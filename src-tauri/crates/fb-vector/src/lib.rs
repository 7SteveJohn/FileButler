//! FileButler v2.0.0 USearch HNSW + SIMD 向量检索引擎（`fb-vector`）。
//!
//! 模块划分：
//! - [`error`]：统一错误定义 [`VectorError`] 与 [`VectorResult`]
//! - [`codec`]：兼容 `knowledge.db` 的 `float16`（`F16\0` 魔数头与裸小端）/`float32` BLOB 编解码及 L2 归一化工具
//! - [`engine`]：基于 USearch SIMD 的自适应向量索引 [`VectorIndex`]（`< 20_000` 全量精确检索，`>= 20_000` 自动 HNSW `f16`）
//! - [`store`]：双槽版本文件无锁切换 [`DualSlotVectorStore`]（延迟清理旧版 `mmap`，规避 Windows 共享锁冲突）
//! - [`hubness`]：对齐 `clip_img.py` 的 Hubness 锚点去偏评分与 Top-1 断崖过滤 [`HubnessScorer`]

pub mod codec;
pub mod engine;
pub mod error;
pub mod hubness;
pub mod store;

pub use codec::{
    cosine_similarity, decode_f16_raw, decode_f32_blob, decode_vec_blob, decode_vec_blob_with_dim,
    detect_blob_format, dot_product, encode_f16_blob, encode_f16_raw, encode_f32_blob,
    l2_norm, l2_normalize, l2_normalize_in_place, try_l2_normalize, validate_finite_vector,
    BlobFormat, NORM_EPSILON, VEC_F16_MAGIC,
};
pub use engine::{
    SearchHit, SearchMode, VectorIndex, VectorIndexConfig, VectorQuantization,
    DEFAULT_CONNECTIVITY, DEFAULT_EXPANSION_ADD, DEFAULT_EXPANSION_SEARCH,
    DEFAULT_INITIAL_CAPACITY, EXACT_SEARCH_THRESHOLD,
};
pub use error::{VectorError, VectorResult};
pub use hubness::{
    DebiasedHit, HubnessConfig, HubnessScorer, DEFAULT_ANCHOR_PROMPTS, DEFAULT_HUB_ALPHA,
    DEFAULT_MIN_ADJ, DEFAULT_MIN_SCORE, DEFAULT_TOP1_DROP,
};
pub use store::{DualSlotVectorStore, PublishedVersion};

/// 返回当前向量引擎版本标识。
pub fn version_tag() -> &'static str {
    "fb-vector-v2"
}
