//! FileButler v2.0.0 零模型 <1ms 自然语言搜索解析器与拼音匹配。

pub mod matcher;
pub mod model;
pub mod parser;
pub mod pinyin_util;

pub use matcher::{has_active_filters, matches_filters};
pub use model::{ChipValue, FileMeta, ParsedQuery, QueryChip, QueryFilters};
pub use parser::{
    default_dir_hint_resolver, parse_natural_query, parse_natural_query_with_dir_resolver,
};
pub use pinyin_util::to_pinyin;

pub const FIXTURES_JSON: &str = include_str!("../../../../contracts/nlquery-fixtures.json");

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Local, NaiveDate, TimeZone};
    use serde::Deserialize;
    use std::time::Instant;

    #[derive(Debug, Deserialize)]
    struct FixtureFile {
        fixed_now_local_tuple: [i32; 6],
        fixed_now_epoch: f64,
        cases: Vec<FixtureCase>,
    }

    #[derive(Debug, Deserialize)]
    struct FixtureCase {
        query: String,
        disabled_chips: Vec<String>,
        expected: ParsedQuery,
    }

    fn local_epoch_from_tuple(t: [i32; 6]) -> f64 {
        let d = NaiveDate::from_ymd_opt(t[0], t[1] as u32, t[2] as u32).expect("valid date");
        let dt = d
            .and_hms_opt(t[3] as u32, t[4] as u32, t[5] as u32)
            .expect("valid time");
        Local
            .from_local_datetime(&dt)
            .earliest()
            .expect("local datetime")
            .timestamp() as f64
    }

    #[test]
    fn shared_20_fixtures_match_python_semantics() {
        let fixture: FixtureFile =
            serde_json::from_str(FIXTURES_JSON).expect("parse contracts/nlquery-fixtures.json");
        assert_eq!(fixture.cases.len(), 20, "共享夹具应包含完整 20 条用例");

        let local_now = local_epoch_from_tuple(fixture.fixed_now_local_tuple);
        let tz_shift = local_now - fixture.fixed_now_epoch;

        for (idx, case) in fixture.cases.iter().enumerate() {
            let actual = parse_natural_query(&case.query, Some(local_now), &case.disabled_chips);
            let exp = &case.expected;

            assert_eq!(actual.raw, exp.raw, "case #{idx} raw mismatch: {}", case.query);
            assert_eq!(
                actual.text, exp.text,
                "case #{idx} text mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.natural_hit, exp.natural_hit,
                "case #{idx} natural_hit mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.chips, exp.chips,
                "case #{idx} chips mismatch: {}",
                case.query
            );

            assert_eq!(
                actual.filters.exts, exp.filters.exts,
                "case #{idx} exts mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.filters.category, exp.filters.category,
                "case #{idx} category mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.filters.min_size, exp.filters.min_size,
                "case #{idx} min_size mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.filters.max_size, exp.filters.max_size,
                "case #{idx} max_size mismatch: {}",
                case.query
            );
            assert_eq!(
                actual.filters.days, exp.filters.days,
                "case #{idx} days mismatch: {}",
                case.query
            );

            // 时间区间：相对偏移（与 fixed_now 的差值）和绝对时间戳（校正本机时区偏移）双重断言
            match (actual.filters.mtime_from, exp.filters.mtime_from) {
                (Some(a), Some(e)) => {
                    let expected_adj = e + tz_shift;
                    assert!(
                        (a - expected_adj).abs() < 1e-6,
                        "case #{idx} mtime_from mismatch: actual={a}, expected_adj={expected_adj}"
                    );
                    let actual_rel = local_now - a;
                    let exp_rel = fixture.fixed_now_epoch - e;
                    assert!(
                        (actual_rel - exp_rel).abs() < 1e-6,
                        "case #{idx} mtime_from relative offset mismatch: actual_rel={actual_rel}, exp_rel={exp_rel}"
                    );
                }
                (None, None) => {}
                other => panic!(
                    "case #{idx} mtime_from presence mismatch for {}: {other:?}",
                    case.query
                ),
            }
            match (actual.filters.mtime_to, exp.filters.mtime_to) {
                (Some(a), Some(e)) => {
                    let expected_adj = e + tz_shift;
                    assert!(
                        (a - expected_adj).abs() < 1e-6,
                        "case #{idx} mtime_to mismatch: actual={a}, expected_adj={expected_adj}"
                    );
                    let actual_rel = a - local_now;
                    let exp_rel = e - fixture.fixed_now_epoch;
                    assert!(
                        (actual_rel - exp_rel).abs() < 1e-6,
                        "case #{idx} mtime_to relative offset mismatch: actual_rel={actual_rel}, exp_rel={exp_rel}"
                    );
                }
                (None, None) => {}
                other => panic!(
                    "case #{idx} mtime_to presence mismatch for {}: {other:?}",
                    case.query
                ),
            }

            // path_sub：极客路径严格相等；目录暗示路径允许不同宿主机 USERPROFILE，但末级目录名必须一致
            match (&actual.filters.path_sub, &exp.filters.path_sub) {
                (Some(a), Some(e)) => {
                    if a != e {
                        let a_tail = a.rsplit(['\\', '/']).next().unwrap_or("");
                        let e_tail = e.rsplit(['\\', '/']).next().unwrap_or("");
                        assert!(
                            a_tail.eq_ignore_ascii_case(e_tail),
                            "case #{idx} path_sub mismatch: actual={a}, expected={e}"
                        );
                    }
                }
                (None, None) => {}
                other => panic!(
                    "case #{idx} path_sub presence mismatch for {}: {other:?}",
                    case.query
                ),
            }
        }
    }

    #[test]
    fn parse_1000_queries_under_100ms() {
        let fixture: FixtureFile = serde_json::from_str(FIXTURES_JSON).expect("parse fixtures");
        let now = fixture.fixed_now_epoch;

        // 预热 OnceLock 正则编译
        let _ = parse_natural_query("上周那个带预算表的 PDF 项目方案", Some(now), &[]);

        let t0 = Instant::now();
        for i in 0..1000 {
            let case = &fixture.cases[i % fixture.cases.len()];
            let parsed = parse_natural_query(&case.query, Some(now), &case.disabled_chips);
            std::hint::black_box(parsed);
        }
        let elapsed = t0.elapsed();
        println!(
            "[fb-nlquery bench] 1000 parses elapsed: {:.2}ms ({:.4}ms/query)",
            elapsed.as_secs_f64() * 1000.0,
            elapsed.as_secs_f64()
        );
        // debug 模式（含共享 CPU 的 CI runner）放宽至 500ms，release 仍保持 < 100ms 性能红线
        let limit_ms: u128 = if cfg!(debug_assertions) { 500 } else { 100 };
        assert!(
            elapsed.as_millis() < limit_ms,
            "1000 次解析耗时应 < {}ms，实际 {:?}",
            limit_ms,
            elapsed
        );
    }

    #[test]
    fn time_variants_and_cn_numbers() {
        let now = local_epoch_from_tuple([2026, 12, 7, 15, 0, 0]);
        let r = parse_natural_query("最近三天 报告", Some(now), &[]);
        assert_eq!(r.text, "报告");
        assert_eq!(r.filters.mtime_from, Some(now - 3.0 * 86_400.0));
        assert_eq!(r.chips[0].label, "时间: 近3天");

        let r2 = parse_natural_query("近两周总结", Some(now), &[]);
        assert_eq!(r2.text, "总结");
        assert_eq!(r2.filters.mtime_from, Some(now - 14.0 * 86_400.0));
        assert_eq!(r2.chips[0].label, "时间: 近2周");

        let r3 = parse_natural_query("本周合同", Some(now), &[]);
        assert_eq!(r3.text, "合同");
        assert_eq!(r3.chips[0].label, "时间: 本周");
        assert_eq!(
            r3.filters.mtime_to.unwrap() - r3.filters.mtime_from.unwrap(),
            7.0 * 86_400.0
        );

        let r4 = parse_natural_query("过去十二天日志", Some(now), &[]);
        assert_eq!(r4.filters.mtime_from, Some(now - 12.0 * 86_400.0));
        assert_eq!(r4.chips[0].label, "时间: 近12天");

        let r5 = parse_natural_query("二十天内备份", Some(now), &[]);
        assert_eq!(r5.filters.mtime_from, Some(now - 20.0 * 86_400.0));
    }

    #[test]
    fn dir_hint_boundaries_and_custom_resolver() {
        let r = parse_natural_query_with_dir_resolver(
            "文档目录里的年度报告",
            Some(1_796_626_800.0),
            &[],
            |lbl| format!("Z:\\Mock\\{lbl}"),
        );
        assert_eq!(r.filters.path_sub.as_deref(), Some("Z:\\Mock\\Documents"));
        assert_eq!(r.text, "年度报告");

        // 防误伤：普通文件名不带方位词
        let safe1 = parse_natural_query("新下载的文档", Some(1_796_626_800.0), &[]);
        assert!(!safe1.natural_hit);
        assert_eq!(safe1.text, "新下载的文档");
        assert!(safe1.filters.path_sub.is_none());

        let safe2 = parse_natural_query("需求文档", Some(1_796_626_800.0), &[]);
        assert!(!safe2.natural_hit);
        assert_eq!(safe2.text, "需求文档");
        assert!(safe2.filters.path_sub.is_none());

        // 英文格式词边界防误伤
        let safe3 = parse_natural_query("mypdf_tool", Some(1_796_626_800.0), &[]);
        assert!(!safe3.natural_hit);
        assert!(safe3.filters.exts.is_none());
    }

    #[test]
    fn to_pinyin_skips_pure_ascii_and_converts_cjk() {
        assert_eq!(to_pinyin("Report_2026.pdf"), (String::new(), String::new()));
        assert_eq!(to_pinyin(""), (String::new(), String::new()));
        assert_eq!(to_pinyin("café.txt"), (String::new(), String::new()));

        let (full, ini) = to_pinyin("项目报告2024v2.pdf");
        assert_eq!(full, "xiangmubaogao2024v2.pdf");
        assert_eq!(ini, "xmbg2024v2.pdf");
    }

    #[test]
    fn matches_filters_checks_all_dimensions() {
        let now = 1_796_626_800.0;
        let parsed = parse_natural_query("ext:pdf,docx size:>10mb dm:week path:work", Some(now), &[]);
        assert!(has_active_filters(&parsed.filters));

        let hit = FileMeta {
            path: "D:\\Work\\2026\\contract.PDF",
            ext: "",
            category: "文档",
            size: Some(20 * 1024 * 1024),
            mtime: now - 2.0 * 86_400.0,
            photo_time: 0.0,
        };
        assert!(matches_filters(&hit, &parsed.filters, Some(now)));

        // 体积不足
        let too_small = FileMeta {
            size: Some(1024),
            ..hit
        };
        assert!(!matches_filters(&too_small, &parsed.filters, Some(now)));

        // 超过时间窗口
        let too_old = FileMeta {
            mtime: now - 10.0 * 86_400.0,
            ..hit
        };
        assert!(!matches_filters(&too_old, &parsed.filters, Some(now)));

        // 优先 photo_time（照片修改时间虽旧，但拍摄时间在范围内）
        let photo_in_range = FileMeta {
            mtime: now - 30.0 * 86_400.0,
            photo_time: now - 1.0 * 86_400.0,
            ..hit
        };
        assert!(matches_filters(&photo_in_range, &parsed.filters, Some(now)));

        // 路径不匹配
        let wrong_path = FileMeta {
            path: "D:\\Other\\contract.pdf",
            ..hit
        };
        assert!(!matches_filters(&wrong_path, &parsed.filters, Some(now)));
    }
}
