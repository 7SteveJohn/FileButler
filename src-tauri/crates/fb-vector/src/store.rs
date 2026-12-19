//! 双槽版本文件无锁热切换向量存储（`DualSlotVectorStore`）。
//!
//! 核心机制（彻底规避 Windows 下 `mmap` 句柄阻止覆盖的 `ERROR_SHARING_VIOLATION`）：
//! 1. 磁盘命名规范：`<vectors_dir>/<space_hash>.v<N>.usearch`；
//! 2. 写入新版本时，先落盘至临时文件 `<space_hash>.v<N+1>.usearch.tmp`，再原子重命名为
//!    `<space_hash>.v<N+1>.usearch`；
//! 3. 使用 `VectorIndex::view()` 以只读 `mmap` 打开新版本文件，封装为 `Arc<VectorIndex>`；
//! 4. 仅在替换内存指针的一瞬短暂加写锁完成原子切换；读路径只需 clone `Arc<VectorIndex>` 即立即释放读锁，
//!    后续检索完全无锁并发；
//! 5. 旧版本索引不会在切换瞬间强制删除，而是登记为 `Weak<VectorIndex>` 进入延迟清理队列；
//!    仅当 `Weak::strong_count() == 0`（所有并发读者均已释放旧版 `mmap` 句柄）时才安全删除旧文件。

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock, Weak};

use serde::{Deserialize, Serialize};
use tracing::{debug, warn};

use crate::engine::{SearchHit, VectorIndex, EXACT_SEARCH_THRESHOLD};
use crate::error::{VectorError, VectorResult};

/// 单次版本发布的元数据结果。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublishedVersion {
    /// 递增后的最新版本号 `N`。
    pub version: u64,
    /// 落盘文件路径 `<vectors_dir>/<space_hash>.v<N>.usearch`。
    pub path: PathBuf,
    /// 索引内向量条数。
    pub len: usize,
    /// 向量维度。
    pub dimensions: usize,
}

#[derive(Debug)]
struct ActiveSlot {
    version: u64,
    path: PathBuf,
    index: Arc<VectorIndex>,
}

#[derive(Debug)]
struct RetiredSlot {
    version: u64,
    path: PathBuf,
    weak: Weak<VectorIndex>,
}

/// 管理单个向量空间 `<space_hash>` 的多版本 `mmap` 索引无锁切换存储器。
pub struct DualSlotVectorStore {
    vectors_dir: PathBuf,
    space_hash: String,
    exact_threshold: usize,
    next_version: AtomicU64,
    active: RwLock<Option<ActiveSlot>>,
    publish_lock: Mutex<()>,
    retired: Mutex<Vec<RetiredSlot>>,
}

impl std::fmt::Debug for DualSlotVectorStore {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DualSlotVectorStore")
            .field("vectors_dir", &self.vectors_dir)
            .field("space_hash", &self.space_hash)
            .field("active_version", &self.active_version())
            .field("pending_retired", &self.pending_retired_count())
            .finish()
    }
}

impl DualSlotVectorStore {
    /// 打开或初始化指定 `<vectors_dir>` 下 `<space_hash>` 的双槽版本存储。
    ///
    /// 若磁盘上已有历史版本文件 `<space_hash>.v<N>.usearch`，自动挂载最大版本号 `N_max` 为只读 mmap 活跃索引，
    /// 并清理已过期的旧版本与残留 `.tmp` 文件。
    pub fn open(
        vectors_dir: impl AsRef<Path>,
        space_hash: impl Into<String>,
    ) -> VectorResult<Self> {
        Self::open_with_threshold(vectors_dir, space_hash, EXACT_SEARCH_THRESHOLD)
    }

    /// 打开或初始化双槽版本存储，并自定义自适应精确检索阈值。
    pub fn open_with_threshold(
        vectors_dir: impl AsRef<Path>,
        space_hash: impl Into<String>,
        exact_threshold: usize,
    ) -> VectorResult<Self> {
        let space_hash = space_hash.into();
        validate_space_hash(&space_hash)?;

        let vectors_dir = vectors_dir.as_ref().to_path_buf();
        std::fs::create_dir_all(&vectors_dir)?;

        let scanned = scan_space_files(&vectors_dir, &space_hash)?;
        let mut versions = scanned.versions;
        for tmp in scanned.stale_tmps {
            let _ = std::fs::remove_file(tmp);
        }

        versions.sort_by_key(|(ver, _)| *ver);

        let mut active_slot: Option<ActiveSlot> = None;
        let mut max_ver: u64 = 0;

        // 从最高版本向下尝试打开（若最新文件意外损坏可自动回退到上一可用版本）
        while let Some((ver, path)) = versions.pop() {
            max_ver = max_ver.max(ver);
            match VectorIndex::view_with_threshold(&path, exact_threshold) {
                Ok(idx) => {
                    active_slot = Some(ActiveSlot {
                        version: ver,
                        path,
                        index: Arc::new(idx),
                    });
                    break;
                }
                Err(err) => {
                    warn!(
                        space = %space_hash,
                        version = ver,
                        path = %path.display(),
                        error = %err,
                        "跳过损坏的向量索引版本文件，尝试回退到上一版本"
                    );
                }
            }
        }

        // 清理启动时已无任何读者的历史旧版文件
        for (old_ver, old_path) in versions {
            if let Err(err) = std::fs::remove_file(&old_path) {
                if err.kind() != std::io::ErrorKind::NotFound {
                    debug!(
                        space = %space_hash,
                        version = old_ver,
                        path = %old_path.display(),
                        error = %err,
                        "启动清理旧版本索引文件失败，将在后续回收"
                    );
                }
            }
        }

        Ok(Self {
            vectors_dir,
            space_hash,
            exact_threshold,
            next_version: AtomicU64::new(max_ver + 1),
            active: RwLock::new(active_slot),
            publish_lock: Mutex::new(()),
            retired: Mutex::new(Vec::new()),
        })
    }

    /// 返回向量索引存放目录。
    pub fn vectors_dir(&self) -> &Path {
        &self.vectors_dir
    }

    /// 返回空间标识名。
    pub fn space_hash(&self) -> &str {
        &self.space_hash
    }

    /// 生成指定版本号对应的规范文件路径 `<vectors_dir>/<space_hash>.v<version>.usearch`。
    pub fn version_file_path(&self, version: u64) -> PathBuf {
        self.vectors_dir
            .join(format!("{}.v{}.usearch", self.space_hash, version))
    }

    /// 获取当前活跃索引的只读快照句柄（微秒级以下仅 clone `Arc`，后续检索完全无锁）。
    pub fn active_index(&self) -> Option<Arc<VectorIndex>> {
        let guard = self.active.read().unwrap_or_else(|e| e.into_inner());
        guard.as_ref().map(|slot| Arc::clone(&slot.index))
    }

    /// 获取当前活跃版本号及其只读 `Arc<VectorIndex>`。
    pub fn active_snapshot(&self) -> Option<(u64, Arc<VectorIndex>)> {
        let guard = self.active.read().unwrap_or_else(|e| e.into_inner());
        guard
            .as_ref()
            .map(|slot| (slot.version, Arc::clone(&slot.index)))
    }

    /// 返回当前活跃版本号；尚无活跃索引时返回 `None`。
    pub fn active_version(&self) -> Option<u64> {
        let guard = self.active.read().unwrap_or_else(|e| e.into_inner());
        guard.as_ref().map(|slot| slot.version)
    }

    /// 返回当前活跃版本落盘文件路径。
    pub fn active_path(&self) -> Option<PathBuf> {
        let guard = self.active.read().unwrap_or_else(|e| e.into_inner());
        guard.as_ref().map(|slot| slot.path.clone())
    }

    /// 返回待延迟清理的旧版本文件数量。
    pub fn pending_retired_count(&self) -> usize {
        self.retired.lock().unwrap_or_else(|e| e.into_inner()).len()
    }

    /// 无锁并发检索当前活跃版本索引。
    pub fn search(&self, query: &[f32], k: usize) -> VectorResult<Vec<SearchHit>> {
        let index = self
            .active_index()
            .ok_or_else(|| VectorError::NoActiveIndex(self.space_hash.clone()))?;
        index.search(query, k)
    }

    /// 原子发布新版本索引：
    /// 1. 写入 `<space_hash>.v<N+1>.usearch.tmp` 并重命名为 `<space_hash>.v<N+1>.usearch`；
    /// 2. 通过 `VectorIndex::view()` 以只读 `mmap` 挂载新版本；
    /// 3. 原子切换内存中的 `Arc<VectorIndex>`；
    /// 4. 将旧版索引转入延迟清理队列，并立即回收所有已无读者的历史文件。
    pub fn publish(&self, index: &VectorIndex) -> VectorResult<PublishedVersion> {
        let _pub_guard = self.publish_lock.lock().unwrap_or_else(|e| e.into_inner());

        std::fs::create_dir_all(&self.vectors_dir)?;
        let version = self.next_version.fetch_add(1, Ordering::SeqCst);
        let final_path = self.version_file_path(version);
        let tmp_path = self
            .vectors_dir
            .join(format!("{}.v{}.usearch.tmp", self.space_hash, version));

        if let Err(err) = index.save(&tmp_path) {
            let _ = std::fs::remove_file(&tmp_path);
            return Err(err);
        }

        if let Err(err) = std::fs::rename(&tmp_path, &final_path) {
            let _ = std::fs::remove_file(&tmp_path);
            return Err(VectorError::Io(err));
        }

        let viewed = match VectorIndex::view_with_threshold(&final_path, self.exact_threshold) {
            Ok(v) => Arc::new(v),
            Err(err) => {
                let _ = std::fs::remove_file(&final_path);
                return Err(err);
            }
        };

        let meta = PublishedVersion {
            version,
            path: final_path.clone(),
            len: viewed.len(),
            dimensions: viewed.dimensions(),
        };

        let new_slot = ActiveSlot {
            version,
            path: final_path,
            index: viewed,
        };

        let previous = {
            let mut active_guard = self.active.write().unwrap_or_else(|e| e.into_inner());
            active_guard.replace(new_slot)
        };

        if let Some(old) = previous {
            let weak = Arc::downgrade(&old.index);
            let old_path = old.path;
            let old_ver = old.version;
            // 在加入 retired 列表后再释放本函数最后一份强引用，随后立刻尝试回收。
            {
                let mut retired = self.retired.lock().unwrap_or_else(|e| e.into_inner());
                retired.push(RetiredSlot {
                    version: old_ver,
                    path: old_path,
                    weak,
                });
            }
            drop(old.index);
        }

        let _ = self.reap_retired();
        Ok(meta)
    }

    /// 清理所有已经没有任何活跃读者（`Weak::strong_count() == 0`）的退役旧版本文件。
    ///
    /// 返回本次成功删除的文件数量。仍被慢查询读者持有的版本会被安全保留到下次回收。
    pub fn reap_retired(&self) -> usize {
        let mut retired = self.retired.lock().unwrap_or_else(|e| e.into_inner());
        let mut removed = 0usize;

        retired.retain(|slot| {
            // 仍有活跃读者持有旧版 mmap，绝不触碰文件，彻底杜绝 Windows ERROR_SHARING_VIOLATION
            if slot.weak.strong_count() > 0 {
                return true;
            }
            match std::fs::remove_file(&slot.path) {
                Ok(()) => {
                    removed += 1;
                    false
                }
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                    removed += 1;
                    false
                }
                Err(err) => {
                    debug!(
                        space = %self.space_hash,
                        version = slot.version,
                        path = %slot.path.display(),
                        error = %err,
                        "延迟删除旧版向量文件暂时受阻，保留待下次回收"
                    );
                    true
                }
            }
        });

        removed
    }
}

impl Drop for DualSlotVectorStore {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.active.write() {
            guard.take();
        }
        let _ = self.reap_retired();
    }
}

fn validate_space_hash(space_hash: &str) -> VectorResult<()> {
    if space_hash.is_empty()
        || space_hash.len() > 128
        || space_hash == "."
        || space_hash == ".."
        || !space_hash
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
    {
        return Err(VectorError::InvalidSpaceHash(space_hash.to_string()));
    }
    Ok(())
}

/// 解析 `<space_hash>.v<N>.usearch` 文件名并提取版本号 `N`。
fn parse_version_filename(file_name: &str, space_hash: &str) -> Option<u64> {
    let prefix = format!("{space_hash}.v");
    let rest = file_name.strip_prefix(&prefix)?;
    let num_str = rest.strip_suffix(".usearch")?;
    if num_str.is_empty() || !num_str.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    num_str.parse::<u64>().ok()
}

struct ScannedSpaceFiles {
    versions: Vec<(u64, PathBuf)>,
    stale_tmps: Vec<PathBuf>,
}

fn scan_space_files(vectors_dir: &Path, space_hash: &str) -> VectorResult<ScannedSpaceFiles> {
    let mut versions = Vec::new();
    let mut stale_tmps = Vec::new();
    let tmp_prefix = format!("{space_hash}.v");

    for entry in std::fs::read_dir(vectors_dir)? {
        let entry = entry?;
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if let Some(ver) = parse_version_filename(name, space_hash) {
            versions.push((ver, path));
        } else if name.starts_with(&tmp_prefix) && name.ends_with(".usearch.tmp") {
            stale_tmps.push(path);
        }
    }
    Ok(ScannedSpaceFiles {
        versions,
        stale_tmps,
    })
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, AtomicUsize};
    use std::thread;
    use std::time::Duration;

    use tempfile::TempDir;

    use super::*;
    use crate::codec::try_l2_normalize;

    fn make_unit_vec(dim: usize, seed: u64) -> Vec<f32> {
        let mut s = seed.wrapping_add(1);
        let raw: Vec<f32> = (0..dim)
            .map(|_| {
                s = s.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
                let u = ((s >> 40) as u32) as f32 / ((1u32 << 24) as f32);
                u * 2.0 - 1.0
            })
            .collect();
        try_l2_normalize(&raw).unwrap()
    }

    fn build_index(dim: usize, start_key: u64, count: usize) -> VectorIndex {
        let idx = VectorIndex::new(dim).unwrap();
        for offset in 0..count {
            let key = start_key + offset as u64;
            idx.add(key, &make_unit_vec(dim, key)).unwrap();
        }
        idx
    }

    #[test]
    fn deferred_cleanup_respects_pinned_reader_without_sharing_violation() {
        let dir = TempDir::new().unwrap();
        let store = DualSlotVectorStore::open(dir.path(), "clip_512").unwrap();

        // 发布 v1 并故意持有读句柄模拟正在进行的慢查询
        let v1_idx = build_index(64, 1, 20);
        let pub1 = store.publish(&v1_idx).unwrap();
        assert_eq!(pub1.version, 1);
        assert!(pub1.path.is_file());

        let pinned_v1 = store.active_index().unwrap();
        assert_eq!(pinned_v1.len(), 20);

        // 发布 v2：因 pinned_v1 仍持有 v1 的 mmap，v1 文件必须保留，不能强删报错
        let v2_idx = build_index(64, 100, 30);
        let pub2 = store.publish(&v2_idx).unwrap();
        assert_eq!(pub2.version, 2);
        assert!(pub2.path.is_file());
        assert!(pub1.path.is_file(), "v1 文件在仍有读者时不可提前删除");
        assert_eq!(store.pending_retired_count(), 1);

        // 在 v2 已生效的同时，旧读者依然可以无报错地继续查询 pinned_v1
        let q1 = make_unit_vec(64, 5);
        let old_hits = pinned_v1.search(&q1, 3).unwrap();
        assert_eq!(old_hits[0].key, 5);

        // 新查询命中 v2
        let q2 = make_unit_vec(64, 115);
        let new_hits = store.search(&q2, 3).unwrap();
        assert_eq!(new_hits[0].key, 115);

        // 释放旧读者句柄后，reap_retired 立即干净删掉 v1 文件
        drop(pinned_v1);
        let reaped = store.reap_retired();
        assert_eq!(reaped, 1);
        assert_eq!(store.pending_retired_count(), 0);
        assert!(!pub1.path.exists(), "v1 文件应在所有读者退出后被删除");
        assert!(pub2.path.is_file());
    }

    #[test]
    fn concurrent_readers_survive_many_hot_swaps_with_zero_errors() {
        let dir = TempDir::new().unwrap();
        let store = Arc::new(DualSlotVectorStore::open(dir.path(), "kb_text_128").unwrap());

        // 初始化 v1
        let init_idx = build_index(128, 1_000, 120);
        store.publish(&init_idx).unwrap();

        let stop = Arc::new(AtomicBool::new(false));
        let total_reads = Arc::new(AtomicUsize::new(0));
        let read_errors = Arc::new(AtomicUsize::new(0));

        // 启动 6 个并发读线程持续读取，模拟高频并发检索
        let mut readers = Vec::new();
        for tid in 0..6_u64 {
            let s = Arc::clone(&store);
            let stop_flag = Arc::clone(&stop);
            let ok_cnt = Arc::clone(&total_reads);
            let err_cnt = Arc::clone(&read_errors);
            readers.push(thread::spawn(move || {
                let mut iter = 0_u64;
                while !stop_flag.load(Ordering::Relaxed) {
                    let Some((ver, idx)) = s.active_snapshot() else {
                        err_cnt.fetch_add(1, Ordering::Relaxed);
                        break;
                    };
                    let base = ver * 1_000;
                    let target_key = base + (iter.wrapping_add(tid) % 120);
                    let query = make_unit_vec(128, target_key);
                    match idx.search(&query, 5) {
                        Ok(hits) if !hits.is_empty() && hits[0].key == target_key => {
                            ok_cnt.fetch_add(1, Ordering::Relaxed);
                        }
                        _ => {
                            err_cnt.fetch_add(1, Ordering::Relaxed);
                        }
                    }
                    iter = iter.wrapping_add(1);
                }
            }));
        }

        // 主写线程连续执行 15 轮热切换（v2..=v16），期间读者全程高并发读取
        for round in 2..=16_u64 {
            let next_idx = build_index(128, round * 1_000, 120);
            let published = store.publish(&next_idx).unwrap();
            assert_eq!(published.version, round);
            thread::sleep(Duration::from_millis(4));
        }

        stop.store(true, Ordering::Relaxed);
        for handle in readers {
            handle.join().unwrap();
        }

        assert_eq!(
            read_errors.load(Ordering::Relaxed),
            0,
            "并发热切换期间读线程必须零报错"
        );
        let reads = total_reads.load(Ordering::Relaxed);
        assert!(reads > 100, "应完成大量并发读取，实际 {reads}");

        // 全部读线程退出后执行最终回收，磁盘应仅剩最新版本 .v16.usearch
        let _ = store.reap_retired();
        assert_eq!(store.pending_retired_count(), 0);
        assert_eq!(store.active_version(), Some(16));

        let remaining: Vec<String> = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|e| e.ok())
            .filter_map(|e| e.file_name().to_str().map(String::from))
            .collect();
        assert_eq!(remaining, vec!["kb_text_128.v16.usearch".to_string()]);
        println!(
            "[dual-slot hot-swap] 6 reader threads x 15 hot swaps completed: reads={reads}, errors=0, remaining={remaining:?}"
        );
    }

    #[test]
    fn reopen_mounts_highest_version_and_cleans_stale_files() {
        let dir = TempDir::new().unwrap();
        {
            let store = DualSlotVectorStore::open(dir.path(), "reopen_space").unwrap();
            let v1 = build_index(32, 1, 10);
            let v2 = build_index(32, 50, 15);
            store.publish(&v1).unwrap();
            let _pin = store.active_index().unwrap();
            store.publish(&v2).unwrap();
            // 故意残留一个 .tmp 文件模拟崩溃现场
            std::fs::write(dir.path().join("reopen_space.v99.usearch.tmp"), b"partial").unwrap();
        }

        // 重新打开应挂载 v2 并清理掉 .tmp 和旧版文件
        let reopened = DualSlotVectorStore::open(dir.path(), "reopen_space").unwrap();
        assert_eq!(reopened.active_version(), Some(2));
        let hits = reopened.search(&make_unit_vec(32, 55), 3).unwrap();
        assert_eq!(hits[0].key, 55);

        // 继续发布版本号应从 3 递增
        let v3 = build_index(32, 200, 10);
        let pub3 = reopened.publish(&v3).unwrap();
        assert_eq!(pub3.version, 3);
        assert!(!dir.path().join("reopen_space.v99.usearch.tmp").exists());
    }

    #[test]
    fn rejects_invalid_space_hash() {
        let dir = TempDir::new().unwrap();
        assert!(DualSlotVectorStore::open(dir.path(), "").is_err());
        assert!(DualSlotVectorStore::open(dir.path(), "../escape").is_err());
        assert!(DualSlotVectorStore::open(dir.path(), "a\\b").is_err());
        assert!(DualSlotVectorStore::open(dir.path(), "a/b").is_err());
    }
}
