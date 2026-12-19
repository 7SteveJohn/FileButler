//! `fb-catalog` 全面单元测试与 100,000 条模拟文件性能基准测试。
//!
//! 安全红线：所有测试严格在 `tempfile::TempDir` 中运行，绝不触碰任何生产目录。

use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use fb_storage::{CustomRule, DbKind, MultiDbManager};
use tempfile::TempDir;

use crate::error::CatalogError;
use crate::memindex::{
    natural_cmp, BrowseParams, FileRecord, MemIndex, SortBy, SortOrder,
    DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL,
};
use crate::rules::{
    contains_han_pinyin, is_temp_file, like_dir_prefix, parent_name, CategoryClassifier,
};
use crate::scanner::{scan_folder, scan_roots, ScanConfig, ScanProgress, ScanRoot, ScanStage};
use crate::sync::{
    add_watch_root, apply_watch_events, full_scan_and_sync, get_data_version, list_watch_roots,
    load_mem_index, load_or_rebuild_mem_index, remove_under_dir, remove_watch_root,
    set_watch_root_enabled, sync_scanned_files, DEFAULT_DB_BATCH_SIZE,
};
use crate::watcher::{
    deduplicate_watch_roots, CatalogWatcher, EventDebouncer, RawWatchAction, WatchEvent,
    WatcherConfig,
};

// ---------------------------------------------------------------------------
// 1. Rules 辅助测试
// ---------------------------------------------------------------------------

#[test]
fn classifier_merges_builtin_and_custom_rules() {
    let custom = vec![
        CustomRule {
            id: 1,
            pattern: ".xyz".to_string(),
            category: "数据".to_string(),
            sub: "自定义".to_string(),
            enabled: 1,
        },
        CustomRule {
            id: 2,
            pattern: "pdf".to_string(),
            category: "归档".to_string(),
            sub: String::new(),
            enabled: 1,
        },
        CustomRule {
            id: 3,
            pattern: "png".to_string(),
            category: "禁用覆盖".to_string(),
            sub: String::new(),
            enabled: 0,
        },
    ];
    let cls = CategoryClassifier::from_custom_rules(&custom);
    assert_eq!(cls.classify_ext("xyz"), "数据");
    assert_eq!(cls.classify_ext("PDF"), "归档");
    assert_eq!(cls.classify_ext("png"), "图片");
    assert_eq!(cls.classify_ext("ts"), "代码");
    assert_eq!(cls.classify_ext("mp4"), "视频");
    assert_eq!(cls.classify_ext("unknown_ext"), "其他");

    assert!(is_temp_file("foo.crdownload"));
    assert!(is_temp_file("~$合同.docx"));
    assert!(is_temp_file("tmp_123.bin"));
    assert!(is_temp_file("backup.bak~"));
    assert!(!is_temp_file("季度报告.docx"));

    assert!(contains_han_pinyin("项目方案.pdf"));
    assert!(!contains_han_pinyin("project_plan.pdf"));
    assert_eq!(parent_name(r"D:\Work\Reports\q1.pdf"), "Reports");
    assert_eq!(parent_name(r"C:\root.txt"), "");
    assert_eq!(like_dir_prefix(r"D:\a_b%c"), r"D:\\a\_b\%c\\%");
}

// ---------------------------------------------------------------------------
// 2. Scanner 测试（Win32 FindFirstFileExW + rayon + junction + 节流 + 取消）
// ---------------------------------------------------------------------------

#[test]
fn scanner_skips_temp_skip_dirs_excludes_and_reparse_junction() {
    let td = TempDir::new().expect("tempdir");
    let root = td.path().join("scan_root");
    let docs = root.join("文档");
    let foo = root.join("foo");
    let foobar = root.join("foobar");
    let node_mod = root.join("node_modules");
    let hidden_dir = root.join(".hidden");
    let external = td.path().join("external_target");

    for d in [&docs, &foo, &foobar, &node_mod, &hidden_dir, &external] {
        fs::create_dir_all(d).expect("mkdir");
    }

    fs::write(docs.join("年度预算表.pdf"), b"pdf-data").unwrap();
    fs::write(docs.join("~$年度预算表.docx"), b"lock").unwrap();
    fs::write(docs.join("downloading.crdownload"), b"partial").unwrap();
    fs::write(foo.join("excluded.txt"), b"nope").unwrap();
    fs::write(foobar.join("kept.txt"), b"keep-me").unwrap();
    fs::write(node_mod.join("pkg.js"), b"noise").unwrap();
    fs::write(hidden_dir.join("secret.txt"), b"hidden").unwrap();
    fs::write(external.join("outside.txt"), b"via-junction").unwrap();

    // 在 TempDir 内创建 NTFS 目录联接（junction，普通用户无需管理员权限）
    let junction_path = root.join("loop_link");
    let mklink_ok = Command::new("cmd")
        .args([
            "/C",
            "mklink",
            "/J",
            &junction_path.to_string_lossy(),
            &external.to_string_lossy(),
        ])
        .output()
        .is_ok_and(|o| o.status.success());

    let cfg = ScanConfig {
        roots: vec![ScanRoot::new(1, &root, "测试根")],
        excludes: vec![foo.to_string_lossy().into_owned()],
        skip_hidden: true,
        ..ScanConfig::default()
    };
    let cancel = Arc::new(AtomicBool::new(false));
    let noop: Option<&fn(ScanProgress)> = None;
    let (files, summary) = scan_roots(&cfg, cancel, noop).expect("scan_roots");

    let names: Vec<&str> = files.iter().map(|f| f.name.as_str()).collect();
    assert_eq!(files.len(), 2, "unexpected files: {names:?}");
    assert!(names.contains(&"年度预算表.pdf"));
    assert!(names.contains(&"kept.txt"));
    assert!(summary.skipped_temp >= 2);
    assert!(summary.skipped_dirs >= 3);
    if mklink_ok {
        assert!(
            summary.skipped_reparse >= 1,
            "junction 重解析点应被跳过: {summary:?}"
        );
        // 清理 junction 避免个别环境 TempDir 清理异常
        let _ = fs::remove_dir(&junction_path);
    }
}

#[test]
fn scanner_accumulates_multi_roots_throttles_and_supports_cancel() {
    let td = TempDir::new().expect("tempdir");
    let r1 = td.path().join("root_a");
    let r2 = td.path().join("root_b");
    fs::create_dir_all(&r1).unwrap();
    fs::create_dir_all(&r2).unwrap();

    for i in 0..350 {
        fs::write(r1.join(format!("a_{i:04}.txt")), b"x").unwrap();
    }
    for i in 0..350 {
        fs::write(r2.join(format!("b_{i:04}.txt")), b"y").unwrap();
    }

    let events = Arc::new(Mutex::new(Vec::<ScanProgress>::new()));
    let ev_clone = Arc::clone(&events);
    let cb = move |p: ScanProgress| {
        ev_clone.lock().unwrap().push(p);
    };

    let cfg = ScanConfig {
        roots: vec![
            ScanRoot::new(1, &r1, "盘A"),
            ScanRoot::new(2, &r2, "盘B"),
        ],
        estimated_total: 500, // 初始估值小于真实 700，验证平滑上调且不倒退
        throttle_files: 500,
        throttle_ms: 350,
        ..ScanConfig::default()
    };
    let cancel = Arc::new(AtomicBool::new(false));
    let (files, summary) = scan_roots(&cfg, cancel, Some(&cb)).expect("multi-root scan");
    assert_eq!(files.len(), 700);
    assert_eq!(summary.total, 700);
    assert_eq!(summary.roots_scanned, 2);

    let recorded = events.lock().unwrap();
    assert!(
        recorded.len() <= 20,
        "进度回调应被 500文件/350ms 节流，实际 {} 次",
        recorded.len()
    );
    assert_eq!(recorded.last().unwrap().stage, ScanStage::Done);
    assert_eq!(recorded.last().unwrap().scanned, 700);
    assert_eq!(recorded.last().unwrap().estimated_total, 700);
    // 校验累计 scanned 与 estimated_total 单调不降
    for win in recorded.windows(2) {
        assert!(win[1].scanned >= win[0].scanned);
        assert!(win[1].estimated_total >= win[0].estimated_total);
    }

    // 取消测试：预先置位与中途置位均返回 Cancelled
    let pre_cancel = Arc::new(AtomicBool::new(true));
    let err = scan_folder(&r1, &[], pre_cancel).expect_err("should cancel");
    assert!(matches!(err, CatalogError::Cancelled));

    let mid_cancel = Arc::new(AtomicBool::new(false));
    let mc = Arc::clone(&mid_cancel);
    let seen = AtomicUsize::new(0);
    let res = crate::scanner::scan_roots_streaming(
        &cfg,
        mid_cancel,
        None::<&fn(ScanProgress)>,
        &|batch| {
            if seen.fetch_add(batch.len(), Ordering::Relaxed) + batch.len() >= 100 {
                mc.store(true, Ordering::Relaxed);
            }
            Ok(())
        },
    );
    assert!(matches!(res, Err(CatalogError::Cancelled)));
}

// ---------------------------------------------------------------------------
// 3. Watcher 测试（嵌套去重 + 防抖批合并 + notify v8 端到端）
// ---------------------------------------------------------------------------

#[test]
fn watcher_deduplicates_nested_roots_preserving_siblings() {
    let input = vec![
        PathBuf::from(r"C:\Users\Alice\Desktop"),
        PathBuf::from(r"c:\"),
        PathBuf::from(r"D:\foo\bar\baz"),
        PathBuf::from(r"D:\foobar"),
        PathBuf::from(r"D:\foo"),
        PathBuf::from(r"d:\FOO\"),
    ];
    let deduped = deduplicate_watch_roots(&input);
    let norms: Vec<String> = deduped
        .iter()
        .map(|p| crate::rules::normalize_path_for_prefix(p))
        .collect();
    assert_eq!(norms, vec![r"c:", r"d:\foo", r"d:\foobar"]);
}

#[test]
fn debouncer_merges_burst_events_and_absorbs_removed_dir_children() {
    let cfg = WatcherConfig {
        debounce_window: Duration::from_millis(200),
        require_size_stable: false,
        excludes: vec![r"D:\work\ignored".to_string()],
        app_data_dir: Some(PathBuf::from(r"D:\work\appdata_fb")),
        skip_hidden: true,
        ..WatcherConfig::default()
    };
    let mut deb = EventDebouncer::new(&cfg);
    let t0 = Instant::now();

    // 同路径连续 3 次修改应合并为 1 条 Upsert
    let f1 = PathBuf::from(r"D:\work\doc.pdf");
    deb.push(RawWatchAction::TouchFile(f1.clone()), t0);
    deb.push(
        RawWatchAction::TouchFile(f1.clone()),
        t0 + Duration::from_millis(50),
    );
    deb.push(
        RawWatchAction::TouchFile(f1.clone()),
        t0 + Duration::from_millis(100),
    );

    // 临时文件 / WAL / 排除目录 / 应用数据目录应被忽略
    deb.push(
        RawWatchAction::TouchFile(PathBuf::from(r"D:\work\a.crdownload")),
        t0,
    );
    deb.push(
        RawWatchAction::TouchFile(PathBuf::from(r"D:\work\test.db-wal")),
        t0,
    );
    deb.push(
        RawWatchAction::TouchFile(PathBuf::from(r"D:\work\ignored\x.txt")),
        t0,
    );
    deb.push(
        RawWatchAction::TouchFile(PathBuf::from(r"D:\work\appdata_fb\user.db")),
        t0,
    );

    // 先创建子文件，再删整个目录 → 仅输出 RemoveDir
    deb.push(
        RawWatchAction::TouchFile(PathBuf::from(r"D:\work\tempdir\inner.txt")),
        t0,
    );
    deb.push(
        RawWatchAction::RemoveDir(PathBuf::from(r"D:\work\tempdir")),
        t0 + Duration::from_millis(20),
    );

    // 未到窗口不冲刷
    assert!(deb.flush_ready(t0 + Duration::from_millis(150)).is_empty());

    // 窗口到达后输出合并结果
    let batch = deb.flush_ready(t0 + Duration::from_millis(350));
    assert_eq!(batch.len(), 2, "batch={batch:?}");
    assert!(batch.contains(&WatchEvent::RemoveDir {
        path: PathBuf::from(r"D:\work\tempdir")
    }));
    assert!(batch.contains(&WatchEvent::Upsert { path: f1 }));
    assert!(!deb.has_pending());
}

#[test]
fn real_notify_watcher_emits_debounced_batches_in_tempdir() {
    let td = TempDir::new().expect("tempdir");
    let root = td.path().join("watched");
    let nested = root.join("sub");
    fs::create_dir_all(&nested).unwrap();

    let cfg = WatcherConfig {
        debounce_window: Duration::from_millis(120),
        tick_interval: Duration::from_millis(40),
        require_size_stable: true,
        ..WatcherConfig::default()
    };
    let (mut watcher, rx) =
        CatalogWatcher::start(&[root.clone(), nested.clone()], cfg).expect("start watcher");
    assert_eq!(
        watcher.active_roots().len(),
        1,
        "嵌套子目录应被去重避免重复监听"
    );

    let target = nested.join("实时测试.txt");
    let skip_nm = root.join("node_modules");
    fs::create_dir_all(&skip_nm).unwrap();
    fs::write(&target, b"v1").unwrap();
    fs::write(&target, b"v2-updated").unwrap();
    // 写入临时文件与相对根下的 node_modules 文件均应被过滤
    fs::write(nested.join("noise.tmp"), b"ignored").unwrap();
    fs::write(skip_nm.join("dep.js"), b"ignored-nm").unwrap();

    let mut got_upsert = false;
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline && !got_upsert {
        if let Ok(batch) = rx.recv_timeout(Duration::from_millis(150)) {
            for ev in batch {
                if let WatchEvent::Upsert { path } = ev {
                    if path.file_name().and_then(|s| s.to_str()) == Some("实时测试.txt") {
                        got_upsert = true;
                    }
                    assert_ne!(
                        path.file_name().and_then(|s| s.to_str()),
                        Some("noise.tmp")
                    );
                    assert_ne!(
                        path.file_name().and_then(|s| s.to_str()),
                        Some("dep.js")
                    );
                }
            }
        }
    }
    assert!(got_upsert, "应收到防抖后的 Upsert 事件");

    fs::remove_file(&target).unwrap();
    let mut got_remove = false;
    let deadline2 = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline2 && !got_remove {
        if let Ok(batch) = rx.recv_timeout(Duration::from_millis(150)) {
            for ev in batch {
                if let WatchEvent::RemoveFile { path } = ev {
                    if path.file_name().and_then(|s| s.to_str()) == Some("实时测试.txt") {
                        got_remove = true;
                    }
                }
            }
        }
    }
    assert!(got_remove, "应收到文件删除事件");

    watcher.stop();
}

// ---------------------------------------------------------------------------
// 4. MemIndex 功能、目录树、快照校验测试
// ---------------------------------------------------------------------------

#[test]
fn memindex_ascii_skips_pinyin_and_supports_nl_search_sort_pagination() {
    let now = 1_796_626_800.0;
    let mut idx = MemIndex::new();
    idx.upsert(FileRecord::new(
        r"D:\Work\report_alpha.pdf",
        "pdf",
        "文档",
        5 * 1024 * 1024,
        now - 3600.0,
    ));
    assert_eq!(
        idx.pinyin_arena_len(),
        0,
        "纯 ASCII 文件名不得写入 pinyin_arena"
    );

    let mut photo = FileRecord::new(
        r"D:\Photos\2026\发票照片.jpg",
        "jpg",
        "图片",
        2 * 1024 * 1024,
        now - 30.0 * 86_400.0, // 修改时间较老
    );
    photo.photo_time = now - 86_400.0; // 拍摄时间是昨天
    idx.upsert(photo);
    assert!(idx.pinyin_arena_len() > 0);

    idx.upsert(FileRecord::new(
        r"D:\Work\项目预算表2026.PDF",
        "pdf",
        "文档",
        15 * 1024 * 1024,
        now - 2.0 * 86_400.0,
    ));
    idx.upsert(FileRecord::new(
        r"D:\Videos\demo_clip.mp4",
        "mp4",
        "视频",
        200 * 1024 * 1024,
        now - 5.0 * 86_400.0,
    ));
    idx.upsert(FileRecord::new(
        r"D:\Work\Café_Notes.txt",
        "txt",
        "文档",
        1024,
        now - 10.0,
    ));

    // 拼音首字母 + 格式过滤
    let r_py = idx.quick_search("xmysb pdf", 8, &[], Some(now));
    assert_eq!(r_py.total, 1);
    assert_eq!(r_py.items[0].name, "项目预算表2026.PDF");
    assert_eq!(r_py.parsed_chips.len(), 1);

    // 大小词 + 类别词
    let r_vid = idx.quick_search("大于100M视频", 8, &[], Some(now));
    assert_eq!(r_vid.total, 1);
    assert_eq!(r_vid.items[0].name, "demo_clip.mp4");

    // disabled_chips 关闭格式过滤后，能同时命中非 PDF
    let r_dis = idx.quick_search("fpzp pdf", 8, &["ext".to_string()], Some(now));
    assert_eq!(r_dis.total, 1);
    assert_eq!(r_dis.items[0].name, "发票照片.jpg");

    // 照片拍摄时间优先过滤（昨天拍的发票）
    let r_photo = idx.quick_search("昨天拍的发票", 8, &[], Some(now));
    assert_eq!(r_photo.total, 1);
    assert_eq!(r_photo.items[0].name, "发票照片.jpg");

    // 非 ASCII 大写字符大小写不敏感匹配
    let r_cafe = idx.quick_search("café", 8, &[], Some(now));
    assert_eq!(r_cafe.total, 1);
    assert_eq!(r_cafe.items[0].name, "Café_Notes.txt");

    // browse_files 排序 + 分页 + is_image
    let page = idx.browse_files(&BrowseParams {
        category: Some("文档".to_string()),
        sort_by: SortBy::Size,
        sort_order: SortOrder::Desc,
        offset: 1,
        limit: 1,
        ..BrowseParams::default()
    });
    assert_eq!(page.total, 3);
    assert_eq!(page.items.len(), 1);
    assert_eq!(page.items[0].name, "report_alpha.pdf");

    let imgs = idx.browse_files(&BrowseParams {
        is_image: true,
        ..BrowseParams::default()
    });
    assert_eq!(imgs.total, 1);
    assert_eq!(imgs.items[0].ext, "jpg");
}

#[test]
fn memindex_dir_tree_lazy_children_incremental_updates_and_scope_counts() {
    let mut idx = MemIndex::new();
    idx.upsert(FileRecord::new(r"C:\Proj\dir10\deep\leaf\a.pdf", "pdf", "文档", 1000, 1.0));
    idx.upsert(FileRecord::new(r"C:\Proj\dir2\b.pdf", "pdf", "文档", 2000, 2.0));
    idx.upsert(FileRecord::new(r"C:\Proj\dir2\c.jpg", "jpg", "图片", 20_000, 3.0));
    idx.upsert(FileRecord::new(r"C:\Proj\dir2\tiny.jpg", "jpg", "图片", 100, 4.0));
    idx.upsert(FileRecord::new(r"C:\ProjOther\d.md", "md", "文档", 500, 5.0));

    // O(1) 递归统计
    assert_eq!(idx.dir_recursive_stats(r"C:\"), Some((5, 23_600)));
    assert_eq!(idx.dir_recursive_stats(r"C:\Proj"), Some((4, 23_100)));
    assert_eq!(idx.dir_recursive_stats(r"C:\Proj\dir10"), Some((1, 1000)));

    // 自然排序 dir2 < dir10
    assert_eq!(natural_cmp("dir2", "dir10"), std::cmp::Ordering::Less);

    let tree = idx.dir_tree(DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL);
    assert_eq!(tree.len(), 1);
    assert_eq!(tree[0].name, "C:");
    assert_eq!(tree[0].files, 5);
    let proj = &tree[0].children[0];
    assert_eq!(proj.name, "Proj");
    assert_eq!(proj.children[0].name, "dir2");
    assert_eq!(proj.children[1].name, "dir10");
    // 第 3 层（depth=2）不继续内联展开，但 has_children = true
    assert!(proj.children[1].children.is_empty());
    assert!(proj.children[1].has_children);

    // 懒加载第 4 层与第 5 层
    let deep = idx.dir_tree_children(r"C:\Proj\dir10");
    assert_eq!(deep.len(), 1);
    assert_eq!(deep[0].name, "deep");
    assert!(deep[0].has_children);
    let leaf = idx.dir_tree_children(r"C:\Proj\dir10\deep");
    assert_eq!(leaf.len(), 1);
    assert_eq!(leaf[0].name, "leaf");
    assert!(!leaf[0].has_children);

    // scope_counts（严格段边界 + tiny.jpg 低于 10KB 阈值不计入）
    let sc = idx.scope_counts_default(&[
        PathBuf::from(r"C:\Proj"),
        PathBuf::from(r"C:\ProjOther"),
    ]);
    assert_eq!(sc, vec![(2, 1), (1, 0)]);

    // 增量更新大小 → 祖先统计同步
    idx.upsert(FileRecord::new(r"C:\Proj\dir2\b.pdf", "pdf", "文档", 5000, 6.0));
    assert_eq!(idx.dir_recursive_stats(r"C:\Proj"), Some((4, 26_100)));

    // 增量删除单文件
    assert!(idx.remove_path(r"C:\Proj\dir2\tiny.jpg"));
    assert_eq!(idx.len(), 4);
    assert_eq!(idx.dir_recursive_stats(r"C:\Proj"), Some((3, 26_000)));

    // 增量删除整个目录树
    let removed = idx.remove_dir(r"C:\Proj\dir10");
    assert_eq!(removed, 1);
    assert_eq!(idx.len(), 3);
    assert_eq!(idx.dir_recursive_stats(r"C:\Proj"), Some((2, 25_000)));
    assert_eq!(idx.dir_recursive_stats(r"C:\"), Some((3, 25_500)));

    idx.compact();
    assert_eq!(idx.stats().dead_count, 0);
    assert_eq!(idx.len(), 3);
}

#[test]
fn snapshot_roundtrip_and_corruption_detection() {
    let td = TempDir::new().expect("tempdir");
    let snap = td.path().join("catalog_mem.bin");

    let mut idx = MemIndex::new();
    idx.set_data_version(42);
    idx.upsert(FileRecord::new(r"D:\Docs\合同方案.pdf", "pdf", "文档", 4096, 100.0));
    idx.upsert(FileRecord::new(r"D:\Docs\readme.md", "md", "文档", 512, 200.0));
    idx.upsert(FileRecord::new(r"D:\Docs\deleted.txt", "txt", "文档", 99, 50.0));
    assert!(idx.remove_path(r"D:\Docs\deleted.txt")); // 含死槽位时保存自动紧凑

    let bytes_written = idx.save_snapshot(&snap).expect("save_snapshot");
    assert!(bytes_written > 32);

    let loaded = MemIndex::load_snapshot(&snap).expect("load_snapshot");
    assert_eq!(loaded.data_version(), 42);
    assert_eq!(loaded.len(), 2);
    assert_eq!(loaded.stats().dead_count, 0);
    assert_eq!(loaded.dir_recursive_stats(r"D:\Docs"), Some((2, 4608)));
    assert_eq!(loaded.quick_search("htfa", 5, &[], None).total, 1);

    // 1. 截断损坏
    let orig = fs::read(&snap).unwrap();
    let bad_trunc = td.path().join("trunc.bin");
    fs::write(&bad_trunc, &orig[..16]).unwrap();
    assert!(matches!(
        MemIndex::load_snapshot(&bad_trunc),
        Err(CatalogError::SnapshotCorrupt(_))
    ));

    // 2. 魔数损坏
    let mut bad_magic = orig.clone();
    bad_magic[0] = b'X';
    let p_magic = td.path().join("magic.bin");
    fs::write(&p_magic, &bad_magic).unwrap();
    assert!(matches!(
        MemIndex::load_snapshot(&p_magic),
        Err(CatalogError::SnapshotCorrupt(_))
    ));

    // 3. 版本号不兼容
    let mut bad_ver = orig.clone();
    bad_ver[8..12].copy_from_slice(&99_u32.to_le_bytes());
    let p_ver = td.path().join("ver.bin");
    fs::write(&p_ver, &bad_ver).unwrap();
    assert!(matches!(
        MemIndex::load_snapshot(&p_ver),
        Err(CatalogError::SnapshotVersionMismatch {
            expected: 1,
            actual: 99
        })
    ));

    // 4. CRC32 单比特翻转
    let mut bad_crc = orig.clone();
    let mid = bad_crc.len() / 2;
    bad_crc[mid] ^= 0x01;
    let p_crc = td.path().join("crc.bin");
    fs::write(&p_crc, &bad_crc).unwrap();
    assert!(matches!(
        MemIndex::load_snapshot(&p_crc),
        Err(CatalogError::SnapshotChecksumMismatch { .. })
    ));

    // 5. 尾部追加垃圾字节
    let mut bad_tail = orig;
    bad_tail.push(0xFF);
    let p_tail = td.path().join("tail.bin");
    fs::write(&p_tail, &bad_tail).unwrap();
    assert!(matches!(
        MemIndex::load_snapshot(&p_tail),
        Err(CatalogError::SnapshotCorrupt(_))
    ));
}

// ---------------------------------------------------------------------------
// 5. Sync (`catalog.db` + `MultiDbManager`) 端到端测试
// ---------------------------------------------------------------------------

#[test]
fn sync_full_scan_delta_fts_roots_and_snapshot_fallback() {
    let td = TempDir::new().expect("tempdir");
    let data_dir = td.path().join("fb_data");
    let scan_root = td.path().join("user_files");
    let sub_foo = scan_root.join("foo_dir");
    let sub_foobar = scan_root.join("foo_dir_extra");
    fs::create_dir_all(&sub_foo).unwrap();
    fs::create_dir_all(&sub_foobar).unwrap();

    fs::write(sub_foo.join("项目规划.pdf"), b"pdf-v1").unwrap();
    fs::write(sub_foo.join("notes.txt"), b"hello").unwrap();
    fs::write(sub_foobar.join("keep.md"), b"markdown").unwrap();

    let db = MultiDbManager::open(&data_dir).expect("open MultiDbManager");
    let wr = add_watch_root(&db, &scan_root, Some("测试目录")).expect("add_watch_root");
    assert!(wr.enabled);
    // 幂等重复添加返回同一 ID
    let wr_dup = add_watch_root(&db, &scan_root, None).expect("dup add");
    assert_eq!(wr.id, wr_dup.id);

    let cls = CategoryClassifier::new();
    let cfg = ScanConfig {
        roots: vec![ScanRoot::new(wr.id, &scan_root, &wr.label)],
        ..ScanConfig::default()
    };
    let cancel = Arc::new(AtomicBool::new(false));
    let noop: Option<&fn(ScanProgress)> = None;

    // 首次全量同步
    let st1 = full_scan_and_sync(&db, &cfg, &cls, Arc::clone(&cancel), noop).expect("sync1");
    assert_eq!(st1.added, 3);
    assert_eq!(st1.updated, 0);
    assert_eq!(st1.removed, 0);
    assert!(st1.data_version >= 1);

    // watch_roots 计数同步准确
    let roots = list_watch_roots(&db, true).unwrap();
    assert_eq!(roots.len(), 1);
    assert_eq!(roots[0].n_files, 3);

    // 验证 file_fts 触发器生效（trigram 中文可检）
    let fts_hits: i64 = db
        .read(DbKind::Catalog, |conn| {
            let c = conn.query_row(
                "SELECT COUNT(*) FROM file_fts WHERE file_fts MATCH '\"项目规\"'",
                [],
                |r| r.get(0),
            )?;
            Ok(c)
        })
        .unwrap();
    assert_eq!(fts_hits, 1);

    // 二次无变更同步：全部跳过
    let st2 = full_scan_and_sync(&db, &cfg, &cls, Arc::clone(&cancel), noop).expect("sync2");
    assert_eq!(st2.added, 0);
    assert_eq!(st2.updated, 0);
    assert_eq!(st2.removed, 0);
    assert_eq!(st2.unchanged, 3);
    assert_eq!(st2.data_version, st1.data_version);

    // 制造增量变化：改 1 个、删 1 个、增 1 个
    fs::write(sub_foo.join("项目规划.pdf"), b"pdf-v2-longer-content").unwrap();
    fs::remove_file(sub_foo.join("notes.txt")).unwrap();
    fs::write(sub_foo.join("新增表格.xlsx"), b"xlsx").unwrap();

    let st3 = full_scan_and_sync(&db, &cfg, &cls, Arc::clone(&cancel), noop).expect("sync3");
    assert_eq!(st3.added, 1);
    assert_eq!(st3.updated, 1);
    assert_eq!(st3.removed, 1);
    assert_eq!(st3.unchanged, 1);
    assert!(st3.data_version > st2.data_version);

    // 快照冷载与损坏自动回退重建
    let snap_path = data_dir.join("catalog_mem.bin");
    let (mem1, from_snap1) = load_or_rebuild_mem_index(&db, &snap_path).expect("rebuild1");
    assert!(!from_snap1);
    assert_eq!(mem1.len(), 3);
    assert_eq!(mem1.data_version(), get_data_version(&db).unwrap());

    let (mem2, from_snap2) = load_or_rebuild_mem_index(&db, &snap_path).expect("cold load");
    assert!(from_snap2);
    assert_eq!(mem2.len(), 3);
    assert_eq!(mem2.quick_search("xzbg", 5, &[], None).total, 1);

    // 破坏快照 → 自动回退从 catalog.db 重建
    fs::write(&snap_path, b"CORRUPTED_DATA").unwrap();
    let (mut mem3, from_snap3) = load_or_rebuild_mem_index(&db, &snap_path).expect("fallback");
    assert!(!from_snap3);
    assert_eq!(mem3.len(), 3);

    // apply_watch_events 增量联动 DB + MemIndex
    let live_new = sub_foobar.join("watch_added.rs");
    fs::write(&live_new, b"fn main() {}").unwrap();
    let moved_dir_dst = scan_root.join("foo_moved");
    fs::rename(&sub_foo, &moved_dir_dst).unwrap();

    let apply_st = apply_watch_events(
        &db,
        &mut mem3,
        &[
            WatchEvent::Upsert { path: live_new },
            WatchEvent::MoveDir {
                from: sub_foo.clone(),
                to: moved_dir_dst.clone(),
            },
        ],
        &cls,
        &[],
        Arc::clone(&cancel),
    )
    .expect("apply_watch_events");
    assert_eq!(apply_st.moved_dirs, 1);
    assert_eq!(apply_st.upserted, 3); // watch_added.rs + moved_dir 下 2 个文件
    assert_eq!(mem3.len(), 4);

    // remove_under_dir 严格前缀（含 `_` 与兄弟目录不误伤）
    let (del_cnt, _) = remove_under_dir(&db, &moved_dir_dst.to_string_lossy()).unwrap();
    assert_eq!(del_cnt, 2);
    let reloaded = load_mem_index(&db).unwrap();
    assert_eq!(reloaded.len(), 2);

    // 禁用/删除 watch_root
    assert!(set_watch_root_enabled(&db, wr.id, false).unwrap());
    assert!(list_watch_roots(&db, true).unwrap().is_empty());
    assert_eq!(list_watch_roots(&db, false).unwrap().len(), 1);
    let removed_rows = remove_watch_root(&db, wr.id, true).unwrap();
    assert_eq!(removed_rows, 2);
    assert!(load_mem_index(&db).unwrap().is_empty());

    // 空扫描校验 sync_scanned_files 边界
    let empty_st = sync_scanned_files(&db, &[], &cls, None, DEFAULT_DB_BATCH_SIZE).unwrap();
    assert_eq!(empty_st.total, 0);
}

// ---------------------------------------------------------------------------
// 6. 100,000 条模拟文件性能基准测试
// ---------------------------------------------------------------------------

#[test]
fn bench_100k_memindex_snapshot_and_filtered_quick_search() {
    const N: usize = 100_000;
    let now = 1_796_626_800.0;
    let exts = ["pdf", "docx", "xlsx", "jpg", "png", "mp4", "mp3", "rs", "zip", "txt"];
    let cats = ["文档", "文档", "文档", "图片", "图片", "视频", "音频", "代码", "压缩包", "文档"];
    let drives = ["C:", "D:", "E:"];
    let topics = ["项目方案", "季度预算", "合同归档", "产品设计", "会议纪要"];

    let t_build = Instant::now();
    let mut idx = MemIndex::with_capacity(N);
    idx.set_data_version(100);

    for i in 0..N {
        let drv = drives[i % drives.len()];
        let l1 = (i / 1000) % 20;
        let l2 = (i / 50) % 20;
        let l3 = (i / 10) % 5;
        let kind = i % exts.len();
        let ext = exts[kind];
        let cat = cats[kind];
        let is_cjk = i % 5 == 0; // 20% 中文名，80% 纯 ASCII（跳过 pinyin_arena）
        let name = if is_cjk {
            format!("{}_{i:06}.{ext}", topics[(i / 10) % topics.len()])
        } else {
            format!("artifact_module_{i:06}.{ext}")
        };
        let path = format!(r"{drv}\Workspace_{l1:02}\Team_{l2:02}\Sprint_{l3}\{name}");
        let size = ((((i / 7) as u64) % 500) + 1) * 512 * 1024; // 0.5MB ~ 250MB
        let mtime = now - (((i / 11) % 90) as f64) * 86_400.0;
        idx.upsert(FileRecord {
            path,
            name,
            ext: ext.to_string(),
            category: cat.to_string(),
            size,
            mtime,
            photo_time: 0.0,
            pinyin: None,
            pinyin_ini: None,
        });
    }
    let build_ms = t_build.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(idx.len(), N);
    let st = idx.stats();

    let td = TempDir::new().expect("tempdir");
    let snap_path = td.path().join("catalog_mem.bin");

    let t_save = Instant::now();
    let snap_bytes = idx.save_snapshot(&snap_path).expect("save 100k snapshot");
    let save_ms = t_save.elapsed().as_secs_f64() * 1000.0;

    let t_load = Instant::now();
    let loaded = MemIndex::load_snapshot(&snap_path).expect("load 100k snapshot");
    let load_ms = t_load.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(loaded.len(), N);
    assert_eq!(loaded.data_version(), 100);

    // 带自然语言结构化过滤的 quick_search（中文 + 大小 + 时间 + 格式）
    let t_q1 = Instant::now();
    let r1 = loaded.quick_search("近7天大于100M的 PDF 预算", 20, &[], Some(now));
    let q1_ms = t_q1.elapsed().as_secs_f64() * 1000.0;
    assert!(r1.total > 0);
    assert!(r1.items.len() <= 20);

    // 拼音首字母 + 类别过滤
    let t_q2 = Instant::now();
    let r2 = loaded.quick_search("xmfa ext:pdf size:>50mb", 20, &[], Some(now));
    let q2_ms = t_q2.elapsed().as_secs_f64() * 1000.0;
    assert!(r2.total > 0);

    // ASCII 文件名 + 目录过滤
    let t_q3 = Instant::now();
    let r3 = loaded.quick_search("path:Workspace_05 artifact_module_005", 20, &[], Some(now));
    let q3_ms = t_q3.elapsed().as_secs_f64() * 1000.0;
    assert!(r3.total > 0);

    // O(1) 递归文件数统计
    let t_rec = Instant::now();
    let rec_stats = loaded.dir_recursive_stats(r"D:\Workspace_01");
    let rec_us = t_rec.elapsed().as_secs_f64() * 1_000_000.0;
    assert!(rec_stats.is_some_and(|(c, _)| c > 0));

    // 目录树与懒加载
    let t_tree = Instant::now();
    let tree = loaded.dir_tree(3, 60);
    let tree_ms = t_tree.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(tree.len(), 3);

    let t_child = Instant::now();
    let children = loaded.dir_tree_children(r"D:\Workspace_01\Team_01");
    let child_us = t_child.elapsed().as_secs_f64() * 1_000_000.0;
    assert!(!children.is_empty());

    println!(
        "[fb-catalog 100k bench] rows={} dirs={} est_mem={:.2}MB name_arena={:.2}MB pinyin_arena={:.2}MB snap={:.2}MB | build={:.1}ms save={:.1}ms cold_load={:.1}ms | q_nl={:.2}ms(hits={}) q_py={:.2}ms(hits={}) q_ascii={:.2}ms(hits={}) | dir_rec={:.1}us dir_tree={:.2}ms dir_children={:.1}us",
        st.count,
        st.dirs,
        st.estimated_mb,
        st.name_arena_bytes as f64 / (1024.0 * 1024.0),
        st.pinyin_arena_bytes as f64 / (1024.0 * 1024.0),
        snap_bytes as f64 / (1024.0 * 1024.0),
        build_ms,
        save_ms,
        load_ms,
        q1_ms,
        r1.total,
        q2_ms,
        r2.total,
        q3_ms,
        r3.total,
        rec_us,
        tree_ms,
        child_us,
    );

    // 毫秒级性能守护断言（兼容 debug 未优化与 release 模式）
    assert!(save_ms < 500.0, "100k snapshot save too slow: {save_ms:.1}ms");
    assert!(load_ms < 500.0, "100k snapshot load too slow: {load_ms:.1}ms");
    assert!(q1_ms < 100.0, "100k filtered NL quick_search too slow: {q1_ms:.2}ms");
    assert!(q2_ms < 100.0, "100k pinyin quick_search too slow: {q2_ms:.2}ms");
    assert!(q3_ms < 100.0, "100k ascii quick_search too slow: {q3_ms:.2}ms");
    assert!(rec_us < 1000.0, "dir_recursive_stats should be < 1ms: {rec_us:.1}us");
    assert!(tree_ms < 50.0, "dir_tree(3,60) too slow: {tree_ms:.2}ms");
}

#[test]
#[ignore]
fn bench_real_catalog_from_env() {
    let Ok(dir_str) = std::env::var("FB_REAL_BENCH_DIR") else {
        println!("[fb-catalog real bench] SKIP: FB_REAL_BENCH_DIR not set");
        return;
    };
    let data_dir = PathBuf::from(&dir_str);
    let db = MultiDbManager::open(&data_dir).expect("open MultiDbManager on bench copy");

    let t_sql = Instant::now();
    let idx = load_mem_index(&db).expect("load_mem_index");
    let sql_ms = t_sql.elapsed().as_secs_f64() * 1000.0;
    let st = idx.stats();

    let snap_path = data_dir.join("catalog_mem.bin");
    let t_save = Instant::now();
    let snap_bytes = idx.save_snapshot(&snap_path).expect("save_snapshot");
    let save_ms = t_save.elapsed().as_secs_f64() * 1000.0;

    let t_cold = Instant::now();
    let loaded = MemIndex::load_snapshot(&snap_path).expect("load_snapshot");
    let cold_ms = t_cold.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(loaded.len(), idx.len());

    let queries = [
        ("nl_pdf", "大于5MB的PDF"),
        ("nl_img", "今年的照片"),
        ("kw_zh", "合同"),
        ("kw_ascii", "readme.md"),
        ("kw_py", "xm"),
    ];
    let mut q_parts = Vec::new();
    for (tag, q) in queries {
        let tq = Instant::now();
        let res = loaded.quick_search(q, 50, &[], None);
        let q_ms = tq.elapsed().as_secs_f64() * 1000.0;
        q_parts.push(format!("{tag}={q_ms:.2}ms(hits={})", res.total));
    }

    let t_tree = Instant::now();
    let tree = loaded.dir_tree(3, 60);
    let tree_ms = t_tree.elapsed().as_secs_f64() * 1000.0;

    println!(
        "[fb-catalog REAL bench] rows={} dirs={} est_mem={:.2}MB name_arena={:.2}MB pinyin_arena={:.2}MB snap={:.2}MB | sql_load={:.1}ms save_snap={:.1}ms cold_load={:.1}ms dir_tree={:.2}ms(roots={}) | {}",
        st.count,
        st.dirs,
        st.estimated_mb,
        st.name_arena_bytes as f64 / (1024.0 * 1024.0),
        st.pinyin_arena_bytes as f64 / (1024.0 * 1024.0),
        snap_bytes as f64 / (1024.0 * 1024.0),
        sql_ms,
        save_ms,
        cold_ms,
        tree_ms,
        tree.len(),
        q_parts.join(" "),
    );
}
