//! 本地毫秒级大白话自然语言 + 极客语法搜索解析器（零模型、< 0.1ms）。
//!
//! 严格对齐 `backend/nlquery.py` 的解析顺序、边界约束与虚词剥离语义：
//! 1. 极客语法（`ext:` / `size:` / `dm:` / `path:` / `cat:` / `category:`）
//! 2. 自然语言时间词（长词优先）
//! 3. 自然语言大小词（最小值、最大值各自匹配，兼容中文紧接单位如「大于100M视频」）
//! 4. 自然语言格式词（ASCII 词受非 `[a-z0-9_]` 边界约束）
//! 5. 自然语言类别词（仅当尚未命中 `category` 与 `exts` 时）
//! 6. 带方位/结构词约束的目录提示（防误伤「新下载的文档」「需求文档」）
//! 7. 口语虚词与衔接字剥离（仅在命中自然语言条件或含明确口语引导词时执行）

use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

use chrono::{Datelike, Duration, Local, NaiveDate, TimeZone};
use regex::Regex;

use crate::model::{ChipValue, ParsedQuery, QueryChip, QueryFilters};

#[derive(Clone, Copy)]
enum TimeKind {
    RecentMonths,
    RecentWeeks,
    RecentDays,
    DayBeforeYesterday,
    Yesterday,
    Today,
    LastWeek,
    ThisWeek,
    LastMonth,
    ThisMonth,
    LastYear,
    ThisYear,
}

struct ExtRule {
    re: Regex,
    exts: &'static [&'static str],
    label: &'static str,
    check_ascii_boundary: bool,
}

struct CatRule {
    re: Regex,
    category: &'static str,
    label: &'static str,
}

struct DirRule {
    re: Regex,
    known_label: &'static str,
    cn_label: &'static str,
}

struct CompiledPatterns {
    geek_tok: Regex,
    geek_size: Regex,
    time_rules: Vec<(Regex, TimeKind, bool)>,
    size_min_prefix: Regex,
    size_min_suffix: Regex,
    size_max_prefix: Regex,
    size_max_suffix: Regex,
    ext_rules: Vec<ExtRule>,
    cat_rules: Vec<CatRule>,
    dir_rules: Vec<DirRule>,
    oral_cue: Regex,
    filler: Regex,
    punct: Regex,
}

fn patterns() -> &'static CompiledPatterns {
    static PATTERNS: OnceLock<CompiledPatterns> = OnceLock::new();
    PATTERNS.get_or_init(|| CompiledPatterns {
        geek_tok: Regex::new(r#"(\w+):(?:"([^"]+)"|([^\s]+))"#).expect("geek_tok regex"),
        geek_size: Regex::new(r"^([<>>=]+)\s*([\d.]+)\s*([kmgt]?b?)$").expect("geek_size regex"),
        time_rules: vec![
            (
                Regex::new(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*个?月")
                    .expect("recent_months"),
                TimeKind::RecentMonths,
                true,
            ),
            (
                Regex::new(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*(?:周|星期|礼拜)")
                    .expect("recent_weeks"),
                TimeKind::RecentWeeks,
                true,
            ),
            (
                Regex::new(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*天")
                    .expect("recent_days_1"),
                TimeKind::RecentDays,
                true,
            ),
            (
                Regex::new(r"([0-9一二两三四五六七八九十]+)\s*天(?:内|以内)")
                    .expect("recent_days_2"),
                TimeKind::RecentDays,
                true,
            ),
            (
                Regex::new(r"前天").expect("day_before_yesterday"),
                TimeKind::DayBeforeYesterday,
                false,
            ),
            (
                Regex::new(r"昨天|昨日").expect("yesterday"),
                TimeKind::Yesterday,
                false,
            ),
            (
                Regex::new(r"今天|今日").expect("today"),
                TimeKind::Today,
                false,
            ),
            (
                Regex::new(r"上个?(?:周|星期|礼拜)").expect("last_week"),
                TimeKind::LastWeek,
                false,
            ),
            (
                Regex::new(r"(?:本|这)个?(?:周|星期|礼拜)").expect("this_week"),
                TimeKind::ThisWeek,
                false,
            ),
            (
                Regex::new(r"上个月|上月").expect("last_month"),
                TimeKind::LastMonth,
                false,
            ),
            (
                Regex::new(r"本月|这个月").expect("this_month"),
                TimeKind::ThisMonth,
                false,
            ),
            (
                Regex::new(r"去年").expect("last_year"),
                TimeKind::LastYear,
                false,
            ),
            (
                Regex::new(r"今年").expect("this_year"),
                TimeKind::ThisYear,
                false,
            ),
        ],
        size_min_prefix: Regex::new(
            r"(?i)(?:大于等于|不小于|大于|超过|高于|至少)\s*(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)",
        )
        .expect("size_min_prefix"),
        size_min_suffix: Regex::new(
            r"(?i)(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)\s*(?:以上|及以上)",
        )
        .expect("size_min_suffix"),
        size_max_prefix: Regex::new(
            r"(?i)(?:小于等于|不超过|小于|低于|至多)\s*(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)",
        )
        .expect("size_max_prefix"),
        size_max_suffix: Regex::new(
            r"(?i)(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)\s*(?:以下|及以下|以内)",
        )
        .expect("size_max_suffix"),
        ext_rules: vec![
            ExtRule {
                re: Regex::new(r"(?i)pdf").expect("ext pdf"),
                exts: &["pdf"],
                label: "PDF",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"(?i)(?:word|docx)").expect("ext word"),
                exts: &["docx", "doc"],
                label: "Word",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"(?i)(?:excel|xlsx)|电子表格|表格").expect("ext excel"),
                exts: &["xlsx", "xls", "csv"],
                label: "表格",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"(?i)(?:pptx?|powerpoint)|幻灯片|演示文稿").expect("ext ppt"),
                exts: &["pptx", "ppt"],
                label: "PPT",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"(?i)markdown").expect("ext md"),
                exts: &["md"],
                label: "Markdown",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"(?i)压缩包|(?:zip|rar|7z)").expect("ext archive"),
                exts: &["zip", "rar", "7z", "tar", "gz"],
                label: "压缩包",
                check_ascii_boundary: true,
            },
            ExtRule {
                re: Regex::new(r"安装包").expect("ext installer"),
                exts: &["exe", "msi", "msix"],
                label: "安装包",
                check_ascii_boundary: false,
            },
        ],
        cat_rules: vec![
            CatRule {
                re: Regex::new(r"照片|相片|图片|截图|截屏").expect("cat image 1"),
                category: "图片",
                label: "图片",
            },
            CatRule {
                re: Regex::new(r"拍摄的|拍的").expect("cat image 2"),
                category: "图片",
                label: "图片",
            },
            CatRule {
                re: Regex::new(r"视频|录像|影片").expect("cat video"),
                category: "视频",
                label: "视频",
            },
            CatRule {
                re: Regex::new(r"录音|音频|音乐").expect("cat audio"),
                category: "音频",
                label: "音频",
            },
        ],
        dir_rules: vec![
            DirRule {
                re: Regex::new(r"桌面(?:上的?|里的?|目录|文件夹)|(?:^|\s)桌面的")
                    .expect("dir desktop"),
                known_label: "Desktop",
                cn_label: "桌面",
            },
            DirRule {
                re: Regex::new(r"下载(?:里的?|目录|文件夹)").expect("dir downloads"),
                known_label: "Downloads",
                cn_label: "下载",
            },
            DirRule {
                re: Regex::new(r"文档(?:里的?|目录|文件夹)").expect("dir documents"),
                known_label: "Documents",
                cn_label: "文档",
            },
            DirRule {
                re: Regex::new(r"图片(?:里的?|目录|文件夹)|相册(?:里的?|目录|文件夹)")
                    .expect("dir pictures"),
                known_label: "Pictures",
                cn_label: "图片目录",
            },
        ],
        oral_cue: Regex::new(r"帮我|那个|找一下|查一下|搜一下|拍的|带有|含有")
            .expect("oral_cue"),
        filler: Regex::new(
            r"帮我找一下|帮我查一下|帮我搜一下|帮我找|帮我查|帮我搜|找一下|查一下|搜一下|那个|这个|那些|这些|带有|含有|包含|关于|拍摄的|拍的|下载的|保存的|里的|中的|上的|文件|资料|东西",
        )
        .expect("filler"),
        punct: Regex::new(r"[，。、？！,?!]+").expect("punct"),
    })
}

fn cn_digit(c: char) -> Option<u32> {
    match c {
        '一' => Some(1),
        '二' | '两' => Some(2),
        '三' => Some(3),
        '四' => Some(4),
        '五' => Some(5),
        '六' => Some(6),
        '七' => Some(7),
        '八' => Some(8),
        '九' => Some(9),
        '十' => Some(10),
        _ => None,
    }
}

fn parse_int_cn(raw: &str) -> Option<u32> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if s.bytes().all(|b| b.is_ascii_digit()) {
        return s.parse::<u32>().ok();
    }
    let chars: Vec<char> = s.chars().collect();
    if chars.len() == 1 {
        return cn_digit(chars[0]);
    }
    if chars.len() == 2 {
        if chars[0] == '十' {
            return cn_digit(chars[1]).map(|v| 10 + v);
        }
        if chars[1] == '十' {
            return cn_digit(chars[0]).map(|v| v * 10);
        }
    }
    None
}

fn size_to_bytes(num_str: &str, unit_str: &str) -> Option<u64> {
    let val = num_str.parse::<f64>().ok()?;
    if !val.is_finite() || val < 0.0 {
        return None;
    }
    let mult: u64 = match unit_str.to_ascii_lowercase().as_str() {
        "" | "b" => 1,
        "k" | "kb" => 1_u64 << 10,
        "m" | "mb" => 1_u64 << 20,
        "g" | "gb" => 1_u64 << 30,
        "t" | "tb" => 1_u64 << 40,
        _ => 1,
    };
    Some((val * mult as f64) as u64)
}

fn fmt_size_label(num_str: &str, unit_str: &str, prefix: &str) -> String {
    let mut u = if unit_str.is_empty() {
        "B".to_string()
    } else {
        unit_str.to_ascii_uppercase()
    };
    if u.len() == 1 && u != "B" {
        u.push('B');
    }
    format!("{prefix}{num_str}{u}")
}

fn is_ascii_ident_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_'
}

fn has_valid_right_boundary(text: &str, end: usize) -> bool {
    match text[end..].chars().next() {
        Some(c) => !is_ascii_ident_char(c),
        None => true,
    }
}

fn has_valid_left_boundary(text: &str, start: usize) -> bool {
    match text[..start].chars().next_back() {
        Some(c) => !is_ascii_ident_char(c),
        None => true,
    }
}

fn day_start_ts(date: NaiveDate) -> f64 {
    let naive = date.and_hms_opt(0, 0, 0).expect("valid midnight");
    Local
        .from_local_datetime(&naive)
        .earliest()
        .or_else(|| Local.from_local_datetime(&naive).latest())
        .map(|dt| dt.timestamp() as f64)
        .unwrap_or(0.0)
}

fn resolve_time_range(kind: TimeKind, now_ts: f64, n: Option<u32>) -> Option<(f64, Option<f64>, String)> {
    let secs = now_ts.floor() as i64;
    let nanos = ((now_ts - secs as f64) * 1_000_000_000.0).clamp(0.0, 999_999_999.0) as u32;
    let dt = Local
        .timestamp_opt(secs, nanos)
        .single()
        .unwrap_or_else(Local::now);
    let today = dt.date_naive();

    match kind {
        TimeKind::Today => {
            let t0 = day_start_ts(today);
            Some((t0, Some(t0 + 86_400.0), "今天".to_string()))
        }
        TimeKind::Yesterday => {
            let t1 = day_start_ts(today);
            Some((t1 - 86_400.0, Some(t1), "昨天".to_string()))
        }
        TimeKind::DayBeforeYesterday => {
            let t2 = day_start_ts(today) - 86_400.0;
            Some((t2 - 86_400.0, Some(t2), "前天".to_string()))
        }
        TimeKind::ThisWeek => {
            let offset = i64::from(today.weekday().num_days_from_monday());
            let mon = today - Duration::days(offset);
            let t0 = day_start_ts(mon);
            Some((t0, Some(t0 + 7.0 * 86_400.0), "本周".to_string()))
        }
        TimeKind::LastWeek => {
            let offset = i64::from(today.weekday().num_days_from_monday());
            let this_mon = today - Duration::days(offset);
            let last_mon = this_mon - Duration::days(7);
            Some((
                day_start_ts(last_mon),
                Some(day_start_ts(this_mon)),
                "上周".to_string(),
            ))
        }
        TimeKind::ThisMonth => {
            let first = NaiveDate::from_ymd_opt(today.year(), today.month(), 1)?;
            let nxt = if today.month() == 12 {
                NaiveDate::from_ymd_opt(today.year() + 1, 1, 1)?
            } else {
                NaiveDate::from_ymd_opt(today.year(), today.month() + 1, 1)?
            };
            Some((day_start_ts(first), Some(day_start_ts(nxt)), "本月".to_string()))
        }
        TimeKind::LastMonth => {
            let first_this = NaiveDate::from_ymd_opt(today.year(), today.month(), 1)?;
            let first_last = if today.month() == 1 {
                NaiveDate::from_ymd_opt(today.year() - 1, 12, 1)?
            } else {
                NaiveDate::from_ymd_opt(today.year(), today.month() - 1, 1)?
            };
            Some((
                day_start_ts(first_last),
                Some(day_start_ts(first_this)),
                "上个月".to_string(),
            ))
        }
        TimeKind::ThisYear => {
            let y0 = NaiveDate::from_ymd_opt(today.year(), 1, 1)?;
            let y1 = NaiveDate::from_ymd_opt(today.year() + 1, 1, 1)?;
            Some((day_start_ts(y0), Some(day_start_ts(y1)), "今年".to_string()))
        }
        TimeKind::LastYear => {
            let y0 = NaiveDate::from_ymd_opt(today.year() - 1, 1, 1)?;
            let y1 = NaiveDate::from_ymd_opt(today.year(), 1, 1)?;
            Some((day_start_ts(y0), Some(day_start_ts(y1)), "去年".to_string()))
        }
        TimeKind::RecentDays => {
            let count = n.filter(|&v| v > 0)?;
            Some((
                now_ts - f64::from(count) * 86_400.0,
                None,
                format!("近{count}天"),
            ))
        }
        TimeKind::RecentWeeks => {
            let count = n.filter(|&v| v > 0)?;
            Some((
                now_ts - f64::from(count) * 7.0 * 86_400.0,
                None,
                format!("近{count}周"),
            ))
        }
        TimeKind::RecentMonths => {
            let count = n.filter(|&v| v > 0)?;
            Some((
                now_ts - f64::from(count) * 30.0 * 86_400.0,
                None,
                format!("近{count}个月"),
            ))
        }
    }
}

/// 默认目录提示解析：尝试映射到本机用户目录（含 OneDrive 重定向兜底），失败回退英文目录名。
pub fn default_dir_hint_resolver(known_label: &str) -> String {
    if let Some(home) = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")) {
        let direct = PathBuf::from(&home).join(known_label);
        if direct.is_dir() {
            return direct.to_string_lossy().into_owned();
        }
    }
    if let Some(onedrive) = std::env::var_os("OneDrive") {
        let redirected = PathBuf::from(onedrive).join(known_label);
        if redirected.is_dir() {
            return redirected.to_string_lossy().into_owned();
        }
    }
    known_label.to_string()
}

fn is_leading_particle(c: char) -> bool {
    matches!(c, '带' | '含' | '有' | '的' | '里' | '中' | '上')
}

fn is_trailing_particle(c: char) -> bool {
    matches!(c, '的' | '里' | '中' | '上')
}

/// 等价于 Python `re.sub(r"(?:^|\s)(?:带|含|有|的|里|中|上)(?=\S)", " ", s)`。
fn strip_leading_particles(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if i == 0
            && is_leading_particle(chars[0])
            && chars.get(1).is_some_and(|c| !c.is_whitespace())
        {
            out.push(' ');
            i += 1;
        } else if chars[i].is_whitespace()
            && i + 2 < chars.len()
            && is_leading_particle(chars[i + 1])
            && !chars[i + 2].is_whitespace()
        {
            out.push(' ');
            i += 2;
        } else {
            out.push(chars[i]);
            i += 1;
        }
    }
    out
}

/// 等价于 Python `re.sub(r"(?:的|里|中|上)(?=\s|$)", " ", s)`。
fn strip_trailing_particles(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    for (i, &ch) in chars.iter().enumerate() {
        let followed_by_ws_or_end = chars.get(i + 1).is_none_or(|c| c.is_whitespace());
        if is_trailing_particle(ch) && followed_by_ws_or_end {
            out.push(' ');
        } else {
            out.push(ch);
        }
    }
    out
}

fn remove_span_with_space(s: &str, start: usize, end: usize) -> String {
    let mut out = String::with_capacity(s.len() - (end - start) + 1);
    out.push_str(&s[..start]);
    out.push(' ');
    out.push_str(&s[end..]);
    out
}

fn current_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn find_size_match(
    rest: &str,
    prefix_re: &Regex,
    suffix_re: &Regex,
) -> Option<(usize, usize, String, String)> {
    for caps in prefix_re.captures_iter(rest) {
        let m = caps.get(0)?;
        if has_valid_right_boundary(rest, m.end()) {
            return Some((
                m.start(),
                m.end(),
                caps.get(1)?.as_str().to_string(),
                caps.get(2)?.as_str().to_string(),
            ));
        }
    }
    if let Some(caps) = suffix_re.captures(rest) {
        let m = caps.get(0)?;
        return Some((
            m.start(),
            m.end(),
            caps.get(1)?.as_str().to_string(),
            caps.get(2)?.as_str().to_string(),
        ));
    }
    None
}

fn find_ext_match(rest: &str, rule: &ExtRule) -> Option<(usize, usize)> {
    for m in rule.re.find_iter(rest) {
        if rule.check_ascii_boundary
            && m.as_str().is_ascii()
            && (!has_valid_left_boundary(rest, m.start())
                || !has_valid_right_boundary(rest, m.end()))
        {
            continue;
        }
        return Some((m.start(), m.end()));
    }
    None
}

/// 解析自然语言 + 极客语法搜索词，使用本机默认目录提示解析器。
pub fn parse_natural_query(
    query: &str,
    now: Option<f64>,
    disabled_chips: &[String],
) -> ParsedQuery {
    parse_natural_query_with_dir_resolver(query, now, disabled_chips, default_dir_hint_resolver)
}

/// 解析自然语言 + 极客语法搜索词，允许调用方自定义已知目录解析器（例如 Win32 KnownFolder 或离线单测）。
pub fn parse_natural_query_with_dir_resolver<F>(
    query: &str,
    now: Option<f64>,
    disabled_chips: &[String],
    mut dir_resolver: F,
) -> ParsedQuery
where
    F: FnMut(&str) -> String,
{
    let raw = query.to_string();
    let mut filters = QueryFilters::default();
    let mut chips = Vec::new();

    if query.trim().is_empty() {
        return ParsedQuery {
            raw,
            text: String::new(),
            filters,
            chips,
            natural_hit: false,
        };
    }

    let disabled: HashSet<&str> = disabled_chips.iter().map(String::as_str).collect();
    let now_ts = now.unwrap_or_else(current_epoch_secs);
    let pats = patterns();
    let mut rest = raw.clone();
    let mut natural_hit = false;

    // 1. 先解析既有极客语法（ext:/size:/dm:/path:/cat:），100% 向后兼容
    for caps in pats.geek_tok.captures_iter(&raw) {
        let Some(full_m) = caps.get(0) else {
            continue;
        };
        let full_tok = full_m.as_str();
        let k = caps
            .get(1)
            .map(|m| m.as_str().to_lowercase())
            .unwrap_or_default();
        let val = caps
            .get(2)
            .or_else(|| caps.get(3))
            .map(|m| m.as_str())
            .unwrap_or("");

        match k.as_str() {
            "ext" => {
                let exts: Vec<String> = val
                    .split(',')
                    .filter(|e| !e.is_empty())
                    .map(|e| e.to_lowercase().trim_start_matches('.').to_string())
                    .collect();
                if !exts.is_empty() && !disabled.contains("ext") {
                    let upper_label = exts
                        .iter()
                        .map(|e| e.to_uppercase())
                        .collect::<Vec<_>>()
                        .join(",");
                    let joined = exts.join(",");
                    filters.exts = Some(exts);
                    chips.push(QueryChip {
                        key: "ext".to_string(),
                        chip_type: "ext".to_string(),
                        label: format!("格式: {upper_label}"),
                        value: ChipValue::Text(joined),
                    });
                }
                rest = rest.replacen(full_tok, " ", 1);
            }
            "size" => {
                let val_lc = val.to_ascii_lowercase();
                if let Some(sc) = pats.geek_size.captures(&val_lc) {
                    let op = sc.get(1).map_or("", |m| m.as_str());
                    let num = sc.get(2).map_or("", |m| m.as_str());
                    let unit = sc.get(3).map_or("", |m| m.as_str());
                    if let Some(sz) = size_to_bytes(num, unit) {
                        if op.contains('<') {
                            if !disabled.contains("max_size") {
                                filters.max_size = Some(sz);
                                chips.push(QueryChip {
                                    key: "max_size".to_string(),
                                    chip_type: "size".to_string(),
                                    label: format!("大小: {}", fmt_size_label(num, unit, "<")),
                                    value: ChipValue::Size(sz),
                                });
                            }
                        } else if !disabled.contains("min_size") {
                            filters.min_size = Some(sz);
                            chips.push(QueryChip {
                                key: "min_size".to_string(),
                                chip_type: "size".to_string(),
                                label: format!("大小: {}", fmt_size_label(num, unit, ">")),
                                value: ChipValue::Size(sz),
                            });
                        }
                        rest = rest.replacen(full_tok, " ", 1);
                    }
                }
            }
            "dm" => {
                let days = match val.to_lowercase().as_str() {
                    "today" | "今天" => Some(1_u32),
                    "yesterday" | "昨天" => Some(2_u32),
                    "week" | "本周" => Some(7_u32),
                    "month" | "本月" => Some(30_u32),
                    "year" => Some(365_u32),
                    _ => None,
                };
                if let Some(d) = days {
                    if !disabled.contains("time") {
                        filters.days = Some(d);
                        chips.push(QueryChip {
                            key: "time".to_string(),
                            chip_type: "time".to_string(),
                            label: format!("时间: 近{d}天"),
                            value: ChipValue::Text(val.to_string()),
                        });
                    }
                    rest = rest.replacen(full_tok, " ", 1);
                }
            }
            "path" => {
                if !disabled.contains("path") {
                    filters.path_sub = Some(val.to_string());
                    chips.push(QueryChip {
                        key: "path".to_string(),
                        chip_type: "path".to_string(),
                        label: format!("目录: {val}"),
                        value: ChipValue::Text(val.to_string()),
                    });
                }
                rest = rest.replacen(full_tok, " ", 1);
            }
            "cat" | "category" => {
                if !disabled.contains("cat") {
                    filters.category = Some(val.to_string());
                    chips.push(QueryChip {
                        key: "cat".to_string(),
                        chip_type: "cat".to_string(),
                        label: format!("类别: {val}"),
                        value: ChipValue::Text(val.to_string()),
                    });
                }
                rest = rest.replacen(full_tok, " ", 1);
            }
            _ => {}
        }
    }

    // 2. 自然语言时间词
    if filters.mtime_from.is_none() && filters.days.is_none() {
        for (re, kind, has_n) in &pats.time_rules {
            if let Some(caps) = re.captures(&rest) {
                let m = caps.get(0).expect("full capture");
                let n = if *has_n {
                    caps.get(1).and_then(|g| parse_int_cn(g.as_str()))
                } else {
                    None
                };
                if let Some((t_from, t_to, lbl)) = resolve_time_range(*kind, now_ts, n) {
                    natural_hit = true;
                    if !disabled.contains("time") {
                        filters.mtime_from = Some(t_from);
                        filters.mtime_to = t_to;
                        chips.push(QueryChip {
                            key: "time".to_string(),
                            chip_type: "time".to_string(),
                            label: format!("时间: {lbl}"),
                            value: ChipValue::Text(lbl),
                        });
                    }
                    rest = remove_span_with_space(&rest, m.start(), m.end());
                    break;
                }
            }
        }
    }

    // 3. 自然语言大小词
    if filters.min_size.is_none() {
        if let Some((start, end, num, unit)) =
            find_size_match(&rest, &pats.size_min_prefix, &pats.size_min_suffix)
        {
            if let Some(sz) = size_to_bytes(&num, &unit) {
                natural_hit = true;
                if !disabled.contains("min_size") {
                    filters.min_size = Some(sz);
                    chips.push(QueryChip {
                        key: "min_size".to_string(),
                        chip_type: "size".to_string(),
                        label: format!("大小: {}", fmt_size_label(&num, &unit, ">")),
                        value: ChipValue::Size(sz),
                    });
                }
                rest = remove_span_with_space(&rest, start, end);
            }
        }
    }

    if filters.max_size.is_none() {
        if let Some((start, end, num, unit)) =
            find_size_match(&rest, &pats.size_max_prefix, &pats.size_max_suffix)
        {
            if let Some(sz) = size_to_bytes(&num, &unit) {
                natural_hit = true;
                if !disabled.contains("max_size") {
                    filters.max_size = Some(sz);
                    chips.push(QueryChip {
                        key: "max_size".to_string(),
                        chip_type: "size".to_string(),
                        label: format!("大小: {}", fmt_size_label(&num, &unit, "<")),
                        value: ChipValue::Size(sz),
                    });
                }
                rest = remove_span_with_space(&rest, start, end);
            }
        }
    }

    // 4. 自然语言格式词（PDF / Word / Excel / 表格 / PPT / 压缩包 / 安装包）
    if filters.exts.is_none() {
        for rule in &pats.ext_rules {
            if let Some((start, end)) = find_ext_match(&rest, rule) {
                natural_hit = true;
                if !disabled.contains("ext") {
                    let exts: Vec<String> = rule.exts.iter().map(|s| (*s).to_string()).collect();
                    let value = exts.join(",");
                    filters.exts = Some(exts);
                    chips.push(QueryChip {
                        key: "ext".to_string(),
                        chip_type: "ext".to_string(),
                        label: format!("格式: {}", rule.label),
                        value: ChipValue::Text(value),
                    });
                }
                rest = remove_span_with_space(&rest, start, end);
                break;
            }
        }
    }

    // 5. 自然语言类别词（图片/照片/视频/音频）
    if filters.category.is_none() && filters.exts.is_none() {
        for rule in &pats.cat_rules {
            if let Some(m) = rule.re.find(&rest) {
                natural_hit = true;
                if !disabled.contains("cat") {
                    filters.category = Some(rule.category.to_string());
                    chips.push(QueryChip {
                        key: "cat".to_string(),
                        chip_type: "cat".to_string(),
                        label: format!("类别: {}", rule.label),
                        value: ChipValue::Text(rule.category.to_string()),
                    });
                }
                rest = remove_span_with_space(&rest, m.start(), m.end());
                break;
            }
        }
    }

    // 6. 目录暗示（必须带方位/结构词约束）
    if filters.path_sub.is_none() {
        for rule in &pats.dir_rules {
            if let Some(m) = rule.re.find(&rest) {
                natural_hit = true;
                if !disabled.contains("path") {
                    let resolved = dir_resolver(rule.known_label);
                    filters.path_sub = Some(resolved);
                    chips.push(QueryChip {
                        key: "path".to_string(),
                        chip_type: "path".to_string(),
                        label: format!("目录: {}", rule.cn_label),
                        value: ChipValue::Text(rule.cn_label.to_string()),
                    });
                }
                rest = remove_span_with_space(&rest, m.start(), m.end());
                break;
            }
        }
    }

    // 7. 口语虚词剥离（仅在命中自然语言条件或含明确口语引导词时执行，避免误伤普通文件名）
    let has_oral_cue = pats.oral_cue.is_match(&raw);
    let clean_text = if natural_hit || has_oral_cue {
        let cleaned = pats.filler.replace_all(&rest, " ");
        let cleaned = strip_leading_particles(&cleaned);
        let cleaned = strip_trailing_particles(&cleaned);
        let cleaned = pats.punct.replace_all(&cleaned, " ");
        cleaned.split_whitespace().collect::<Vec<_>>().join(" ")
    } else {
        rest.split_whitespace().collect::<Vec<_>>().join(" ")
    };

    ParsedQuery {
        raw,
        text: clean_text,
        filters,
        chips,
        natural_hit,
    }
}
