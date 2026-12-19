"""FileButler v2.0.0 底层接口契约校验测试：
1. contracts/schema-v2.sql 四个数据库分段均可合法建库，触发器与 FTS5 正常；
2. 覆盖全部 26 张 v1 存量表（零遗漏）+ v2 新增元表；
3. contracts/rpc-protocol-v2.json 与 backend/api.py 公共方法及签名 100% 对齐。
"""
import ast
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name}" + (f" -> {detail}" if detail else ""))


def split_schema_sections(sql_text):
    sections = {}
    cur = None
    buf = []
    for line in sql_text.splitlines():
        m = re.match(r"^--\s*@db:([A-Za-z0-9_.-]+)\s*$", line.strip())
        if m:
            if cur:
                sections[cur] = "\n".join(buf).strip()
            cur = m.group(1)
            buf = []
        elif cur:
            buf.append(line)
    if cur:
        sections[cur] = "\n".join(buf).strip()
    return sections


def main():
    schema_path = ROOT / "contracts" / "schema-v2.sql"
    rpc_path = ROOT / "contracts" / "rpc-protocol-v2.json"
    check("schema-v2.sql 存在", schema_path.is_file())
    check("rpc-protocol-v2.json 存在", rpc_path.is_file())

    sections = split_schema_sections(schema_path.read_text(encoding="utf-8"))
    expected_dbs = {"user.db", "catalog.db", "content.db", "knowledge.db"}
    check("包含精确 4 个业务库分段", set(sections.keys()) == expected_dbs, str(sections.keys()))

    all_tables = set()
    with tempfile.TemporaryDirectory(prefix="fb_v2_contract_") as td:
        for db_name, ddl in sections.items():
            conn = sqlite3.connect(os.path.join(td, db_name))
            try:
                conn.executescript(ddl)
                conn.commit()
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
                tset = {r[0] for r in rows}
                all_tables.update(tset)
                check(f"{db_name} 含 schema_meta", "schema_meta" in tset)
                # 验证触发器与 FTS5 冒烟
                if db_name == "catalog.db":
                    conn.execute(
                        "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,pinyin,pinyin_ini,parent_name) "
                        "VALUES(1,'C:\\\\tmp\\\\测试报告.pdf','测试报告.pdf','pdf','文档',123,1.0,'ceshibaogao','csbg','tmp')"
                    )
                    hit = conn.execute(
                        "SELECT rowid FROM file_fts WHERE file_fts MATCH '\"测试报\"'"
                    ).fetchall()
                    check("catalog.db file_fts 插入触发器生效", len(hit) == 1, str(hit))
                    conn.execute("DELETE FROM file_index WHERE name='测试报告.pdf'")
                    hit2 = conn.execute(
                        "SELECT rowid FROM file_fts WHERE file_fts MATCH '\"测试报\"'"
                    ).fetchall()
                    check("catalog.db file_fts 删除触发器生效", len(hit2) == 0, str(hit2))
                elif db_name == "knowledge.db":
                    conn.execute("INSERT INTO kb_folders(path,added_at) VALUES('C:\\\\kb',1.0)")
                    fid = conn.execute("SELECT id FROM kb_folders").fetchone()[0]
                    conn.execute("INSERT INTO kb_files(folder_id,path) VALUES(?,'C:\\\\kb\\\\a.md')", (fid,))
                    file_id = conn.execute("SELECT id FROM kb_files").fetchone()[0]
                    conn.execute("INSERT INTO chunks(file_id,seq,text,btext) VALUES(?,0,'hello world','hello world')", (file_id,))
                    ch = conn.execute("SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH 'hello'").fetchall()
                    check("knowledge.db chunk_fts 触发器生效", len(ch) == 1)
                    conn.execute("INSERT INTO kb_facts(fid,text,btext) VALUES('f1','预算 100w','预算 100w')")
                    fh = conn.execute("SELECT rowid FROM kb_facts_fts WHERE kb_facts_fts MATCH '100w'").fetchall()
                    check("knowledge.db kb_facts_fts 触发器生效", len(fh) == 1)
            finally:
                conn.close()

    # 校验全部 26 张 v1 存量表零遗漏
    v1_tables = {
        "settings", "rules", "favorites", "exclude_rules", "tags", "file_tags",
        "organize_templates", "operations", "weekly_reports", "qa_sessions", "qa_messages",
        "watch_roots", "file_index", "file_fts",
        "doc_content_state", "doc_content_fts",
        "kb_folders", "kb_files", "kb_collections", "kb_collection_files",
        "kb_links", "kb_manual_links", "kb_facts", "kb_fact_events", "kb_facts_fts",
        "kb_shadow", "chunks", "chunk_fts", "img_index", "img_clip",
    }
    missing = v1_tables - all_tables
    check("全部 v1 表完整映射到 v2 四库", not missing, f"missing={missing}")

    # 校验新增 v2 元表
    for new_tbl in ("sync_outbox", "usn_checkpoints", "vector_spaces", "sync_cursor"):
        check(f"包含 v2 新增表 {new_tbl}", new_tbl in all_tables)

    # 校验 RPC 契约与 Api AST 100% 对齐
    rpc = json.loads(rpc_path.read_text(encoding="utf-8"))
    tree = ast.parse((ROOT / "backend" / "api.py").read_text(encoding="utf-8"))
    api_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Api")
    ast_methods = {
        item.name: [a.arg for a in item.args.args if a.arg != "self"]
        for item in api_cls.body
        if isinstance(item, ast.FunctionDef) and not item.name.startswith("_")
    }
    rpc_methods = rpc.get("methods", {})
    missing_rpc = set(ast_methods) - set(rpc_methods)
    extra_rpc = set(rpc_methods) - set(ast_methods)
    check("RPC 契约覆盖全部 Api 公共方法", not missing_rpc and not extra_rpc,
          f"missing={missing_rpc} extra={extra_rpc}")
    sig_mismatch = [
        m for m, args in ast_methods.items()
        if m in rpc_methods and rpc_methods[m].get("args") != args
    ]
    check("RPC 契约方法参数签名与 Api 一致", not sig_mismatch, str(sig_mismatch[:5]))
    check("Named Pipe 传输协议声明完整",
          rpc.get("transport", {}).get("kind") == "windows_named_pipe"
          and "$/handshake" in rpc.get("control_methods", {})
          and "$/cancel" in rpc.get("control_methods", {})
          and "$/event" in rpc.get("control_methods", {}))

    print(f"test_v200_contracts: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
