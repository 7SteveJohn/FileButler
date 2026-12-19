//! `fb-fsops` 全模块隔离单元测试。
//!
//! 安全红线声明：
//! - 全部文件系统与 SQLite 操作严格隔离在 `tempfile::TempDir` 中；
//! - 严禁触碰任何真实用户目录或系统真实回收站（回收站测试使用 [`MockTrashExecutor`]）。

use std::collections::{BTreeSet, HashMap};
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime};

use fb_storage::{CustomRule, MultiDbManager, OutboxKind, UserRepo};
use image::{DynamicImage, ImageFormat, Rgb, RgbImage};
use tempfile::TempDir;

use crate::error::{FsOpsError, FsOpsResult};
use crate::hash_dedupe::{
    dedupe_cleanup, file_hash, find_duplicates, quarantine_purge_with_executor, quarantine_status,
    DuplicateGroup, FileEntry,
};
use crate::ops::{
    build_plan, execute_plan, list_empty_dirs, redo_batch, rename_files, transfer_files,
    trash_empty_dirs_with_executor, undo_batch, PlanFileInput, RenameRow,
};
use crate::path_util::{
    copy_then_remove, format_unix_secs_compact, split_ext, strip_verbatim_prefix,
};
use crate::simimg::{
    cluster_similar_hashes, dhash, find_similar_images, hamming, is_low_information_hash,
};
use crate::space::{find_conflict_files, find_conflict_files_from_entries, space_analysis, ConflictFileInput, SpaceFileItem, TOP_DIR_LIMIT};
use crate::trash::{
    build_shfileop_params, encode_shfileop_pfrom, trash_files_with_executor, TrashExecutor,
    DEFAULT_TRASH_FLAGS, SH_FOF_ALLOWUNDO, SH_FOF_NOCONFIRMATION, SH_FOF_NOERRORUI, SH_FOF_SILENT,
    SH_FO_DELETE,
};

// ---------------------------------------------------------------------------
// 测试夹具（100% TempDir 隔离 + MockTrashExecutor）
// ---------------------------------------------------------------------------

struct TestEnv {
    _root: TempDir,
    work_dir: PathBuf,
    quarantine_dir: PathBuf,
    user_repo: UserRepo,
}

impl TestEnv {
    fn new() -> Self {
        let root = TempDir::new().expect("create tempdir");
        let data_dir = root.path().join("data");
        let work_dir = root.path().join("work");
        let quarantine_dir = data_dir.join("待清理");
        fs::create_dir_all(&data_dir).expect("mkdir data");
        fs::create_dir_all(&work_dir).expect("mkdir work");
        let db = Arc::new(MultiDbManager::open_with_pool_size(&data_dir, 2).expect("open multi db"));
        let user_repo = UserRepo::new(db);
        Self {
            _root: root,
            work_dir,
            quarantine_dir,
            user_repo,
        }
    }

    fn write_file(&self, rel: &str, bytes: &[u8]) -> PathBuf {
        let p = self.work_dir.join(rel);
        if let Some(parent) = p.parent() {
            fs::create_dir_all(parent).expect("mkdir parent");
        }
        fs::write(&p, bytes).expect("write test file");
        p
    }
}

/// 离线 Mock 回收站执行器：仅在 TempDir 中移除目标并记录调用历史，绝不触碰系统真实回收站。
struct MockTrashExecutor {
    allowed_root: PathBuf,
    fail_on_substring: Option<String>,
    deleted: Mutex<Vec<PathBuf>>,
}

impl MockTrashExecutor {
    fn new(allowed_root: &Path) -> Self {
        Self {
            allowed_root: allowed_root.to_path_buf(),
            fail_on_substring: None,
            deleted: Mutex::new(Vec::new()),
        }
    }

    fn with_failure(allowed_root: &Path, needle: &str) -> Self {
        Self {
            allowed_root: allowed_root.to_path_buf(),
            fail_on_substring: Some(needle.to_string()),
            deleted: Mutex::new(Vec::new()),
        }
    }

    fn deleted_paths(&self) -> Vec<PathBuf> {
        self.deleted.lock().expect("lock").clone()
    }
}

impl TrashExecutor for MockTrashExecutor {
    fn send_to_recycle_bin(&self, path: &Path) -> FsOpsResult<()> {
        // 双重保险：确保 Mock 只会删除本次测试 TempDir 下的路径
        let p_str = path.to_string_lossy().to_lowercase();
        let root_str = self.allowed_root.to_string_lossy().to_lowercase();
        assert!(
            p_str.starts_with(&root_str),
            "refusing to delete outside TempDir: {}",
            path.display()
        );

        if let Some(needle) = &self.fail_on_substring {
            if path.to_string_lossy().contains(needle) {
                return Err(FsOpsError::TrashFailed {
                    code: 32,
                    message: "simulated sharing violation".into(),
                });
            }
        }

        let meta = fs::symlink_metadata(path)?;
        if meta.is_dir() {
            fs::remove_dir_all(path)?;
        } else {
            fs::remove_file(path)?;
        }
        self.deleted.lock().expect("lock").push(path.to_path_buf());
        Ok(())
    }
}

fn set_file_mtime(path: &Path, secs_ago: u64) {
    let target = SystemTime::now()
        .checked_sub(Duration::from_secs(secs_ago))
        .unwrap_or(SystemTime::UNIX_EPOCH);
    let f = fs::OpenOptions::new()
        .write(true)
        .open(path)
        .expect("open for mtime");
    f.set_modified(target).expect("set_modified");
}

// ---------------------------------------------------------------------------
// 1. path_util 测试
// ---------------------------------------------------------------------------

#[test]
fn test_path_util_split_ext_and_verbatim_and_timestamp() {
    assert_eq!(split_ext("report.pdf"), ("report", ".pdf"));
    assert_eq!(split_ext("archive.tar.gz"), ("archive.tar", ".gz"));
    assert_eq!(split_ext("README"), ("README", ""));
    assert_eq!(split_ext(".gitignore"), (".gitignore", ""));
    assert_eq!(split_ext("..hidden"), ("..hidden", ""));
    assert_eq!(split_ext(".config.json"), (".config", ".json"));

    assert_eq!(
        strip_verbatim_prefix(Path::new(r"\\?\C:\foo\bar.txt")),
        PathBuf::from(r"C:\foo\bar.txt")
    );
    assert_eq!(
        strip_verbatim_prefix(Path::new(r"\\?\UNC\server\share\a.txt")),
        PathBuf::from(r"\\server\share\a.txt")
    );

    assert_eq!(format_unix_secs_compact(0), "19700101-000000");
    // 2024-02-29 23:59:59 UTC (闰年)
    assert_eq!(format_unix_secs_compact(1_709_251_199), "20240229-235959");
    // 2026-06-15 12:34:56 UTC
    assert_eq!(format_unix_secs_compact(1_781_526_896), "20260615-123456");
}

#[test]
fn test_cross_device_copy_then_remove_fallback() {
    let env = TestEnv::new();
    let src_file = env.write_file("src.bin", b"cross-device-payload");
    let dst_file = env.work_dir.join("nested").join("dst.bin");
    copy_then_remove(&src_file, &dst_file).expect("copy_then_remove file");
    assert!(!src_file.exists());
    assert_eq!(fs::read(&dst_file).expect("read dst"), b"cross-device-payload");

    let _ = env.write_file("src_dir/sub/a.txt", b"hello");
    let _ = env.write_file("src_dir/b.txt", b"world");
    let src_dir = env.work_dir.join("src_dir");
    let dst_dir = env.work_dir.join("moved_dir");
    copy_then_remove(&src_dir, &dst_dir).expect("copy_then_remove dir");
    assert!(!src_dir.exists());
    assert_eq!(fs::read(dst_dir.join("sub/a.txt")).unwrap(), b"hello");
    assert_eq!(fs::read(dst_dir.join("b.txt")).unwrap(), b"world");
}

// ---------------------------------------------------------------------------
// 2. trash.rs 测试（Win32 双 NUL UTF-16 + Mock 执行 + 删除前 is_dir）
// ---------------------------------------------------------------------------

#[test]
fn test_encode_shfileop_pfrom_double_nul_and_flags() {
    let single = build_shfileop_params(r"\\?\C:\Temp\中文文件.txt").expect("build params");
    assert_eq!(single.w_func, SH_FO_DELETE);
    assert_eq!(single.f_flags, DEFAULT_TRASH_FLAGS);
    assert_ne!(single.f_flags & SH_FOF_ALLOWUNDO, 0);
    assert_ne!(single.f_flags & SH_FOF_NOCONFIRMATION, 0);
    assert_ne!(single.f_flags & SH_FOF_SILENT, 0);
    assert_ne!(single.f_flags & SH_FOF_NOERRORUI, 0);

    // 严格双 NUL 结尾，且剥离了 \\?\ 前缀
    let len = single.p_from.len();
    assert!(len >= 3);
    assert_eq!(single.p_from[len - 1], 0);
    assert_eq!(single.p_from[len - 2], 0);
    assert_ne!(single.p_from[len - 3], 0);
    let decoded = String::from_utf16(&single.p_from[..len - 2]).expect("valid utf16");
    assert_eq!(decoded, r"C:\Temp\中文文件.txt");

    // 多路径：以单 0 分隔、末尾双 0
    let multi = encode_shfileop_pfrom(&[r"C:\Temp\a.txt", r"C:\Temp\b.txt"]).expect("multi");
    assert_eq!(&multi[multi.len() - 2..], &[0, 0]);
    let parts: Vec<String> = multi[..multi.len() - 2]
        .split(|&u| u == 0)
        .map(|s| String::from_utf16(s).unwrap())
        .collect();
    assert_eq!(parts, vec![r"C:\Temp\a.txt", r"C:\Temp\b.txt"]);

    // 非法输入拦截
    let empty: [&str; 0] = [];
    assert!(matches!(
        encode_shfileop_pfrom(&empty),
        Err(FsOpsError::InvalidInput(_))
    ));
    assert!(matches!(
        encode_shfileop_pfrom(&["   "]),
        Err(FsOpsError::InvalidInput(_))
    ));
    assert!(matches!(
        encode_shfileop_pfrom(&["C:\\Temp\\bad\0name.txt"]),
        Err(FsOpsError::InvalidInput(_))
    ));
}

#[test]
fn test_trash_files_records_is_dir_before_delete_and_writes_outbox() {
    let env = TestEnv::new();
    let f = env.write_file("doc.txt", b"content");
    let _nested = env.write_file("folder/inside.txt", b"child");
    let dir = env.work_dir.join("folder");
    let locked = env.write_file("locked_file.txt", b"busy");
    let missing = env.work_dir.join("ghost.txt");

    let mock = MockTrashExecutor::with_failure(env._root.path(), "locked_file");
    let resp = trash_files_with_executor(
        &[&f, &dir, &locked, &missing],
        Some(&env.user_repo),
        &mock,
    );

    assert_eq!(resp.batch_id.len(), 12);
    assert_eq!(resp.results.len(), 4);

    // 文件已真删，但 is_dir=false
    assert!(resp.results[0].ok);
    assert!(!resp.results[0].is_dir);
    assert!(!f.exists());

    // 目录已真删（事后 is_dir() 会返回 false），但预记录 is_dir=true！
    assert!(resp.results[1].ok);
    assert!(resp.results[1].is_dir);
    assert!(!dir.exists());

    // 失败项 & 不存在项
    assert!(!resp.results[2].ok);
    assert!(locked.exists());
    assert!(!resp.results[3].ok);

    // 验证 operations 与 sync_outbox 精准分派 PathRemoved vs DirRemoved
    let ops = env
        .user_repo
        .list_operations(Some(&resp.batch_id), 20)
        .expect("list ops");
    assert_eq!(ops.len(), 2);
    assert!(ops.iter().all(|o| o.action == "trash" && o.dst == "回收站"));

    let outbox = env
        .user_repo
        .list_pending_outbox(0, 20)
        .expect("list outbox");
    assert_eq!(outbox.len(), 2);
    assert_eq!(outbox[0].kind, OutboxKind::PathRemoved.as_str());
    assert_eq!(outbox[0].src_path, f.to_string_lossy());
    assert_eq!(outbox[1].kind, OutboxKind::DirRemoved.as_str());
    assert_eq!(outbox[1].src_path, dir.to_string_lossy());
    assert_eq!(mock.deleted_paths().len(), 2);
}

// ---------------------------------------------------------------------------
// 3. ops.rs 测试（rename / transfer / plan / execute / undo / redo / empty_dirs）
// ---------------------------------------------------------------------------

#[test]
fn test_rename_files_conflict_resolution_case_only_and_outbox() {
    let env = TestEnv::new();
    let existing = env.write_file("target.txt", b"original-target");
    let src1 = env.write_file("a.txt", b"from-a");
    let src2 = env.write_file("b.txt", b"from-b");
    let case_src = env.write_file("readme.md", b"case-test");

    let rows = vec![
        // 冲突 → target (1).txt
        RenameRow {
            src: src1.to_string_lossy().into_owned(),
            new_name: "target.txt".into(),
        },
        // 再次冲突 → target (2).txt
        RenameRow {
            src: src2.to_string_lossy().into_owned(),
            new_name: "target.txt".into(),
        },
        // 仅大小写改名 → README.md（不追加 (1)）
        RenameRow {
            src: case_src.to_string_lossy().into_owned(),
            new_name: "README.md".into(),
        },
        // 路径穿越拒绝
        RenameRow {
            src: existing.to_string_lossy().into_owned(),
            new_name: r"..\evil.txt".into(),
        },
        // 同名跳过
        RenameRow {
            src: existing.to_string_lossy().into_owned(),
            new_name: "target.txt".into(),
        },
    ];

    let resp = rename_files(&rows, Some(&env.user_repo));
    assert_eq!(resp.results.len(), 4);
    assert!(resp.results[0].ok);
    assert!(resp.results[0]
        .dst
        .as_deref()
        .unwrap()
        .ends_with("target (1).txt"));
    assert!(resp.results[1].ok);
    assert!(resp.results[1]
        .dst
        .as_deref()
        .unwrap()
        .ends_with("target (2).txt"));
    assert!(resp.results[2].ok);
    assert!(resp.results[2]
        .dst
        .as_deref()
        .unwrap()
        .ends_with("README.md"));
    assert!(!resp.results[3].ok);

    // 原 target.txt 绝未被覆盖
    assert_eq!(fs::read(&existing).unwrap(), b"original-target");
    assert_eq!(fs::read(env.work_dir.join("target (1).txt")).unwrap(), b"from-a");
    assert_eq!(fs::read(env.work_dir.join("target (2).txt")).unwrap(), b"from-b");

    // operations & sync_outbox 联动校验
    let ops = env
        .user_repo
        .list_operations(Some(&resp.batch_id), 20)
        .unwrap();
    assert_eq!(ops.len(), 3);
    assert!(ops.iter().all(|o| o.action == "rename"));

    let outbox = env.user_repo.list_pending_outbox(0, 20).unwrap();
    assert_eq!(outbox.len(), 3);
    assert!(outbox
        .iter()
        .all(|e| e.kind == OutboxKind::PathMoved.as_str()));

    // JSON 字段兼容性校验
    let json = serde_json::to_value(&resp).expect("serialize rename resp");
    assert!(json.get("batch_id").is_some());
    assert!(json.get("results").and_then(|v| v.as_array()).is_some());
}

#[test]
fn test_transfer_files_move_copy_and_safety_guards() {
    let env = TestEnv::new();
    let dest = env.work_dir.join("dest");
    fs::create_dir_all(&dest).unwrap();

    // 参数校验
    let empty: [&Path; 0] = [];
    assert!(!transfer_files(&empty, &dest, "move", None).ok);
    let f_move = env.write_file("src_move.txt", b"move-data");
    assert!(!transfer_files(&[&f_move], &dest, "invalid", None).ok);
    assert!(!transfer_files(&[&f_move], env.work_dir.join("no_such_dir"), "move", None).ok);

    // 目标已有同名文件 → 自动 (1)
    let _existing = env.write_file("dest/src_move.txt", b"keep-me");
    let mv_resp = transfer_files(&[&f_move], &dest, "move", Some(&env.user_repo));
    assert!(mv_resp.ok);
    assert!(mv_resp.results[0].ok);
    assert!(!f_move.exists());
    assert_eq!(fs::read(dest.join("src_move.txt")).unwrap(), b"keep-me");
    assert_eq!(fs::read(dest.join("src_move (1).txt")).unwrap(), b"move-data");

    let outbox_after_move = env.user_repo.list_pending_outbox(0, 20).unwrap();
    assert_eq!(outbox_after_move.len(), 1);
    assert_eq!(outbox_after_move[0].kind, OutboxKind::PathMoved.as_str());

    // copy 目录：源保留，记 operations("copy")，不追加 PathMoved outbox
    let _d_child = env.write_file("pack/sub/item.txt", b"pack-body");
    let pack_dir = env.work_dir.join("pack");
    let cp_resp = transfer_files(&[&pack_dir], &dest, "copy", Some(&env.user_repo));
    assert!(cp_resp.ok);
    assert!(cp_resp.results[0].ok);
    assert!(pack_dir.join("sub/item.txt").exists());
    assert_eq!(
        fs::read(dest.join("pack/sub/item.txt")).unwrap(),
        b"pack-body"
    );
    let outbox_after_copy = env.user_repo.list_pending_outbox(0, 20).unwrap();
    assert_eq!(outbox_after_copy.len(), 1);

    // 禁止撤销 copy 批次（计入 skipped）
    let undo_cp = undo_batch(cp_resp.batch_id.as_deref().unwrap(), &env.user_repo);
    assert_eq!(undo_cp.undone, 0);
    assert_eq!(undo_cp.skipped, 1);
    assert!(dest.join("pack/sub/item.txt").exists());

    // 禁止把目录移入/复制到自身子目录
    let sub_inside = pack_dir.join("sub");
    let self_mv = transfer_files(&[&pack_dir], &sub_inside, "move", None);
    assert!(!self_mv.results[0].ok);
    let self_cp = transfer_files(&[&pack_dir], &sub_inside, "copy", None);
    assert!(!self_cp.results[0].ok);
}

#[test]
fn test_build_execute_undo_redo_plan_with_exif_and_rules() {
    let env = TestEnv::new();
    let target_root = env.work_dir.join("organized");

    let f_pdf = env.write_file("inbox/spec.pdf", b"pdf-bytes");
    let f_dup_name = env.write_file("inbox2/spec.pdf", b"pdf-bytes-2");
    let f_custom = env.write_file("inbox/model.xyz", b"custom-ext");
    let f_ai = env.write_file("inbox/mystery.bin", b"ai-bin");
    // 构造最小 JPEG 头 + ASCII EXIF 日期
    let mut jpeg_bytes = vec![0xFF, 0xD8, 0xFF, 0xE1, 0x00, 0x20];
    jpeg_bytes.extend_from_slice(b"Exif\0\x002023:08:15 10:20:30\0");
    let f_jpg_exif = env.write_file("inbox/trip.jpg", &jpeg_bytes);
    let f_png_no_exif = env.write_file("inbox/plain.png", b"not-a-jpeg");
    // 已在目标位置 → skip
    let f_already = env.write_file("organized/文档/文本/note.txt", b"already");

    let custom_rules = vec![CustomRule {
        id: 1,
        pattern: "xyz".into(),
        category: "3D模型".into(),
        sub: "打印".into(),
        enabled: 1,
    }];
    let mut category_map = HashMap::new();
    category_map.insert(
        f_png_no_exif.to_string_lossy().into_owned(),
        ("设计素材".to_string(), "图标".to_string()),
    );

    let inputs = vec![
        PlanFileInput {
            path: f_pdf.to_string_lossy().into_owned(),
            name: "spec.pdf".into(),
            ext: "pdf".into(),
            size: 9,
            ai_category: None,
        },
        PlanFileInput {
            path: f_dup_name.to_string_lossy().into_owned(),
            name: "spec.pdf".into(),
            ext: "pdf".into(),
            size: 11,
            ai_category: None,
        },
        PlanFileInput {
            path: f_custom.to_string_lossy().into_owned(),
            name: "model.xyz".into(),
            ext: "xyz".into(),
            size: 10,
            ai_category: None,
        },
        PlanFileInput {
            path: f_ai.to_string_lossy().into_owned(),
            name: "mystery.bin".into(),
            ext: "bin".into(),
            size: 6,
            ai_category: Some("归档".into()),
        },
        PlanFileInput {
            path: f_jpg_exif.to_string_lossy().into_owned(),
            name: "trip.jpg".into(),
            ext: "jpg".into(),
            size: jpeg_bytes.len() as u64,
            ai_category: None,
        },
        PlanFileInput {
            path: f_png_no_exif.to_string_lossy().into_owned(),
            name: "plain.png".into(),
            ext: "png".into(),
            size: 10,
            ai_category: None,
        },
        PlanFileInput {
            path: f_already.to_string_lossy().into_owned(),
            name: "note.txt".into(),
            ext: "txt".into(),
            size: 7,
            ai_category: None,
        },
    ];

    let built = build_plan(
        &inputs,
        &target_root,
        Some(&category_map),
        true,
        &custom_rules,
    );
    assert_eq!(built.plan.len(), 7);
    assert_eq!(built.plan[0].action, "move");
    assert_eq!(built.plan[1].action, "move");
    assert!(built.plan[1].dst.ends_with("spec (1).pdf"));
    assert_eq!(built.plan[2].category, "3D模型");
    assert_eq!(built.plan[2].sub, "打印");
    assert_eq!(built.plan[3].category, "归档");
    assert_eq!(built.plan[4].category, "图片");
    assert_eq!(built.plan[4].sub, "2023");
    assert_eq!(built.plan[5].category, "设计素材");
    assert_eq!(built.plan[6].action, "skip");
    assert_eq!(built.summary.get("文档").unwrap().count, 2);
    assert_eq!(built.summary.get("文档").unwrap().size, 20);

    // 执行计划
    let exec_resp = execute_plan(&built.plan, Some(&env.user_repo));
    assert_eq!(exec_resp.results.len(), 6);
    assert!(exec_resp.results.iter().all(|r| r.ok));
    assert!(!f_pdf.exists());
    assert!(target_root.join("文档/PDF/spec.pdf").exists());
    assert!(target_root.join("文档/PDF/spec (1).pdf").exists());
    assert!(target_root.join("图片/2023/trip.jpg").exists());

    // 撤销批次
    let undo_resp = undo_batch(&exec_resp.batch_id, &env.user_repo);
    assert_eq!(undo_resp.undone, 6);
    assert_eq!(undo_resp.failed, 0);
    assert!(f_pdf.exists());
    assert!(f_dup_name.exists());
    assert!(f_jpg_exif.exists());
    assert!(!target_root.join("文档/PDF/spec.pdf").exists());

    // 重做批次
    let redo_resp = redo_batch(&exec_resp.batch_id, &env.user_repo);
    assert_eq!(redo_resp.redone, 6);
    assert_eq!(redo_resp.failed, 0);
    assert!(!f_pdf.exists());
    assert!(target_root.join("文档/PDF/spec.pdf").exists());
    assert!(target_root.join("图片/2023/trip.jpg").exists());

    // outbox 应累计 6(exec) + 6(undo) + 6(redo) = 18 条 path_moved
    let outbox = env.user_repo.list_pending_outbox(0, 100).unwrap();
    assert_eq!(outbox.len(), 18);
    assert!(outbox
        .iter()
        .all(|e| e.kind == OutboxKind::PathMoved.as_str()));
}

#[test]
fn test_undo_batch_reverse_chain_and_recycle_bin_skip() {
    let env = TestEnv::new();
    let p_a = env.write_file("chain_a.txt", b"chain");
    let p_b = env.work_dir.join("chain_b.txt");
    let p_c = env.work_dir.join("chain_c.txt");

    fs::rename(&p_a, &p_b).unwrap();
    fs::rename(&p_b, &p_c).unwrap();
    let bid = "chainbatch01";
    env.user_repo
        .log_operation(bid, "move", &p_a.to_string_lossy(), &p_b.to_string_lossy())
        .unwrap();
    env.user_repo
        .log_operation(bid, "move", &p_b.to_string_lossy(), &p_c.to_string_lossy())
        .unwrap();
    env.user_repo
        .log_operation(bid, "copy", "x", "y")
        .unwrap();
    env.user_repo
        .log_operation(bid, "trash", "z", "回收站")
        .unwrap();

    let res = undo_batch(bid, &env.user_repo);
    assert_eq!(res.undone, 2);
    assert_eq!(res.failed, 0);
    assert_eq!(res.skipped, 1);
    assert_eq!(res.recycle_bin, 1);
    assert!(p_a.exists());
    assert!(!p_b.exists());
    assert!(!p_c.exists());
    assert_eq!(fs::read(&p_a).unwrap(), b"chain");
}

#[test]
fn test_list_and_trash_empty_dirs_bottom_up_with_protected_exclusion() {
    let env = TestEnv::new();
    let root = env.work_dir.join("tree");
    let deep = root.join("empty_a/empty_b/empty_c");
    let solo = root.join("solo_empty");
    let git_dir = root.join("has_git/.git");
    let nm_dir = root.join("has_nm/node_modules");
    let hidden_dot = root.join("has_hidden/.secret");
    fs::create_dir_all(&deep).unwrap();
    fs::create_dir_all(&solo).unwrap();
    fs::create_dir_all(&git_dir).unwrap();
    fs::create_dir_all(&nm_dir).unwrap();
    fs::create_dir_all(&hidden_dot).unwrap();
    let _keep = env.write_file("tree/non_empty/keep.txt", b"1");

    // Windows 隐藏属性目录保护验证
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        use windows::core::PCWSTR;
        use windows::Win32::Storage::FileSystem::{SetFileAttributesW, FILE_ATTRIBUTE_HIDDEN};
        let win_hidden = root.join("has_win_hidden/secret_attr");
        fs::create_dir_all(&win_hidden).unwrap();
        let wide: Vec<u16> = win_hidden
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        unsafe {
            SetFileAttributesW(PCWSTR(wide.as_ptr()), FILE_ATTRIBUTE_HIDDEN).expect("set hidden");
        }
    }

    let listed = list_empty_dirs(&root);
    // 仅 empty_c, empty_b, empty_a, solo_empty；不包含 root 本身及任何保护目录或其父目录
    assert_eq!(listed.dirs.len(), 4, "dirs = {:?}", listed.dirs);
    let idx_c = listed.dirs.iter().position(|d| d.ends_with("empty_c")).unwrap();
    let idx_b = listed.dirs.iter().position(|d| d.ends_with("empty_b")).unwrap();
    let idx_a = listed.dirs.iter().position(|d| d.ends_with("empty_a")).unwrap();
    assert!(idx_c < idx_b && idx_b < idx_a, "must be bottom-up order");

    // 顺序传给 trash_empty_dirs_with_executor 应一次性清空整棵嵌套空目录树
    let mock = MockTrashExecutor::new(env._root.path());
    let trashed = trash_empty_dirs_with_executor(&listed.dirs, Some(&env.user_repo), &mock);
    assert_eq!(trashed.results.len(), 4);
    assert!(trashed.results.iter().all(|r| r.ok && r.is_dir));
    assert!(!root.join("empty_a").exists());
    assert!(!solo.exists());
    assert!(git_dir.exists());
    assert!(nm_dir.exists());

    // 拒绝回收非空目录与受保护目录
    let guard_resp = trash_empty_dirs_with_executor(
        &[root.join("non_empty"), git_dir.clone()],
        Some(&env.user_repo),
        &mock,
    );
    assert!(!guard_resp.results[0].ok);
    assert!(!guard_resp.results[1].ok);

    let outbox = env.user_repo.list_pending_outbox(0, 20).unwrap();
    assert_eq!(outbox.len(), 4);
    assert!(outbox
        .iter()
        .all(|e| e.kind == OutboxKind::DirRemoved.as_str()));
}

// ---------------------------------------------------------------------------
// 4. hash_dedupe.rs 测试（file_hash / find_duplicates / dedupe_cleanup / quarantine）
// ---------------------------------------------------------------------------

#[test]
fn test_file_hash_rfc_vectors_and_errors() {
    let env = TestEnv::new();
    let empty = env.write_file("empty.bin", b"");
    let abc = env.write_file("abc.txt", b"abc");

    // 空串标准向量
    assert_eq!(
        file_hash(&empty, "").hash.as_deref(),
        Some("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    );
    assert_eq!(
        file_hash(&empty, "sha1").hash.as_deref(),
        Some("da39a3ee5e6b4b0d3255bfef95601890afd80709")
    );
    assert_eq!(
        file_hash(&empty, "md5").hash.as_deref(),
        Some("d41d8cd98f00b204e9800998ecf8427e")
    );

    // "abc" 标准向量
    assert_eq!(
        file_hash(&abc, "sha256").hash.as_deref(),
        Some("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    );
    assert_eq!(
        file_hash(&abc, "sha1").hash.as_deref(),
        Some("a9993e364706816aba3e25717850c26c9cd0d89d")
    );
    assert_eq!(
        file_hash(&abc, "md5").hash.as_deref(),
        Some("900150983cd24fb0d6963f7d28e17f72")
    );

    // 跨越 64 字节块边界的多块测试（"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"）
    let multi = env.write_file(
        "multi.txt",
        b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
    );
    assert_eq!(
        file_hash(&multi, "sha1").hash.as_deref(),
        Some("84983e441c3bd26ebaae4aa1f95129e5e54670f1")
    );
    assert_eq!(
        file_hash(&multi, "md5").hash.as_deref(),
        Some("8215ef0796a20bcaaae116d3876c664a")
    );

    // 错误分支
    assert!(!file_hash(&abc, "blake99").ok);
    assert!(!file_hash(env.work_dir.join("missing.txt"), "sha256").ok);
}

#[test]
fn test_find_duplicates_three_stage_pipeline() {
    let env = TestEnv::new();

    // 0 字节文件应跳过
    let z1 = env.write_file("z1.bin", b"");
    let z2 = env.write_file("z2.bin", b"");

    // 小文件（<= 8KB）快速指纹直出全量
    let s1 = env.write_file("small_1.txt", b"small-dup-payload");
    let s2 = env.write_file("small_2.txt", b"small-dup-payload");

    // 大文件（20KB）：首尾 4KB 相同但中间字节不同（验证阶段 3 全量 SHA-256 精确区分）
    let mut big_base = vec![0xAA_u8; 20_480];
    let mut big_mid_diff = big_base.clone();
    big_mid_diff[10_000] = 0x55;
    let mut big_tail_diff = big_base.clone();
    big_tail_diff[20_470] = 0x77;
    big_base[0] = 0x11;
    big_mid_diff[0] = 0x11;
    big_tail_diff[0] = 0x11;

    let b1 = env.write_file("big_1.bin", &big_base);
    let b2 = env.write_file("big_2.bin", &big_base);
    let b3 = env.write_file("big_3.bin", &big_base);
    let b_mid = env.write_file("big_mid_diff.bin", &big_mid_diff);
    let b_tail = env.write_file("big_tail_diff.bin", &big_tail_diff);

    let mk = |p: &Path, sz: u64| FileEntry {
        path: p.to_string_lossy().into_owned(),
        size: sz,
        ext: String::new(),
        mtime: None,
    };

    let entries = vec![
        mk(&z1, 0),
        mk(&z2, 0),
        mk(&s1, 17),
        mk(&s1, 17), // 故意重复传入同一路径，验证去重
        mk(&s2, 17),
        mk(&b1, 20_480),
        mk(&b2, 20_480),
        mk(&b3, 20_480),
        mk(&b_mid, 20_480),
        mk(&b_tail, 20_480),
    ];

    let resp = find_duplicates(&entries);
    assert_eq!(resp.groups.len(), 2);
    // 第 1 组应为可释放空间更大的 20KB 组（3 份 → 浪费 40960）
    assert_eq!(resp.groups[0].size, 20_480);
    assert_eq!(resp.groups[0].paths.len(), 3);
    assert_eq!(resp.groups[0].hash.len(), 16);
    assert_eq!(resp.groups[1].size, 17);
    assert_eq!(resp.groups[1].paths.len(), 2);
    assert_eq!(resp.total_waste, 20_480 * 2 + 17);
}

#[test]
fn test_dedupe_cleanup_rules_dry_run_undo_and_quarantine_purge() {
    let env = TestEnv::new();
    let short_old = env.write_file("a.txt", b"dup-data-12345");
    let long_new = env.write_file("very/deep/nested/copy_of_a.txt", b"dup-data-12345");
    let mid_pinned = env.write_file("sub/pinned.txt", b"dup-data-12345");
    set_file_mtime(&short_old, 300);
    set_file_mtime(&mid_pinned, 150);
    set_file_mtime(&long_new, 10);

    let group = DuplicateGroup {
        hash: "deadbeef12345678".into(),
        size: 14,
        paths: vec![
            short_old.to_string_lossy().into_owned(),
            long_new.to_string_lossy().into_owned(),
            mid_pinned.to_string_lossy().into_owned(),
        ],
    };

    // 1. dry_run 不动磁盘、不写库
    let dry = dedupe_cleanup(
        std::slice::from_ref(&group),
        "shortest_path",
        true,
        None,
        &env.quarantine_dir,
        Some(&env.user_repo),
    );
    assert!(dry.dry_run);
    assert_eq!(dry.kept, 1);
    assert_eq!(dry.moved, 2);
    assert!(short_old.exists() && long_new.exists() && mid_pinned.exists());
    assert!(!env.quarantine_dir.exists());
    assert!(env.user_repo.list_pending_outbox(0, 20).unwrap().is_empty());

    // 2. keep_paths 显式保留优先于 keep_rule
    let keep_list = vec![mid_pinned.to_string_lossy().into_owned()];
    let real = dedupe_cleanup(
        std::slice::from_ref(&group),
        "newest",
        false,
        Some(&keep_list),
        &env.quarantine_dir,
        Some(&env.user_repo),
    );
    assert!(!real.dry_run);
    assert_eq!(real.kept, 1);
    assert_eq!(real.moved, 2);
    assert_eq!(real.failed, 0);
    assert!(mid_pinned.exists());
    assert!(!short_old.exists());
    assert!(!long_new.exists());

    // 验证 outbox 写入 2 条 path_removed
    let outbox = env.user_repo.list_pending_outbox(0, 20).unwrap();
    assert_eq!(outbox.len(), 2);
    assert!(outbox
        .iter()
        .all(|e| e.kind == OutboxKind::PathRemoved.as_str()));

    // 验证 quarantine_status
    let st = quarantine_status(&env.quarantine_dir);
    assert_eq!(st.items.len(), 1);
    assert_eq!(st.total_files, 2);
    assert_eq!(st.total_size, 28);

    // 3. 隔离区批次可被 undo_batch 完整撤销还原
    let undone = undo_batch(&real.batch_id, &env.user_repo);
    assert_eq!(undone.undone, 2);
    assert_eq!(undone.failed, 0);
    assert!(short_old.exists() && long_new.exists() && mid_pinned.exists());

    // 4. 再测试 shortest_path 规则清理并验证 quarantine_purge 越界防护
    let real2 = dedupe_cleanup(
        std::slice::from_ref(&group),
        "shortest_path",
        false,
        None,
        &env.quarantine_dir,
        Some(&env.user_repo),
    );
    assert_eq!(real2.moved, 2);
    assert!(short_old.exists());
    assert!(!long_new.exists());
    assert!(!mid_pinned.exists());

    let mock = MockTrashExecutor::new(env._root.path());
    let bad_names = vec![
        "..".to_string(),
        r"..\work".to_string(),
        "a/b".to_string(),
        "missing_batch".to_string(),
    ];
    let bad_purge = quarantine_purge_with_executor(
        &env.quarantine_dir,
        Some(&bad_names),
        Some(&env.user_repo),
        &mock,
    );
    assert!(!bad_purge.ok);
    assert_eq!(bad_purge.purged, 0);
    assert_eq!(bad_purge.failed, 4);

    // 合法全部清除（经 Mock 回收站）
    let ok_purge =
        quarantine_purge_with_executor(&env.quarantine_dir, None, Some(&env.user_repo), &mock);
    assert!(ok_purge.ok);
    assert!(ok_purge.purged >= 1);
    assert_eq!(ok_purge.freed_bytes, 28);
    assert_eq!(quarantine_status(&env.quarantine_dir).total_files, 0);
}

#[test]
fn test_dedupe_cleanup_oldest_and_newest_rules() {
    let env = TestEnv::new();
    let old_f = env.write_file("old_long_name_file.txt", b"same");
    let new_f = env.write_file("new.txt", b"same");
    set_file_mtime(&old_f, 500);
    set_file_mtime(&new_f, 10);

    let g = DuplicateGroup {
        hash: "1111222233334444".into(),
        size: 4,
        paths: vec![
            old_f.to_string_lossy().into_owned(),
            new_f.to_string_lossy().into_owned(),
        ],
    };

    // oldest 保留 old_f
    let r = dedupe_cleanup(&[g], "oldest", false, None, &env.quarantine_dir, None);
    assert_eq!(r.moved, 1);
    assert!(old_f.exists());
    assert!(!new_f.exists());
}

// ---------------------------------------------------------------------------
// 5. simimg.rs 测试（dHash + 纯色过滤 + LSH 分桶 vs 暴力一致性）
// ---------------------------------------------------------------------------

fn make_textured_image(width: u32, height: u32, variant: u32) -> DynamicImage {
    let mut img = RgbImage::new(width, height);
    for y in 0..height {
        for x in 0..width {
            let nx = (x * 8) / width.max(1);
            let ny = (y * 8) / height.max(1);
            let v: u8 = if variant == 0 {
                // 高对比度非对称网格/条纹图案，确保 dHash 约一半为 1
                let wave = ((nx * 3 + ny * 5) % 4) as u8 * 65;
                if (nx + ny).is_multiple_of(2) {
                    wave
                } else {
                    255_u8.saturating_sub(wave)
                }
            } else {
                // 完全不同的图案（垂直反转 + 强对角块）
                let block = if (nx < 4) ^ (ny >= 4) { 240 } else { 15 };
                let jitter = ((nx * 7 + ny * 2) % 3) as u8 * 30;
                if block > 128 {
                    block - jitter
                } else {
                    block + jitter
                }
            };
            img.put_pixel(x, y, Rgb([v, v, v]));
        }
    }
    DynamicImage::ImageRgb8(img)
}

fn make_solid_image(width: u32, height: u32, luma: u8) -> DynamicImage {
    let img = RgbImage::from_pixel(width, height, Rgb([luma, luma, luma]));
    DynamicImage::ImageRgb8(img)
}

#[test]
fn test_simimg_dhash_scaling_compression_and_solid_filtering() {
    let env = TestEnv::new();
    let base_img = make_textured_image(128, 128, 0);
    let scaled_img = base_img.resize_exact(48, 48, image::imageops::FilterType::Lanczos3);
    let diff_img = make_textured_image(128, 128, 1);
    let solid_white = make_solid_image(64, 64, 255);
    let solid_black = make_solid_image(64, 64, 0);

    let p_orig = env.work_dir.join("scene_orig.png");
    let p_scaled = env.work_dir.join("scene_small.png");
    let p_jpeg = env.work_dir.join("scene_recomp.jpg");
    let p_diff = env.work_dir.join("other.png");
    let p_white = env.work_dir.join("solid_w.png");
    let p_black = env.work_dir.join("solid_b.png");
    let p_txt = env.write_file("not_image.txt", b"hello");

    base_img.save_with_format(&p_orig, ImageFormat::Png).unwrap();
    scaled_img
        .save_with_format(&p_scaled, ImageFormat::Png)
        .unwrap();
    base_img.save_with_format(&p_jpeg, ImageFormat::Jpeg).unwrap();
    diff_img.save_with_format(&p_diff, ImageFormat::Png).unwrap();
    solid_white
        .save_with_format(&p_white, ImageFormat::Png)
        .unwrap();
    solid_black
        .save_with_format(&p_black, ImageFormat::Png)
        .unwrap();

    // 纯色图 dHash 为 0，应被识别为低信息量并自动过滤
    let hw = dhash(&p_white).expect("white dhash");
    let hb = dhash(&p_black).expect("black dhash");
    assert!(is_low_information_hash(hw));
    assert!(is_low_information_hash(hb));

    let h_orig = dhash(&p_orig).expect("orig dhash");
    let h_scaled = dhash(&p_scaled).expect("scaled dhash");
    let h_diff = dhash(&p_diff).expect("diff dhash");
    assert!(!is_low_information_hash(h_orig));
    assert!(hamming(h_orig, h_scaled) <= 10);
    assert!(hamming(h_orig, h_diff) > 10);

    let mk = |p: &Path| FileEntry {
        path: p.to_string_lossy().into_owned(),
        size: fs::metadata(p).map(|m| m.len()).unwrap_or(0),
        ext: String::new(),
        mtime: None,
    };

    let res = find_similar_images(
        &[
            mk(&p_orig),
            mk(&p_scaled),
            mk(&p_jpeg),
            mk(&p_diff),
            mk(&p_white),
            mk(&p_black),
            mk(&p_txt),
        ],
        10,
    );
    assert_eq!(res.groups.len(), 1, "groups = {:?}", res.groups);
    assert_eq!(res.groups[0].hash, "sim:0");
    assert_eq!(res.groups[0].paths.len(), 3);
    assert!(res.total_waste > 0);
}

#[test]
fn test_simimg_lsh_buckets_exact_equivalence_with_bruteforce() {
    // 构造 120 个确定性 64-bit 哈希，包含汉明距离 = 0, 5, 10（跨多个段分布！）与 11 以及传递链
    let mut items: Vec<(String, u64)> = Vec::new();
    let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
    for i in 0..100 {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        items.push((format!("rand_{i}.jpg"), seed));
    }

    // 精确构造跨越 10 个不同 LSH 段的 10-bit 翻转（恰好在阈值边界 10 上，验证抽屉原理 0 漏检）
    let anchor: u64 = 0xA5A5_5A5A_3C3C_C3C3;
    let flip_10_bands: u64 = (1 << 0)
        | (1 << 6)
        | (1 << 12)
        | (1 << 18)
        | (1 << 24)
        | (1 << 30)
        | (1 << 36)
        | (1 << 42)
        | (1 << 48)
        | (1 << 54);
    assert_eq!(flip_10_bands.count_ones(), 10);
    items.push(("anchor_a.jpg".into(), anchor));
    items.push(("anchor_b.jpg".into(), anchor ^ flip_10_bands));
    // 传递链 C 与 B 差 4 位（与 A 差 14 位），并查集应将 A/B/C 聚为同一组
    let flip_4: u64 = (1 << 1) | (1 << 7) | (1 << 13) | (1 << 19);
    items.push(("anchor_c.jpg".into(), anchor ^ flip_10_bands ^ flip_4));

    let normalize = |raw: Vec<Vec<usize>>| -> BTreeSet<Vec<usize>> {
        raw.into_iter()
            .map(|mut g| {
                g.sort_unstable();
                g
            })
            .collect()
    };

    let by_bucket = normalize(cluster_similar_hashes(&items, 10, true));
    let by_brute = normalize(cluster_similar_hashes(&items, 10, false));
    assert_eq!(by_bucket, by_brute, "LSH bucketing must have zero false negatives");

    // 确认 anchor_a/b/c 全部合并到同一组
    let anchor_group = by_bucket
        .iter()
        .find(|g| g.contains(&100))
        .expect("anchor group exists");
    assert!(anchor_group.contains(&101));
    assert!(anchor_group.contains(&102));
}

// ---------------------------------------------------------------------------
// 6. space.rs 测试（space_analysis Top 100 + 常见网盘冲突副本检测）
// ---------------------------------------------------------------------------

#[test]
fn test_space_analysis_categories_and_top_100_dirs() {
    let mut items = Vec::new();
    for i in 0..125_u64 {
        let dir = format!(r"C:\mock\dir_{i:03}");
        items.push(SpaceFileItem {
            path: format!(r"{dir}\file.dat"),
            size: (i + 1) * 100,
            category: if i % 3 == 0 {
                "视频".into()
            } else if i % 3 == 1 {
                "文档".into()
            } else {
                String::new() // 空类别应归入 "其他"
            },
        });
    }
    // 给 dir_000 再追加一个文件测试同目录累加
    items.push(SpaceFileItem {
        path: r"C:\mock\dir_000\extra.dat".into(),
        size: 50_000,
        category: "视频".into(),
    });

    let res = space_analysis(&items);
    assert_eq!(res.by_dir.len(), TOP_DIR_LIMIT);
    assert_eq!(res.by_dir[0].dir, r"C:\mock\dir_000");
    assert_eq!(res.by_dir[0].size, 50_100);
    assert_eq!(res.by_dir[0].count, 2);
    assert_eq!(res.by_dir[1].dir, r"C:\mock\dir_124");
    assert_eq!(res.by_dir[1].size, 12_500);

    assert_eq!(res.total_files, 126);
    let expected_sum: u64 = (1..=125).map(|i| i * 100).sum::<u64>() + 50_000;
    assert_eq!(res.total, expected_sum);

    // 验证 3 个类别存在且按体积降序，数量之和等于 total_files
    assert_eq!(res.by_category.len(), 3);
    assert!(res.by_category.iter().any(|c| c.category == "其他"));
    assert_eq!(
        res.by_category.iter().map(|c| c.count).sum::<usize>(),
        res.total_files
    );
    assert!(res.by_category[0].size >= res.by_category[1].size);
    assert!(res.by_category[1].size >= res.by_category[2].size);
}

#[test]
fn test_find_conflict_files_major_cloud_drives_and_no_false_positives() {
    let env = TestEnv::new();
    let mut paths: Vec<PathBuf> = Vec::new();
    let mut add = |rel: &str| {
        let p = env.write_file(rel, b"x");
        paths.push(p.clone());
        p
    };

    // 原文件
    let orig_budget = add("sync/budget.xlsx");
    let orig_plan = add("sync/方案.docx");
    let orig_report = add("sync/report.pdf");
    let orig_photo = add("sync/photo.jpg");
    let orig_contract = add("sync/合同.docx");
    let orig_doc = add("sync/doc.txt");
    let orig_notes = add("sync/notes.md");

    // 各类同步冲突副本
    let dropbox = add("sync/budget (Alice's conflicted copy 2025-02-01).xlsx");
    let nutstore = add("sync/方案 (冲突副本 2025-03-01).docx");
    let nutstore2 = add("sync/笔记_冲突_20250302.md");
    let onedrive_host = add("sync/slides-DESKTOP-A1B2C3D.pptx");
    let onedrive_copy = add("sync/doc - Copy.txt");
    let icloud = add("sync/photo 2.jpg");
    let syncthing = add("sync/notes.sync-conflict-20250101-120000-ABC1234.md");
    let numbered = add("sync/report (1).pdf");
    let win_cn = add("sync/合同 - 副本.docx");

    // 绝不应误报的正常文件
    let _normal_v2 = add("sync/project-v2.txt");
    let _normal_no_orig_num = add("sync/orphan (1).pdf");
    let _normal_no_orig_icloud = add("sync/vacation 2.jpg");
    let _normal_leading_zero = add("sync/photo 02.jpg");
    let _normal_code = add("sync/main.rs");

    let resp = find_conflict_files(&paths);
    let by_path: HashMap<String, _> = resp
        .items
        .iter()
        .map(|it| (it.path.clone(), it.clone()))
        .collect();

    assert_eq!(resp.items.len(), 9, "detected = {:?}", resp.items);

    let dbx = &by_path[&dropbox.to_string_lossy().into_owned()];
    assert_eq!(dbx.reason, "同步冲突");
    assert_eq!(dbx.provider.as_deref(), Some("Dropbox"));
    assert_eq!(dbx.related, orig_budget.to_string_lossy());

    let nut = &by_path[&nutstore.to_string_lossy().into_owned()];
    assert_eq!(nut.reason, "同步冲突");
    assert_eq!(nut.provider.as_deref(), Some("坚果云"));
    assert_eq!(nut.related, orig_plan.to_string_lossy());
    assert!(by_path.contains_key(&nutstore2.to_string_lossy().into_owned()));

    let od = &by_path[&onedrive_host.to_string_lossy().into_owned()];
    assert_eq!(od.provider.as_deref(), Some("OneDrive"));
    let odc = &by_path[&onedrive_copy.to_string_lossy().into_owned()];
    assert_eq!(odc.provider.as_deref(), Some("OneDrive"));
    assert_eq!(odc.related, orig_doc.to_string_lossy());

    let ic = &by_path[&icloud.to_string_lossy().into_owned()];
    assert_eq!(ic.provider.as_deref(), Some("iCloud"));
    assert_eq!(ic.related, orig_photo.to_string_lossy());

    let st = &by_path[&syncthing.to_string_lossy().into_owned()];
    assert_eq!(st.provider.as_deref(), Some("Syncthing"));
    assert_eq!(st.related, orig_notes.to_string_lossy());

    let nb = &by_path[&numbered.to_string_lossy().into_owned()];
    assert_eq!(nb.reason, "编号副本");
    assert_eq!(nb.related, orig_report.to_string_lossy());

    let wc = &by_path[&win_cn.to_string_lossy().into_owned()];
    assert_eq!(wc.reason, "编号副本");
    assert_eq!(wc.related, orig_contract.to_string_lossy());

    // 测试按 mtime 降序排序（纯内存条目入口，无需磁盘 I/O）
    let mem_res = find_conflict_files_from_entries(&[
        ConflictFileInput {
            path: r"C:\virtual\old (conflict).txt".into(),
            size: 10,
            mtime: 100.0,
        },
        ConflictFileInput {
            path: r"C:\virtual\new (conflict).txt".into(),
            size: 20,
            mtime: 500.0,
        },
    ]);
    assert_eq!(mem_res.items.len(), 2);
    assert!(mem_res.items[0].path.ends_with("new (conflict).txt"));
    assert_eq!(mem_res.items[0].size, 20);
}

#[test]
fn test_large_streaming_hash_over_1mib() {
    let env = TestEnv::new();
    let big = env.work_dir.join("stream_1_5mib.bin");
    {
        let mut f = File::create(&big).unwrap();
        let chunk = vec![0x42_u8; 256 * 1024];
        for _ in 0..6 {
            f.write_all(&chunk).unwrap();
        }
    }
    let h1 = file_hash(&big, "sha256");
    let h2 = file_hash(&big, "sha256");
    assert!(h1.ok);
    assert_eq!(h1.hash, h2.hash);
    assert_eq!(h1.hash.as_deref().unwrap().len(), 64);
}
