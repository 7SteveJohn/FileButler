use std::collections::HashSet;
use std::fs::{self, File};
use std::io::copy;
use std::path::Path;
use std::sync::Arc;
use std::thread;

use flate2::read::GzDecoder;
use rusqlite::{params, Connection};
use serde_json::json;
use tempfile::TempDir;

use crate::*;

// ---------------------------------------------------------------------------
// 1. Schema 解析与四库建表
// ---------------------------------------------------------------------------

#[test]
fn schema_embeds_and_parses_four_sections() {
    assert_eq!(schema_sections_count(), 4);
    let sections = embedded_schema_sections().expect("embedded schema should parse");
    assert_eq!(sections.len(), 4);
    for kind in DbKind::ALL {
        let ddl = sections.get(&kind).expect("section exists");
        assert!(ddl.contains("CREATE TABLE IF NOT EXISTS schema_meta"));
    }

    // 异常契约校验：缺段、未知段、重复段均报错
    assert!(parse_schema_sections("-- @db:user.db\nCREATE TABLE a(x INT);").is_err());
    assert!(parse_schema_sections("-- @db:unknown.db\nCREATE TABLE a(x INT);").is_err());
    let dup = "-- @db:user.db\nCREATE TABLE a(x);\n-- @db:user.db\nCREATE TABLE b(x);";
    assert!(parse_schema_sections(dup).is_err());
}

#[test]
fn init_all_creates_four_dbs_tables_triggers_and_schema_meta() {
    let tmp = TempDir::new().expect("tempdir");
    let paths = init_all(tmp.path()).expect("init_all");
    assert_eq!(paths.len(), 4);

    for kind in DbKind::ALL {
        let p = paths.get(&kind).expect("db path");
        assert!(p.is_file(), "{} should exist", p.display());
        let conn = Connection::open(p).expect("open db");
        assert_eq!(
            get_schema_version(&conn).expect("schema version"),
            Some(SCHEMA_VERSION.to_string())
        );
        let mode: String = conn
            .pragma_query_value(None, "journal_mode", |r| r.get(0))
            .expect("journal_mode");
        assert_eq!(mode.to_ascii_lowercase(), "wal");
    }

    // 校验 user.db 全部 13 张表（schema_meta + 12 业务表）
    let user_tables = list_tables(&paths[&DbKind::User]);
    for tbl in [
        "schema_meta",
        "settings",
        "rules",
        "favorites",
        "exclude_rules",
        "tags",
        "file_tags",
        "organize_templates",
        "operations",
        "weekly_reports",
        "qa_sessions",
        "qa_messages",
        "sync_outbox",
    ] {
        assert!(user_tables.contains(tbl), "user.db missing table {tbl}");
    }

    // 校验 catalog.db 表 + file_fts 触发器联动
    let catalog_tables = list_tables(&paths[&DbKind::Catalog]);
    for tbl in [
        "schema_meta",
        "watch_roots",
        "file_index",
        "usn_checkpoints",
        "file_fts",
    ] {
        assert!(catalog_tables.contains(tbl), "catalog.db missing table {tbl}");
    }
    {
        let conn = Connection::open(&paths[&DbKind::Catalog]).expect("open catalog");
        conn.execute(
            "INSERT INTO file_index(root_id, path, name, ext, category, size, mtime, pinyin, pinyin_ini, parent_name) \
             VALUES(1, 'D:\\docs\\季度报告.pdf', '季度报告.pdf', 'pdf', '文档', 1024, 1.0, 'jidubaogao', 'jdbg', 'docs')",
            [],
        )
        .expect("insert file_index");
        let fts_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM file_fts WHERE name MATCH '季度报'", [], |r| {
                r.get(0)
            })
            .expect("fts query");
        assert_eq!(fts_count, 1);
    }

    // 校验 content.db & knowledge.db 核心表
    let content_tables = list_tables(&paths[&DbKind::Content]);
    for tbl in ["schema_meta", "doc_content_state", "doc_content_fts", "sync_cursor"] {
        assert!(content_tables.contains(tbl), "content.db missing table {tbl}");
    }

    let knowledge_tables = list_tables(&paths[&DbKind::Knowledge]);
    for tbl in [
        "schema_meta",
        "vector_spaces",
        "kb_folders",
        "kb_files",
        "kb_collections",
        "kb_collection_files",
        "kb_links",
        "kb_facts",
        "kb_fact_events",
        "kb_shadow",
        "kb_manual_links",
        "chunks",
        "img_index",
        "img_clip",
        "sync_cursor",
        "chunk_fts",
        "kb_facts_fts",
    ] {
        assert!(
            knowledge_tables.contains(tbl),
            "knowledge.db missing table {tbl}"
        );
    }

    // 重复初始化完全幂等
    init_all(tmp.path()).expect("idempotent re-init");
}

fn list_tables(db_path: &Path) -> HashSet<String> {
    let conn = Connection::open(db_path).expect("open db");
    let mut stmt = conn
        .prepare("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        .expect("prepare");
    stmt.query_map([], |r| r.get::<_, String>(0))
        .expect("query")
        .map(|r| r.expect("row"))
        .collect()
}

// ---------------------------------------------------------------------------
// 2. Single-Writer 权限边界与 PRAGMA 验证
// ---------------------------------------------------------------------------

#[test]
fn multi_db_manager_enforces_host_single_writer_policy_and_pragmas() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = MultiDbManager::open(tmp.path()).expect("open manager");

    assert!(mgr.is_writable(DbKind::User));
    assert!(mgr.is_writable(DbKind::Catalog));
    assert!(!mgr.is_writable(DbKind::Content));
    assert!(!mgr.is_writable(DbKind::Knowledge));

    // Host 尝试写 content.db 与 knowledge.db 必须返回明确 StorageError::ReadOnly
    for ro_db in [DbKind::Content, DbKind::Knowledge] {
        let err = mgr
            .write(ro_db, |tx| {
                tx.execute(
                    "INSERT INTO sync_cursor(key, last_outbox_id, updated_at) VALUES('x', 1, 1.0)",
                    [],
                )?;
                Ok(())
            })
            .expect_err("host write to readonly db must fail");
        assert!(
            matches!(err, StorageError::ReadOnly { db, role } if db == ro_db && role == "host"),
            "unexpected error for {ro_db}: {err:?}"
        );

        let raw_err = mgr
            .write_raw(ro_db, |_conn| Ok(()))
            .expect_err("write_raw to readonly db must fail");
        assert!(matches!(raw_err, StorageError::ReadOnly { db, .. } if db == ro_db));

        let vac_err = mgr
            .vacuum_db(ro_db)
            .expect_err("vacuum readonly db must fail");
        assert!(matches!(vac_err, StorageError::ReadOnly { db, .. } if db == ro_db));

        // 即使在 read() 回调中强行执行 INSERT，底层 SQLITE_OPEN_READ_ONLY + query_only=ON 也会硬拦截
        let sql_err = mgr
            .read(ro_db, |conn| {
                conn.execute(
                    "INSERT INTO sync_cursor(key, last_outbox_id, updated_at) VALUES('hack', 1, 1.0)",
                    [],
                )?;
                Ok(())
            })
            .expect_err("readonly connection must reject writes at SQLite layer");
        assert!(matches!(sql_err, StorageError::Sqlite(_)));
    }

    // 校验写连接 PRAGMA
    mgr.write_raw(DbKind::User, |conn| {
        let jm: String = conn.pragma_query_value(None, "journal_mode", |r| r.get(0))?;
        let fk: i64 = conn.pragma_query_value(None, "foreign_keys", |r| r.get(0))?;
        let bt: i64 = conn.pragma_query_value(None, "busy_timeout", |r| r.get(0))?;
        let sync: i64 = conn.pragma_query_value(None, "synchronous", |r| r.get(0))?;
        assert_eq!(jm.to_ascii_lowercase(), "wal");
        assert_eq!(fk, 1);
        assert_eq!(bt, DEFAULT_BUSY_TIMEOUT_MS as i64);
        assert_eq!(sync, 1); // NORMAL = 1
        Ok(())
    })
    .expect("writer pragmas");

    // 校验只读连接池 PRAGMA（四库统一）
    for kind in DbKind::ALL {
        mgr.read(kind, |conn| {
            let qo: i64 = conn.pragma_query_value(None, "query_only", |r| r.get(0))?;
            let cs: i64 = conn.pragma_query_value(None, "cache_size", |r| r.get(0))?;
            let mm: i64 = conn.pragma_query_value(None, "mmap_size", |r| r.get(0))?;
            assert_eq!(qo, 1, "{kind} query_only should be ON");
            assert_eq!(cs, DEFAULT_CACHE_SIZE, "{kind} cache_size");
            assert_eq!(mm, DEFAULT_MMAP_SIZE, "{kind} mmap_size");
            Ok(())
        })
        .expect("readonly pragmas");
    }

    // 校验写事务失败自动回滚
    let _ = mgr.write(DbKind::User, |tx| {
        tx.execute("INSERT INTO settings(key, value) VALUES('rollback_k', 'dirty')", [])?;
        Err::<(), StorageError>(StorageError::InvalidInput("force rollback".into()))
    });
    let rolled_back: Option<String> = mgr
        .read(DbKind::User, |conn| {
            let mut stmt = conn.prepare("SELECT value FROM settings WHERE key = 'rollback_k'")?;
            let mut rows = stmt.query([])?;
            if let Some(r) = rows.next()? {
                Ok(Some(r.get(0)?))
            } else {
                Ok(None)
            }
        })
        .expect("check rollback");
    assert_eq!(rolled_back, None);
}

// ---------------------------------------------------------------------------
// 3. 多线程并发读写零 SQLITE_BUSY
// ---------------------------------------------------------------------------

#[test]
fn concurrent_multithread_reads_and_writes_zero_sqlite_busy() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(Arc::clone(&mgr));

    let writer_threads = 8usize;
    let writes_per_thread = 40usize;
    let reader_threads = 8usize;
    let reads_per_thread = 60usize;

    let mut handles = Vec::new();

    // 并发写 user.db + catalog.db
    for tid in 0..writer_threads {
        let r = repo.clone();
        let m = Arc::clone(&mgr);
        handles.push(thread::spawn(move || {
            for i in 0..writes_per_thread {
                let key = format!("k_{tid}_{i}");
                let val = format!("v_{tid}_{i}");
                r.set_setting(&key, &val).expect("concurrent set_setting");
                r.log_operation(
                    &format!("batch_{tid}"),
                    "move",
                    &format!("D:\\src\\{tid}_{i}.txt"),
                    &format!("D:\\dst\\{tid}_{i}.txt"),
                )
                .expect("concurrent log_operation");

                let path = format!("D:\\catalog\\file_{tid}_{i}.txt");
                let name = format!("file_{tid}_{i}.txt");
                m.write(DbKind::Catalog, move |tx| {
                    tx.execute(
                        "INSERT INTO file_index(root_id, path, name, ext, category, size, mtime, pinyin, pinyin_ini, parent_name) \
                         VALUES(1, ?1, ?2, 'txt', '文档', 128, 1.0, 'file', 'f', 'catalog')",
                        params![path, name],
                    )?;
                    Ok(())
                })
                .expect("concurrent catalog write");
            }
        }));
    }

    // 并发读 4 条只读连接池
    for _ in 0..reader_threads {
        let r = repo.clone();
        let m = Arc::clone(&mgr);
        handles.push(thread::spawn(move || {
            for _ in 0..reads_per_thread {
                let _ = r.list_batches(20).expect("concurrent read batches");
                let _ = m
                    .read(DbKind::Catalog, |conn| {
                        let cnt: i64 = conn.query_row("SELECT COUNT(*) FROM file_index", [], |row| {
                            row.get(0)
                        })?;
                        Ok(cnt)
                    })
                    .expect("concurrent read catalog");
            }
        }));
    }

    for h in handles {
        h.join().expect("worker thread panicked");
    }

    let expected = (writer_threads * writes_per_thread) as i64;
    let ops_count: i64 = mgr
        .read(DbKind::User, |conn| {
            Ok(conn.query_row("SELECT COUNT(*) FROM operations", [], |r| r.get(0))?)
        })
        .expect("count operations");
    let catalog_count: i64 = mgr
        .read(DbKind::Catalog, |conn| {
            Ok(conn.query_row("SELECT COUNT(*) FROM file_index", [], |r| r.get(0))?)
        })
        .expect("count catalog");
    assert_eq!(ops_count, expected);
    assert_eq!(catalog_count, expected);
}

// ---------------------------------------------------------------------------
// 4. user_repo 全表 CRUD 与 sync_outbox 入队
// ---------------------------------------------------------------------------

#[test]
fn user_repo_full_crud_and_json_contract() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(Arc::clone(&mgr));

    // --- settings & ui_state ---
    assert_eq!(repo.get_setting("missing").unwrap(), None);
    repo.set_setting("embed_model", "bge-m3").unwrap();
    assert_eq!(
        repo.get_setting("embed_model").unwrap(),
        Some("bge-m3".to_string())
    );
    repo.set_setting("embed_model", "qwen3-embedding").unwrap();
    assert_eq!(
        repo.get_setting("embed_model").unwrap(),
        Some("qwen3-embedding".to_string())
    );
    assert!(repo.delete_setting("embed_model").unwrap());
    assert_eq!(repo.get_setting("embed_model").unwrap(), None);

    repo.set_ui_state("theme", "dark").unwrap();
    repo.set_ui_state("lang", "zh-CN").unwrap();
    repo.set_ui_state("onboarded", "1").unwrap();
    assert!(repo.set_ui_state("invalid_key", "x").is_err());
    let ui = repo.get_ui_state().unwrap();
    assert_eq!(ui.get("theme").map(String::as_str), Some("dark"));
    assert_eq!(ui.get("lang").map(String::as_str), Some("zh-CN"));
    assert_eq!(repo.get_setting("ui_theme").unwrap(), Some("dark".into()));

    // --- favorites ---
    let fav_path = r"D:\Work\contract.pdf";
    assert!(!repo.is_favorite(fav_path).unwrap());
    assert!(!repo.set_favorite_note(fav_path, "未收藏不新建").unwrap());
    repo.add_favorite(fav_path, "重要合同").unwrap();
    assert!(repo.is_favorite(fav_path).unwrap());
    assert!(repo.set_favorite_note(fav_path, "  已审阅  ").unwrap());
    let favs = repo.list_favorites().unwrap();
    assert_eq!(favs.len(), 1);
    assert_eq!(favs[0].note, "已审阅");
    let fav_json = serde_json::to_value(&favs[0]).unwrap();
    assert!(fav_json.get("path").is_some());
    assert!(fav_json.get("note").is_some());
    assert!(fav_json.get("created_at").is_some());
    assert!(repo.remove_favorite(fav_path).unwrap());
    assert!(!repo.is_favorite(fav_path).unwrap());

    // --- tags & file_tags ---
    assert!(repo.add_tag("   ").is_err());
    let t1 = repo.add_tag("财务").unwrap();
    let t1_dup = repo.add_tag("财务").unwrap();
    assert_eq!(t1, t1_dup);
    let t2 = repo.add_tag("待处理").unwrap();
    assert!(repo.rename_tag(t2, "财务").is_err()); // 同名拦截
    repo.rename_tag(t2, "归档").unwrap();

    let tagged_file = r"D:\Work\report-2026.xlsx";
    repo.set_file_tags(tagged_file, &[t1, t2]).unwrap();
    let ftags = repo.list_file_tags(tagged_file).unwrap();
    assert_eq!(ftags.len(), 2);

    let all_tags = repo.list_tags().unwrap();
    assert_eq!(all_tags.len(), 2);
    assert!(all_tags.iter().all(|t| t.c == 1));
    let tag_json = serde_json::to_value(&all_tags[0]).unwrap();
    assert_eq!(tag_json["c"], json!(1));

    repo.delete_tag(t1).unwrap();
    assert_eq!(repo.list_file_tags(tagged_file).unwrap().len(), 1);

    // --- search_history & saved_searches ---
    for i in 1..=25 {
        repo.save_search_history(&format!("词条{i}")).unwrap();
    }
    let hist = repo.get_search_history().unwrap();
    assert_eq!(hist.len(), 20);
    assert_eq!(hist[0], "词条25");
    // 重复查询置顶去重
    let hist2 = repo.save_search_history("词条10").unwrap();
    assert_eq!(hist2.len(), 20);
    assert_eq!(hist2[0], "词条10");
    // 校验 settings 键原样兼容 Python JSON 格式
    let raw_hist = repo.get_setting("search_history").unwrap().unwrap();
    let parsed_hist: Vec<String> = serde_json::from_str(&raw_hist).unwrap();
    assert_eq!(parsed_hist[0], "词条10");
    let after_del = repo.delete_search_history("词条10").unwrap();
    assert!(!after_del.contains(&"词条10".to_string()));
    repo.clear_search_history().unwrap();
    assert!(repo.get_search_history().unwrap().is_empty());

    assert!(repo.save_search("", "ext:pdf").is_err());
    // 测试超长中文名称按 Unicode 字符截断 30 字不 panic
    let long_cn = "一二三四五六七八九十".repeat(4);
    repo.save_search(&long_cn, "ext:pdf size>10mb").unwrap();
    repo.save_search("最近发票", "发票 ext:pdf").unwrap();
    repo.save_search("最近发票", "发票 ext:pdf date:30d").unwrap(); // 同名覆盖
    let saved = repo.list_saved_searches().unwrap();
    assert_eq!(saved.len(), 2);
    assert_eq!(saved[0].name, "最近发票");
    assert_eq!(saved[0].query, "发票 ext:pdf date:30d");
    assert_eq!(saved[1].name.chars().count(), 30);
    repo.delete_saved_search("最近发票").unwrap();
    assert_eq!(repo.list_saved_searches().unwrap().len(), 1);

    // --- exclude_rules ---
    let ex1 = repo.add_exclude(r"D:\Cache\node_modules").unwrap();
    let ex1_dup = repo.add_exclude(r"D:\Cache\node_modules").unwrap();
    assert_eq!(ex1, ex1_dup);
    assert_eq!(repo.list_excludes().unwrap().len(), 1);
    assert!(repo.remove_exclude(ex1).unwrap());
    assert!(repo.list_excludes().unwrap().is_empty());

    // --- organize_templates ---
    let tpl1 = repo
        .save_template("摄影归档", r"E:\Photos", true)
        .unwrap();
    let tpl1_upd = repo
        .save_template("摄影归档", r"F:\Photos2", false)
        .unwrap();
    assert_eq!(tpl1, tpl1_upd);
    let tpls = repo.list_templates().unwrap();
    assert_eq!(tpls.len(), 1);
    assert_eq!(tpls[0].target_root, r"F:\Photos2");
    assert_eq!(tpls[0].images_by_year, 0);
    assert!(repo.delete_template(tpl1).unwrap());
    assert!(repo.list_templates().unwrap().is_empty());

    // --- rules ---
    let r1 = repo.add_rule(".DWG", "设计图纸", "CAD").unwrap();
    let r1_upd = repo.add_rule("dwg", "工程图纸", "AutoCAD").unwrap();
    assert_eq!(r1, r1_upd);
    let rules = repo.list_rules().unwrap();
    assert_eq!(rules.len(), 1);
    assert_eq!(rules[0].pattern, "dwg");
    assert_eq!(rules[0].category, "工程图纸");
    assert_eq!(rules[0].sub, "AutoCAD");
    assert_eq!(repo.delete_rule_by_pattern(".DWG").unwrap(), 1);
    assert!(repo.list_rules().unwrap().is_empty());
    let r2 = repo.add_rule("psd", "设计", "PS").unwrap();
    assert!(repo.delete_rule_by_id(r2).unwrap());

    // --- operations ---
    repo.log_operation("b001", "move", r"D:\a.txt", r"D:\docs\a.txt")
        .unwrap();
    repo.log_operation("b001", "move", r"D:\b.txt", r"D:\docs\b.txt")
        .unwrap();
    let ops = repo.list_operations(Some("b001"), 50).unwrap();
    assert_eq!(ops.len(), 2);
    let batches = repo.list_batches(10).unwrap();
    assert_eq!(batches.len(), 1);
    assert_eq!(batches[0].n, 2);
    assert_eq!(batches[0].undone_n, 0);
    assert_eq!(repo.mark_batch_undone("b001").unwrap(), 2);
    assert!(repo.list_operations(Some("b001"), 50).unwrap().is_empty());
    assert_eq!(repo.list_batches(10).unwrap()[0].undone_n, 2);
    assert_eq!(repo.mark_batch_redone("b001").unwrap(), 2);
    assert_eq!(repo.list_operations(Some("b001"), 50).unwrap().len(), 2);

    // --- qa_sessions & qa_messages ---
    let sid = repo.qa_new_session("新对话").unwrap();
    let long_q = "请帮我详细总结一下今年第三季度所有采购与物流合同中关于运费结算周期、发票开具要求及违约金条款的核心差异点";
    assert!(long_q.chars().count() > 40);
    repo.qa_save_message(sid, "user", long_q, None).unwrap();
    let src_val = json!([{"path": "D:\\contract.pdf", "score": 0.92}]);
    repo.qa_save_message(sid, "assistant", "核心差异如下……", Some(&src_val))
        .unwrap();

    let sessions = repo.qa_list_sessions().unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].n_msgs, 2);
    // 首条 user 消息自动截取前 40 个 Unicode 字符更新标题
    assert_eq!(sessions[0].title.chars().count(), 40);
    assert!(long_q.starts_with(&sessions[0].title));

    let msgs = repo.qa_messages(sid).unwrap();
    assert_eq!(msgs.len(), 2);
    let msg0_json = serde_json::to_value(&msgs[0]).unwrap();
    assert!(msg0_json.get("sources").is_none()); // None 时省略 sources 键
    assert_eq!(msgs[1].sources, Some(src_val));

    repo.qa_delete_session(sid).unwrap();
    assert!(repo.qa_list_sessions().unwrap().is_empty());
    assert!(repo.qa_messages(sid).unwrap().is_empty());

    // --- weekly_reports ---
    repo.save_weekly_report("2026-12-07", r#"{"total":42}"#)
        .unwrap();
    let rep = repo.latest_weekly_report().unwrap().expect("report");
    assert_eq!(rep.week_start, "2026-12-07");
    assert_eq!(rep.data, r#"{"total":42}"#);
}

#[test]
fn sync_outbox_enqueue_list_and_ack() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(mgr);

    assert!(repo
        .enqueue_outbox(OutboxKind::PathMoved, "  ", r"D:\b.txt")
        .is_err());

    let id1 = repo
        .enqueue_outbox(OutboxKind::PathMoved, r"D:\a.txt", r"D:\b.txt")
        .unwrap();
    let id2 = repo
        .enqueue_outbox(OutboxKind::PathRemoved, r"D:\c.txt", "")
        .unwrap();
    let id3 = repo
        .enqueue_outbox(OutboxKind::DirRemoved, r"D:\old_dir", "")
        .unwrap();
    assert!(id1 < id2 && id2 < id3);

    let pending = repo.list_pending_outbox(0, 100).unwrap();
    assert_eq!(pending.len(), 3);
    assert_eq!(pending[0].kind, "path_moved");
    assert_eq!(pending[0].src_path, r"D:\a.txt");
    assert_eq!(pending[0].dst_path, r"D:\b.txt");
    assert_eq!(pending[1].kind, "path_removed");
    assert_eq!(pending[2].kind, "dir_removed");
    assert!(pending.iter().all(|e| e.acked_by_worker == 0));

    let acked = repo.ack_outbox(id2).unwrap();
    assert_eq!(acked, 2);
    let remaining = repo.list_pending_outbox(0, 100).unwrap();
    assert_eq!(remaining.len(), 1);
    assert_eq!(remaining[0].id, id3);
}

// ---------------------------------------------------------------------------
// 5. 安全 VACUUM（暂停 mmap -> VACUUM -> 恢复 mmap）
// ---------------------------------------------------------------------------

#[test]
fn safe_vacuum_shrinks_bloated_db_and_restores_mmap() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(Arc::clone(&mgr));

    // 1. 灌入 ~2.5 MB 不可压缩感较强的填充数据制造明显库体积
    let payload = "A".repeat(4096);
    mgr.write(DbKind::User, move |tx| {
        for i in 0..600 {
            tx.execute(
                "INSERT INTO settings(key, value) VALUES(?1, ?2)",
                params![format!("bloat_{i}"), format!("{payload}_{i}")],
            )?;
        }
        Ok(())
    })
    .expect("seed bloat");

    // 刷一次 checkpoint，确保 bloat 全部落进主文件而非仅留在 -wal
    mgr.write_raw(DbKind::User, |conn| {
        conn.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
        Ok(())
    })
    .expect("checkpoint");

    // 2. 预热全部 4 条只读连接，使它们都持有 active mmap 映射
    for _ in 0..8 {
        let _ = repo.get_setting("bloat_0").unwrap();
    }

    // 3. 删除绝大部分数据制造大量空闲页
    mgr.write(DbKind::User, |tx| {
        tx.execute("DELETE FROM settings WHERE key LIKE 'bloat_%'", [])?;
        Ok(())
    })
    .expect("delete bloat");

    // 4. 执行安全 VACUUM（自动暂停 4 条只读池 mmap_size=0 -> VACUUM -> 恢复 mmap_size）
    let vac = mgr.vacuum_db(DbKind::User).expect("vacuum user.db");
    assert!(vac.ok);
    assert_eq!(vac.db, DbKind::User);
    assert!(
        vac.before > 500_000,
        "expected bloated db before vacuum, got {}",
        vac.before
    );
    assert!(
        vac.after < vac.before / 2,
        "expected VACUUM to shrink file significantly: before={}, after={}",
        vac.before,
        vac.after
    );

    // 5. 验证 VACUUM 后只读池与写连接均已恢复 mmap_size 并可正常读写
    mgr.read(DbKind::User, |conn| {
        let mm: i64 = conn.pragma_query_value(None, "mmap_size", |r| r.get(0))?;
        assert_eq!(mm, DEFAULT_MMAP_SIZE);
        Ok(())
    })
    .expect("readonly mmap restored");

    mgr.write_raw(DbKind::User, |conn| {
        let mm: i64 = conn.pragma_query_value(None, "mmap_size", |r| r.get(0))?;
        assert_eq!(mm, DEFAULT_MMAP_SIZE);
        Ok(())
    })
    .expect("writer mmap restored");

    repo.set_setting("post_vacuum", "alive").unwrap();
    assert_eq!(
        repo.get_setting("post_vacuum").unwrap(),
        Some("alive".to_string())
    );
}

// ---------------------------------------------------------------------------
// 6. .db.gz 在线备份与 20 份轮转
// ---------------------------------------------------------------------------

#[test]
fn backup_user_db_creates_valid_gzip_snapshot_and_rotates_20() {
    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(Arc::clone(&mgr));

    // 在 WAL 活跃状态下写入数据，不手动 checkpoint，验证在线备份包含 WAL 最新提交
    repo.set_setting("backup_probe", "v2_alive").unwrap();
    repo.add_tag("备份校验标签").unwrap();

    let gz_path = backup_user_db(tmp.path()).expect("backup_user_db");
    assert!(gz_path.is_file());
    let fname = gz_path.file_name().unwrap().to_string_lossy();
    assert!(fname.starts_with("user-") && fname.ends_with(".db.gz"));

    // 解压 .db.gz 并用独立 SQLite 连接校验完整性与业务数据
    let restored_path = tmp.path().join("restored_check.db");
    {
        let gz_file = File::open(&gz_path).expect("open gz");
        let mut decoder = GzDecoder::new(gz_file);
        let mut out = File::create(&restored_path).expect("create restored");
        copy(&mut decoder, &mut out).expect("gunzip");
    }
    {
        let conn = Connection::open(&restored_path).expect("open restored");
        let check: String = conn
            .pragma_query_value(None, "quick_check", |r| r.get(0))
            .expect("quick_check");
        assert_eq!(check, "ok");

        let val: String = conn
            .query_row(
                "SELECT value FROM settings WHERE key = 'backup_probe'",
                [],
                |r| r.get(0),
            )
            .expect("read restored setting");
        assert_eq!(val, "v2_alive");

        let tag_cnt: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM tags WHERE name = '备份校验标签'",
                [],
                |r| r.get(0),
            )
            .expect("read restored tag");
        assert_eq!(tag_cnt, 1);
    }

    // 连续触发 24 次备份（总计 25 次），校验自动轮转仅保留最新 20 份
    let mut last_path = gz_path;
    for i in 0..24 {
        repo.set_setting("backup_seq", &i.to_string()).unwrap();
        last_path = mgr.backup_user_db().expect("mgr.backup_user_db");
    }

    let backups = list_user_backups(tmp.path()).expect("list backups");
    assert_eq!(backups.len(), USER_BACKUP_KEEP);
    // 刚生成的最新一份绝不能被轮转误删，且排在列表首位
    assert!(last_path.is_file());
    assert_eq!(backups[0].path, last_path);

    // 即使传入 keep=0，也绝不误删唯一最新一份
    let bdir = tmp.path().join("backups");
    let kept = rotate_user_backups(&bdir, 0).expect("rotate keep=0");
    assert_eq!(kept.len(), 1);
    assert!(last_path.is_file());
}

// ---------------------------------------------------------------------------
// 7. datadir.txt 指针读写与失效探测
// ---------------------------------------------------------------------------

#[test]
fn datadir_pointer_read_write_validation_and_issue_detection() {
    let tmp = TempDir::new().expect("tempdir");
    let default_dir = tmp.path().join("default_root");
    let custom_dir = tmp.path().join("custom_data_dir");
    let store = DataDirStore::new(&default_dir);

    // 1. 初始无 datadir.txt -> 回落 default_dir，无 pointer_issue
    let r0 = store.resolve();
    assert_eq!(r0.current, default_dir);
    assert!(r0.is_default);
    assert_eq!(r0.pointer_issue, None);
    assert_eq!(store.pointer_issue(), None);

    // 2. 拒绝非法目标（空、..、盘根、系统目录）
    assert!(store.set_data_dir(Some(Path::new(""))).is_err());
    assert!(store.set_data_dir(Some(Path::new(r"D:\a\..\b"))).is_err());
    assert!(store.set_data_dir(Some(Path::new(r"C:\"))).is_err());
    assert!(store
        .set_data_dir(Some(Path::new(r"C:\Windows\FileButlerTest")))
        .is_err());

    // 3. 写入合法自定义目录
    let applied = store
        .set_data_dir(Some(&custom_dir))
        .expect("set custom dir");
    assert!(custom_dir.is_dir());
    assert!(store.marker_path().is_file());
    assert_eq!(store.get_data_dir(), applied);
    let r1 = store.resolve();
    assert!(!r1.is_default);
    assert_eq!(r1.pointer_issue, None);

    // 4. 兼容带 UTF-8 BOM 的 datadir.txt
    let bom_content = format!("\u{feff}{}\r\n", custom_dir.display());
    fs::write(store.marker_path(), bom_content.as_bytes()).expect("write bom");
    assert_eq!(store.pointer_issue(), None);
    assert_eq!(store.get_data_dir(), custom_dir);

    // 5. 目标目录被移除 -> pointer_issue() 准确报警并回落 default_dir
    fs::remove_dir_all(&custom_dir).expect("remove custom dir");
    let issue = store.pointer_issue();
    assert!(issue.is_some());
    assert_eq!(
        issue.as_deref(),
        Some(custom_dir.to_string_lossy().as_ref())
    );
    assert_eq!(store.get_data_dir(), default_dir);

    // 6. 传 None 清除指针恢复默认
    store.set_data_dir(None).expect("reset pointer");
    assert!(!store.marker_path().exists());
    assert_eq!(store.pointer_issue(), None);
    assert_eq!(store.get_data_dir(), default_dir);
}

// ---------------------------------------------------------------------------
// 8. Win32 disk_status 与 10 GB / 3 GB 水位熔断判定
// ---------------------------------------------------------------------------

#[test]
fn disk_status_queries_win32_and_evaluates_watermarks() {
    let tmp = TempDir::new().expect("tempdir");

    // 真实 Win32 GetDiskFreeSpaceExW 查询已存在目录
    let st = disk_status(tmp.path()).expect("disk_status on tempdir");
    assert!(st.total > 0);
    assert!(st.free > 0);
    assert!(st.free <= st.total);
    assert!(st.total_gb > 0.0);
    assert!(st.free_gb > 0.0);
    assert_eq!(st.warn_gb, DISK_WARN_DEFAULT_GB);
    assert_eq!(st.critical_gb, DISK_CRITICAL_DEFAULT_GB);
    assert!(st.drive.ends_with(':'));
    assert!(matches!(st.level.as_str(), "ok" | "warn" | "critical"));

    // 尚未创建的嵌套路径自动回溯到最近存在的父目录
    let missing_nested = tmp.path().join("not_yet").join("deep_dir");
    let st_nested = disk_status(&missing_nested).expect("disk_status on non-existent child");
    assert_eq!(st_nested.total, st.total);
    assert_eq!(st_nested.drive, st.drive);

    // 精确验证 10 GB 预警 & 3 GB 红线熔断边界
    let gb: u64 = 1024 * 1024 * 1024;
    let fake_path = Path::new(r"D:\FileButlerData");

    let ok_st = evaluate_disk_status(fake_path, 500 * gb, 50 * gb, 10.0, 3.0);
    assert!(!ok_st.warning);
    assert!(!ok_st.critical);
    assert_eq!(ok_st.level, "ok");
    assert_eq!(ok_st.drive, "D:");

    let exact_10 = evaluate_disk_status(fake_path, 500 * gb, 10 * gb, 10.0, 3.0);
    assert!(!exact_10.warning);
    assert!(!exact_10.critical);
    assert_eq!(exact_10.level, "ok");

    let warn_st = evaluate_disk_status(fake_path, 500 * gb, 9 * gb, 10.0, 3.0);
    assert!(warn_st.warning);
    assert!(!warn_st.critical);
    assert_eq!(warn_st.level, "warn");

    let exact_3 = evaluate_disk_status(fake_path, 500 * gb, 3 * gb, 10.0, 3.0);
    assert!(exact_3.warning);
    assert!(!exact_3.critical);
    assert_eq!(exact_3.level, "warn");

    let crit_st = evaluate_disk_status(fake_path, 500 * gb, 2 * gb, 10.0, 3.0);
    assert!(crit_st.warning);
    assert!(crit_st.critical);
    assert_eq!(crit_st.level, "critical");

    // 校验 db_sizes 辅助接口
    let mgr = MultiDbManager::open(tmp.path()).expect("open manager");
    let sizes = mgr.db_sizes();
    assert_eq!(sizes.len(), 4);
    assert!(sizes[&DbKind::User].db > 0);
}

#[test]
fn vacuum_coordinates_with_inflight_and_waiting_readers_without_deadlock() {
    use std::str::FromStr;
    use std::sync::Barrier;
    use std::time::Duration;

    let tmp = TempDir::new().expect("tempdir");
    let mgr = Arc::new(MultiDbManager::open(tmp.path()).expect("open manager"));
    let repo = UserRepo::new(Arc::clone(&mgr));
    repo.set_setting("k", "v").unwrap();

    let barrier = Arc::new(Barrier::new(2));
    let mgr_r1 = Arc::clone(&mgr);
    let b1 = Arc::clone(&barrier);
    let reader1 = thread::spawn(move || {
        mgr_r1
            .read(DbKind::User, |conn| {
                // 通知主线程在途读已开始，短暂持锁以测试 suspend_mmap 等待归还
                b1.wait();
                thread::sleep(Duration::from_millis(40));
                let val: String =
                    conn.query_row("SELECT value FROM settings WHERE key = 'k'", [], |r| {
                        r.get(0)
                    })?;
                assert_eq!(val, "v");
                Ok(())
            })
            .expect("inflight reader succeeds");
    });

    barrier.wait();
    let vac = mgr.vacuum_db(DbKind::User).expect("vacuum user.db");
    assert!(vac.ok);
    reader1.join().expect("reader1 join");

    // 校验 catalog.db 同样支持安全 VACUUM
    let cat_vac = mgr.vacuum_db(DbKind::Catalog).expect("vacuum catalog.db");
    assert!(cat_vac.ok);
    assert_eq!(cat_vac.db, DbKind::Catalog);

    // 校验 OutboxKind 解析往返
    assert_eq!(OutboxKind::from_str("path_moved").unwrap(), OutboxKind::PathMoved);
    assert_eq!(OutboxKind::from_str("path_removed").unwrap(), OutboxKind::PathRemoved);
    assert_eq!(OutboxKind::from_str("dir_removed").unwrap(), OutboxKind::DirRemoved);
    assert!(OutboxKind::from_str("invalid_kind").is_err());
}
