//! 相似图片检测：64-bit 差异感知哈希（dHash）+ 低信息量过滤 + 多段 LSH 分桶加速 + 并查集分组。
//!
//! 对齐 `backend/core/simimg.py` 与 `backend/api.py::find_similar_images`，
//! 返回结构与 [`crate::hash_dedupe::FindDuplicatesResponse`] 兼容，可直接复用 `dedupe_cleanup`。

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::Path;

use image::imageops::{resize, FilterType};
use image::DynamicImage;
use rayon::prelude::*;

use crate::hash_dedupe::{DuplicateGroup, FileEntry, FindDuplicatesResponse};
use crate::path_util::{file_mtime_f64, normcase_path};

/// 参与相似图检测的图片扩展名（与 `backend/core/simimg.py::SIM_IMAGE_EXTS` 一致）。
pub const SIM_IMAGE_EXTS: &[&str] = &[
    "jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "heif", "tif", "tiff", "ico",
];

/// 默认汉明距离阈值（与 `backend/core/simimg.py` 一致）。
pub const DEFAULT_SIMILAR_THRESHOLD: u32 = 10;

/// 64-bit dHash 划分为 11 个不相交段（9×6bit + 2×5bit = 64bit）：
/// 由抽屉原理，任意两张汉明距离 `<= 10` 的图片必至少有 1 段完全一致（0 漏检）。
const LSH_SLICES: [(u32, u64); 11] = [
    (0, 0x3F),
    (6, 0x3F),
    (12, 0x3F),
    (18, 0x3F),
    (24, 0x3F),
    (30, 0x3F),
    (36, 0x3F),
    (42, 0x3F),
    (48, 0x3F),
    (54, 0x1F),
    (59, 0x1F),
];

/// 小于等于该规模直接两两比对，超过且 `threshold <= 10` 时自动启用 LSH 分桶加速。
const LSH_MIN_ITEMS: usize = 64;

/// 判断扩展名是否属于相似图检测支持的图片类型。
pub fn is_sim_image_ext(ext: &str) -> bool {
    let norm = ext.trim().trim_start_matches('.').to_ascii_lowercase();
    SIM_IMAGE_EXTS.contains(&norm.as_str())
}

/// 从已解码的 [`DynamicImage`] 计算 64-bit 差异感知哈希（dHash）：
/// 转为 8-bit 灰度 → `Lanczos3` 缩放到 `9×8` → 逐行比较相邻像素 `px(x, y) > px(x+1, y)`。
pub fn dhash_from_image(img: &DynamicImage) -> u64 {
    let gray = img.to_luma8();
    let resized = resize(&gray, 9, 8, FilterType::Lanczos3);
    let mut h = 0_u64;
    for y in 0..8_u32 {
        for x in 0..8_u32 {
            let left = resized.get_pixel(x, y)[0];
            let right = resized.get_pixel(x + 1, y)[0];
            h = (h << 1) | u64::from(left > right);
        }
    }
    h
}

/// 读取图像文件并计算 64-bit dHash；无法打开或不支持的格式返回 `None`。
pub fn dhash(path: impl AsRef<Path>) -> Option<u64> {
    let img = image::open(path.as_ref()).ok()?;
    Some(dhash_from_image(&img))
}

/// 计算两个 64-bit 哈希值的汉明距离（范围 `0..=64`）。
pub const fn hamming(a: u64, b: u64) -> u32 {
    (a ^ b).count_ones()
}

/// 判断 dHash 是否属于低信息量哈希（纯色图 / 退化单调渐变图会退化为全 0 或全 1）。
/// 有效信息量区间为 `6..=58` 个 `1` bit（与 `backend/core/simimg.py` 完全一致）。
pub const fn is_low_information_hash(h: u64) -> bool {
    let ones = h.count_ones();
    ones < 6 || ones > 58
}

/// 并查集（路径压缩 + 按秩合并）。
struct Dsu {
    parent: Vec<usize>,
    rank: Vec<u8>,
}

impl Dsu {
    fn new(n: usize) -> Self {
        Self {
            parent: (0..n).collect(),
            rank: vec![0; n],
        }
    }

    fn find(&mut self, mut x: usize) -> usize {
        while self.parent[x] != x {
            let p = self.parent[x];
            self.parent[x] = self.parent[p];
            x = p;
        }
        x
    }

    fn union(&mut self, a: usize, b: usize) {
        let ra = self.find(a);
        let rb = self.find(b);
        if ra == rb {
            return;
        }
        match self.rank[ra].cmp(&self.rank[rb]) {
            std::cmp::Ordering::Less => self.parent[ra] = rb,
            std::cmp::Ordering::Greater => self.parent[rb] = ra,
            std::cmp::Ordering::Equal => {
                self.parent[rb] = ra;
                self.rank[ra] = self.rank[ra].saturating_add(1);
            }
        }
    }
}

/// 对 `(path, dhash)` 集合执行分桶加速（可选）与并查集连通分量聚类，返回所有成员数 `>= 2` 的分组。
pub fn cluster_similar_hashes(
    items: &[(String, u64)],
    threshold: u32,
    use_buckets: bool,
) -> Vec<Vec<usize>> {
    let n = items.len();
    if n < 2 {
        return Vec::new();
    }

    let mut dsu = Dsu::new(n);

    if use_buckets && threshold <= 10 {
        let mut buckets: HashMap<(u8, u64), Vec<usize>> = HashMap::new();
        for (idx, (_, h)) in items.iter().enumerate() {
            for (band, &(shift, mask)) in LSH_SLICES.iter().enumerate() {
                let key = (band as u8, (h >> shift) & mask);
                buckets.entry(key).or_default().push(idx);
            }
        }
        for bucket in buckets.values() {
            if bucket.len() < 2 {
                continue;
            }
            for i in 0..bucket.len() {
                let idx_i = bucket[i];
                let hi = items[idx_i].1;
                for &idx_j in &bucket[i + 1..] {
                    if dsu.find(idx_i) == dsu.find(idx_j) {
                        continue;
                    }
                    if hamming(hi, items[idx_j].1) <= threshold {
                        dsu.union(idx_i, idx_j);
                    }
                }
            }
        }
    } else {
        for (i, (_, hi)) in items.iter().enumerate() {
            for (j, (_, hj)) in items.iter().enumerate().skip(i + 1) {
                if dsu.find(i) == dsu.find(j) {
                    continue;
                }
                if hamming(*hi, *hj) <= threshold {
                    dsu.union(i, j);
                }
            }
        }
    }

    let mut grouped: HashMap<usize, Vec<usize>> = HashMap::new();
    for i in 0..n {
        let root = dsu.find(i);
        grouped.entry(root).or_default().push(i);
    }

    grouped
        .into_values()
        .filter(|members| members.len() >= 2)
        .collect()
}

/// 相似图片检测入口（对齐 `backend/api.py::find_similar_images`）。
///
/// - 仅处理图片扩展名文件，并按路径去重；
/// - 使用 `rayon` 并行计算 64-bit dHash；
/// - 自动过滤低信息量纯色/单调图（`ones < 6 || ones > 58`）；
/// - 使用 11 段 LSH 分桶加速 + 并查集聚类（`hamming <= threshold`）；
/// - 每组内按 `(-mtime, path.len(), path)` 排序，首位为建议保留项（最新）；
/// - 整体按可释放空间 `size * (paths.len() - 1)` 降序返回。
pub fn find_similar_images(files: &[FileEntry], threshold: u32) -> FindDuplicatesResponse {
    let mut seen: HashSet<String> = HashSet::with_capacity(files.len());
    let mut candidates: Vec<&FileEntry> = Vec::new();

    for fi in files {
        if fi.path.trim().is_empty() {
            continue;
        }
        let ext = if fi.ext.is_empty() {
            Path::new(&fi.path)
                .extension()
                .map(|e| e.to_string_lossy().to_ascii_lowercase())
                .unwrap_or_default()
        } else {
            fi.ext.trim().trim_start_matches('.').to_ascii_lowercase()
        };
        if !is_sim_image_ext(&ext) {
            continue;
        }
        let key = normcase_path(Path::new(&fi.path));
        if seen.insert(key) {
            candidates.push(fi);
        }
    }

    let hashes: Vec<(String, u64)> = candidates
        .par_iter()
        .filter_map(|fi| {
            let h = dhash(&fi.path)?;
            if is_low_information_hash(h) {
                return None;
            }
            Some((fi.path.clone(), h))
        })
        .collect();

    if hashes.len() < 2 {
        return FindDuplicatesResponse {
            groups: Vec::new(),
            total_waste: 0,
        };
    }

    let use_buckets = threshold <= 10 && hashes.len() > LSH_MIN_ITEMS;
    let raw_clusters = cluster_similar_hashes(&hashes, threshold, use_buckets);

    let mut prepared: Vec<(u64, Vec<String>)> = Vec::with_capacity(raw_clusters.len());
    for cluster in raw_clusters {
        let mut paths: Vec<String> = cluster.into_iter().map(|i| hashes[i].0.clone()).collect();
        paths.sort_by(|a, b| {
            let ma = file_mtime_f64(Path::new(a));
            let mb = file_mtime_f64(Path::new(b));
            mb.total_cmp(&ma)
                .then_with(|| a.chars().count().cmp(&b.chars().count()))
                .then_with(|| a.cmp(b))
        });
        paths.dedup();
        if paths.len() < 2 {
            continue;
        }
        let size = fs::metadata(&paths[0]).map(|m| m.len()).unwrap_or(0);
        prepared.push((size, paths));
    }

    // 先按可释放空间降序、首路径升序做确定性排序，再赋 `sim:{idx}` 稳定标签
    prepared.sort_by(|a, b| {
        let waste_a = a.0.saturating_mul((a.1.len().saturating_sub(1)) as u64);
        let waste_b = b.0.saturating_mul((b.1.len().saturating_sub(1)) as u64);
        waste_b
            .cmp(&waste_a)
            .then_with(|| a.1[0].cmp(&b.1[0]))
    });

    let groups: Vec<DuplicateGroup> = prepared
        .into_iter()
        .enumerate()
        .map(|(idx, (size, paths))| DuplicateGroup {
            hash: format!("sim:{idx}"),
            size,
            paths,
        })
        .collect();

    let total_waste = groups.iter().fold(0_u64, |acc, g| {
        acc.saturating_add(g.size.saturating_mul((g.paths.len().saturating_sub(1)) as u64))
    });

    FindDuplicatesResponse {
        groups,
        total_waste,
    }
}
