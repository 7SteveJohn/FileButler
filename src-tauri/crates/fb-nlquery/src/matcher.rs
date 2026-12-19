//! 结构化搜索过滤条件判定（供全盘搜索四路结果下推复用）。

use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::model::{FileMeta, QueryFilters};

/// 是否包含任何结构化过滤条件。
pub fn has_active_filters(filters: &QueryFilters) -> bool {
    filters.exts.as_ref().is_some_and(|v| !v.is_empty())
        || filters.min_size.is_some()
        || filters.max_size.is_some()
        || filters.mtime_from.is_some()
        || filters.mtime_to.is_some()
        || filters.days.is_some()
        || filters.path_sub.as_ref().is_some_and(|s| !s.is_empty())
        || filters.category.as_ref().is_some_and(|s| !s.is_empty())
}

/// 判断单个文件元数据是否满足解析出的结构化过滤条件。
///
/// 语义与 `backend/nlquery.py::matches_filters` 保持 100% 一致：
/// - 时间过滤优先采用 `photo_time > 0`，否则回退 `mtime`，左闭右开 `[mtime_from, mtime_to)`；
/// - `days` 仅在 `mtime_from` 为空时生效，等价于 `now - days * 86400`；
/// - `path_sub` 做大小写不敏感子串匹配；
/// - `ext` 为空时自动从 `path` 后缀提取并去前导点转小写。
pub fn matches_filters(meta: &FileMeta<'_>, filters: &QueryFilters, now: Option<f64>) -> bool {
    if !has_active_filters(filters) {
        return true;
    }

    if let Some(exts) = filters.exts.as_deref().filter(|e| !e.is_empty()) {
        let ext_owned;
        let ext = if !meta.ext.is_empty() {
            ext_owned = meta.ext.trim_start_matches('.').to_lowercase();
            ext_owned.as_str()
        } else {
            ext_owned = Path::new(meta.path)
                .extension()
                .and_then(|s| s.to_str())
                .map(str::to_lowercase)
                .unwrap_or_default();
            ext_owned.as_str()
        };
        if !exts.iter().any(|e| e == ext) {
            return false;
        }
    }

    if let Some(cat) = filters.category.as_deref().filter(|c| !c.is_empty()) {
        if meta.category != cat {
            return false;
        }
    }

    if let Some(size) = meta.size {
        if let Some(min_sz) = filters.min_size {
            if size < min_sz {
                return false;
            }
        }
        if let Some(max_sz) = filters.max_size {
            if size > max_sz {
                return false;
            }
        }
    }

    if let Some(path_sub) = filters.path_sub.as_deref().filter(|p| !p.is_empty()) {
        if !meta
            .path
            .to_lowercase()
            .contains(&path_sub.to_lowercase())
        {
            return false;
        }
    }

    let mut mtime_from = filters.mtime_from;
    let mtime_to = filters.mtime_to;
    if mtime_from.is_none() {
        if let Some(days) = filters.days.filter(|&d| d > 0) {
            let now_ts = now.unwrap_or_else(|| {
                SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0)
            });
            mtime_from = Some(now_ts - f64::from(days) * 86_400.0);
        }
    }

    if mtime_from.is_some() || mtime_to.is_some() {
        let eff_t = if meta.photo_time > 0.0 {
            meta.photo_time
        } else {
            meta.mtime
        };
        if eff_t > 0.0 {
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
    }

    true
}
