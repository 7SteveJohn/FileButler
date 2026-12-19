//! 自然语言搜索解析结果、过滤器与文件元数据契约模型。

use serde::{Deserialize, Serialize};

/// 前端「理解胶囊」的值（文本或字节大小整数，与 Python 契约 JSON 100% 对齐）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum ChipValue {
    Text(String),
    Size(u64),
}

/// 前端可交互「理解胶囊」（点击关闭时通过 `disabled_chips` 传入 `key`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct QueryChip {
    pub key: String,
    #[serde(rename = "type")]
    pub chip_type: String,
    pub label: String,
    pub value: ChipValue,
}

/// 解析出的结构化过滤条件。
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct QueryFilters {
    pub exts: Option<Vec<String>>,
    pub min_size: Option<u64>,
    pub max_size: Option<u64>,
    pub mtime_from: Option<f64>,
    pub mtime_to: Option<f64>,
    pub days: Option<u32>,
    pub path_sub: Option<String>,
    pub category: Option<String>,
}

/// 自然语言 + 极客语法解析完整输出。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ParsedQuery {
    pub raw: String,
    pub text: String,
    pub filters: QueryFilters,
    pub chips: Vec<QueryChip>,
    pub natural_hit: bool,
}

impl ParsedQuery {
    /// 序列化为与前端/Python 契约一致的 JSON Value。
    pub fn to_json_value(&self) -> serde_json::Result<serde_json::Value> {
        serde_json::to_value(self)
    }
}

/// 用于 [`crate::matches_filters`] 的轻量借用文件元数据视图。
#[derive(Debug, Clone, Copy, Default)]
pub struct FileMeta<'a> {
    pub path: &'a str,
    pub ext: &'a str,
    pub category: &'a str,
    pub size: Option<u64>,
    pub mtime: f64,
    pub photo_time: f64,
}
