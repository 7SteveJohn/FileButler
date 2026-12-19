//! 紧凑列式内存文件索引（SoA）、毫秒级目录树与 `catalog_mem.bin` 二进制快照。
//!
//! 内存与性能设计：
//! 1. **`dir_pool` 前缀去重与祖先链统计**：每个目录及其祖先仅存一份，增删改时沿父链
//!    O(depth) 同步 `recursive_files` / `recursive_size`，使任意目录递归计数、`dir_tree`
//!    与 `dir_tree_children` 懒加载均 `< 1ms`；
//! 2. **连续字节池 Arena**：`name_arena` 存原始 UTF-8 文件名；`pinyin_arena` 以
//!    `"{full}\0{initials}"` 紧凑存储汉字拼音，**纯 ASCII 文件名完全跳过（span=0）**；
//! 3. **列式数组（SoA）**：`dir_id`、`name_span`、`pinyin_span`、`ext_id`、`cat_id`、
//!    `size`、`mtime`、`photo_time`、`flags`；
//! 4. **零分配开放定址路径表**：`slot_table: Vec<u32>` 直接对 `(dir_id, name_ci)` 做
//!    FNV-1a 64-bit 哈希，避免百万级 `String` 堆分配，冷载重建仅数毫秒；
//! 5. **`catalog_mem.bin` 快照**：`MEM_SNAPSHOT_MAGIC` + 格式版本号 + `data_version` +
//!    `payload_len` + `crc32fast` 校验和 + 原子落盘，损坏时返回明确错误供调用方回退重算。

use std::cmp::Ordering;
use std::collections::{HashMap, VecDeque};
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use crc32fast::Hasher as Crc32Hasher;
use fb_nlquery::{parse_natural_query, to_pinyin, QueryChip};
use serde::{Deserialize, Serialize};
use windows::core::PCWSTR;
use windows::Win32::Storage::FileSystem::{
    MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
};

use crate::error::{CatalogError, CatalogResult};
use crate::rules::{
    dir_leaf_name_lower, extract_ext_lower, is_image_ext, normalize_path_for_prefix,
    normalize_str_for_prefix, path_matches_prefix, DEFAULT_DOC_EXTS, IMAGE_EXTS,
};
use crate::MEM_SNAPSHOT_MAGIC;

/// `catalog_mem.bin` 二进制格式版本号。
pub const MEM_SNAPSHOT_VERSION: u32 = 1;

/// 固定 Header 字节数：`magic(8) + format_version(4) + data_version(8) + payload_len(8)`。
const SNAPSHOT_HEADER_LEN: usize = 28;
/// 固定 Trailer 字节数：`crc32(4)`。
const SNAPSHOT_TRAILER_LEN: usize = 4;

/// 默认目录树首屏深度与每层截断数。
pub const DEFAULT_DIR_TREE_MAX_DEPTH: usize = 3;
pub const DEFAULT_DIR_TREE_TOP_PER_LEVEL: usize = 60;
/// `dir_tree_children` 懒加载每层最多保留直接子目录数（与 `backend/api.py` 一致）。
const LAZY_CHILDREN_LIMIT: usize = 150;

/// 列式 `flags` 位标志。
pub const FLAG_ALIVE: u8 = 1 << 0;
pub const FLAG_ASCII_ONLY: u8 = 1 << 1;
pub const FLAG_ALL_LOWER: u8 = 1 << 2;
pub const FLAG_NON_ASCII_UPPER: u8 = 1 << 3;
pub const FLAG_IS_IMAGE: u8 = 1 << 4;

/// 开放定址哈希表槽位标记。
const SLOT_EMPTY: u32 = 0;
const SLOT_TOMBSTONE: u32 = u32::MAX;

/// Arena 连续 UTF-8 字节区间。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct TextSpan {
    pub offset: u32,
    pub len: u32,
}

impl TextSpan {
    pub const EMPTY: Self = Self { offset: 0, len: 0 };

    #[inline]
    pub const fn is_empty(self) -> bool {
        self.len == 0
    }
}

/// 目录池节点（含祖先父子关系与 O(1) 递归文件统计）。
#[derive(Debug, Clone)]
struct DirNode {
    path: String,
    path_lc: String,
    name: String,
    parent_name_lc: String,
    parent_id: Option<u32>,
    children: Vec<u32>,
    direct_files: u32,
    direct_size: u64,
    recursive_files: u32,
    recursive_size: u64,
}

/// 写入 `MemIndex` 的文件记录。
#[derive(Debug, Clone)]
pub struct FileRecord {
    pub path: String,
    pub name: String,
    pub ext: String,
    pub category: String,
    pub size: u64,
    pub mtime: f64,
    pub photo_time: f64,
    /// 可选预计算全拼；留 `None` 时自动按需调用 `fb_nlquery::to_pinyin`（纯 ASCII 跳过）。
    pub pinyin: Option<String>,
    /// 可选预计算拼音首字母。
    pub pinyin_ini: Option<String>,
}

impl FileRecord {
    pub fn new(
        path: impl Into<String>,
        ext: impl Into<String>,
        category: impl Into<String>,
        size: u64,
        mtime: f64,
    ) -> Self {
        let path = path.into();
        let (_, base) = split_dir_and_name(&path);
        let name = base.to_string();
        let ext_s = ext.into();
        let ext_final = if ext_s.is_empty() {
            extract_ext_lower(&name)
        } else {
            ext_s.trim_start_matches('.').to_ascii_lowercase()
        };
        Self {
            path,
            name,
            ext: ext_final,
            category: category.into(),
            size,
            mtime,
            photo_time: 0.0,
            pinyin: None,
            pinyin_ini: None,
        }
    }
}

/// 检索返回的单条文件项（JSON 字段与 `backend/memindex.py` 兼容）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FileSearchItem {
    pub path: String,
    pub name: String,
    pub ext: String,
    pub category: String,
    pub size: u64,
    pub mtime: f64,
    pub photo_time: f64,
    pub tags: Option<String>,
}

/// 检索/浏览响应结构。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchResponse {
    pub total: usize,
    pub items: Vec<FileSearchItem>,
    pub total_capped: bool,
    pub parsed_chips: Vec<QueryChip>,
    pub parsed_text: String,
}

/// 排序字段。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SortBy {
    #[default]
    Mtime,
    Name,
    Size,
    Ext,
    Relevance,
}

impl SortBy {
    pub fn parse(s: &str) -> Self {
        match s.to_ascii_lowercase().as_str() {
            "name" => Self::Name,
            "size" => Self::Size,
            "ext" => Self::Ext,
            "relevance" => Self::Relevance,
            _ => Self::Mtime,
        }
    }
}

/// 排序方向。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SortOrder {
    #[default]
    Desc,
    Asc,
}

impl SortOrder {
    pub fn parse(s: &str) -> Self {
        if s.eq_ignore_ascii_case("asc") {
            Self::Asc
        } else {
            Self::Desc
        }
    }
}

/// `browse_files` 参数集合（与 `backend/api.py::browse_files` 对齐）。
#[derive(Debug, Clone)]
pub struct BrowseParams {
    pub query: Option<String>,
    pub category: Option<String>,
    pub ext: Option<String>,
    pub min_size: Option<u64>,
    pub is_image: bool,
    pub mtime_from: Option<f64>,
    pub mtime_to: Option<f64>,
    pub disabled_chips: Vec<String>,
    pub tag_paths: Option<Vec<String>>,
    pub sort_by: SortBy,
    pub sort_order: SortOrder,
    pub offset: usize,
    pub limit: usize,
    pub now: Option<f64>,
}

impl Default for BrowseParams {
    fn default() -> Self {
        Self {
            query: None,
            category: None,
            ext: None,
            min_size: None,
            is_image: false,
            mtime_from: None,
            mtime_to: None,
            disabled_chips: Vec::new(),
            tag_paths: None,
            sort_by: SortBy::Mtime,
            sort_order: SortOrder::Desc,
            offset: 0,
            limit: 200,
            now: None,
        }
    }
}

/// 目录树节点（JSON 字段与 `backend/api.py::dir_tree` 完全兼容）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DirTreeNode {
    pub name: String,
    pub path: String,
    pub files: u32,
    pub size: u64,
    pub children: Vec<DirTreeNode>,
    pub has_children: bool,
}

/// `MemIndex` 运行时统计信息。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MemIndexStats {
    pub count: usize,
    pub dead_count: usize,
    pub dirs: usize,
    pub name_arena_bytes: usize,
    pub pinyin_arena_bytes: usize,
    pub data_version: u64,
    pub estimated_mb: f64,
}

/// 紧凑列式内存文件索引（SoA）。
pub struct MemIndex {
    data_version: u64,

    dir_pool: Vec<DirNode>,
    dir_to_id: HashMap<String, u32>,
    top_dir_ids: Vec<u32>,

    ext_pool: Vec<String>,
    ext_to_id: HashMap<String, u32>,

    cat_pool: Vec<String>,
    cat_to_id: HashMap<String, u16>,

    name_arena: Vec<u8>,
    pinyin_arena: Vec<u8>,

    // 列式数组（SoA）
    dir_id: Vec<u32>,
    name_span: Vec<TextSpan>,
    pinyin_span: Vec<TextSpan>,
    ext_id: Vec<u32>,
    cat_id: Vec<u16>,
    size: Vec<u64>,
    mtime: Vec<f64>,
    photo_time: Vec<f64>,
    flags: Vec<u8>,

    // 零分配开放定址路径查重表：(dir_id, name_ci) -> slot + 1
    slot_table: Vec<u32>,
    table_used: usize,
    live_count: usize,
    dead_count: usize,
}

impl Default for MemIndex {
    fn default() -> Self {
        Self::new()
    }
}

impl MemIndex {
    /// 创建空内存索引。
    pub fn new() -> Self {
        Self::with_capacity(0)
    }

    /// 预分配列式容量的空内存索引。
    pub fn with_capacity(rows: usize) -> Self {
        let mut ext_to_id = HashMap::new();
        ext_to_id.insert(String::new(), 0);
        let mut cat_to_id = HashMap::new();
        cat_to_id.insert(String::new(), 0);

        let table_cap = if rows > 0 {
            ((rows * 2).max(16)).next_power_of_two()
        } else {
            0
        };

        Self {
            data_version: 0,
            dir_pool: Vec::new(),
            dir_to_id: HashMap::new(),
            top_dir_ids: Vec::new(),
            ext_pool: vec![String::new()],
            ext_to_id,
            cat_pool: vec![String::new()],
            cat_to_id,
            name_arena: Vec::with_capacity(rows.saturating_mul(24)),
            pinyin_arena: Vec::with_capacity(rows.saturating_mul(8)),
            dir_id: Vec::with_capacity(rows),
            name_span: Vec::with_capacity(rows),
            pinyin_span: Vec::with_capacity(rows),
            ext_id: Vec::with_capacity(rows),
            cat_id: Vec::with_capacity(rows),
            size: Vec::with_capacity(rows),
            mtime: Vec::with_capacity(rows),
            photo_time: Vec::with_capacity(rows),
            flags: Vec::with_capacity(rows),
            slot_table: vec![SLOT_EMPTY; table_cap],
            table_used: 0,
            live_count: 0,
            dead_count: 0,
        }
    }

    /// 当前存活文件数。
    pub fn len(&self) -> usize {
        self.live_count
    }

    /// 是否为空。
    pub fn is_empty(&self) -> bool {
        self.live_count == 0
    }

    /// 当前目录池节点总数（含祖先节点）。
    pub fn dir_count(&self) -> usize {
        self.dir_pool.len()
    }

    /// `pinyin_arena` 占用字节数（纯 ASCII 文件不占用任何字节）。
    pub fn pinyin_arena_len(&self) -> usize {
        self.pinyin_arena.len()
    }

    /// `name_arena` 占用字节数。
    pub fn name_arena_len(&self) -> usize {
        self.name_arena.len()
    }

    /// 数据版本号（用于与 `catalog.db` 的 `catalog_data_version` 对齐）。
    pub fn data_version(&self) -> u64 {
        self.data_version
    }

    /// 设置数据版本号。
    pub fn set_data_version(&mut self, version: u64) {
        self.data_version = version;
    }

    /// 运行时统计信息。
    pub fn stats(&self) -> MemIndexStats {
        let col_bytes = self.dir_id.len() * std::mem::size_of::<u32>()
            + self.name_span.len() * std::mem::size_of::<TextSpan>()
            + self.pinyin_span.len() * std::mem::size_of::<TextSpan>()
            + self.ext_id.len() * std::mem::size_of::<u32>()
            + self.cat_id.len() * std::mem::size_of::<u16>()
            + self.size.len() * std::mem::size_of::<u64>()
            + self.mtime.len() * std::mem::size_of::<f64>()
            + self.photo_time.len() * std::mem::size_of::<f64>()
            + self.flags.len()
            + self.slot_table.len() * std::mem::size_of::<u32>()
            + self.name_arena.len()
            + self.pinyin_arena.len()
            + self.dir_pool.len() * 128;
        MemIndexStats {
            count: self.live_count,
            dead_count: self.dead_count,
            dirs: self.dir_pool.len(),
            name_arena_bytes: self.name_arena.len(),
            pinyin_arena_bytes: self.pinyin_arena.len(),
            data_version: self.data_version,
            estimated_mb: (col_bytes as f64 / (1024.0 * 1024.0) * 100.0).round() / 100.0,
        }
    }

    /// 序列化统计信息为 JSON Value。
    pub fn stats_json(&self) -> serde_json::Result<serde_json::Value> {
        serde_json::to_value(self.stats())
    }

    // ---------- 内部 Arena 与池操作 ----------

    #[inline]
    fn name_str(&self, idx: usize) -> &str {
        let sp = self.name_span[idx];
        let start = sp.offset as usize;
        let end = start + sp.len as usize;
        std::str::from_utf8(&self.name_arena[start..end]).unwrap_or("")
    }

    /// 返回 `(full_pinyin, initials)`；纯 ASCII 文件返回 `("", "")`。
    #[inline]
    fn pinyin_pair(&self, idx: usize) -> (&str, &str) {
        let sp = self.pinyin_span[idx];
        if sp.len == 0 {
            return ("", "");
        }
        let start = sp.offset as usize;
        let end = start + sp.len as usize;
        let slice = &self.pinyin_arena[start..end];
        if let Some(sep) = slice.iter().position(|&b| b == 0) {
            let full = std::str::from_utf8(&slice[..sep]).unwrap_or("");
            let ini = std::str::from_utf8(&slice[sep + 1..]).unwrap_or("");
            (full, ini)
        } else {
            let full = std::str::from_utf8(slice).unwrap_or("");
            (full, "")
        }
    }

    fn append_name(&mut self, name: &str) -> TextSpan {
        if name.is_empty() {
            return TextSpan::EMPTY;
        }
        let offset = self.name_arena.len() as u32;
        self.name_arena.extend_from_slice(name.as_bytes());
        TextSpan {
            offset,
            len: name.len() as u32,
        }
    }

    fn append_pinyin(&mut self, full: &str, ini: &str) -> TextSpan {
        if full.is_empty() && ini.is_empty() {
            return TextSpan::EMPTY;
        }
        let offset = self.pinyin_arena.len() as u32;
        self.pinyin_arena.extend_from_slice(full.as_bytes());
        self.pinyin_arena.push(0);
        self.pinyin_arena.extend_from_slice(ini.as_bytes());
        TextSpan {
            offset,
            len: (full.len() + 1 + ini.len()) as u32,
        }
    }

    fn intern_ext(&mut self, ext: &str) -> u32 {
        let clean = ext.trim_start_matches('.');
        if clean.is_empty() {
            return 0;
        }
        let key = clean.to_ascii_lowercase();
        if let Some(&id) = self.ext_to_id.get(&key) {
            return id;
        }
        let id = self.ext_pool.len() as u32;
        self.ext_pool.push(key.clone());
        self.ext_to_id.insert(key, id);
        id
    }

    fn intern_cat(&mut self, cat: &str) -> u16 {
        if cat.is_empty() {
            return 0;
        }
        if let Some(&id) = self.cat_to_id.get(cat) {
            return id;
        }
        let id = u16::try_from(self.cat_pool.len()).unwrap_or(0);
        if id == 0 {
            return 0;
        }
        self.cat_pool.push(cat.to_string());
        self.cat_to_id.insert(cat.to_string(), id);
        id
    }

    /// 驻留目录及其全部祖先节点，维护 `parent_id` 与 `children`。
    fn intern_dir_chain(&mut self, raw_dir: &str) -> u32 {
        let clean = clean_dir_preserve_case(raw_dir);
        let key_lc = clean.to_lowercase();
        if let Some(&id) = self.dir_to_id.get(&key_lc) {
            return id;
        }

        let segments = split_dir_chain(&clean);
        let mut parent_id: Option<u32> = None;
        let mut last_id = 0_u32;

        for (seg_full, seg_name) in segments {
            let seg_lc = seg_full.to_lowercase();
            if let Some(&existing) = self.dir_to_id.get(&seg_lc) {
                parent_id = Some(existing);
                last_id = existing;
                continue;
            }
            let new_id = self.dir_pool.len() as u32;
            let parent_name_lc = dir_leaf_name_lower(&seg_full);
            self.dir_pool.push(DirNode {
                path: seg_full,
                path_lc: seg_lc.clone(),
                name: seg_name,
                parent_name_lc,
                parent_id,
                children: Vec::new(),
                direct_files: 0,
                direct_size: 0,
                recursive_files: 0,
                recursive_size: 0,
            });
            self.dir_to_id.insert(seg_lc, new_id);
            if let Some(pid) = parent_id {
                self.dir_pool[pid as usize].children.push(new_id);
            } else {
                self.top_dir_ids.push(new_id);
            }
            parent_id = Some(new_id);
            last_id = new_id;
        }

        last_id
    }

    fn adjust_dir_ancestors(&mut self, dir_id: u32, file_delta: i64, size_delta: i128) {
        if let Some(node) = self.dir_pool.get_mut(dir_id as usize) {
            node.direct_files = apply_delta_u32(node.direct_files, file_delta);
            node.direct_size = apply_delta_u64(node.direct_size, size_delta);
        }
        let mut cur = Some(dir_id);
        while let Some(id) = cur {
            let Some(node) = self.dir_pool.get_mut(id as usize) else {
                break;
            };
            node.recursive_files = apply_delta_u32(node.recursive_files, file_delta);
            node.recursive_size = apply_delta_u64(node.recursive_size, size_delta);
            cur = node.parent_id;
        }
    }

    fn full_path(&self, idx: usize) -> String {
        let dir = &self.dir_pool[self.dir_id[idx] as usize].path;
        let name = self.name_str(idx);
        if dir.is_empty() {
            name.to_string()
        } else if dir.ends_with('\\') || dir.ends_with('/') {
            format!("{dir}{name}")
        } else {
            format!("{dir}\\{name}")
        }
    }

    // ---------- 零分配开放定址路径表 ----------

    fn ensure_table_capacity(&mut self, extra: usize) {
        let needed_live = self.live_count + extra;
        let cur_cap = self.slot_table.len();
        if cur_cap > 0 && (self.table_used + extra) * 10 < cur_cap * 6 {
            return;
        }
        let target_cap = ((needed_live.max(8)) * 2).next_power_of_two();
        let new_cap = if cur_cap >= target_cap && self.live_count * 10 < cur_cap * 5 {
            // 仅墓碑过多，原地同容量清理
            cur_cap
        } else {
            target_cap.max(16)
        };
        self.rebuild_slot_table(new_cap);
    }

    fn rebuild_slot_table(&mut self, cap: usize) {
        let actual_cap = cap.max(16).next_power_of_two();
        let mut table = vec![SLOT_EMPTY; actual_cap];
        let mask = actual_cap - 1;
        let mut used = 0usize;

        for idx in 0..self.flags.len() {
            if (self.flags[idx] & FLAG_ALIVE) == 0 {
                continue;
            }
            let did = self.dir_id[idx];
            let sp = self.name_span[idx];
            let name = std::str::from_utf8(
                &self.name_arena[sp.offset as usize..(sp.offset + sp.len) as usize],
            )
            .unwrap_or("");
            let hash = hash_dir_name_ci(did, name, self.flags[idx]);
            let mut pos = (hash as usize) & mask;
            while table[pos] != SLOT_EMPTY {
                pos = (pos + 1) & mask;
            }
            table[pos] = (idx as u32) + 1;
            used += 1;
        }

        self.slot_table = table;
        self.table_used = used;
    }

    fn lookup_slot(&self, dir_id: u32, name: &str, name_flags: u8) -> Option<usize> {
        let cap = self.slot_table.len();
        if cap == 0 {
            return None;
        }
        let mask = cap - 1;
        let hash = hash_dir_name_ci(dir_id, name, name_flags);
        let mut pos = (hash as usize) & mask;
        loop {
            let entry = self.slot_table[pos];
            if entry == SLOT_EMPTY {
                return None;
            }
            if entry != SLOT_TOMBSTONE {
                let idx = (entry - 1) as usize;
                if self.dir_id[idx] == dir_id
                    && (self.flags[idx] & FLAG_ALIVE) != 0
                    && eq_name_ci(self.name_str(idx), self.flags[idx], name, name_flags)
                {
                    return Some(idx);
                }
            }
            pos = (pos + 1) & mask;
        }
    }

    fn insert_slot(&mut self, dir_id: u32, name: &str, name_flags: u8, idx: usize) {
        self.ensure_table_capacity(1);
        let mask = self.slot_table.len() - 1;
        let hash = hash_dir_name_ci(dir_id, name, name_flags);
        let mut pos = (hash as usize) & mask;
        let mut first_tombstone: Option<usize> = None;
        loop {
            let entry = self.slot_table[pos];
            if entry == SLOT_EMPTY {
                let target = first_tombstone.unwrap_or(pos);
                if first_tombstone.is_none() {
                    self.table_used += 1;
                }
                self.slot_table[target] = (idx as u32) + 1;
                return;
            }
            if entry == SLOT_TOMBSTONE && first_tombstone.is_none() {
                first_tombstone = Some(pos);
            }
            pos = (pos + 1) & mask;
        }
    }

    fn remove_slot(&mut self, dir_id: u32, name: &str, name_flags: u8) -> Option<usize> {
        let cap = self.slot_table.len();
        if cap == 0 {
            return None;
        }
        let mask = cap - 1;
        let hash = hash_dir_name_ci(dir_id, name, name_flags);
        let mut pos = (hash as usize) & mask;
        loop {
            let entry = self.slot_table[pos];
            if entry == SLOT_EMPTY {
                return None;
            }
            if entry != SLOT_TOMBSTONE {
                let idx = (entry - 1) as usize;
                if self.dir_id[idx] == dir_id
                    && (self.flags[idx] & FLAG_ALIVE) != 0
                    && eq_name_ci(self.name_str(idx), self.flags[idx], name, name_flags)
                {
                    self.slot_table[pos] = SLOT_TOMBSTONE;
                    return Some(idx);
                }
            }
            pos = (pos + 1) & mask;
        }
    }

    // ---------- 增量更新 ----------

    /// 插入或更新单条文件记录（O(1) 路径查重 + O(depth) 祖先目录计数维护）。
    pub fn upsert(&mut self, rec: FileRecord) {
        if rec.path.is_empty() {
            return;
        }
        let (raw_dir, base) = split_dir_and_name(&rec.path);
        let name = if rec.name.is_empty() {
            base.to_string()
        } else {
            rec.name
        };
        let ext = if rec.ext.is_empty() {
            extract_ext_lower(&name)
        } else {
            rec.ext.trim_start_matches('.').to_ascii_lowercase()
        };

        let did = self.intern_dir_chain(raw_dir);
        let eid = self.intern_ext(&ext);
        let cid = self.intern_cat(&rec.category);
        let name_flags = compute_name_flags(&name, is_image_ext(&ext));

        // 拼音：纯 ASCII 直接跳过，不写入 pinyin_arena
        let (py_full, py_ini) = if (name_flags & FLAG_ASCII_ONLY) != 0 {
            (String::new(), String::new())
        } else if let Some(full) = rec.pinyin {
            let ini = rec.pinyin_ini.unwrap_or_default();
            let f_lc = full.to_lowercase();
            let i_lc = ini.to_lowercase();
            if f_lc.is_empty() && i_lc.is_empty() {
                (String::new(), String::new())
            } else {
                let n_lc = name.to_lowercase();
                if f_lc == n_lc && (i_lc.is_empty() || i_lc == n_lc) {
                    (String::new(), String::new())
                } else {
                    (f_lc, i_lc)
                }
            }
        } else {
            to_pinyin(&name)
        };

        if let Some(idx) = self.lookup_slot(did, &name, name_flags) {
            let old_size = self.size[idx];
            if self.name_str(idx) != name {
                self.name_span[idx] = self.append_name(&name);
            }
            let (old_py, old_ini) = self.pinyin_pair(idx);
            if old_py != py_full || old_ini != py_ini {
                self.pinyin_span[idx] = self.append_pinyin(&py_full, &py_ini);
            }
            self.ext_id[idx] = eid;
            self.cat_id[idx] = cid;
            self.size[idx] = rec.size;
            self.mtime[idx] = rec.mtime;
            self.photo_time[idx] = rec.photo_time;
            self.flags[idx] = name_flags | FLAG_ALIVE;
            let size_delta = i128::from(rec.size) - i128::from(old_size);
            if size_delta != 0 {
                self.adjust_dir_ancestors(did, 0, size_delta);
            }
            return;
        }

        let idx = self.flags.len();
        let n_span = self.append_name(&name);
        let p_span = self.append_pinyin(&py_full, &py_ini);

        self.dir_id.push(did);
        self.name_span.push(n_span);
        self.pinyin_span.push(p_span);
        self.ext_id.push(eid);
        self.cat_id.push(cid);
        self.size.push(rec.size);
        self.mtime.push(rec.mtime);
        self.photo_time.push(rec.photo_time);
        self.flags.push(name_flags | FLAG_ALIVE);

        self.live_count += 1;
        self.insert_slot(did, &name, name_flags, idx);
        self.adjust_dir_ancestors(did, 1, i128::from(rec.size));
    }

    /// 批量插入/更新文件记录。
    pub fn upsert_batch<I>(&mut self, items: I)
    where
        I: IntoIterator<Item = FileRecord>,
    {
        let iter = items.into_iter();
        let (lower, _) = iter.size_hint();
        if lower > 0 {
            self.dir_id.reserve(lower);
            self.name_span.reserve(lower);
            self.pinyin_span.reserve(lower);
            self.ext_id.reserve(lower);
            self.cat_id.reserve(lower);
            self.size.reserve(lower);
            self.mtime.reserve(lower);
            self.photo_time.reserve(lower);
            self.flags.reserve(lower);
            self.ensure_table_capacity(lower);
        }
        for rec in iter {
            self.upsert(rec);
        }
    }

    /// 增量移除单个文件路径；若命中返回 `true`。
    pub fn remove_path(&mut self, path: &str) -> bool {
        if path.is_empty() {
            return false;
        }
        let (raw_dir, name) = split_dir_and_name(path);
        let clean_lc = clean_dir_preserve_case(raw_dir).to_lowercase();
        let Some(&did) = self.dir_to_id.get(&clean_lc) else {
            return false;
        };
        let n_flags = compute_name_flags(name, false);
        let Some(idx) = self.remove_slot(did, name, n_flags) else {
            return false;
        };
        let old_size = self.size[idx];
        self.flags[idx] &= !FLAG_ALIVE;
        self.live_count = self.live_count.saturating_sub(1);
        self.dead_count += 1;
        self.adjust_dir_ancestors(did, -1, -i128::from(old_size));
        self.maybe_compact();
        true
    }

    /// 判断给定路径是否为索引中已知目录（且存在存活文件）。
    pub fn has_dir(&self, dir_path: &str) -> bool {
        let key = clean_dir_preserve_case(dir_path).to_lowercase();
        self.dir_to_id
            .get(&key)
            .is_some_and(|&did| self.dir_pool[did as usize].recursive_files > 0)
    }

    /// 增量移除指定目录及其所有子目录下的全部文件，返回移除的文件数量。
    pub fn remove_dir(&mut self, dir_path: &str) -> usize {
        if dir_path.is_empty() {
            return 0;
        }
        let key = clean_dir_preserve_case(dir_path).to_lowercase();
        let Some(&root_did) = self.dir_to_id.get(&key) else {
            return 0;
        };

        let removed_files_est = self.dir_pool[root_did as usize].recursive_files;
        let removed_size_est = self.dir_pool[root_did as usize].recursive_size;
        if removed_files_est == 0 {
            return 0;
        }

        // BFS 收集子树全部 dir_id
        let mut dead_mask = vec![false; self.dir_pool.len()];
        let mut queue = VecDeque::new();
        queue.push_back(root_did);
        dead_mask[root_did as usize] = true;
        while let Some(did) = queue.pop_front() {
            let node = &mut self.dir_pool[did as usize];
            node.direct_files = 0;
            node.direct_size = 0;
            node.recursive_files = 0;
            node.recursive_size = 0;
            for &child in &node.children {
                if !dead_mask[child as usize] {
                    dead_mask[child as usize] = true;
                    queue.push_back(child);
                }
            }
        }

        // 沿严格祖先链一次性扣减子树总文件数与总字节数
        let mut ancestor = self.dir_pool[root_did as usize].parent_id;
        while let Some(aid) = ancestor {
            let node = &mut self.dir_pool[aid as usize];
            node.recursive_files = node.recursive_files.saturating_sub(removed_files_est);
            node.recursive_size = node.recursive_size.saturating_sub(removed_size_est);
            ancestor = node.parent_id;
        }

        // 标记文件槽位为 dead，并重建或置墓碑
        let mut removed = 0usize;
        for idx in 0..self.flags.len() {
            if (self.flags[idx] & FLAG_ALIVE) != 0 && dead_mask[self.dir_id[idx] as usize] {
                self.flags[idx] &= !FLAG_ALIVE;
                removed += 1;
            }
        }
        self.live_count = self.live_count.saturating_sub(removed);
        self.dead_count += removed;

        if removed > 0 && !self.maybe_compact() {
            let cap = ((self.live_count.max(8)) * 2).next_power_of_two();
            self.rebuild_slot_table(cap);
        }
        removed
    }

    fn maybe_compact(&mut self) -> bool {
        let total = self.flags.len();
        if total >= 1000 && (self.dead_count > 5000 || self.dead_count * 4 > total) {
            self.compact();
            return true;
        }
        false
    }

    /// 主动回收软删除槽位与 Arena 碎片字节。
    pub fn compact(&mut self) {
        if self.dead_count == 0 {
            return;
        }
        let n_live = self.live_count;
        let mut new_name_arena = Vec::with_capacity(self.name_arena.len());
        let mut new_pinyin_arena = Vec::with_capacity(self.pinyin_arena.len());
        let mut new_dir_id = Vec::with_capacity(n_live);
        let mut new_name_span = Vec::with_capacity(n_live);
        let mut new_pinyin_span = Vec::with_capacity(n_live);
        let mut new_ext_id = Vec::with_capacity(n_live);
        let mut new_cat_id = Vec::with_capacity(n_live);
        let mut new_size = Vec::with_capacity(n_live);
        let mut new_mtime = Vec::with_capacity(n_live);
        let mut new_photo_time = Vec::with_capacity(n_live);
        let mut new_flags = Vec::with_capacity(n_live);

        for idx in 0..self.flags.len() {
            if (self.flags[idx] & FLAG_ALIVE) == 0 {
                continue;
            }
            let ns = self.name_span[idx];
            let new_ns = if ns.len == 0 {
                TextSpan::EMPTY
            } else {
                let off = new_name_arena.len() as u32;
                let s = ns.offset as usize;
                new_name_arena.extend_from_slice(&self.name_arena[s..s + ns.len as usize]);
                TextSpan {
                    offset: off,
                    len: ns.len,
                }
            };

            let ps = self.pinyin_span[idx];
            let new_ps = if ps.len == 0 {
                TextSpan::EMPTY
            } else {
                let off = new_pinyin_arena.len() as u32;
                let s = ps.offset as usize;
                new_pinyin_arena.extend_from_slice(&self.pinyin_arena[s..s + ps.len as usize]);
                TextSpan {
                    offset: off,
                    len: ps.len,
                }
            };

            new_dir_id.push(self.dir_id[idx]);
            new_name_span.push(new_ns);
            new_pinyin_span.push(new_ps);
            new_ext_id.push(self.ext_id[idx]);
            new_cat_id.push(self.cat_id[idx]);
            new_size.push(self.size[idx]);
            new_mtime.push(self.mtime[idx]);
            new_photo_time.push(self.photo_time[idx]);
            new_flags.push(self.flags[idx]);
        }

        self.name_arena = new_name_arena;
        self.pinyin_arena = new_pinyin_arena;
        self.dir_id = new_dir_id;
        self.name_span = new_name_span;
        self.pinyin_span = new_pinyin_span;
        self.ext_id = new_ext_id;
        self.cat_id = new_cat_id;
        self.size = new_size;
        self.mtime = new_mtime;
        self.photo_time = new_photo_time;
        self.flags = new_flags;
        self.live_count = self.flags.len();
        self.dead_count = 0;

        let cap = ((self.live_count.max(8)) * 2).next_power_of_two();
        self.rebuild_slot_table(cap);
    }

    // ---------- 目录树与 O(1) 递归统计 ----------

    /// O(1) 查询任意目录的递归文件数与递归总字节数（`< 1ms`）。
    pub fn dir_recursive_stats(&self, dir_path: &str) -> Option<(u32, u64)> {
        let key = clean_dir_preserve_case(dir_path).to_lowercase();
        let &did = self.dir_to_id.get(&key)?;
        let node = &self.dir_pool[did as usize];
        Some((node.recursive_files, node.recursive_size))
    }

    /// 构造目录树首屏视图（默认 `max_depth = 3, top_per_level = 60`）。
    ///
    /// 每层按递归文件数降序保留前 `top_per_level` 个非空目录，再按自然排序输出。
    pub fn dir_tree(&self, max_depth: usize, top_per_level: usize) -> Vec<DirTreeNode> {
        let depth_cap = max_depth.max(1);
        let limit = top_per_level.max(1);
        let mut roots: Vec<u32> = self
            .top_dir_ids
            .iter()
            .copied()
            .filter(|&id| self.dir_pool[id as usize].recursive_files > 0)
            .collect();
        roots.sort_by(|&a, &b| natural_cmp(&self.dir_pool[a as usize].name, &self.dir_pool[b as usize].name));
        roots
            .into_iter()
            .map(|id| self.build_tree_node(id, 0, depth_cap, limit))
            .collect()
    }

    fn build_tree_node(
        &self,
        did: u32,
        depth: usize,
        max_depth: usize,
        top_per_level: usize,
    ) -> DirTreeNode {
        let node = &self.dir_pool[did as usize];
        let mut active_kids: Vec<u32> = node
            .children
            .iter()
            .copied()
            .filter(|&cid| self.dir_pool[cid as usize].recursive_files > 0)
            .collect();
        let has_children = !active_kids.is_empty();

        let children = if has_children && depth + 1 < max_depth {
            if active_kids.len() > top_per_level {
                active_kids.select_nth_unstable_by(top_per_level - 1, |&a, &b| {
                    self.dir_pool[b as usize]
                        .recursive_files
                        .cmp(&self.dir_pool[a as usize].recursive_files)
                        .then_with(|| {
                            natural_cmp(
                                &self.dir_pool[a as usize].name,
                                &self.dir_pool[b as usize].name,
                            )
                        })
                });
                active_kids.truncate(top_per_level);
            }
            active_kids.sort_by(|&a, &b| {
                natural_cmp(
                    &self.dir_pool[a as usize].name,
                    &self.dir_pool[b as usize].name,
                )
            });
            active_kids
                .into_iter()
                .map(|cid| self.build_tree_node(cid, depth + 1, max_depth, top_per_level))
                .collect()
        } else {
            Vec::new()
        };

        DirTreeNode {
            name: node.name.clone(),
            path: node.path.clone(),
            files: node.recursive_files,
            size: node.recursive_size,
            children,
            has_children,
        }
    }

    /// 懒加载任意深层目录的直接子目录（O(1) 定位父节点，最多返回前 150 个非空子目录并自然排序）。
    pub fn dir_tree_children(&self, parent_path: &str) -> Vec<DirTreeNode> {
        let key = clean_dir_preserve_case(parent_path).to_lowercase();
        let Some(&pid) = self.dir_to_id.get(&key) else {
            return Vec::new();
        };
        let mut active_kids: Vec<u32> = self.dir_pool[pid as usize]
            .children
            .iter()
            .copied()
            .filter(|&cid| self.dir_pool[cid as usize].recursive_files > 0)
            .collect();
        if active_kids.is_empty() {
            return Vec::new();
        }
        if active_kids.len() > LAZY_CHILDREN_LIMIT {
            active_kids.select_nth_unstable_by(LAZY_CHILDREN_LIMIT - 1, |&a, &b| {
                self.dir_pool[b as usize]
                    .recursive_files
                    .cmp(&self.dir_pool[a as usize].recursive_files)
            });
            active_kids.truncate(LAZY_CHILDREN_LIMIT);
        }
        active_kids.sort_by(|&a, &b| {
            natural_cmp(
                &self.dir_pool[a as usize].name,
                &self.dir_pool[b as usize].name,
            )
        });
        active_kids
            .into_iter()
            .map(|cid| {
                let n = &self.dir_pool[cid as usize];
                let has_grand = n
                    .children
                    .iter()
                    .any(|&gc| self.dir_pool[gc as usize].recursive_files > 0);
                DirTreeNode {
                    name: n.name.clone(),
                    path: n.path.clone(),
                    files: n.recursive_files,
                    size: n.recursive_size,
                    children: Vec::new(),
                    has_children: has_grand,
                }
            })
            .collect()
    }

    /// 毫秒级统计多个候选目录内的 `(有效文档数, 有效图片数)`（与 `backend/memindex.py::scope_counts` 一致）。
    pub fn scope_counts(
        &self,
        dirs: &[PathBuf],
        doc_exts: &[&str],
        img_exts: &[&str],
        max_doc_bytes: u64,
        min_img_bytes: u64,
    ) -> Vec<(usize, usize)> {
        let n_cand = dirs.len();
        if n_cand == 0 {
            return Vec::new();
        }
        let cand_norms: Vec<String> = dirs.iter().map(|p| normalize_path_for_prefix(p)).collect();

        // 仅遍历目录池建立 dir_id -> 命中的候选目录下标
        let mut dir_hits: Vec<Vec<usize>> = vec![Vec::new(); self.dir_pool.len()];
        let mut any_dir_hit = false;
        for (did, node) in self.dir_pool.iter().enumerate() {
            if node.direct_files == 0 {
                continue;
            }
            for (ci, cn) in cand_norms.iter().enumerate() {
                if path_matches_prefix(&node.path_lc, cn) {
                    dir_hits[did].push(ci);
                    any_dir_hit = true;
                }
            }
        }
        if !any_dir_hit {
            return vec![(0, 0); n_cand];
        }

        let mut is_doc_ext = vec![false; self.ext_pool.len()];
        for &e in doc_exts {
            if let Some(&eid) = self.ext_to_id.get(&e.to_ascii_lowercase()) {
                is_doc_ext[eid as usize] = true;
            }
        }
        let mut is_img_ext_mask = vec![false; self.ext_pool.len()];
        for &e in img_exts {
            if let Some(&eid) = self.ext_to_id.get(&e.to_ascii_lowercase()) {
                is_img_ext_mask[eid as usize] = true;
            }
        }

        let mut counts = vec![(0usize, 0usize); n_cand];
        for idx in 0..self.flags.len() {
            if (self.flags[idx] & FLAG_ALIVE) == 0 {
                continue;
            }
            let hits = &dir_hits[self.dir_id[idx] as usize];
            if hits.is_empty() {
                continue;
            }
            let eid = self.ext_id[idx] as usize;
            let sz = self.size[idx];
            if is_doc_ext[eid] && sz > 0 && sz <= max_doc_bytes {
                for &ci in hits {
                    counts[ci].0 += 1;
                }
            } else if is_img_ext_mask[eid] && sz >= min_img_bytes {
                for &ci in hits {
                    counts[ci].1 += 1;
                }
            }
        }
        counts
    }

    /// 使用默认文档/图片扩展名集合统计候选目录 `(文档数, 图片数)`。
    pub fn scope_counts_default(&self, dirs: &[PathBuf]) -> Vec<(usize, usize)> {
        const DEFAULT_MAX_DOC_BYTES: u64 = 32 * 1024 * 1024;
        const DEFAULT_MIN_IMG_BYTES: u64 = 10 * 1024;
        self.scope_counts(
            dirs,
            DEFAULT_DOC_EXTS,
            IMAGE_EXTS,
            DEFAULT_MAX_DOC_BYTES,
            DEFAULT_MIN_IMG_BYTES,
        )
    }

    // ---------- 极速检索与分页浏览 ----------

    /// 快速唤起（Ctrl+K）专用搜索：自动解析自然语言与极客语法，相关度优先 + top-k 截断。
    pub fn quick_search(
        &self,
        query: &str,
        limit: usize,
        disabled_chips: &[String],
        now: Option<f64>,
    ) -> SearchResponse {
        let parsed = parse_natural_query(query, now, disabled_chips);
        let sort_by = if parsed.text.is_empty() {
            SortBy::Mtime
        } else {
            SortBy::Relevance
        };
        let mut params = BrowseParams {
            query: Some(query.to_string()),
            disabled_chips: disabled_chips.to_vec(),
            sort_by,
            sort_order: SortOrder::Desc,
            offset: 0,
            limit: limit.max(1),
            now,
            ..BrowseParams::default()
        };
        if params.query.as_deref().is_some_and(|s| s.trim().is_empty()) {
            params.query = None;
        }
        self.execute_parsed_search(parsed, &params)
    }

    /// 分页浏览与自然语言过滤（完整支持 NL 解析 + 显式筛选合并 + 排序 + 分页）。
    pub fn browse_files(&self, params: &BrowseParams) -> SearchResponse {
        let parsed = match params.query.as_deref() {
            Some(q) if !q.trim().is_empty() => {
                parse_natural_query(q, params.now, &params.disabled_chips)
            }
            _ => parse_natural_query("", params.now, &params.disabled_chips),
        };
        self.execute_parsed_search(parsed, params)
    }

    fn execute_parsed_search(
        &self,
        parsed: fb_nlquery::ParsedQuery,
        params: &BrowseParams,
    ) -> SearchResponse {
        let text = parsed.text;
        let f = parsed.filters;
        let chips = parsed.chips;

        let mut eff_mt_from = params.mtime_from.or(f.mtime_from);
        let eff_mt_to = params.mtime_to.or(f.mtime_to);
        if eff_mt_from.is_none() {
            if let Some(days) = f.days.filter(|&d| d > 0) {
                let now_ts = params.now.unwrap_or_else(current_epoch_secs);
                eff_mt_from = Some(now_ts - f64::from(days) * 86_400.0);
            }
        }

        let eff_exts: Option<Vec<String>> = if f.exts.as_ref().is_some_and(|v| !v.is_empty()) {
            f.exts
        } else {
            params
                .ext
                .as_deref()
                .filter(|s| !s.is_empty())
                .map(|s| vec![s.trim_start_matches('.').to_ascii_lowercase()])
        };

        let eff_min_size = match (f.min_size, params.min_size) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        };
        let eff_max_size = f.max_size;
        let eff_cat = f
            .category
            .as_deref()
            .filter(|s| !s.is_empty())
            .or_else(|| params.category.as_deref().filter(|s| !s.is_empty()));
        let path_sub = f.path_sub.as_deref().filter(|s| !s.is_empty());

        let toks: Vec<String> = text
            .split_whitespace()
            .filter(|s| !s.is_empty())
            .map(str::to_lowercase)
            .collect();

        let matched = self.collect_matches(
            &toks,
            eff_exts.as_deref(),
            eff_min_size,
            eff_max_size,
            eff_mt_from,
            eff_mt_to,
            path_sub,
            eff_cat,
            params.is_image,
            params.tag_paths.as_deref(),
        );

        let total = matched.len();
        if total == 0 || params.offset >= total || params.limit == 0 {
            return SearchResponse {
                total,
                items: Vec::new(),
                total_capped: false,
                parsed_chips: chips,
                parsed_text: text,
            };
        }

        let need = params.offset.saturating_add(params.limit).min(total);
        let desc = params.sort_order == SortOrder::Desc;
        let page_ids = self.sort_and_slice(matched, &toks, params.sort_by, desc, params.offset, need);
        let items = page_ids
            .into_iter()
            .map(|idx| FileSearchItem {
                path: self.full_path(idx),
                name: self.name_str(idx).to_string(),
                ext: self.ext_pool[self.ext_id[idx] as usize].clone(),
                category: self.cat_pool[self.cat_id[idx] as usize].clone(),
                size: self.size[idx],
                mtime: self.mtime[idx],
                photo_time: self.photo_time[idx],
                tags: None,
            })
            .collect();

        SearchResponse {
            total,
            items,
            total_capped: false,
            parsed_chips: chips,
            parsed_text: text,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn collect_matches(
        &self,
        toks: &[String],
        exts: Option<&[String]>,
        min_size: Option<u64>,
        max_size: Option<u64>,
        mtime_from: Option<f64>,
        mtime_to: Option<f64>,
        path_sub: Option<&str>,
        category: Option<&str>,
        is_image: bool,
        tag_paths: Option<&[String]>,
    ) -> Vec<usize> {
        let n = self.flags.len();
        if n == 0 || self.live_count == 0 {
            return Vec::new();
        }

        let ext_mask = if let Some(ext_list) = exts {
            let mut mask = vec![false; self.ext_pool.len()];
            let mut any = false;
            for e in ext_list {
                if let Some(&id) = self.ext_to_id.get(&e.to_ascii_lowercase()) {
                    mask[id as usize] = true;
                    any = true;
                }
            }
            if !any {
                return Vec::new();
            }
            Some(mask)
        } else {
            None
        };

        let cat_target = if let Some(cat) = category {
            let Some(&cid) = self.cat_to_id.get(cat) else {
                return Vec::new();
            };
            Some(cid)
        } else {
            None
        };

        let dir_mask = if let Some(ps) = path_sub {
            let ps_lc = ps.replace('/', "\\").to_lowercase();
            let mut mask = vec![false; self.dir_pool.len()];
            let mut any = false;
            for (did, node) in self.dir_pool.iter().enumerate() {
                if node.direct_files > 0 && node.path_lc.contains(&ps_lc) {
                    mask[did] = true;
                    any = true;
                }
            }
            if !any {
                return Vec::new();
            }
            Some(mask)
        } else {
            None
        };

        let has_time = mtime_from.is_some() || mtime_to.is_some();
        let mut matched = Vec::new();

        let check_idx = |idx: usize| -> bool {
            let fl = self.flags[idx];
            if (fl & FLAG_ALIVE) == 0 {
                return false;
            }
            if is_image && (fl & FLAG_IS_IMAGE) == 0 {
                return false;
            }
            if let Some(cid) = cat_target {
                if self.cat_id[idx] != cid {
                    return false;
                }
            }
            if let Some(ref em) = ext_mask {
                if !em[self.ext_id[idx] as usize] {
                    return false;
                }
            }
            if let Some(ref dm) = dir_mask {
                if !dm[self.dir_id[idx] as usize] {
                    return false;
                }
            }
            let sz = self.size[idx];
            if let Some(min_s) = min_size {
                if sz < min_s {
                    return false;
                }
            }
            if let Some(max_s) = max_size {
                if sz > max_s {
                    return false;
                }
            }
            if has_time {
                let pt = self.photo_time[idx];
                let eff_t = if pt > 0.0 { pt } else { self.mtime[idx] };
                if let Some(from) = mtime_from {
                    if eff_t < from {
                        return false;
                    }
                }
                if let Some(to) = mtime_to {
                    if eff_t >= to {
                        return false;
                    }
                }
            }
            if !toks.is_empty() {
                let name = self.name_str(idx);
                let (py_full, py_ini) = self.pinyin_pair(idx);
                let pdir = &self.dir_pool[self.dir_id[idx] as usize].parent_name_lc;
                for tok in toks {
                    let hit = contains_ci(name, fl, tok)
                        || (!py_ini.is_empty() && py_ini.contains(tok.as_str()))
                        || (!py_full.is_empty() && py_full.contains(tok.as_str()))
                        || (!pdir.is_empty() && pdir.contains(tok.as_str()));
                    if !hit {
                        return false;
                    }
                }
            }
            true
        };

        if let Some(tpaths) = tag_paths {
            for tp in tpaths {
                let (raw_dir, name) = split_dir_and_name(tp);
                let key = clean_dir_preserve_case(raw_dir).to_lowercase();
                if let Some(&did) = self.dir_to_id.get(&key) {
                    let nf = compute_name_flags(name, false);
                    if let Some(idx) = self.lookup_slot(did, name, nf) {
                        if check_idx(idx) {
                            matched.push(idx);
                        }
                    }
                }
            }
        } else {
            for idx in 0..n {
                if check_idx(idx) {
                    matched.push(idx);
                }
            }
        }

        matched
    }

    fn score_relevance(&self, idx: usize, toks: &[String]) -> (u32, f64) {
        let name = self.name_str(idx);
        let fl = self.flags[idx];
        let (py_full, py_ini) = self.pinyin_pair(idx);
        let pdir = &self.dir_pool[self.dir_id[idx] as usize].parent_name_lc;
        let mut score = 0_u32;
        for tok in toks {
            if eq_name_ci(name, fl, tok, FLAG_ALL_LOWER) {
                score += 100;
            } else if starts_with_ci(name, fl, tok) {
                score += 60;
            } else if contains_ci(name, fl, tok) {
                score += 35;
            } else if !py_ini.is_empty() && py_ini.contains(tok.as_str()) {
                score += 20;
            } else if !py_full.is_empty() && py_full.contains(tok.as_str()) {
                score += 15;
            } else if !pdir.is_empty() && pdir.contains(tok.as_str()) {
                score += 8;
            }
        }
        (score, self.mtime[idx])
    }

    fn sort_and_slice(
        &self,
        mut matched: Vec<usize>,
        toks: &[String],
        sort_by: SortBy,
        desc: bool,
        offset: usize,
        need: usize,
    ) -> Vec<usize> {
        let total = matched.len();
        let use_partial = need < total / 4 && need <= 2000 && need > 0;

        if sort_by == SortBy::Relevance && !toks.is_empty() {
            let mut scored: Vec<(usize, u32, f64)> = matched
                .into_iter()
                .map(|i| {
                    let (s, mt) = self.score_relevance(i, toks);
                    (i, s, mt)
                })
                .collect();
            let cmp = |a: &(usize, u32, f64), b: &(usize, u32, f64)| {
                b.1.cmp(&a.1)
                    .then_with(|| b.2.total_cmp(&a.2))
                    .then_with(|| a.0.cmp(&b.0))
            };
            if use_partial {
                scored.select_nth_unstable_by(need - 1, cmp);
                scored[..need].sort_unstable_by(cmp);
            } else {
                scored.sort_unstable_by(cmp);
            }
            return scored[offset..need].iter().map(|x| x.0).collect();
        }

        let cmp_order = |ord: Ordering| if desc { ord.reverse() } else { ord };
        match sort_by {
            SortBy::Size => {
                let cmp = |a: &usize, b: &usize| cmp_order(self.size[*a].cmp(&self.size[*b]));
                partial_or_full_sort(&mut matched, need, use_partial, cmp);
            }
            SortBy::Name => {
                let cmp = |a: &usize, b: &usize| {
                    cmp_order(cmp_name_ci(
                        self.name_str(*a),
                        self.flags[*a],
                        self.name_str(*b),
                        self.flags[*b],
                    ))
                };
                partial_or_full_sort(&mut matched, need, use_partial, cmp);
            }
            SortBy::Ext => {
                let cmp = |a: &usize, b: &usize| {
                    cmp_order(
                        self.ext_pool[self.ext_id[*a] as usize]
                            .cmp(&self.ext_pool[self.ext_id[*b] as usize]),
                    )
                };
                partial_or_full_sort(&mut matched, need, use_partial, cmp);
            }
            SortBy::Mtime | SortBy::Relevance => {
                let cmp = |a: &usize, b: &usize| {
                    cmp_order(self.mtime[*a].total_cmp(&self.mtime[*b]))
                };
                partial_or_full_sort(&mut matched, need, use_partial, cmp);
            }
        }
        matched[offset..need].to_vec()
    }

    // ---------- catalog_mem.bin 紧凑二进制快照 ----------

    /// 原子写入紧凑二进制快照（含 `MEM_SNAPSHOT_MAGIC` + 版本号 + `data_version` + CRC32 校验和）。
    pub fn save_snapshot(&self, path: impl AsRef<Path>) -> CatalogResult<u64> {
        let target = path.as_ref();
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent)?;
        }

        let payload = self.encode_snapshot_payload();
        let payload_len = payload.len() as u64;

        let mut header = [0_u8; SNAPSHOT_HEADER_LEN];
        header[0..8].copy_from_slice(MEM_SNAPSHOT_MAGIC);
        header[8..12].copy_from_slice(&MEM_SNAPSHOT_VERSION.to_le_bytes());
        header[12..20].copy_from_slice(&self.data_version.to_le_bytes());
        header[20..28].copy_from_slice(&payload_len.to_le_bytes());

        let mut hasher = Crc32Hasher::new();
        hasher.update(&header);
        hasher.update(&payload);
        let crc = hasher.finalize();

        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let mut tmp_os = target.as_os_str().to_os_string();
        tmp_os.push(format!(".tmp.{}.{nonce}", std::process::id()));
        let tmp_path = PathBuf::from(tmp_os);

        let write_res: CatalogResult<u64> = (|| {
            let file = File::create(&tmp_path)?;
            let mut writer = BufWriter::with_capacity(256 * 1024, file);
            writer.write_all(&header)?;
            writer.write_all(&payload)?;
            writer.write_all(&crc.to_le_bytes())?;
            writer.flush()?;
            let inner = writer
                .into_inner()
                .map_err(|e| CatalogError::Io(e.into_error()))?;
            inner.sync_all()?;
            Ok((SNAPSHOT_HEADER_LEN + payload.len() + SNAPSHOT_TRAILER_LEN) as u64)
        })();

        let written = match write_res {
            Ok(n) => n,
            Err(e) => {
                let _ = fs::remove_file(&tmp_path);
                return Err(e);
            }
        };

        if let Err(e) = replace_file_atomic(&tmp_path, target) {
            let _ = fs::remove_file(&tmp_path);
            return Err(e);
        }

        Ok(written)
    }

    fn encode_snapshot_payload(&self) -> Vec<u8> {
        let row_count = self.live_count;
        let est_cap = 64
            + self.dir_pool.len() * 48
            + self.ext_pool.len() * 8
            + self.cat_pool.len() * 12
            + self.name_arena.len()
            + self.pinyin_arena.len()
            + row_count * (4 + 8 + 8 + 4 + 2 + 8 + 8 + 8 + 1);
        let mut buf = Vec::with_capacity(est_cap);

        // 1. dir_pool
        buf.extend_from_slice(&(self.dir_pool.len() as u32).to_le_bytes());
        for node in &self.dir_pool {
            let pid = node.parent_id.unwrap_or(u32::MAX);
            buf.extend_from_slice(&pid.to_le_bytes());
            write_str_u32(&mut buf, &node.path);
            write_str_u32(&mut buf, &node.name);
        }

        // 2. ext_pool
        buf.extend_from_slice(&(self.ext_pool.len() as u32).to_le_bytes());
        for ext in &self.ext_pool {
            write_str_u32(&mut buf, ext);
        }

        // 3. cat_pool
        buf.extend_from_slice(&(self.cat_pool.len() as u32).to_le_bytes());
        for cat in &self.cat_pool {
            write_str_u32(&mut buf, cat);
        }

        // 4. row_count + arenas + 列式数组（全活快路径直接 bulk 写入；含死槽位时过滤紧凑写入）
        buf.extend_from_slice(&(row_count as u32).to_le_bytes());

        if self.dead_count == 0 {
            buf.extend_from_slice(&(self.name_arena.len() as u64).to_le_bytes());
            buf.extend_from_slice(&self.name_arena);
            buf.extend_from_slice(&(self.pinyin_arena.len() as u64).to_le_bytes());
            buf.extend_from_slice(&self.pinyin_arena);

            for &v in &self.dir_id {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            for &sp in &self.name_span {
                buf.extend_from_slice(&sp.offset.to_le_bytes());
                buf.extend_from_slice(&sp.len.to_le_bytes());
            }
            for &sp in &self.pinyin_span {
                buf.extend_from_slice(&sp.offset.to_le_bytes());
                buf.extend_from_slice(&sp.len.to_le_bytes());
            }
            for &v in &self.ext_id {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            for &v in &self.cat_id {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            for &v in &self.size {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            for &v in &self.mtime {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            for &v in &self.photo_time {
                buf.extend_from_slice(&v.to_le_bytes());
            }
            buf.extend_from_slice(&self.flags);
        } else {
            let mut compact_names = Vec::with_capacity(self.name_arena.len());
            let mut compact_pinyins = Vec::with_capacity(self.pinyin_arena.len());
            let mut live_indices = Vec::with_capacity(row_count);
            let mut new_n_spans = Vec::with_capacity(row_count);
            let mut new_p_spans = Vec::with_capacity(row_count);

            for idx in 0..self.flags.len() {
                if (self.flags[idx] & FLAG_ALIVE) == 0 {
                    continue;
                }
                live_indices.push(idx);
                let ns = self.name_span[idx];
                if ns.len == 0 {
                    new_n_spans.push(TextSpan::EMPTY);
                } else {
                    let off = compact_names.len() as u32;
                    let s = ns.offset as usize;
                    compact_names.extend_from_slice(&self.name_arena[s..s + ns.len as usize]);
                    new_n_spans.push(TextSpan {
                        offset: off,
                        len: ns.len,
                    });
                }
                let ps = self.pinyin_span[idx];
                if ps.len == 0 {
                    new_p_spans.push(TextSpan::EMPTY);
                } else {
                    let off = compact_pinyins.len() as u32;
                    let s = ps.offset as usize;
                    compact_pinyins.extend_from_slice(&self.pinyin_arena[s..s + ps.len as usize]);
                    new_p_spans.push(TextSpan {
                        offset: off,
                        len: ps.len,
                    });
                }
            }

            buf.extend_from_slice(&(compact_names.len() as u64).to_le_bytes());
            buf.extend_from_slice(&compact_names);
            buf.extend_from_slice(&(compact_pinyins.len() as u64).to_le_bytes());
            buf.extend_from_slice(&compact_pinyins);

            for &idx in &live_indices {
                buf.extend_from_slice(&self.dir_id[idx].to_le_bytes());
            }
            for &sp in &new_n_spans {
                buf.extend_from_slice(&sp.offset.to_le_bytes());
                buf.extend_from_slice(&sp.len.to_le_bytes());
            }
            for &sp in &new_p_spans {
                buf.extend_from_slice(&sp.offset.to_le_bytes());
                buf.extend_from_slice(&sp.len.to_le_bytes());
            }
            for &idx in &live_indices {
                buf.extend_from_slice(&self.ext_id[idx].to_le_bytes());
            }
            for &idx in &live_indices {
                buf.extend_from_slice(&self.cat_id[idx].to_le_bytes());
            }
            for &idx in &live_indices {
                buf.extend_from_slice(&self.size[idx].to_le_bytes());
            }
            for &idx in &live_indices {
                buf.extend_from_slice(&self.mtime[idx].to_le_bytes());
            }
            for &idx in &live_indices {
                buf.extend_from_slice(&self.photo_time[idx].to_le_bytes());
            }
            for &idx in &live_indices {
                buf.push(self.flags[idx]);
            }
        }

        buf
    }

    /// 读取并严格校验 `catalog_mem.bin` 二进制快照；损坏时返回明确错误供调用方回退重建。
    pub fn load_snapshot(path: impl AsRef<Path>) -> CatalogResult<Self> {
        let bytes = fs::read(path.as_ref())?;
        if bytes.len() < SNAPSHOT_HEADER_LEN + SNAPSHOT_TRAILER_LEN {
            return Err(CatalogError::SnapshotCorrupt(format!(
                "快照文件过短：{} 字节",
                bytes.len()
            )));
        }

        if &bytes[0..8] != MEM_SNAPSHOT_MAGIC {
            return Err(CatalogError::SnapshotCorrupt(
                "快照魔数不匹配（期望 FBMEM002）".to_string(),
            ));
        }

        let version = u32::from_le_bytes(bytes[8..12].try_into().expect("4 bytes"));
        if version != MEM_SNAPSHOT_VERSION {
            return Err(CatalogError::SnapshotVersionMismatch {
                expected: MEM_SNAPSHOT_VERSION,
                actual: version,
            });
        }

        let data_version = u64::from_le_bytes(bytes[12..20].try_into().expect("8 bytes"));
        let payload_len = u64::from_le_bytes(bytes[20..28].try_into().expect("8 bytes"));
        let expected_total = (SNAPSHOT_HEADER_LEN as u64)
            .checked_add(payload_len)
            .and_then(|v| v.checked_add(SNAPSHOT_TRAILER_LEN as u64))
            .ok_or_else(|| CatalogError::SnapshotCorrupt("payload_len 溢出".into()))?;
        if expected_total != bytes.len() as u64 {
            return Err(CatalogError::SnapshotCorrupt(format!(
                "快照长度与头部声明不符：期望 {expected_total}，实际 {}",
                bytes.len()
            )));
        }

        let crc_offset = bytes.len() - SNAPSHOT_TRAILER_LEN;
        let expected_crc =
            u32::from_le_bytes(bytes[crc_offset..].try_into().expect("4 bytes crc"));
        let actual_crc = crc32fast::hash(&bytes[..crc_offset]);
        if actual_crc != expected_crc {
            return Err(CatalogError::SnapshotChecksumMismatch {
                expected: expected_crc,
                actual: actual_crc,
            });
        }

        let mut reader = BinReader::new(&bytes[SNAPSHOT_HEADER_LEN..crc_offset]);

        // 1. dir_pool
        let dir_count = reader.read_u32()? as usize;
        let mut dir_pool = Vec::with_capacity(dir_count.min(1 << 20));
        let mut dir_to_id = HashMap::with_capacity(dir_count.min(1 << 20));
        let mut top_dir_ids = Vec::new();
        for i in 0..dir_count {
            let pid_raw = reader.read_u32()?;
            let parent_id = if pid_raw == u32::MAX {
                None
            } else {
                if (pid_raw as usize) >= dir_count || (pid_raw as usize) == i {
                    return Err(CatalogError::SnapshotCorrupt(format!(
                        "目录节点 {i} 的 parent_id={pid_raw} 非法"
                    )));
                }
                Some(pid_raw)
            };
            let path = reader.read_string_u32()?;
            let name = reader.read_string_u32()?;
            let path_lc = path.to_lowercase();
            let parent_name_lc = dir_leaf_name_lower(&path);
            dir_to_id.insert(path_lc.clone(), i as u32);
            dir_pool.push(DirNode {
                path,
                path_lc,
                name,
                parent_name_lc,
                parent_id,
                children: Vec::new(),
                direct_files: 0,
                direct_size: 0,
                recursive_files: 0,
                recursive_size: 0,
            });
        }
        for i in 0..dir_count {
            if let Some(pid) = dir_pool[i].parent_id {
                dir_pool[pid as usize].children.push(i as u32);
            } else {
                top_dir_ids.push(i as u32);
            }
        }

        // 2. ext_pool
        let ext_count = reader.read_u32()? as usize;
        if ext_count == 0 {
            return Err(CatalogError::SnapshotCorrupt("ext_pool 不能为空".into()));
        }
        let mut ext_pool = Vec::with_capacity(ext_count.min(1 << 16));
        let mut ext_to_id = HashMap::with_capacity(ext_count.min(1 << 16));
        for i in 0..ext_count {
            let s = reader.read_string_u32()?;
            ext_to_id.insert(s.clone(), i as u32);
            ext_pool.push(s);
        }

        // 3. cat_pool
        let cat_count = reader.read_u32()? as usize;
        if cat_count == 0 || cat_count > u16::MAX as usize {
            return Err(CatalogError::SnapshotCorrupt("cat_pool 大小非法".into()));
        }
        let mut cat_pool = Vec::with_capacity(cat_count);
        let mut cat_to_id = HashMap::with_capacity(cat_count);
        for i in 0..cat_count {
            let s = reader.read_string_u32()?;
            cat_to_id.insert(s.clone(), i as u16);
            cat_pool.push(s);
        }

        // 4. row_count + arenas + 列式数组
        let row_count = reader.read_u32()? as usize;
        let name_arena_len = usize::try_from(reader.read_u64()?)
            .map_err(|_| CatalogError::SnapshotCorrupt("name_arena 长度溢出".into()))?;
        let name_arena = reader.read_bytes(name_arena_len)?.to_vec();
        // 整块校验 UTF-8 合法性，防止后续切片出现非法字符
        if std::str::from_utf8(&name_arena).is_err() {
            return Err(CatalogError::SnapshotCorrupt("name_arena 含非法 UTF-8".into()));
        }

        let pinyin_arena_len = usize::try_from(reader.read_u64()?)
            .map_err(|_| CatalogError::SnapshotCorrupt("pinyin_arena 长度溢出".into()))?;
        let pinyin_arena = reader.read_bytes(pinyin_arena_len)?.to_vec();
        if std::str::from_utf8(&pinyin_arena).is_err() {
            return Err(CatalogError::SnapshotCorrupt(
                "pinyin_arena 含非法 UTF-8".into(),
            ));
        }

        let dir_id = reader.read_u32_vec(row_count)?;
        let name_span = reader.read_span_vec(row_count)?;
        let pinyin_span = reader.read_span_vec(row_count)?;
        let ext_id = reader.read_u32_vec(row_count)?;
        let cat_id = reader.read_u16_vec(row_count)?;
        let size = reader.read_u64_vec(row_count)?;
        let mtime = reader.read_f64_vec(row_count)?;
        let photo_time = reader.read_f64_vec(row_count)?;
        let flags = reader.read_bytes(row_count)?.to_vec();

        if reader.remaining() != 0 {
            return Err(CatalogError::SnapshotCorrupt(format!(
                "快照尾部存在未消费字节：{}",
                reader.remaining()
            )));
        }

        // 5. 校验所有索引与 span 边界，并汇总目录 direct 统计
        let mut live_count = 0usize;
        let mut dead_count = 0usize;
        for i in 0..row_count {
            let did = dir_id[i] as usize;
            if did >= dir_count {
                return Err(CatalogError::SnapshotCorrupt(format!(
                    "行 {i} dir_id={did} 越界"
                )));
            }
            if (ext_id[i] as usize) >= ext_count {
                return Err(CatalogError::SnapshotCorrupt(format!(
                    "行 {i} ext_id={} 越界",
                    ext_id[i]
                )));
            }
            if (cat_id[i] as usize) >= cat_count {
                return Err(CatalogError::SnapshotCorrupt(format!(
                    "行 {i} cat_id={} 越界",
                    cat_id[i]
                )));
            }
            validate_span(name_span[i], &name_arena, "name_span", i)?;
            validate_span(pinyin_span[i], &pinyin_arena, "pinyin_span", i)?;

            if (flags[i] & FLAG_ALIVE) != 0 {
                live_count += 1;
                let node = &mut dir_pool[did];
                node.direct_files = node.direct_files.saturating_add(1);
                node.direct_size = node.direct_size.saturating_add(size[i]);
            } else {
                dead_count += 1;
            }
        }

        // 6. 校验目录树无环并自底向上汇总 recursive 统计
        let mut topo_order = Vec::with_capacity(dir_count);
        let mut q = VecDeque::new();
        for &tid in &top_dir_ids {
            q.push_back(tid);
        }
        while let Some(did) = q.pop_front() {
            topo_order.push(did);
            for &cid in &dir_pool[did as usize].children {
                q.push_back(cid);
            }
        }
        if topo_order.len() != dir_count {
            return Err(CatalogError::SnapshotCorrupt("目录池存在环形 parent_id".into()));
        }
        for &did in topo_order.iter().rev() {
            let (rf, rs, pid) = {
                let n = &mut dir_pool[did as usize];
                n.recursive_files = n.recursive_files.saturating_add(n.direct_files);
                n.recursive_size = n.recursive_size.saturating_add(n.direct_size);
                (n.recursive_files, n.recursive_size, n.parent_id)
            };
            if let Some(p) = pid {
                let parent = &mut dir_pool[p as usize];
                parent.recursive_files = parent.recursive_files.saturating_add(rf);
                parent.recursive_size = parent.recursive_size.saturating_add(rs);
            }
        }

        let mut index = Self {
            data_version,
            dir_pool,
            dir_to_id,
            top_dir_ids,
            ext_pool,
            ext_to_id,
            cat_pool,
            cat_to_id,
            name_arena,
            pinyin_arena,
            dir_id,
            name_span,
            pinyin_span,
            ext_id,
            cat_id,
            size,
            mtime,
            photo_time,
            flags,
            slot_table: Vec::new(),
            table_used: 0,
            live_count,
            dead_count,
        };
        if live_count > 0 {
            let cap = ((live_count.max(8)) * 2).next_power_of_two();
            index.rebuild_slot_table(cap);
        }
        Ok(index)
    }
}

// ---------- 二进制编解码辅助 ----------

fn write_str_u32(buf: &mut Vec<u8>, s: &str) {
    buf.extend_from_slice(&(s.len() as u32).to_le_bytes());
    buf.extend_from_slice(s.as_bytes());
}

fn validate_span(sp: TextSpan, arena: &[u8], label: &str, row: usize) -> CatalogResult<()> {
    let start = sp.offset as usize;
    let end = start
        .checked_add(sp.len as usize)
        .ok_or_else(|| CatalogError::SnapshotCorrupt(format!("行 {row} {label} 溢出")))?;
    if end > arena.len() {
        return Err(CatalogError::SnapshotCorrupt(format!(
            "行 {row} {label} [{start}..{end}] 超出 arena 长度 {}",
            arena.len()
        )));
    }
    if !arena.is_empty() && (!is_utf8_char_boundary(arena, start) || !is_utf8_char_boundary(arena, end))
    {
        return Err(CatalogError::SnapshotCorrupt(format!(
            "行 {row} {label} 未对齐 UTF-8 字符边界"
        )));
    }
    Ok(())
}

#[inline]
fn is_utf8_char_boundary(bytes: &[u8], index: usize) -> bool {
    if index == 0 || index == bytes.len() {
        return true;
    }
    match bytes.get(index) {
        Some(&b) => (b as i8) >= -0x40,
        None => false,
    }
}

struct BinReader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> BinReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    fn remaining(&self) -> usize {
        self.data.len().saturating_sub(self.pos)
    }

    fn read_bytes(&mut self, len: usize) -> CatalogResult<&'a [u8]> {
        let end = self
            .pos
            .checked_add(len)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("读取偏移溢出".into()))?;
        if end > self.data.len() {
            return Err(CatalogError::SnapshotCorrupt(format!(
                "快照提前截断：需要 {len} 字节，仅剩 {} 字节",
                self.remaining()
            )));
        }
        let slice = &self.data[self.pos..end];
        self.pos = end;
        Ok(slice)
    }

    fn read_u32(&mut self) -> CatalogResult<u32> {
        let b = self.read_bytes(4)?;
        Ok(u32::from_le_bytes(b.try_into().expect("4 bytes")))
    }

    fn read_u64(&mut self) -> CatalogResult<u64> {
        let b = self.read_bytes(8)?;
        Ok(u64::from_le_bytes(b.try_into().expect("8 bytes")))
    }

    fn read_string_u32(&mut self) -> CatalogResult<String> {
        let len = self.read_u32()? as usize;
        let b = self.read_bytes(len)?;
        std::str::from_utf8(b)
            .map(str::to_string)
            .map_err(|_| CatalogError::SnapshotCorrupt("字符串含非法 UTF-8".into()))
    }

    fn read_u16_vec(&mut self, count: usize) -> CatalogResult<Vec<u16>> {
        let byte_len = count
            .checked_mul(2)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("u16 列长度溢出".into()))?;
        let raw = self.read_bytes(byte_len)?;
        let (chunks, _) = raw.as_chunks::<2>();
        let mut out = Vec::with_capacity(count);
        for &chunk in chunks {
            out.push(u16::from_le_bytes(chunk));
        }
        Ok(out)
    }

    fn read_u32_vec(&mut self, count: usize) -> CatalogResult<Vec<u32>> {
        let byte_len = count
            .checked_mul(4)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("u32 列长度溢出".into()))?;
        let raw = self.read_bytes(byte_len)?;
        let (chunks, _) = raw.as_chunks::<4>();
        let mut out = Vec::with_capacity(count);
        for &chunk in chunks {
            out.push(u32::from_le_bytes(chunk));
        }
        Ok(out)
    }

    fn read_u64_vec(&mut self, count: usize) -> CatalogResult<Vec<u64>> {
        let byte_len = count
            .checked_mul(8)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("u64 列长度溢出".into()))?;
        let raw = self.read_bytes(byte_len)?;
        let (chunks, _) = raw.as_chunks::<8>();
        let mut out = Vec::with_capacity(count);
        for &chunk in chunks {
            out.push(u64::from_le_bytes(chunk));
        }
        Ok(out)
    }

    fn read_f64_vec(&mut self, count: usize) -> CatalogResult<Vec<f64>> {
        let byte_len = count
            .checked_mul(8)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("f64 列长度溢出".into()))?;
        let raw = self.read_bytes(byte_len)?;
        let (chunks, _) = raw.as_chunks::<8>();
        let mut out = Vec::with_capacity(count);
        for &chunk in chunks {
            out.push(f64::from_le_bytes(chunk));
        }
        Ok(out)
    }

    fn read_span_vec(&mut self, count: usize) -> CatalogResult<Vec<TextSpan>> {
        let byte_len = count
            .checked_mul(8)
            .ok_or_else(|| CatalogError::SnapshotCorrupt("span 列长度溢出".into()))?;
        let raw = self.read_bytes(byte_len)?;
        let (chunks, _) = raw.as_chunks::<8>();
        let mut out = Vec::with_capacity(count);
        for &chunk in chunks {
            let offset = u32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
            let len = u32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
            out.push(TextSpan { offset, len });
        }
        Ok(out)
    }
}

fn replace_file_atomic(tmp_path: &Path, target: &Path) -> CatalogResult<()> {
    let src_w: Vec<u16> = OsString::from(tmp_path)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let dst_w: Vec<u16> = OsString::from(target)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    // SAFETY: `src_w` 与 `dst_w` 均为 NUL 结尾有效 UTF-16 路径。
    unsafe {
        MoveFileExW(
            PCWSTR(src_w.as_ptr()),
            PCWSTR(dst_w.as_ptr()),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    }
    .map_err(|e| CatalogError::Io(std::io::Error::other(e.to_string())))?;
    Ok(())
}

// ---------- 字符串、路径、哈希与排序辅助 ----------

fn split_dir_and_name(path: &str) -> (&str, &str) {
    let trimmed = path.trim_end_matches(['\\', '/']);
    match trimmed.rfind(['\\', '/']) {
        Some(pos) => (&trimmed[..pos], &trimmed[pos + 1..]),
        None => ("", trimmed),
    }
}

fn clean_dir_preserve_case(raw_dir: &str) -> String {
    let stripped = raw_dir
        .strip_prefix(r"\\?\UNC\")
        .map(|rest| format!(r"\\{rest}"))
        .or_else(|| raw_dir.strip_prefix(r"\\?\").map(str::to_string))
        .unwrap_or_else(|| raw_dir.to_string());
    let unified = stripped.replace('/', "\\");
    let trimmed = unified.trim_end_matches('\\');
    if trimmed.is_empty() {
        String::new()
    } else if trimmed.len() == 2 && trimmed.as_bytes()[1] == b':' {
        // 统一盘符字母大写，例如 "c:" -> "C:"
        let drive = (trimmed.as_bytes()[0] as char).to_ascii_uppercase();
        format!("{drive}:")
    } else if trimmed.len() > 2 && trimmed.as_bytes()[1] == b':' {
        let drive = (trimmed.as_bytes()[0] as char).to_ascii_uppercase();
        format!("{drive}{}", &trimmed[1..])
    } else {
        trimmed.to_string()
    }
}

/// 将规范化目录拆为从顶层到自身的 `(full_path, segment_name)` 链。
fn split_dir_chain(clean_dir: &str) -> Vec<(String, String)> {
    if clean_dir.is_empty() {
        return vec![(String::new(), String::new())];
    }
    // 处理 UNC 路径 \\server\share\sub...
    if let Some(rest) = clean_dir.strip_prefix(r"\\") {
        let parts: Vec<&str> = rest.split('\\').filter(|s| !s.is_empty()).collect();
        if parts.len() >= 2 {
            let root = format!(r"\\{}\{}", parts[0], parts[1]);
            let mut chain = vec![(root.clone(), root.clone())];
            let mut cur = root;
            for &seg in &parts[2..] {
                cur.push('\\');
                cur.push_str(seg);
                chain.push((cur.clone(), seg.to_string()));
            }
            return chain;
        }
    }
    let parts: Vec<&str> = clean_dir.split('\\').filter(|s| !s.is_empty()).collect();
    if parts.is_empty() {
        return vec![(clean_dir.to_string(), clean_dir.to_string())];
    }
    let mut chain = Vec::with_capacity(parts.len());
    let mut cur = String::with_capacity(clean_dir.len());
    for (i, &seg) in parts.iter().enumerate() {
        if i > 0 {
            cur.push('\\');
        }
        cur.push_str(seg);
        chain.push((cur.clone(), seg.to_string()));
    }
    chain
}

fn compute_name_flags(name: &str, is_image: bool) -> u8 {
    let mut f = 0_u8;
    if is_image {
        f |= FLAG_IS_IMAGE;
    }
    if name.is_ascii() {
        f |= FLAG_ASCII_ONLY;
        if !name.bytes().any(|b| b.is_ascii_uppercase()) {
            f |= FLAG_ALL_LOWER;
        }
        return f;
    }
    let mut has_upper = false;
    let mut has_non_ascii_upper = false;
    for ch in name.chars() {
        if ch.is_ascii() {
            if ch.is_ascii_uppercase() {
                has_upper = true;
            }
        } else if ch.is_uppercase() {
            has_upper = true;
            has_non_ascii_upper = true;
            break;
        }
    }
    if !has_upper {
        f |= FLAG_ALL_LOWER;
    }
    if has_non_ascii_upper {
        f |= FLAG_NON_ASCII_UPPER;
    }
    f
}

#[inline]
fn hash_dir_name_ci(dir_id: u32, name: &str, flags: u8) -> u64 {
    const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
    const FNV_PRIME: u64 = 0x0100_0000_01b3;
    let mut h = FNV_OFFSET;
    for b in dir_id.to_le_bytes() {
        h ^= u64::from(b);
        h = h.wrapping_mul(FNV_PRIME);
    }
    if (flags & FLAG_NON_ASCII_UPPER) == 0 {
        for &b in name.as_bytes() {
            h ^= u64::from(b.to_ascii_lowercase());
            h = h.wrapping_mul(FNV_PRIME);
        }
    } else {
        for ch in name.chars() {
            for lc in ch.to_lowercase() {
                let mut buf = [0_u8; 4];
                for &b in lc.encode_utf8(&mut buf).as_bytes() {
                    h ^= u64::from(b);
                    h = h.wrapping_mul(FNV_PRIME);
                }
            }
        }
    }
    h
}

#[inline]
fn eq_name_ci(a: &str, a_flags: u8, b: &str, b_flags: u8) -> bool {
    if ((a_flags | b_flags) & FLAG_NON_ASCII_UPPER) == 0 {
        let ab = a.as_bytes();
        let bb = b.as_bytes();
        ab.eq_ignore_ascii_case(bb)
    } else {
        a.to_lowercase() == b.to_lowercase()
    }
}

#[inline]
fn cmp_name_ci(a: &str, a_flags: u8, b: &str, b_flags: u8) -> Ordering {
    if ((a_flags | b_flags) & FLAG_NON_ASCII_UPPER) == 0 {
        for (&x, &y) in a.as_bytes().iter().zip(b.as_bytes().iter()) {
            let ord = x.to_ascii_lowercase().cmp(&y.to_ascii_lowercase());
            if ord != Ordering::Equal {
                return ord;
            }
        }
        a.len().cmp(&b.len())
    } else {
        a.to_lowercase().cmp(&b.to_lowercase())
    }
}

#[inline]
fn starts_with_ci(haystack: &str, h_flags: u8, needle_lc: &str) -> bool {
    if (h_flags & FLAG_ALL_LOWER) != 0 {
        return haystack.starts_with(needle_lc);
    }
    if (h_flags & FLAG_NON_ASCII_UPPER) == 0 {
        let hb = haystack.as_bytes();
        let nb = needle_lc.as_bytes();
        if hb.len() < nb.len() {
            return false;
        }
        return hb[..nb.len()]
            .iter()
            .zip(nb.iter())
            .all(|(&x, &y)| x.to_ascii_lowercase() == y);
    }
    haystack.to_lowercase().starts_with(needle_lc)
}

#[inline]
fn contains_ci(haystack: &str, h_flags: u8, needle_lc: &str) -> bool {
    if needle_lc.is_empty() {
        return true;
    }
    if (h_flags & FLAG_ALL_LOWER) != 0 {
        return haystack.contains(needle_lc);
    }
    if (h_flags & FLAG_NON_ASCII_UPPER) == 0 {
        return contains_bytes_ascii_ci(haystack.as_bytes(), needle_lc.as_bytes());
    }
    haystack.to_lowercase().contains(needle_lc)
}

/// 零分配字节子串匹配（`needle_lc` 的 ASCII 字母已提前转小写；UTF-8 多字节 >= 0x80 绝不与 A-Z 冲突）。
#[inline]
fn contains_bytes_ascii_ci(haystack: &[u8], needle_lc: &[u8]) -> bool {
    let n_len = needle_lc.len();
    if n_len == 0 {
        return true;
    }
    if haystack.len() < n_len {
        return false;
    }
    let first = needle_lc[0];
    let last_start = haystack.len() - n_len;
    let mut i = 0;
    while i <= last_start {
        if haystack[i].to_ascii_lowercase() == first {
            let mut matched = true;
            let mut j = 1;
            while j < n_len {
                if haystack[i + j].to_ascii_lowercase() != needle_lc[j] {
                    matched = false;
                    break;
                }
                j += 1;
            }
            if matched {
                return true;
            }
        }
        i += 1;
    }
    false
}

fn partial_or_full_sort<F>(items: &mut [usize], need: usize, use_partial: bool, mut cmp: F)
where
    F: FnMut(&usize, &usize) -> Ordering,
{
    if use_partial && need < items.len() {
        items.select_nth_unstable_by(need - 1, &mut cmp);
        items[..need].sort_unstable_by(cmp);
    } else {
        items.sort_unstable_by(cmp);
    }
}

fn apply_delta_u32(val: u32, delta: i64) -> u32 {
    if delta >= 0 {
        val.saturating_add(delta as u32)
    } else {
        val.saturating_sub(delta.unsigned_abs() as u32)
    }
}

fn apply_delta_u64(val: u64, delta: i128) -> u64 {
    if delta >= 0 {
        val.saturating_add(delta as u64)
    } else {
        val.saturating_sub(delta.unsigned_abs() as u64)
    }
}

fn current_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// 自然排序比较（数字段按无符号整数值排序，文本段按小写排序，如 `dir2 < dir10`）。
pub fn natural_cmp(a: &str, b: &str) -> Ordering {
    let mut ai = a.chars().peekable();
    let mut bi = b.chars().peekable();

    loop {
        match (ai.peek().copied(), bi.peek().copied()) {
            (None, None) => return Ordering::Equal,
            (None, Some(_)) => return Ordering::Less,
            (Some(_), None) => return Ordering::Greater,
            (Some(ac), Some(bc)) if ac.is_ascii_digit() && bc.is_ascii_digit() => {
                let mut an = 0_u128;
                let mut a_len = 0usize;
                while let Some(&c) = ai.peek() {
                    if !c.is_ascii_digit() {
                        break;
                    }
                    an = an.saturating_mul(10).saturating_add(u128::from((c as u8) - b'0'));
                    a_len += 1;
                    ai.next();
                }
                let mut bn = 0_u128;
                let mut b_len = 0usize;
                while let Some(&c) = bi.peek() {
                    if !c.is_ascii_digit() {
                        break;
                    }
                    bn = bn.saturating_mul(10).saturating_add(u128::from((c as u8) - b'0'));
                    b_len += 1;
                    bi.next();
                }
                let ord = an.cmp(&bn).then_with(|| a_len.cmp(&b_len));
                if ord != Ordering::Equal {
                    return ord;
                }
            }
            (Some(ac), Some(bc)) => {
                ai.next();
                bi.next();
                let ord = ac.to_lowercase().cmp(bc.to_lowercase());
                if ord != Ordering::Equal {
                    return ord;
                }
            }
        }
    }
}

/// 便于上层把路径字符串规范化后用于 `dir_tree_children` / `remove_dir` 查询。
pub fn normalize_dir_key(dir_path: &str) -> String {
    normalize_str_for_prefix(dir_path)
}
