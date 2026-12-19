//! `fb-vector` 统一错误定义。

use thiserror::Error;

/// FileButler v2.0.0 向量引擎错误类型。
#[derive(Debug, Error)]
pub enum VectorError {
    /// 向量维度必须大于 0。
    #[error("向量维度必须大于 0")]
    ZeroDimension,

    /// 输入向量或 BLOB 维度与索引维度不匹配。
    #[error("向量维度不匹配：期望 {expected}，实际 {actual}")]
    InvalidDimension { expected: usize, actual: usize },

    /// 向量为空。
    #[error("向量不能为空")]
    EmptyVector,

    /// 向量包含 NaN 或无穷大等非有限浮点数。
    #[error("向量包含非有限浮点数（NaN/Inf）")]
    NonFiniteVector,

    /// 零向量无法做余弦归一化。
    #[error("零向量无法进行 L2 归一化")]
    ZeroNormVector,

    /// 向量 BLOB 编码格式无效或长度损坏。
    #[error("无效的向量 BLOB：{0}")]
    InvalidBlob(String),

    /// 对只读 mmap 视图执行了写操作。
    #[error("只读 mmap 向量索引不支持写入或删除操作")]
    ReadOnly,

    /// 无效的向量空间标识（防止路径穿越或非法文件名）。
    #[error("无效的向量空间标识：{0}")]
    InvalidSpaceHash(String),

    /// 目标路径无法转换为有效 UTF-8 字符串供 USearch 打开。
    #[error("索引文件路径包含无效 UTF-8 字符：{0}")]
    InvalidPath(String),

    /// 尚未发布任何活跃版本索引。
    #[error("向量空间 {0} 尚无活跃索引")]
    NoActiveIndex(String),

    /// USearch 底层引擎返回错误。
    #[error("USearch 引擎错误：{0}")]
    Engine(String),

    /// 文件系统 I/O 错误。
    #[error("I/O 错误：{0}")]
    Io(#[from] std::io::Error),

    /// JSON 序列化/反序列化错误。
    #[error("JSON 错误：{0}")]
    Json(#[from] serde_json::Error),

    /// 其他上下文错误（桥接 `anyhow::Error`）。
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

pub type VectorResult<T> = std::result::Result<T, VectorError>;
