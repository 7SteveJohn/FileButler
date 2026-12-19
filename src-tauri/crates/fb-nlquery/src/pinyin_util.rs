//! 文件名拼音转换工具（纯 ASCII 自动跳过存储以省内存）。

use pinyin::ToPinyin;

/// 将文件名转换为 `(全拼小写, 首字母缩写小写)`。
///
/// 内存优化契约：
/// - 纯 ASCII 文件名（以及不含任何汉字的字符串）直接返回 `(String::new(), String::new())`，
///   调用方免存重复拼音字节；
/// - 含汉字的文件名将汉字转为无声调小写全拼/首字母，其余非汉字字符转小写原样保留，
///   例如 `"项目报告2024v2.pdf"` → `("xiangmubaogao2024v2.pdf", "xmbg2024v2.pdf")`。
pub fn to_pinyin(name: &str) -> (String, String) {
    if name.is_empty() || name.is_ascii() {
        return (String::new(), String::new());
    }

    let mut full = String::with_capacity(name.len() * 2);
    let mut initials = String::with_capacity(name.len());
    let mut has_han = false;

    for ch in name.chars() {
        if let Some(py) = ch.to_pinyin() {
            has_han = true;
            full.push_str(py.plain());
            initials.push_str(py.first_letter());
        } else if ch.is_ascii() {
            let lower = ch.to_ascii_lowercase();
            full.push(lower);
            initials.push(lower);
        } else {
            for lc in ch.to_lowercase() {
                full.push(lc);
                initials.push(lc);
            }
        }
    }

    if !has_han {
        return (String::new(), String::new());
    }

    (full, initials)
}
