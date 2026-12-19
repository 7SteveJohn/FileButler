//! Hubness 锚点去偏评分器（严格对齐 `backend/knowledge/clip_img.py` 与 `backend/db.py`）。
//!
//! 公式与过滤流程：
//! 1. 原始余弦相似度：`raw_score = dot(v_norm, q_norm)`；
//! 2. 通用背景锚点枢纽分：`hub_score = dot(v_norm, anchor_norm)`；
//! 3. 去偏净分：`adj_score = raw_score - hub_alpha * hub_score`；
//! 4. 绝对阈值过滤：同时满足 `raw_score >= min_score` 且 `adj_score >= min_adj`；
//! 5. 相对 Top-1 断崖过滤：设最高去偏分为 `top_adj`，剔除 `adj_score < top_adj - top1_drop` 的长尾噪声。

use std::cmp::Ordering;
use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use crate::codec::{dot_product, try_l2_normalize};
use crate::engine::VectorIndex;
use crate::error::{VectorError, VectorResult};

/// 默认最低原始余弦相似度阈值（对齐 `clip_img.py:DEFAULT_MIN_SCORE`）。
pub const DEFAULT_MIN_SCORE: f32 = 0.405;

/// 默认最低去偏净分阈值（对齐 `clip_img.py:DEFAULT_MIN_ADJ`）。
pub const DEFAULT_MIN_ADJ: f32 = 0.165;

/// 默认 Hubness 锚点扣减系数（对齐 `clip_img.py:DEFAULT_HUB_ALPHA`）。
pub const DEFAULT_HUB_ALPHA: f32 = 0.65;

/// 默认相对 Top-1 断崖最大允许落差（对齐 `clip_img.py:DEFAULT_TOP1_DROP`）。
pub const DEFAULT_TOP1_DROP: f32 = 0.048;

/// 通用中文视觉背景锚点 Prompt 集合（对齐 `clip_img.py:_ANCHOR_PROMPTS`）。
pub const DEFAULT_ANCHOR_PROMPTS: &[&str] = &[
    "一张照片",
    "一张图片",
    "壁纸",
    "风景",
    "电脑截图",
    "插画",
    "日常照片",
    "东西",
];

/// Hubness 去偏与过滤参数配置。
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct HubnessConfig {
    /// 最低原始余弦相似度（默认 `0.405`）。
    pub min_score: f32,
    /// 最低去偏净分（默认 `0.165`）。
    pub min_adj: f32,
    /// 锚点扣减系数 `alpha`（默认 `0.65`）。
    pub hub_alpha: f32,
    /// 相对 Top-1 最大允许落差（默认 `0.048`）。
    pub top1_drop: f32,
}

impl Default for HubnessConfig {
    fn default() -> Self {
        Self {
            min_score: DEFAULT_MIN_SCORE,
            min_adj: DEFAULT_MIN_ADJ,
            hub_alpha: DEFAULT_HUB_ALPHA,
            top1_drop: DEFAULT_TOP1_DROP,
        }
    }
}

/// 单条 Hubness 去偏评分命中结果。
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct DebiasedHit {
    /// 候选向量主键。
    pub key: u64,
    /// 原始余弦相似度。
    pub raw_score: f32,
    /// 与通用背景锚点向量的相似度（越大越偏“万金油壁纸”）。
    pub hub_score: f32,
    /// 去偏后净分（`raw_score - hub_alpha * hub_score`）。
    pub adj_score: f32,
}

/// Hubness 锚点去偏评分器。
#[derive(Debug, Clone)]
pub struct HubnessScorer {
    anchor_norm: Vec<f32>,
    config: HubnessConfig,
}

impl HubnessScorer {
    /// 使用单个已聚合的锚点向量构造评分器（自动 L2 归一化）。
    pub fn new(anchor_vec: &[f32], config: HubnessConfig) -> VectorResult<Self> {
        let anchor_norm = try_l2_normalize(anchor_vec)?;
        Ok(Self {
            anchor_norm,
            config,
        })
    }

    /// 对多个锚点 Prompt 向量求均值并 L2 归一化构造评分器（对齐 `clip_img.py:_get_anchor_vec`）。
    pub fn from_anchor_vectors<V: AsRef<[f32]>>(
        anchors: &[V],
        config: HubnessConfig,
    ) -> VectorResult<Self> {
        if anchors.is_empty() {
            return Err(VectorError::EmptyVector);
        }
        let dim = anchors[0].as_ref().len();
        if dim == 0 {
            return Err(VectorError::ZeroDimension);
        }
        let mut mean = vec![0.0_f64; dim];
        for item in anchors {
            let slice = item.as_ref();
            if slice.len() != dim {
                return Err(VectorError::InvalidDimension {
                    expected: dim,
                    actual: slice.len(),
                });
            }
            let norm_v = try_l2_normalize(slice)?;
            for (acc, &v) in mean.iter_mut().zip(norm_v.iter()) {
                *acc += f64::from(v);
            }
        }
        let denom = anchors.len() as f64;
        let mean_f32: Vec<f32> = mean.into_iter().map(|v| (v / denom) as f32).collect();
        Self::new(&mean_f32, config)
    }

    /// 返回当前生效配置。
    pub fn config(&self) -> HubnessConfig {
        self.config
    }

    /// 返回归一化后的锚点向量。
    pub fn anchor_vector(&self) -> &[f32] {
        &self.anchor_norm
    }

    /// 返回锚点向量维度。
    pub fn dimensions(&self) -> usize {
        self.anchor_norm.len()
    }

    /// 计算单个候选向量的去偏得分。
    pub fn score_candidate(
        &self,
        key: u64,
        raw_score: f32,
        candidate_vec: &[f32],
    ) -> VectorResult<DebiasedHit> {
        if candidate_vec.len() != self.anchor_norm.len() {
            return Err(VectorError::InvalidDimension {
                expected: self.anchor_norm.len(),
                actual: candidate_vec.len(),
            });
        }
        let cand_norm = try_l2_normalize(candidate_vec)?;
        let hub_score = dot_product(&cand_norm, &self.anchor_norm)?;
        let adj_score = raw_score - self.config.hub_alpha * hub_score;
        Ok(DebiasedHit {
            key,
            raw_score,
            hub_score,
            adj_score,
        })
    }

    /// 对候选列表执行去偏排序、绝对双阈值过滤与相对 Top-1 断崖过滤。
    pub fn rerank_and_filter(
        &self,
        mut candidates: Vec<DebiasedHit>,
        limit: usize,
    ) -> Vec<DebiasedHit> {
        if limit == 0 || candidates.is_empty() {
            return Vec::new();
        }

        // 1. 按去偏净分降序（同分按原始分降序、主键升序稳定排序）
        candidates.sort_by(|a, b| {
            b.adj_score
                .partial_cmp(&a.adj_score)
                .unwrap_or(Ordering::Equal)
                .then_with(|| {
                    b.raw_score
                        .partial_cmp(&a.raw_score)
                        .unwrap_or(Ordering::Equal)
                })
                .then_with(|| a.key.cmp(&b.key))
        });

        // 2. 绝对阈值过滤（同时要求原始余弦与去偏净分过线）
        let kept: Vec<DebiasedHit> = candidates
            .into_iter()
            .filter(|h| {
                h.raw_score.is_finite()
                    && h.adj_score.is_finite()
                    && h.raw_score >= self.config.min_score
                    && h.adj_score >= self.config.min_adj
            })
            .collect();

        let Some(top) = kept.first() else {
            return Vec::new();
        };

        // 3. 相对 Top-1 断崖过滤：自动剔除远落后于第一名的长尾噪声
        let min_rel = top.adj_score - self.config.top1_drop;
        kept.into_iter()
            .filter(|h| h.adj_score >= min_rel)
            .take(limit)
            .collect()
    }

    /// 对内存中的向量切片执行全量精确 Hubness 去偏检索与过滤。
    pub fn search_vectors<V: AsRef<[f32]>>(
        &self,
        query: &[f32],
        items: &[(u64, V)],
        k: usize,
    ) -> VectorResult<Vec<DebiasedHit>> {
        if query.len() != self.anchor_norm.len() {
            return Err(VectorError::InvalidDimension {
                expected: self.anchor_norm.len(),
                actual: query.len(),
            });
        }
        if k == 0 || items.is_empty() {
            return Ok(Vec::new());
        }
        let q_norm = try_l2_normalize(query)?;
        let mut hits = Vec::with_capacity(items.len());
        for (key, vec_ref) in items {
            let v_slice = vec_ref.as_ref();
            if v_slice.len() != self.anchor_norm.len() {
                return Err(VectorError::InvalidDimension {
                    expected: self.anchor_norm.len(),
                    actual: v_slice.len(),
                });
            }
            let v_norm = try_l2_normalize(v_slice)?;
            let raw_score = dot_product(&v_norm, &q_norm)?;
            let hub_score = dot_product(&v_norm, &self.anchor_norm)?;
            let adj_score = raw_score - self.config.hub_alpha * hub_score;
            hits.push(DebiasedHit {
                key: *key,
                raw_score,
                hub_score,
                adj_score,
            });
        }
        Ok(self.rerank_and_filter(hits, k))
    }

    /// 结合 `VectorIndex` 执行 Hubness 去偏检索：
    /// 采用双路过采样召回（原始方向 `q` + 去偏方向 `q - alpha * anchor` 合并去重），
    /// 避免“万金油枢纽图”在初召阶段挤出真正相关的正样本，再按精确向量计算 `raw_score` / `adj_score` 并过滤。
    pub fn search_index(
        &self,
        index: &VectorIndex,
        query: &[f32],
        k: usize,
    ) -> VectorResult<Vec<DebiasedHit>> {
        if query.len() != self.anchor_norm.len() {
            return Err(VectorError::InvalidDimension {
                expected: self.anchor_norm.len(),
                actual: query.len(),
            });
        }
        if index.dimensions() != self.anchor_norm.len() {
            return Err(VectorError::InvalidDimension {
                expected: self.anchor_norm.len(),
                actual: index.dimensions(),
            });
        }
        if k == 0 || index.is_empty() {
            return Ok(Vec::new());
        }

        let q_norm = try_l2_normalize(query)?;
        let oversample = (k.saturating_mul(3)).max(24).min(index.len());

        // 路 1：原始余弦 Top 召回
        let mut candidate_keys: HashSet<u64> = HashSet::with_capacity(oversample * 2);
        for hit in index.search(&q_norm, oversample)? {
            candidate_keys.insert(hit.key);
        }

        // 路 2：去偏方向 `q - alpha * anchor` 补召回（确保被枢纽图压制的正样本不漏召）
        let debiased_dir: Vec<f32> = q_norm
            .iter()
            .zip(self.anchor_norm.iter())
            .map(|(&q, &a)| q - self.config.hub_alpha * a)
            .collect();
        if let Ok(debiased_norm) = try_l2_normalize(&debiased_dir) {
            for hit in index.search(&debiased_norm, oversample)? {
                candidate_keys.insert(hit.key);
            }
        }

        let mut scored = Vec::with_capacity(candidate_keys.len());
        for key in candidate_keys {
            let Some(vec) = index.get(key)? else {
                continue;
            };
            let v_norm = try_l2_normalize(&vec)?;
            let raw_score = dot_product(&v_norm, &q_norm)?;
            let hub_score = dot_product(&v_norm, &self.anchor_norm)?;
            let adj_score = raw_score - self.config.hub_alpha * hub_score;
            scored.push(DebiasedHit {
                key,
                raw_score,
                hub_score,
                adj_score,
            });
        }

        Ok(self.rerank_and_filter(scored, k))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vec4(a: f32, b: f32, c: f32, d: f32) -> Vec<f32> {
        try_l2_normalize(&[a, b, c, d]).unwrap()
    }

    #[test]
    fn default_constants_match_python_clip_img() {
        let cfg = HubnessConfig::default();
        assert!((cfg.min_score - 0.405).abs() < 1e-6);
        assert!((cfg.min_adj - 0.165).abs() < 1e-6);
        assert!((cfg.hub_alpha - 0.65).abs() < 1e-6);
        assert!((cfg.top1_drop - 0.048).abs() < 1e-6);
        assert_eq!(DEFAULT_ANCHOR_PROMPTS.len(), 8);
    }

    #[test]
    fn debiasing_suppresses_generic_wallpaper_hub_and_keeps_true_positive() {
        // 坐标系构造：
        // e0 = 通用背景锚点方向（"壁纸/风景"）
        // e1 = 查询专属语义方向（"窗台上的橘猫"）
        // e2 = 无关方向
        let anchor = vec4(1.0, 0.0, 0.0, 0.0);
        // 查询与背景略有关联，但主语义在 e1
        let query = vec4(0.35, 0.9367, 0.0, 0.0);

        let scorer = HubnessScorer::new(&anchor, HubnessConfig::default()).unwrap();

        // 候选 1（万金油壁纸）：极高 hub_score ≈ 0.95，靠背景分量混到 raw ≈ 0.56，但 adj ≈ 0.56 - 0.65*0.95 = -0.05 < 0.165
        let hub_wallpaper = vec4(0.95, 0.25, 0.18, 0.0);
        // 候选 2（真正橘猫图）：低 hub_score ≈ 0.15，高语义匹配 raw ≈ 0.55，adj ≈ 0.55 - 0.65*0.15 = 0.45 >> 0.165
        let true_cat = vec4(0.15, 0.55, 0.82, 0.0);
        // 候选 3（低分无关图）：raw < 0.405
        let irrelevant = vec4(0.05, 0.10, 0.99, 0.0);

        let hits = scorer
            .search_vectors(
                &query,
                &[(1, &hub_wallpaper), (2, &true_cat), (3, &irrelevant)],
                10,
            )
            .unwrap();

        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].key, 2);
        assert!(hits[0].raw_score >= DEFAULT_MIN_SCORE);
        assert!(hits[0].adj_score >= DEFAULT_MIN_ADJ);
    }

    #[test]
    fn top1_drop_cliff_prunes_weak_tail_noise() {
        let anchor = vec4(1.0, 0.0, 0.0, 0.0);
        let scorer = HubnessScorer::new(&anchor, HubnessConfig::default()).unwrap();

        let candidates = vec![
            // Top1: adj = 0.250
            DebiasedHit {
                key: 101,
                raw_score: 0.500,
                hub_score: 0.3846,
                adj_score: 0.250,
            },
            // 第二名：落差 0.030 <= 0.048，应保留
            DebiasedHit {
                key: 102,
                raw_score: 0.470,
                hub_score: 0.3846,
                adj_score: 0.220,
            },
            // 第三名：虽过绝对阈值 (0.190 >= 0.165)，但距 Top1 落差 0.060 > 0.048，应被断崖剪枝
            DebiasedHit {
                key: 103,
                raw_score: 0.440,
                hub_score: 0.3846,
                adj_score: 0.190,
            },
            // 第四名：raw_score 0.400 < 0.405，绝对阈值淘汰
            DebiasedHit {
                key: 104,
                raw_score: 0.400,
                hub_score: 0.2000,
                adj_score: 0.270,
            },
        ];

        let filtered = scorer.rerank_and_filter(candidates, 10);
        let keys: Vec<u64> = filtered.iter().map(|h| h.key).collect();
        assert_eq!(keys, vec![101, 102]);
    }

    #[test]
    fn search_index_with_multi_anchor_average_recovers_positive_under_hubs() {
        let anchors = vec![vec4(0.98, 0.10, 0.10, 0.0), vec4(0.98, -0.10, -0.10, 0.0)];
        let scorer = HubnessScorer::from_anchor_vectors(&anchors, HubnessConfig::default()).unwrap();
        let query = vec4(0.35, 0.9367, 0.0, 0.0);

        let idx = VectorIndex::new(4).unwrap();
        // 塞入 30 张高 raw 的万金油壁纸枢纽图，验证双路召回依然不会漏掉正样本
        for key in 1..=30_u64 {
            let jitter = (key as f32) * 0.001;
            idx.add(key, &vec4(0.94, 0.28 + jitter, 0.15, 0.0)).unwrap();
        }
        // 正样本
        idx.add(999, &vec4(0.10, 0.60, 0.79, 0.0)).unwrap();

        let hits = scorer.search_index(&idx, &query, 5).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].key, 999);
        assert!(hits[0].adj_score > 0.40);
    }
}
