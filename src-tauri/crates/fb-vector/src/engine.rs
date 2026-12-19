//! 基于 USearch SIMD 的自适应向量索引引擎。
//!
//! 设计要点：
//! - 支持任意自定义维度（512 / 768 / 1024 / 2560 等），统一采用余弦相似度（`MetricKind::Cos`）；
//! - 自适应双模式检索：
//!   - 索引规模 `< 20_000`（可配置）时走 `exact_search` 全量 SIMD 精确扫描，保证 100% 召回；
//!   - 索引规模 `>= 20_000` 时自动切至 HNSW 近似近邻检索（`f16` 量化，`connectivity=16`,
//!     `expansion_add=128`, `expansion_search=64`）；
//! - 写路径由内部轻量互斥锁保护自动扩容与幂等覆盖；只读 `search` / `get` / `view` 路径完全无锁并发。

use std::cmp::Ordering;
use std::path::Path;
use std::sync::{Condvar, Mutex};

use serde::{Deserialize, Serialize};
use usearch::{Index, IndexOptions, MetricKind, ScalarKind};

use crate::codec::{decode_vec_blob_with_dim, l2_norm, try_l2_normalize, validate_finite_vector, NORM_EPSILON};
use crate::error::{VectorError, VectorResult};

/// 自适应精确检索与 HNSW 近似检索的默认切换阈值。
pub const EXACT_SEARCH_THRESHOLD: usize = 20_000;

/// HNSW 默认每节点连接度（M）。
pub const DEFAULT_CONNECTIVITY: usize = 16;

/// HNSW 默认建图搜索宽度（efConstruction）。
pub const DEFAULT_EXPANSION_ADD: usize = 128;

/// HNSW 默认查询搜索宽度（efSearch）。
pub const DEFAULT_EXPANSION_SEARCH: usize = 64;

/// 默认初始预分配容量。
pub const DEFAULT_INITIAL_CAPACITY: usize = 1024;

/// 向量存储量化精度。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VectorQuantization {
    /// IEEE-754 float16（默认，兼顾高召回与一半内存/磁盘占用）。
    #[default]
    F16,
    /// IEEE-754 float32（无量化损失）。
    F32,
    /// Brain Float16。
    Bf16,
}

impl VectorQuantization {
    fn to_usearch(self) -> ScalarKind {
        match self {
            Self::F16 => ScalarKind::F16,
            Self::F32 => ScalarKind::F32,
            Self::Bf16 => ScalarKind::BF16,
        }
    }
}

/// 向量索引构建与检索配置。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VectorIndexConfig {
    /// 向量维度（如 512 / 768 / 1024 / 2560）。
    pub dimensions: usize,
    /// 底层量化格式（默认 `F16`）。
    pub quantization: VectorQuantization,
    /// HNSW 每节点连接度（默认 16）。
    pub connectivity: usize,
    /// HNSW 构图扩展度（默认 128）。
    pub expansion_add: usize,
    /// HNSW 检索扩展度（默认 64）。
    pub expansion_search: usize,
    /// 低于该向量数量走 SIMD 精确检索，达到或超过走 HNSW（默认 20_000）。
    pub exact_threshold: usize,
    /// 初始预留容量（默认 1024）。
    pub initial_capacity: usize,
}

impl VectorIndexConfig {
    /// 使用推荐默认参数为指定维度构造配置。
    pub fn for_dimensions(dimensions: usize) -> Self {
        Self {
            dimensions,
            quantization: VectorQuantization::F16,
            connectivity: DEFAULT_CONNECTIVITY,
            expansion_add: DEFAULT_EXPANSION_ADD,
            expansion_search: DEFAULT_EXPANSION_SEARCH,
            exact_threshold: EXACT_SEARCH_THRESHOLD,
            initial_capacity: DEFAULT_INITIAL_CAPACITY,
        }
    }
}

/// 实际生效的检索模式。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchMode {
    /// 全量 SIMD 精确检索（100% 召回）。
    Exact,
    /// USearch HNSW 近似近邻检索。
    Hnsw,
}

/// 单条向量检索命中结果。
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SearchHit {
    /// 业务记录主键（如 SQLite `rowid` / `chunk_id`）。
    pub key: u64,
    /// 余弦相似度（`1.0 - distance`，范围 `[-1.0, 1.0]`，越大越相似）。
    pub score: f32,
    /// USearch 原始余弦距离（越小越相似）。
    pub distance: f32,
}

/// USearch 并发线程槽上限（受 `available_threads_` 容量约束；超出将触发 C++ abort）。
fn default_thread_slots() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4)
        .clamp(1, 16)
}

/// 轻量并发槽位门控，确保同一 `VectorIndex` 上同时进入 USearch 的线程数绝不超过已预留槽位数。
struct ThreadGate {
    available: Mutex<usize>,
    cvar: Condvar,
}

impl ThreadGate {
    fn new(slots: usize) -> Self {
        Self {
            available: Mutex::new(slots.max(1)),
            cvar: Condvar::new(),
        }
    }

    fn acquire(&self) -> ThreadPermit<'_> {
        let mut avail = self.available.lock().unwrap_or_else(|e| e.into_inner());
        while *avail == 0 {
            avail = self.cvar.wait(avail).unwrap_or_else(|e| e.into_inner());
        }
        *avail -= 1;
        ThreadPermit { gate: self }
    }
}

struct ThreadPermit<'a> {
    gate: &'a ThreadGate,
}

impl Drop for ThreadPermit<'_> {
    fn drop(&mut self) {
        let mut avail = self.gate.available.lock().unwrap_or_else(|e| e.into_inner());
        *avail += 1;
        self.gate.cvar.notify_one();
    }
}

/// USearch SIMD 向量索引封装。
pub struct VectorIndex {
    inner: Index,
    dimensions: usize,
    exact_threshold: usize,
    read_only: bool,
    thread_slots: usize,
    thread_gate: ThreadGate,
    write_lock: Mutex<()>,
}

impl std::fmt::Debug for VectorIndex {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("VectorIndex")
            .field("dimensions", &self.dimensions)
            .field("len", &self.len())
            .field("capacity", &self.capacity())
            .field("exact_threshold", &self.exact_threshold)
            .field("read_only", &self.read_only)
            .finish()
    }
}

impl VectorIndex {
    /// 以默认配置（余弦度量、`f16` 量化、`connectivity=16`、`expansion_add=128`、`expansion_search=64`）创建可写索引。
    pub fn new(dimensions: usize) -> VectorResult<Self> {
        Self::with_config(VectorIndexConfig::for_dimensions(dimensions))
    }

    /// 按自定义配置创建可写索引。
    pub fn with_config(config: VectorIndexConfig) -> VectorResult<Self> {
        if config.dimensions == 0 {
            return Err(VectorError::ZeroDimension);
        }
        let options = IndexOptions {
            dimensions: config.dimensions,
            metric: MetricKind::Cos,
            quantization: config.quantization.to_usearch(),
            connectivity: config.connectivity,
            expansion_add: config.expansion_add,
            expansion_search: config.expansion_search,
            multi: false,
        };
        let inner = Index::new(&options).map_err(map_cxx_err)?;
        let thread_slots = default_thread_slots();
        inner
            .reserve_capacity_and_threads(config.initial_capacity, thread_slots)
            .map_err(map_cxx_err)?;
        Ok(Self {
            inner,
            dimensions: config.dimensions,
            exact_threshold: config.exact_threshold,
            read_only: false,
            thread_slots,
            thread_gate: ThreadGate::new(thread_slots),
            write_lock: Mutex::new(()),
        })
    }

    /// 以只读内存映射（`mmap view`）方式打开已落盘的 `.usearch` 索引文件（零拷贝加载）。
    pub fn view(path: impl AsRef<Path>) -> VectorResult<Self> {
        Self::view_with_threshold(path, EXACT_SEARCH_THRESHOLD)
    }

    /// 以只读 `mmap view` 打开索引文件并指定自适应精确检索阈值。
    pub fn view_with_threshold(
        path: impl AsRef<Path>,
        exact_threshold: usize,
    ) -> VectorResult<Self> {
        let path_ref = path.as_ref();
        if !path_ref.is_file() {
            return Err(VectorError::Io(std::io::Error::new(
                std::io::ErrorKind::NotFound,
                format!("索引文件不存在：{}", path_ref.display()),
            )));
        }
        let path_str = path_to_utf8(path_ref)?;
        let placeholder = IndexOptions {
            dimensions: 1,
            metric: MetricKind::Cos,
            quantization: ScalarKind::F16,
            connectivity: DEFAULT_CONNECTIVITY,
            expansion_add: DEFAULT_EXPANSION_ADD,
            expansion_search: DEFAULT_EXPANSION_SEARCH,
            multi: false,
        };
        let inner = Index::new(&placeholder).map_err(map_cxx_err)?;
        let thread_slots = default_thread_slots();
        inner
            .reserve_capacity_and_threads(0, thread_slots)
            .map_err(map_cxx_err)?;
        inner.view(path_str).map_err(map_cxx_err)?;
        let dimensions = inner.dimensions();
        if dimensions == 0 {
            return Err(VectorError::Engine("索引文件元数据维度为 0".into()));
        }
        Ok(Self {
            inner,
            dimensions,
            exact_threshold,
            read_only: true,
            thread_slots,
            thread_gate: ThreadGate::new(thread_slots),
            write_lock: Mutex::new(()),
        })
    }

    /// 将磁盘上的 `.usearch` 索引完整读入内存（返回可写索引）。
    pub fn load(path: impl AsRef<Path>) -> VectorResult<Self> {
        Self::load_with_threshold(path, EXACT_SEARCH_THRESHOLD)
    }

    /// 将磁盘索引完整读入内存并指定自适应精确检索阈值。
    pub fn load_with_threshold(
        path: impl AsRef<Path>,
        exact_threshold: usize,
    ) -> VectorResult<Self> {
        let path_ref = path.as_ref();
        if !path_ref.is_file() {
            return Err(VectorError::Io(std::io::Error::new(
                std::io::ErrorKind::NotFound,
                format!("索引文件不存在：{}", path_ref.display()),
            )));
        }
        let path_str = path_to_utf8(path_ref)?;
        let placeholder = IndexOptions {
            dimensions: 1,
            metric: MetricKind::Cos,
            quantization: ScalarKind::F16,
            connectivity: DEFAULT_CONNECTIVITY,
            expansion_add: DEFAULT_EXPANSION_ADD,
            expansion_search: DEFAULT_EXPANSION_SEARCH,
            multi: false,
        };
        let inner = Index::new(&placeholder).map_err(map_cxx_err)?;
        let thread_slots = default_thread_slots();
        inner
            .reserve_capacity_and_threads(0, thread_slots)
            .map_err(map_cxx_err)?;
        inner.load(path_str).map_err(map_cxx_err)?;
        let dimensions = inner.dimensions();
        if dimensions == 0 {
            return Err(VectorError::Engine("索引文件元数据维度为 0".into()));
        }
        Ok(Self {
            inner,
            dimensions,
            exact_threshold,
            read_only: false,
            thread_slots,
            thread_gate: ThreadGate::new(thread_slots),
            write_lock: Mutex::new(()),
        })
    }

    /// 预留至少 `capacity` 条向量的存储空间。
    pub fn reserve(&self, capacity: usize) -> VectorResult<()> {
        self.ensure_writable()?;
        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        if capacity > self.inner.capacity() {
            self.inner
                .reserve_capacity_and_threads(capacity, self.thread_slots)
                .map_err(map_cxx_err)?;
        }
        Ok(())
    }

    /// 写入或覆盖一条 `f32` 向量（写入前自动校验维度、有限性并做 L2 归一化）。
    pub fn add(&self, key: u64, vector: &[f32]) -> VectorResult<()> {
        self.ensure_writable()?;
        self.check_dim(vector.len())?;
        let normalized = try_l2_normalize(vector)?;

        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        if self.inner.contains(key) {
            self.inner.remove(key).map_err(map_cxx_err)?;
        }
        self.ensure_capacity_locked(self.inner.size() + 1)?;
        self.inner.add(key, &normalized).map_err(map_cxx_err)
    }

    /// 直接写入来自 `knowledge.db` 的向量 BLOB（兼容 `F16\0` 魔数头 `f16`、裸 `f16` 与历史 `f32`）。
    pub fn add_f16_blob(&self, key: u64, blob: &[u8]) -> VectorResult<()> {
        let vec = decode_vec_blob_with_dim(blob, self.dimensions)?;
        self.add(key, &vec)
    }

    /// 批量写入多条向量（一次性预留容量减少重分配）。
    pub fn add_batch<V: AsRef<[f32]>>(&self, items: &[(u64, V)]) -> VectorResult<()> {
        self.ensure_writable()?;
        if items.is_empty() {
            return Ok(());
        }
        let mut normalized = Vec::with_capacity(items.len());
        for (key, vec_ref) in items {
            let slice = vec_ref.as_ref();
            self.check_dim(slice.len())?;
            normalized.push((*key, try_l2_normalize(slice)?));
        }

        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        self.ensure_capacity_locked(self.inner.size() + normalized.len())?;
        for (key, vec) in &normalized {
            if self.inner.contains(*key) {
                self.inner.remove(*key).map_err(map_cxx_err)?;
            }
            self.inner.add(*key, vec).map_err(map_cxx_err)?;
        }
        Ok(())
    }

    /// 删除指定 `key` 的向量；返回是否确实存在并移除了该条目。
    pub fn remove(&self, key: u64) -> VectorResult<bool> {
        self.ensure_writable()?;
        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        if !self.inner.contains(key) {
            return Ok(false);
        }
        let removed = self.inner.remove(key).map_err(map_cxx_err)?;
        Ok(removed > 0)
    }

    /// 判断索引中是否包含指定 `key`。
    pub fn contains(&self, key: u64) -> bool {
        self.inner.contains(key)
    }

    /// 按 `key` 读取索引中存储的归一化向量（以 `f32` 返回）。
    pub fn get(&self, key: u64) -> VectorResult<Option<Vec<f32>>> {
        if !self.inner.contains(key) {
            return Ok(None);
        }
        let mut buf = vec![0.0_f32; self.dimensions];
        let count = self.inner.get(key, &mut buf).map_err(map_cxx_err)?;
        if count == 0 {
            Ok(None)
        } else {
            Ok(Some(buf))
        }
    }

    /// 返回当前索引内的向量条数。
    pub fn len(&self) -> usize {
        self.inner.size()
    }

    /// 索引是否为空。
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 返回向量维度。
    pub fn dimensions(&self) -> usize {
        self.dimensions
    }

    /// 返回当前预留容量。
    pub fn capacity(&self) -> usize {
        self.inner.capacity()
    }

    /// 返回当前索引是否为只读 mmap 视图。
    pub fn is_read_only(&self) -> bool {
        self.read_only
    }

    /// 返回 HNSW 构图连接度配置。
    pub fn connectivity(&self) -> usize {
        self.inner.connectivity()
    }

    /// 返回 HNSW 检索扩展度配置。
    pub fn expansion_search(&self) -> usize {
        self.inner.expansion_search()
    }

    /// 返回自适应精确检索阈值。
    pub fn exact_threshold(&self) -> usize {
        self.exact_threshold
    }

    /// 根据当前向量规模返回生效的检索模式（`< exact_threshold` 走 `Exact`，否则走 `Hnsw`）。
    pub fn effective_search_mode(&self) -> SearchMode {
        if self.len() < self.exact_threshold {
            SearchMode::Exact
        } else {
            SearchMode::Hnsw
        }
    }

    /// 返回底层估算内存占用（字节）。
    pub fn memory_usage(&self) -> usize {
        self.inner.memory_usage()
    }

    /// 返回当前运行环境启用的 SIMD 指令集名称（如 `skylake` / `haswell` / `serial`）。
    pub fn hardware_acceleration(&self) -> String {
        self.inner.hardware_acceleration()
    }

    /// 自适应检索 Top-K 最相似向量：
    /// - 当前规模 `< exact_threshold`（默认 `20_000`）：走 `exact_search` 保证 100% 精确召回；
    /// - 当前规模 `>= exact_threshold`：走 USearch HNSW 近似近邻检索。
    pub fn search(&self, query: &[f32], k: usize) -> VectorResult<Vec<SearchHit>> {
        match self.effective_search_mode() {
            SearchMode::Exact => self.search_exact(query, k),
            SearchMode::Hnsw => self.search_hnsw(query, k),
        }
    }

    /// 强制走全量 SIMD 精确检索（100% 召回）。
    pub fn search_exact(&self, query: &[f32], k: usize) -> VectorResult<Vec<SearchHit>> {
        let Some((norm_query, effective_k)) = self.prepare_query(query, k)? else {
            return Ok(Vec::new());
        };
        let _permit = self.thread_gate.acquire();
        let matches = self
            .inner
            .exact_search(&norm_query, effective_k)
            .map_err(map_cxx_err)?;
        Ok(matches_to_hits(matches))
    }

    /// 强制走 USearch HNSW 近似近邻检索。
    pub fn search_hnsw(&self, query: &[f32], k: usize) -> VectorResult<Vec<SearchHit>> {
        let Some((norm_query, effective_k)) = self.prepare_query(query, k)? else {
            return Ok(Vec::new());
        };
        let _permit = self.thread_gate.acquire();
        let matches = self
            .inner
            .search(&norm_query, effective_k)
            .map_err(map_cxx_err)?;
        Ok(matches_to_hits(matches))
    }

    /// 带键过滤谓词的近邻检索（例如按知识库专题/目录范围筛选）。
    pub fn filtered_search<F>(
        &self,
        query: &[f32],
        k: usize,
        predicate: F,
    ) -> VectorResult<Vec<SearchHit>>
    where
        F: Fn(u64) -> bool,
    {
        let Some((norm_query, effective_k)) = self.prepare_query(query, k)? else {
            return Ok(Vec::new());
        };
        let _permit = self.thread_gate.acquire();
        let matches = self
            .inner
            .filtered_search(&norm_query, effective_k, predicate)
            .map_err(map_cxx_err)?;
        Ok(matches_to_hits(matches))
    }

    /// 将当前索引序列化落盘至指定路径（自动创建父目录）。
    pub fn save(&self, path: impl AsRef<Path>) -> VectorResult<()> {
        let path_ref = path.as_ref();
        if let Some(parent) = path_ref.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let path_str = path_to_utf8(path_ref)?;
        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        self.inner.save(path_str).map_err(map_cxx_err)
    }

    fn ensure_writable(&self) -> VectorResult<()> {
        if self.read_only {
            Err(VectorError::ReadOnly)
        } else {
            Ok(())
        }
    }

    fn check_dim(&self, actual: usize) -> VectorResult<()> {
        if actual != self.dimensions {
            Err(VectorError::InvalidDimension {
                expected: self.dimensions,
                actual,
            })
        } else {
            Ok(())
        }
    }

    fn ensure_capacity_locked(&self, needed: usize) -> VectorResult<()> {
        let current = self.inner.capacity();
        if needed <= current {
            return Ok(());
        }
        let mut next = current.max(64);
        while next < needed {
            next = next.saturating_mul(2);
        }
        self.inner
            .reserve_capacity_and_threads(next, self.thread_slots)
            .map_err(map_cxx_err)
    }

    fn prepare_query(&self, query: &[f32], k: usize) -> VectorResult<Option<(Vec<f32>, usize)>> {
        self.check_dim(query.len())?;
        validate_finite_vector(query)?;
        let len = self.len();
        if k == 0 || len == 0 {
            return Ok(None);
        }
        let norm = l2_norm(query);
        if norm <= NORM_EPSILON {
            // 与 backend/db.py:1567 对齐：全零查询向量优雅返回空结果
            return Ok(None);
        }
        let inv = 1.0 / norm;
        let norm_query: Vec<f32> = query.iter().map(|&v| v * inv).collect();
        Ok(Some((norm_query, k.min(len))))
    }
}

fn matches_to_hits(matches: usearch::ffi::Matches) -> Vec<SearchHit> {
    let mut hits: Vec<SearchHit> = matches
        .keys
        .into_iter()
        .zip(matches.distances)
        .map(|(key, distance)| {
            let score = (1.0 - distance).clamp(-1.0, 1.0);
            SearchHit {
                key,
                score,
                distance,
            }
        })
        .collect();
    hits.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(Ordering::Equal)
            .then_with(|| a.key.cmp(&b.key))
    });
    hits
}

fn path_to_utf8(path: &Path) -> VectorResult<&str> {
    path.to_str()
        .ok_or_else(|| VectorError::InvalidPath(path.display().to_string()))
}

fn map_cxx_err(err: impl std::fmt::Display) -> VectorError {
    VectorError::Engine(err.to_string())
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;
    use std::time::Instant;

    use tempfile::TempDir;

    use super::*;
    use crate::codec::{cosine_similarity, encode_f16_blob, encode_f32_blob};

    /// 确定性 SplitMix64 伪随机发生器（无外部依赖，保证单测可复现）。
    struct DeterministicRng(u64);

    impl DeterministicRng {
        fn new(seed: u64) -> Self {
            Self(seed)
        }

        fn next_u64(&mut self) -> u64 {
            self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
            let mut z = self.0;
            z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
            z ^ (z >> 31)
        }

        fn next_unit_f32(&mut self) -> f32 {
            // 映射到 [-1.0, 1.0]
            let bits = (self.next_u64() >> 40) as u32;
            (bits as f32 / ((1u32 << 24) as f32)) * 2.0 - 1.0
        }

        fn random_unit_vec(&mut self, dim: usize) -> Vec<f32> {
            let raw: Vec<f32> = (0..dim).map(|_| self.next_unit_f32()).collect();
            try_l2_normalize(&raw).unwrap()
        }
    }

    #[test]
    fn supports_multiple_dimensions_and_f16_blob_upsert_remove() {
        for dim in [512_usize, 768, 1024, 2560] {
            let idx = VectorIndex::new(dim).unwrap();
            let mut rng = DeterministicRng::new(dim as u64);
            let v1 = rng.random_unit_vec(dim);
            let v2 = rng.random_unit_vec(dim);

            idx.add(10, &v1).unwrap();
            let blob2 = encode_f16_blob(&v2).unwrap();
            idx.add_f16_blob(20, &blob2).unwrap();
            assert_eq!(idx.len(), 2);
            assert_eq!(idx.dimensions(), dim);
            assert_eq!(idx.effective_search_mode(), SearchMode::Exact);

            let hits = idx.search(&v2, 2).unwrap();
            assert_eq!(hits.len(), 2);
            assert_eq!(hits[0].key, 20);
            assert!(hits[0].score > 0.995);

            // 覆盖更新 key=20 为历史 f32 BLOB（指向 v1）
            let blob_f32 = encode_f32_blob(&v1).unwrap();
            idx.add_f16_blob(20, &blob_f32).unwrap();
            assert_eq!(idx.len(), 2);

            assert!(idx.remove(10).unwrap());
            assert!(!idx.remove(10).unwrap());
            assert_eq!(idx.len(), 1);
            assert!(!idx.contains(10));
            assert!(idx.contains(20));
        }
    }

    #[test]
    fn adaptive_exact_to_hnsw_mode_switch_and_mmap_view_readonly() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("adaptive.usearch");

        // 用较小阈值验证自动切换逻辑
        let mut cfg = VectorIndexConfig::for_dimensions(64);
        cfg.exact_threshold = 50;
        let idx = VectorIndex::with_config(cfg).unwrap();

        let mut rng = DeterministicRng::new(2026);
        for i in 0..49_u64 {
            idx.add(i, &rng.random_unit_vec(64)).unwrap();
        }
        assert_eq!(idx.effective_search_mode(), SearchMode::Exact);

        let target = rng.random_unit_vec(64);
        idx.add(49, &target).unwrap();
        assert_eq!(idx.effective_search_mode(), SearchMode::Hnsw);

        let hits = idx.search(&target, 5).unwrap();
        assert_eq!(hits[0].key, 49);
        assert!(hits[0].score > 0.995);

        // 落盘后 mmap 只读视图验证
        idx.save(&path).unwrap();
        let viewed = VectorIndex::view_with_threshold(&path, 50).unwrap();
        assert!(viewed.is_read_only());
        assert_eq!(viewed.len(), 50);
        assert_eq!(viewed.dimensions(), 64);
        assert_eq!(viewed.effective_search_mode(), SearchMode::Hnsw);

        let view_hits = viewed.search(&target, 5).unwrap();
        assert_eq!(view_hits[0].key, 49);
        assert!(matches!(viewed.add(99, &target), Err(VectorError::ReadOnly)));
        assert!(matches!(viewed.remove(49), Err(VectorError::ReadOnly)));
    }

    #[test]
    fn benchmark_10k_x_512_save_mmap_view_search_latency_and_recall() {
        const N: usize = 10_000;
        const DIM: usize = 512;
        const QUERIES: usize = 20;
        const TOP_K: usize = 10;

        let dir = TempDir::new().unwrap();
        let path = dir.path().join("bench_10k_512.usearch");

        let mut rng = DeterministicRng::new(0xFB20_2600);
        let mut dataset: Vec<Vec<f32>> = Vec::with_capacity(N);
        for _ in 0..N {
            dataset.push(rng.random_unit_vec(DIM));
        }

        let mut cfg = VectorIndexConfig::for_dimensions(DIM);
        cfg.initial_capacity = N;
        let idx = VectorIndex::with_config(cfg).unwrap();

        let t_build = Instant::now();
        for (i, vec) in dataset.iter().enumerate() {
            idx.add(i as u64, vec).unwrap();
        }
        let build_ms = t_build.elapsed().as_secs_f64() * 1000.0;
        assert_eq!(idx.len(), N);
        assert_eq!(idx.effective_search_mode(), SearchMode::Exact);

        let t_save = Instant::now();
        idx.save(&path).unwrap();
        let save_ms = t_save.elapsed().as_secs_f64() * 1000.0;

        let t_view = Instant::now();
        let viewed = VectorIndex::view(&path).unwrap();
        let view_ms = t_view.elapsed().as_secs_f64() * 1000.0;
        assert_eq!(viewed.len(), N);
        assert_eq!(viewed.dimensions(), DIM);

        // 构造 20 条查询（含 10 条带轻微扰动的库内目标向量 + 10 条全新随机向量），对比全量 f32 暴力真值
        let mut exact_recall_hits = 0usize;
        let mut hnsw_recall_hits = 0usize;
        let mut top1_exact_ok = 0usize;
        let mut top1_hnsw_perturbed_ok = 0usize;
        let mut total_exact_search_ms = 0.0_f64;
        let mut total_hnsw_search_ms = 0.0_f64;

        for q_idx in 0..QUERIES {
            let query = if q_idx < 10 {
                let base = &dataset[q_idx * 997];
                let noise = rng.random_unit_vec(DIM);
                let mixed: Vec<f32> = base
                    .iter()
                    .zip(noise.iter())
                    .map(|(a, b)| a * 0.92 + b * 0.08)
                    .collect();
                try_l2_normalize(&mixed).unwrap()
            } else {
                rng.random_unit_vec(DIM)
            };

            // Ground truth（纯 Rust f32 暴力余弦）
            let mut truth: Vec<(u64, f32)> = dataset
                .iter()
                .enumerate()
                .map(|(i, v)| (i as u64, cosine_similarity(v, &query).unwrap()))
                .collect();
            truth.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal));
            let truth_top: HashSet<u64> = truth.iter().take(TOP_K).map(|x| x.0).collect();

            // 1. 自适应检索（N=10_000 < 20_000 => Exact SIMD）
            let t_q = Instant::now();
            let exact_res = viewed.search(&query, TOP_K).unwrap();
            total_exact_search_ms += t_q.elapsed().as_secs_f64() * 1000.0;
            assert_eq!(exact_res.len(), TOP_K);
            if exact_res[0].key == truth[0].0 {
                top1_exact_ok += 1;
            }
            exact_recall_hits += exact_res
                .iter()
                .filter(|h| truth_top.contains(&h.key))
                .count();

            // 2. HNSW 检索对比
            let t_h = Instant::now();
            let hnsw_res = viewed.search_hnsw(&query, TOP_K).unwrap();
            total_hnsw_search_ms += t_h.elapsed().as_secs_f64() * 1000.0;
            if q_idx < 10 && !hnsw_res.is_empty() && hnsw_res[0].key == truth[0].0 {
                top1_hnsw_perturbed_ok += 1;
            }
            hnsw_recall_hits += hnsw_res
                .iter()
                .filter(|h| truth_top.contains(&h.key))
                .count();
        }

        let avg_exact_ms = total_exact_search_ms / QUERIES as f64;
        let avg_hnsw_ms = total_hnsw_search_ms / QUERIES as f64;
        let exact_recall = exact_recall_hits as f64 / (QUERIES * TOP_K) as f64;
        let hnsw_recall = hnsw_recall_hits as f64 / (QUERIES * TOP_K) as f64;

        println!(
            "[bench 10k x 512] isa={} build={:.2}ms save={:.2}ms mmap_view={:.2}ms \
             exact_avg={:.3}ms (recall@10={:.2}%, top1={}/{}) \
             hnsw_avg={:.3}ms (perturbed_top1={}/10, recall@10={:.2}%)",
            viewed.hardware_acceleration(),
            build_ms,
            save_ms,
            view_ms,
            avg_exact_ms,
            exact_recall * 100.0,
            top1_exact_ok,
            QUERIES,
            avg_hnsw_ms,
            top1_hnsw_perturbed_ok,
            hnsw_recall * 100.0,
        );

        // 严格校验：自适应 exact 模式 Top-1 100% 精准、Recall@10 >= 98%（仅含极小 f16 量化边界抖动）
        assert_eq!(top1_exact_ok, QUERIES, "exact search top-1 must be 100%");
        assert!(
            exact_recall >= 0.98,
            "exact recall@10 expected >= 0.98, got {exact_recall:.4}"
        );
        // 带扰动近邻查询在 HNSW 下 Top-1 也应全部命中
        assert_eq!(top1_hnsw_perturbed_ok, 10, "hnsw perturbed top-1 must be 10/10");
        assert!(hnsw_recall > 0.0);
    }

    #[test]
    fn capacity_auto_grows_batch_filtered_search_and_load_work() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("reloadable.usearch");

        let mut cfg = VectorIndexConfig::for_dimensions(16);
        cfg.initial_capacity = 2;
        let idx = VectorIndex::with_config(cfg.clone()).unwrap();

        // 空索引与全零查询向量均优雅返回空
        let mut rng = DeterministicRng::new(77);
        let q0 = rng.random_unit_vec(16);
        assert!(idx.search(&q0, 5).unwrap().is_empty());
        assert!(idx.search(&[0.0; 16], 5).unwrap().is_empty());

        // 维度不匹配报错
        assert!(matches!(
            idx.add(1, &[1.0, 2.0]),
            Err(VectorError::InvalidDimension {
                expected: 16,
                actual: 2
            })
        ));

        // 批量写入触发自动扩容（2 -> >= 20）
        let batch: Vec<(u64, Vec<f32>)> = (1..=20_u64)
            .map(|k| (k, rng.random_unit_vec(16)))
            .collect();
        idx.add_batch(&batch).unwrap();
        assert_eq!(idx.len(), 20);
        assert!(idx.capacity() >= 20);

        // 过滤检索仅返回偶数键
        let target_even = &batch[9].1; // key=10
        let even_hits = idx.filtered_search(target_even, 5, |k| k % 2 == 0).unwrap();
        assert!(!even_hits.is_empty());
        assert!(even_hits.iter().all(|h| h.key % 2 == 0));
        assert_eq!(even_hits[0].key, 10);

        // save + load 返回可写副本，可继续写入
        idx.save(&path).unwrap();
        let loaded = VectorIndex::load(&path).unwrap();
        assert!(!loaded.is_read_only());
        assert_eq!(loaded.len(), 20);
        loaded.add(21, &rng.random_unit_vec(16)).unwrap();
        assert_eq!(loaded.len(), 21);

        // 配置与命中结果 JSON 往返校验
        let cfg_json = serde_json::to_string(&cfg).unwrap();
        let cfg_back: VectorIndexConfig = serde_json::from_str(&cfg_json).unwrap();
        assert_eq!(cfg_back, cfg);
        let hit_json = serde_json::to_string(&even_hits[0]).unwrap();
        let hit_back: SearchHit = serde_json::from_str(&hit_json).unwrap();
        assert_eq!(hit_back.key, 10);
    }
}
