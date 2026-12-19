//! `user.db` 核心用户资产仓储（完全对齐既有前端与 Python JSON 字段契约）。
//!
//! 覆盖全部 `user.db` 业务表：
//! - `settings`（含 `ui_*` 偏好、`search_history`、`saved_searches`）
//! - `favorites`
//! - `tags` & `file_tags`
//! - `exclude_rules`
//! - `organize_templates`
//! - `rules`
//! - `operations`
//! - `qa_sessions` & `qa_messages`
//! - `weekly_reports`
//! - `sync_outbox`（供 Rust 移动/删除文件后入队，Sidecar 消费同步 `content.db`/`knowledge.db`）

use std::collections::BTreeMap;
use std::path::{Component, Path, PathBuf};
use std::str::FromStr;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::error::{StorageError, StorageResult};
use crate::pool::MultiDbManager;
use crate::schema::DbKind;

/// 允许通过 `get_ui_state` / `set_ui_state` 读写的白名单键（与 `backend/api.py` 完全一致）。
pub const UI_STATE_KEYS: &[&str] = &[
    "theme",
    "last_view",
    "sider_collapsed",
    "view_mode",
    "onboarded",
    "lang",
    "index_mode",
];

const SEARCH_HISTORY_KEY: &str = "search_history";
const SAVED_SEARCHES_KEY: &str = "saved_searches";
const MAX_SEARCH_HISTORY: usize = 20;
const MAX_SEARCH_HISTORY_CHARS: usize = 100;
const MAX_SAVED_SEARCHES: usize = 20;
const MAX_SAVED_SEARCH_NAME_CHARS: usize = 30;
const MAX_TEMPLATE_NAME_CHARS: usize = 40;
const MAX_QA_TITLE_CHARS: usize = 60;
const MAX_QA_AUTO_TITLE_CHARS: usize = 40;

// ---------------------------------------------------------------------------
// 领域数据结构（JSON 字段名与既有前端 / Python 100% 兼容）
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FavoriteItem {
    pub path: String,
    pub note: String,
    pub created_at: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TagWithCount {
    pub id: i64,
    pub name: String,
    /// 该标签关联的文件数（保留既有字段名 `c`）。
    pub c: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TagItem {
    pub id: i64,
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedSearch {
    pub name: String,
    pub query: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExcludeRule {
    pub id: i64,
    pub path: String,
    pub added_at: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OrganizeTemplate {
    pub id: i64,
    pub name: String,
    pub target_root: String,
    pub images_by_year: i64,
    pub created_at: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomRule {
    pub id: i64,
    pub pattern: String,
    pub category: String,
    pub sub: String,
    pub enabled: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OperationRecord {
    pub id: i64,
    pub batch_id: String,
    pub ts: f64,
    pub action: String,
    pub src: String,
    pub dst: String,
    pub undone: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OperationBatchSummary {
    pub batch_id: String,
    pub ts: f64,
    pub n: i64,
    pub undone_n: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QaSessionSummary {
    pub id: i64,
    pub title: String,
    pub updated_at: f64,
    pub n_msgs: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QaMessage {
    pub id: i64,
    pub role: String,
    pub content: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sources: Option<Value>,
    pub ts: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WeeklyReport {
    pub id: i64,
    pub week_start: String,
    pub created_at: f64,
    pub data: String,
}

/// `sync_outbox` 事件类型（与 `contracts/schema-v2.sql` 及 `worker/storage/multi_db.py` 对齐）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OutboxKind {
    PathMoved,
    PathRemoved,
    DirRemoved,
}

impl OutboxKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            OutboxKind::PathMoved => "path_moved",
            OutboxKind::PathRemoved => "path_removed",
            OutboxKind::DirRemoved => "dir_removed",
        }
    }
}

impl FromStr for OutboxKind {
    type Err = StorageError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim() {
            "path_moved" => Ok(OutboxKind::PathMoved),
            "path_removed" => Ok(OutboxKind::PathRemoved),
            "dir_removed" => Ok(OutboxKind::DirRemoved),
            other => Err(StorageError::InvalidInput(format!(
                "无效 outbox 事件类型：{other}（允许值：path_moved | path_removed | dir_removed）"
            ))),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SyncOutboxEvent {
    pub id: i64,
    pub kind: String,
    pub src_path: String,
    pub dst_path: String,
    pub ts: f64,
    pub acked_by_worker: i64,
}

// ---------------------------------------------------------------------------
// UserRepo 实现
// ---------------------------------------------------------------------------

/// `user.db` 用户资产仓储。
#[derive(Clone)]
pub struct UserRepo {
    db: Arc<MultiDbManager>,
}

impl UserRepo {
    pub fn new(db: Arc<MultiDbManager>) -> Self {
        Self { db }
    }

    pub fn db(&self) -> &Arc<MultiDbManager> {
        &self.db
    }

    // ---------- 1. settings & ui_state ----------

    pub fn get_setting(&self, key: &str) -> StorageResult<Option<String>> {
        let key = key.to_string();
        self.db.read(DbKind::User, move |conn| {
            let val = conn
                .query_row(
                    "SELECT value FROM settings WHERE key = ?1",
                    params![key],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()?
                .flatten();
            Ok(val)
        })
    }

    pub fn set_setting(&self, key: &str, value: &str) -> StorageResult<()> {
        let key = key.to_string();
        let value = value.to_string();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![key, value],
            )?;
            Ok(())
        })
    }

    pub fn delete_setting(&self, key: &str) -> StorageResult<bool> {
        let key = key.to_string();
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute("DELETE FROM settings WHERE key = ?1", params![key])?;
            Ok(n > 0)
        })
    }

    /// 读取白名单内的前端 UI 偏好（对应 `settings` 表 `ui_<key>`）。
    pub fn get_ui_state(&self) -> StorageResult<BTreeMap<String, String>> {
        self.db.read(DbKind::User, |conn| {
            let mut out = BTreeMap::new();
            let mut stmt = conn.prepare("SELECT value FROM settings WHERE key = ?1")?;
            for &k in UI_STATE_KEYS {
                let db_key = format!("ui_{k}");
                if let Some(Some(val)) = stmt
                    .query_row(params![db_key], |row| row.get::<_, Option<String>>(0))
                    .optional()?
                {
                    out.insert(k.to_string(), val);
                }
            }
            Ok(out)
        })
    }

    /// 写入白名单内的前端 UI 偏好（非法键返回 `StorageError::InvalidInput`）。
    pub fn set_ui_state(&self, key: &str, value: &str) -> StorageResult<()> {
        if !UI_STATE_KEYS.contains(&key) {
            return Err(StorageError::InvalidInput(format!("未知的状态项：{key}")));
        }
        self.set_setting(&format!("ui_{key}"), value)
    }

    // ---------- 2. favorites ----------

    pub fn list_favorites(&self) -> StorageResult<Vec<FavoriteItem>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT path, COALESCE(note, '') AS note, COALESCE(created_at, 0.0) AS created_at \
                 FROM favorites ORDER BY created_at DESC",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(FavoriteItem {
                        path: row.get(0)?,
                        note: row.get(1)?,
                        created_at: row.get(2)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn add_favorite(&self, path: &str, note: &str) -> StorageResult<()> {
        let norm = normalize_user_path(path)?;
        let note = note.to_string();
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT OR IGNORE INTO favorites(path, note, created_at) VALUES(?1, ?2, ?3)",
                params![norm, note, now],
            )?;
            Ok(())
        })
    }

    pub fn remove_favorite(&self, path: &str) -> StorageResult<bool> {
        let norm = normalize_user_path(path)?;
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute("DELETE FROM favorites WHERE path = ?1", params![norm])?;
            Ok(n > 0)
        })
    }

    /// 修改收藏备注（纯空白按空处理）；路径未在收藏夹中时返回 `Ok(false)`（不隐式新建）。
    pub fn set_favorite_note(&self, path: &str, note: &str) -> StorageResult<bool> {
        let norm = normalize_user_path(path)?;
        let cleaned = note.trim().to_string();
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute(
                "UPDATE favorites SET note = ?1 WHERE path = ?2",
                params![cleaned, norm],
            )?;
            Ok(n > 0)
        })
    }

    pub fn is_favorite(&self, path: &str) -> StorageResult<bool> {
        let norm = normalize_user_path(path)?;
        self.db.read(DbKind::User, move |conn| {
            let found = conn
                .query_row(
                    "SELECT 1 FROM favorites WHERE path = ?1",
                    params![norm],
                    |_| Ok(()),
                )
                .optional()?
                .is_some();
            Ok(found)
        })
    }

    // ---------- 3. tags & file_tags ----------

    pub fn list_tags(&self) -> StorageResult<Vec<TagWithCount>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT t.id, t.name, COUNT(ft.path) AS c \
                 FROM tags t \
                 LEFT JOIN file_tags ft ON ft.tag_id = t.id \
                 GROUP BY t.id \
                 ORDER BY t.name",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(TagWithCount {
                        id: row.get(0)?,
                        name: row.get(1)?,
                        c: row.get(2)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn add_tag(&self, name: &str) -> StorageResult<i64> {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            return Err(StorageError::InvalidInput("标签名不能为空".into()));
        }
        let name_owned = trimmed.to_string();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT OR IGNORE INTO tags(name) VALUES(?1)",
                params![name_owned],
            )?;
            let id: i64 = tx.query_row(
                "SELECT id FROM tags WHERE name = ?1",
                params![name_owned],
                |row| row.get(0),
            )?;
            Ok(id)
        })
    }

    pub fn rename_tag(&self, tag_id: i64, name: &str) -> StorageResult<()> {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            return Err(StorageError::InvalidInput("标签名不能为空".into()));
        }
        let name_owned = trimmed.to_string();
        self.db.write(DbKind::User, move |tx| {
            let dup = tx
                .query_row(
                    "SELECT 1 FROM tags WHERE name = ?1",
                    params![name_owned],
                    |_| Ok(()),
                )
                .optional()?
                .is_some();
            if dup {
                return Err(StorageError::InvalidInput("同名标签已存在".into()));
            }
            tx.execute(
                "UPDATE tags SET name = ?1 WHERE id = ?2",
                params![name_owned, tag_id],
            )?;
            Ok(())
        })
    }

    pub fn delete_tag(&self, tag_id: i64) -> StorageResult<()> {
        self.db.write(DbKind::User, move |tx| {
            tx.execute("DELETE FROM file_tags WHERE tag_id = ?1", params![tag_id])?;
            tx.execute("DELETE FROM tags WHERE id = ?1", params![tag_id])?;
            Ok(())
        })
    }

    pub fn list_file_tags(&self, path: &str) -> StorageResult<Vec<TagItem>> {
        let norm = normalize_user_path(path)?;
        self.db.read(DbKind::User, move |conn| {
            let mut stmt = conn.prepare(
                "SELECT t.id, t.name \
                 FROM file_tags ft \
                 JOIN tags t ON t.id = ft.tag_id \
                 WHERE ft.path = ?1 \
                 ORDER BY t.name",
            )?;
            let rows = stmt
                .query_map(params![norm], |row| {
                    Ok(TagItem {
                        id: row.get(0)?,
                        name: row.get(1)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn set_file_tags(&self, path: &str, tag_ids: &[i64]) -> StorageResult<()> {
        let norm = normalize_user_path(path)?;
        let ids: Vec<i64> = tag_ids.to_vec();
        self.db.write(DbKind::User, move |tx| {
            tx.execute("DELETE FROM file_tags WHERE path = ?1", params![norm])?;
            for tid in ids {
                tx.execute(
                    "INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?1, ?2)",
                    params![norm, tid],
                )?;
            }
            Ok(())
        })
    }

    // ---------- 4. search_history & saved_searches (存 settings JSON 键) ----------

    pub fn get_search_history(&self) -> StorageResult<Vec<String>> {
        let raw = self.get_setting(SEARCH_HISTORY_KEY)?;
        Ok(parse_json_vec_or_empty(raw.as_deref()))
    }

    pub fn save_search_history(&self, query: &str) -> StorageResult<Vec<String>> {
        let trimmed = query.trim();
        if trimmed.is_empty() || trimmed.chars().count() > MAX_SEARCH_HISTORY_CHARS {
            return self.get_search_history();
        }
        let q = trimmed.to_string();
        self.db.write(DbKind::User, move |tx| {
            let raw = tx
                .query_row(
                    "SELECT value FROM settings WHERE key = ?1",
                    params![SEARCH_HISTORY_KEY],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()?
                .flatten();
            let mut hist: Vec<String> = parse_json_vec_or_empty(raw.as_deref());
            hist.retain(|x| x != &q);
            hist.insert(0, q);
            hist.truncate(MAX_SEARCH_HISTORY);
            let serialized = serde_json::to_string(&hist)?;
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![SEARCH_HISTORY_KEY, serialized],
            )?;
            Ok(hist)
        })
    }

    pub fn delete_search_history(&self, query: &str) -> StorageResult<Vec<String>> {
        let q = query.trim().to_string();
        self.db.write(DbKind::User, move |tx| {
            let raw = tx
                .query_row(
                    "SELECT value FROM settings WHERE key = ?1",
                    params![SEARCH_HISTORY_KEY],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()?
                .flatten();
            let mut hist: Vec<String> = parse_json_vec_or_empty(raw.as_deref());
            hist.retain(|x| x != &q);
            let serialized = serde_json::to_string(&hist)?;
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![SEARCH_HISTORY_KEY, serialized],
            )?;
            Ok(hist)
        })
    }

    pub fn clear_search_history(&self) -> StorageResult<()> {
        self.set_setting(SEARCH_HISTORY_KEY, "[]")
    }

    pub fn list_saved_searches(&self) -> StorageResult<Vec<SavedSearch>> {
        let raw = self.get_setting(SAVED_SEARCHES_KEY)?;
        Ok(parse_json_vec_or_empty(raw.as_deref()))
    }

    pub fn save_search(&self, name: &str, query: &str) -> StorageResult<()> {
        let clean_name = truncate_chars(name.trim(), MAX_SAVED_SEARCH_NAME_CHARS);
        let clean_query = query.trim().to_string();
        if clean_name.is_empty() || clean_query.is_empty() {
            return Err(StorageError::InvalidInput("名称和搜索条件不能为空".into()));
        }
        self.db.write(DbKind::User, move |tx| {
            let raw = tx
                .query_row(
                    "SELECT value FROM settings WHERE key = ?1",
                    params![SAVED_SEARCHES_KEY],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()?
                .flatten();
            let mut items: Vec<SavedSearch> = parse_json_vec_or_empty(raw.as_deref());
            items.retain(|x| x.name != clean_name);
            items.insert(
                0,
                SavedSearch {
                    name: clean_name,
                    query: clean_query,
                },
            );
            items.truncate(MAX_SAVED_SEARCHES);
            let serialized = serde_json::to_string(&items)?;
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![SAVED_SEARCHES_KEY, serialized],
            )?;
            Ok(())
        })
    }

    pub fn delete_saved_search(&self, name: &str) -> StorageResult<()> {
        let target = name.to_string();
        self.db.write(DbKind::User, move |tx| {
            let raw = tx
                .query_row(
                    "SELECT value FROM settings WHERE key = ?1",
                    params![SAVED_SEARCHES_KEY],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()?
                .flatten();
            let mut items: Vec<SavedSearch> = parse_json_vec_or_empty(raw.as_deref());
            items.retain(|x| x.name != target);
            let serialized = serde_json::to_string(&items)?;
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![SAVED_SEARCHES_KEY, serialized],
            )?;
            Ok(())
        })
    }

    // ---------- 5. exclude_rules ----------

    pub fn list_excludes(&self) -> StorageResult<Vec<ExcludeRule>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT id, path, COALESCE(added_at, 0.0) AS added_at \
                 FROM exclude_rules ORDER BY id",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(ExcludeRule {
                        id: row.get(0)?,
                        path: row.get(1)?,
                        added_at: row.get(2)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn add_exclude(&self, path: &str) -> StorageResult<i64> {
        let norm = normalize_user_path(path)?;
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT OR IGNORE INTO exclude_rules(path, added_at) VALUES(?1, ?2)",
                params![norm, now],
            )?;
            let id: i64 = tx.query_row(
                "SELECT id FROM exclude_rules WHERE path = ?1",
                params![norm],
                |row| row.get(0),
            )?;
            Ok(id)
        })
    }

    pub fn remove_exclude(&self, rule_id: i64) -> StorageResult<bool> {
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute("DELETE FROM exclude_rules WHERE id = ?1", params![rule_id])?;
            Ok(n > 0)
        })
    }

    // ---------- 6. organize_templates ----------

    pub fn list_templates(&self) -> StorageResult<Vec<OrganizeTemplate>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT id, COALESCE(name, '') AS name, COALESCE(target_root, '') AS target_root, \
                 COALESCE(images_by_year, 1) AS images_by_year, COALESCE(created_at, 0.0) AS created_at \
                 FROM organize_templates ORDER BY id DESC",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(OrganizeTemplate {
                        id: row.get(0)?,
                        name: row.get(1)?,
                        target_root: row.get(2)?,
                        images_by_year: row.get(3)?,
                        created_at: row.get(4)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn save_template(
        &self,
        name: &str,
        target_root: &str,
        images_by_year: bool,
    ) -> StorageResult<i64> {
        let clean_name = truncate_chars(name.trim(), MAX_TEMPLATE_NAME_CHARS);
        if clean_name.is_empty() {
            return Err(StorageError::InvalidInput("模板名称不能为空".into()));
        }
        let root = target_root.to_string();
        let by_year: i64 = if images_by_year { 1 } else { 0 };
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO organize_templates(name, target_root, images_by_year, created_at) \
                 VALUES(?1, ?2, ?3, ?4) \
                 ON CONFLICT(name) DO UPDATE SET \
                     target_root = excluded.target_root, \
                     images_by_year = excluded.images_by_year",
                params![clean_name, root, by_year, now],
            )?;
            let id: i64 = tx.query_row(
                "SELECT id FROM organize_templates WHERE name = ?1",
                params![clean_name],
                |row| row.get(0),
            )?;
            Ok(id)
        })
    }

    pub fn delete_template(&self, template_id: i64) -> StorageResult<bool> {
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute(
                "DELETE FROM organize_templates WHERE id = ?1",
                params![template_id],
            )?;
            Ok(n > 0)
        })
    }

    // ---------- 7. rules ----------

    pub fn list_rules(&self) -> StorageResult<Vec<CustomRule>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT id, pattern, category, COALESCE(sub, '') AS sub, COALESCE(enabled, 1) AS enabled \
                 FROM rules WHERE enabled = 1 ORDER BY id",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(CustomRule {
                        id: row.get(0)?,
                        pattern: row.get(1)?,
                        category: row.get(2)?,
                        sub: row.get(3)?,
                        enabled: row.get(4)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    /// 新增或覆盖用户自定义扩展名分类规则（兼容 `schema-v2.sql` 无 `UNIQUE(pattern)` 约束）。
    pub fn add_rule(&self, pattern: &str, category: &str, sub: &str) -> StorageResult<i64> {
        let pat = pattern.trim().trim_start_matches('.').trim().to_ascii_lowercase();
        if pat.is_empty() {
            return Err(StorageError::InvalidInput("扩展名规则 pattern 不能为空".into()));
        }
        let cat = category.trim().to_string();
        if cat.is_empty() {
            return Err(StorageError::InvalidInput("规则分类 category 不能为空".into()));
        }
        let sub_owned = sub.to_string();
        self.db.write(DbKind::User, move |tx| {
            let existing: Option<i64> = tx
                .query_row(
                    "SELECT id FROM rules WHERE pattern = ?1 ORDER BY id DESC LIMIT 1",
                    params![pat],
                    |row| row.get(0),
                )
                .optional()?;
            if let Some(id) = existing {
                tx.execute(
                    "UPDATE rules SET category = ?1, sub = ?2, enabled = 1 WHERE id = ?3",
                    params![cat, sub_owned, id],
                )?;
                // 若历史迁移存在同 pattern 的冗余旧行，顺手清理以保持唯一语义
                tx.execute(
                    "DELETE FROM rules WHERE pattern = ?1 AND id <> ?2",
                    params![pat, id],
                )?;
                Ok(id)
            } else {
                tx.execute(
                    "INSERT INTO rules(pattern, category, sub, enabled) VALUES(?1, ?2, ?3, 1)",
                    params![pat, cat, sub_owned],
                )?;
                Ok(tx.last_insert_rowid())
            }
        })
    }

    pub fn delete_rule_by_id(&self, rule_id: i64) -> StorageResult<bool> {
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute("DELETE FROM rules WHERE id = ?1", params![rule_id])?;
            Ok(n > 0)
        })
    }

    pub fn delete_rule_by_pattern(&self, pattern: &str) -> StorageResult<usize> {
        let pat = pattern.trim().trim_start_matches('.').trim().to_ascii_lowercase();
        if pat.is_empty() {
            return Ok(0);
        }
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute("DELETE FROM rules WHERE pattern = ?1", params![pat])?;
            Ok(n)
        })
    }

    // ---------- 8. operations ----------

    pub fn log_operation(
        &self,
        batch_id: &str,
        action: &str,
        src: &str,
        dst: &str,
    ) -> StorageResult<i64> {
        if batch_id.trim().is_empty() {
            return Err(StorageError::InvalidInput("batch_id 不能为空".into()));
        }
        let batch_id = batch_id.to_string();
        let action = action.to_string();
        let src = src.to_string();
        let dst = dst.to_string();
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO operations(batch_id, ts, action, src, dst, undone) \
                 VALUES(?1, ?2, ?3, ?4, ?5, 0)",
                params![batch_id, now, action, src, dst],
            )?;
            Ok(tx.last_insert_rowid())
        })
    }

    pub fn list_operations(
        &self,
        batch_id: Option<&str>,
        limit: usize,
    ) -> StorageResult<Vec<OperationRecord>> {
        let bid = batch_id.map(|s| s.to_string());
        let lim = limit.max(1) as i64;
        self.db.read(DbKind::User, move |conn| {
            let map_row = |row: &rusqlite::Row<'_>| -> rusqlite::Result<OperationRecord> {
                Ok(OperationRecord {
                    id: row.get(0)?,
                    batch_id: row.get(1)?,
                    ts: row.get(2)?,
                    action: row.get(3)?,
                    src: row.get(4)?,
                    dst: row.get(5)?,
                    undone: row.get(6)?,
                })
            };
            if let Some(b) = bid {
                let mut stmt = conn.prepare(
                    "SELECT id, batch_id, COALESCE(ts, 0.0), COALESCE(action, ''), \
                     COALESCE(src, ''), COALESCE(dst, ''), COALESCE(undone, 0) \
                     FROM operations WHERE batch_id = ?1 AND undone = 0 ORDER BY id DESC",
                )?;
                let rows = stmt
                    .query_map(params![b], map_row)?
                    .collect::<Result<Vec<_>, _>>()?;
                Ok(rows)
            } else {
                let mut stmt = conn.prepare(
                    "SELECT id, batch_id, COALESCE(ts, 0.0), COALESCE(action, ''), \
                     COALESCE(src, ''), COALESCE(dst, ''), COALESCE(undone, 0) \
                     FROM operations ORDER BY id DESC LIMIT ?1",
                )?;
                let rows = stmt
                    .query_map(params![lim], map_row)?
                    .collect::<Result<Vec<_>, _>>()?;
                Ok(rows)
            }
        })
    }

    pub fn list_batches(&self, limit: usize) -> StorageResult<Vec<OperationBatchSummary>> {
        let lim = limit.max(1) as i64;
        self.db.read(DbKind::User, move |conn| {
            let mut stmt = conn.prepare(
                "SELECT batch_id, COALESCE(MIN(ts), 0.0) AS ts, COUNT(*) AS n, \
                 COALESCE(SUM(undone), 0) AS undone_n \
                 FROM operations GROUP BY batch_id ORDER BY ts DESC LIMIT ?1",
            )?;
            let rows = stmt
                .query_map(params![lim], |row| {
                    Ok(OperationBatchSummary {
                        batch_id: row.get(0)?,
                        ts: row.get(1)?,
                        n: row.get(2)?,
                        undone_n: row.get(3)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn mark_batch_undone(&self, batch_id: &str) -> StorageResult<usize> {
        let bid = batch_id.to_string();
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute(
                "UPDATE operations SET undone = 1 WHERE batch_id = ?1",
                params![bid],
            )?;
            Ok(n)
        })
    }

    pub fn mark_batch_redone(&self, batch_id: &str) -> StorageResult<usize> {
        let bid = batch_id.to_string();
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute(
                "UPDATE operations SET undone = 0 WHERE batch_id = ?1",
                params![bid],
            )?;
            Ok(n)
        })
    }

    // ---------- 9. qa_sessions & qa_messages ----------

    pub fn qa_new_session(&self, title: &str) -> StorageResult<i64> {
        let base = if title.trim().is_empty() {
            "新对话"
        } else {
            title
        };
        let clean = truncate_chars(base, MAX_QA_TITLE_CHARS);
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO qa_sessions(title, created_at, updated_at) VALUES(?1, ?2, ?3)",
                params![clean, now, now],
            )?;
            Ok(tx.last_insert_rowid())
        })
    }

    pub fn qa_list_sessions(&self) -> StorageResult<Vec<QaSessionSummary>> {
        self.db.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT s.id, COALESCE(s.title, '') AS title, COALESCE(s.updated_at, 0.0) AS updated_at, \
                 (SELECT COUNT(*) FROM qa_messages m WHERE m.session_id = s.id) AS n_msgs \
                 FROM qa_sessions s ORDER BY s.updated_at DESC LIMIT 100",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(QaSessionSummary {
                        id: row.get(0)?,
                        title: row.get(1)?,
                        updated_at: row.get(2)?,
                        n_msgs: row.get(3)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn qa_messages(&self, session_id: i64) -> StorageResult<Vec<QaMessage>> {
        self.db.read(DbKind::User, move |conn| {
            let mut stmt = conn.prepare(
                "SELECT id, COALESCE(role, ''), COALESCE(content, ''), sources, COALESCE(ts, 0.0) \
                 FROM qa_messages WHERE session_id = ?1 ORDER BY id",
            )?;
            let rows = stmt
                .query_map(params![session_id], |row| {
                    let sources_raw: Option<String> = row.get(3)?;
                    let sources = sources_raw
                        .as_deref()
                        .filter(|s| !s.is_empty())
                        .and_then(|s| serde_json::from_str::<Value>(s).ok());
                    Ok(QaMessage {
                        id: row.get(0)?,
                        role: row.get(1)?,
                        content: row.get(2)?,
                        sources,
                        ts: row.get(4)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    /// 保存问答消息；若为该会话首条 `role == "user"` 消息，自动将前 40 字设为会话标题。
    pub fn qa_save_message(
        &self,
        session_id: i64,
        role: &str,
        content: &str,
        sources: Option<&Value>,
    ) -> StorageResult<i64> {
        let role_owned = role.to_string();
        let content_owned = content.to_string();
        let sources_json = match sources {
            Some(v) if !v.is_null() => Some(serde_json::to_string(v)?),
            _ => None,
        };
        let auto_title = truncate_chars(content, MAX_QA_AUTO_TITLE_CHARS);
        let now = now_unix_f64();

        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO qa_messages(session_id, role, content, sources, ts) \
                 VALUES(?1, ?2, ?3, ?4, ?5)",
                params![session_id, role_owned, content_owned, sources_json, now],
            )?;
            let msg_id = tx.last_insert_rowid();
            tx.execute(
                "UPDATE qa_sessions SET updated_at = ?1 WHERE id = ?2",
                params![now, session_id],
            )?;
            if role_owned == "user" {
                let count: i64 = tx.query_row(
                    "SELECT COUNT(*) FROM qa_messages WHERE session_id = ?1",
                    params![session_id],
                    |row| row.get(0),
                )?;
                if count <= 1 {
                    tx.execute(
                        "UPDATE qa_sessions SET title = ?1 WHERE id = ?2",
                        params![auto_title, session_id],
                    )?;
                }
            }
            Ok(msg_id)
        })
    }

    pub fn qa_delete_session(&self, session_id: i64) -> StorageResult<()> {
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "DELETE FROM qa_messages WHERE session_id = ?1",
                params![session_id],
            )?;
            tx.execute(
                "DELETE FROM qa_sessions WHERE id = ?1",
                params![session_id],
            )?;
            Ok(())
        })
    }

    // ---------- 10. weekly_reports ----------

    pub fn save_weekly_report(&self, week_start: &str, data: &str) -> StorageResult<i64> {
        let ws = week_start.trim().to_string();
        if ws.is_empty() {
            return Err(StorageError::InvalidInput("week_start 不能为空".into()));
        }
        let body = data.to_string();
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO weekly_reports(week_start, created_at, data) VALUES(?1, ?2, ?3) \
                 ON CONFLICT(week_start) DO UPDATE SET created_at = excluded.created_at, data = excluded.data",
                params![ws, now, body],
            )?;
            let id: i64 = tx.query_row(
                "SELECT id FROM weekly_reports WHERE week_start = ?1",
                params![ws],
                |row| row.get(0),
            )?;
            Ok(id)
        })
    }

    pub fn latest_weekly_report(&self) -> StorageResult<Option<WeeklyReport>> {
        self.db.read(DbKind::User, |conn| {
            let item = conn
                .query_row(
                    "SELECT id, COALESCE(week_start, ''), COALESCE(created_at, 0.0), COALESCE(data, '') \
                     FROM weekly_reports ORDER BY created_at DESC, id DESC LIMIT 1",
                    [],
                    |row| {
                        Ok(WeeklyReport {
                            id: row.get(0)?,
                            week_start: row.get(1)?,
                            created_at: row.get(2)?,
                            data: row.get(3)?,
                        })
                    },
                )
                .optional()?;
            Ok(item)
        })
    }

    // ---------- 11. sync_outbox（跨库路径同步发件箱） ----------

    /// 将路径变更事件入队至 `user.db.sync_outbox`，供 Python Sidecar 消费补齐
    /// `content.db` 与 `knowledge.db`（Host 写、Worker 只读消费，严格遵守单写者铁律）。
    pub fn enqueue_outbox(
        &self,
        kind: OutboxKind,
        src_path: &str,
        dst_path: &str,
    ) -> StorageResult<i64> {
        let src = src_path.trim().to_string();
        if src.is_empty() {
            return Err(StorageError::InvalidInput("src_path 不能为空".into()));
        }
        let dst = dst_path.trim().to_string();
        let kind_str = kind.as_str();
        let now = now_unix_f64();
        self.db.write(DbKind::User, move |tx| {
            tx.execute(
                "INSERT INTO sync_outbox(kind, src_path, dst_path, ts, acked_by_worker) \
                 VALUES(?1, ?2, ?3, ?4, 0)",
                params![kind_str, src, dst, now],
            )?;
            Ok(tx.last_insert_rowid())
        })
    }

    /// 列出 `id > after_id` 且尚未确认的 `sync_outbox` 事件（按 `id ASC`）。
    pub fn list_pending_outbox(
        &self,
        after_id: i64,
        limit: usize,
    ) -> StorageResult<Vec<SyncOutboxEvent>> {
        let lim = limit.max(1) as i64;
        self.db.read(DbKind::User, move |conn| {
            let mut stmt = conn.prepare(
                "SELECT id, kind, src_path, COALESCE(dst_path, ''), ts, COALESCE(acked_by_worker, 0) \
                 FROM sync_outbox WHERE id > ?1 AND acked_by_worker = 0 ORDER BY id ASC LIMIT ?2",
            )?;
            let rows = stmt
                .query_map(params![after_id, lim], |row| {
                    Ok(SyncOutboxEvent {
                        id: row.get(0)?,
                        kind: row.get(1)?,
                        src_path: row.get(2)?,
                        dst_path: row.get(3)?,
                        ts: row.get(4)?,
                        acked_by_worker: row.get(5)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    /// 标记 `id <= max_id` 的事件已被 Sidecar 确认消费（仅 Host 可调用）。
    pub fn ack_outbox(&self, max_id: i64) -> StorageResult<usize> {
        self.db.write(DbKind::User, move |tx| {
            let n = tx.execute(
                "UPDATE sync_outbox SET acked_by_worker = 1 \
                 WHERE id <= ?1 AND acked_by_worker = 0",
                params![max_id],
            )?;
            Ok(n)
        })
    }
}

// ---------------------------------------------------------------------------
// 内部辅助函数
// ---------------------------------------------------------------------------

fn now_unix_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

fn parse_json_vec_or_empty<T: for<'de> Deserialize<'de>>(raw: Option<&str>) -> Vec<T> {
    raw.and_then(|s| serde_json::from_str::<Vec<T>>(s).ok())
        .unwrap_or_default()
}

/// 词法级路径规范化（行为等价于 Python `os.path.abspath`，不要求目标文件必须真实存在）。
fn normalize_user_path(raw: &str) -> StorageResult<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(StorageError::InvalidInput("路径不能为空".into()));
    }
    let p = Path::new(trimmed);
    let abs = if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir()?.join(p)
    };

    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    Ok(out.to_string_lossy().into_owned())
}
