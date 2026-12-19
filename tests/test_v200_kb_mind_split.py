"""v2.0.0 Phase 1 Lane B：kb_mind 模块化拆包边界、行数、无环依赖、导出完备性与 monkeypatch 兼容测试。"""
import ast
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from unittest import mock

_SANDBOX = tempfile.mkdtemp(prefix="fb_v200_kbmind_split_")
os.environ["APPDATA"] = _SANDBOX
_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import backend.knowledge.kb_mind as kb_mind_pkg  # noqa: E402
from backend import db, fileindex, llm  # noqa: E402
from backend.knowledge import kb_mind  # noqa: E402

PASS, FAIL = 0, 0
MAX_LINES = 450

EXPECTED_SUBMODULES = (
    "__init__.py",
    "_shared.py",
    "vault.py",
    "collections.py",
    "links.py",
    "facts.py",
    "shadow.py",
    "graph.py",
    "notes.py",
)

EXPECTED_OWNERSHIP = {
    "collections": (
        "list_collections",
        "create_collection",
        "delete_collection",
        "set_collection_files",
    ),
    "vault": (
        "kb_tree",
        "file_outline",
        "file_chunks",
        "related_docs",
    ),
    "links": (
        "_resolve_link_target",
        "sync_md_metadata",
        "_normalize_link_pair",
        "add_manual_link",
        "remove_manual_link",
    ),
    "facts": (
        "_next_fid",
        "add_fact",
        "edit_fact",
        "pin_fact",
        "set_fact_tier",
        "invalidate_fact",
        "restore_fact",
        "delete_fact_permanently",
        "purge_archived_facts",
        "list_facts",
        "search_facts",
        "_replay_events",
        "replay_facts",
        "doctor",
        "context_card",
    ),
    "shadow": (
        "list_shadow",
        "enqueue_shadow",
        "approve_shadow",
        "dismiss_shadow",
        "verify_quote",
        "_parse_adj_op",
        "adjudicate_candidate",
        "_commit_candidate_fact",
        "extract_shadow_from_qa",
        "extract_shadow_from_scope",
    ),
    "graph": (
        "_extract_graph_keywords",
        "build_graph",
    ),
    "notes": (
        "_is_under_kb_folders",
        "_atomic_write_utf8",
        "save_markdown_note",
        "update_markdown_file",
        "_sync_after_md_write",
        "export_facts_markdown",
    ),
    "_shared": (
        "_vec_bytes",
        "_try_embed_one",
        "_fact_to_dict",
        "_cos_sim",
        "_norm_quote_text",
    ),
}

EXPECTED_CONSTANTS = (
    "FACT_TIERS",
    "SHADOW_ACTIONS",
    "_EXTRACT_FORMAT",
    "_ADJ_NOOP",
    "_ADJ_ASK",
    "_ADJ_PROMPT",
    "_GRAPH_STOP_CHARS",
    "_GRAPH_STOP_WORDS",
    "_EN_WORD_RE",
    "_CJK_RUN_RE",
)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def _init_sandbox_db():
    db.init_db()
    conn = db.get_conn()
    try:
        conn.executescript(fileindex.SCHEMA_EXTRA)
        conn.commit()
    finally:
        conn.close()
    db.init_db()


def _detect_cycle(graph):
    state = {}  # 0=unvisited, 1=visiting, 2=done

    def _dfs(node, path):
        state[node] = 1
        for nxt in graph.get(node, ()):
            st = state.get(nxt, 0)
            if st == 1:
                return path + [nxt]
            if st == 0:
                cyc = _dfs(nxt, path + [nxt])
                if cyc:
                    return cyc
        state[node] = 2
        return None

    for n in sorted(graph):
        if state.get(n, 0) == 0:
            cyc = _dfs(n, [n])
            if cyc:
                return cyc
    return None


def main():
    pkg_dir = _REPO_ROOT / "backend" / "knowledge" / "kb_mind"
    legacy_file = _REPO_ROOT / "backend" / "knowledge" / "kb_mind.py"
    legacy_globs = list((_REPO_ROOT / "backend" / "knowledge").glob("kb_mind_legacy*"))

    # ---------- 1. 包结构与无冲突校验 ----------
    check("原单体 backend/knowledge/kb_mind.py 已移除", not legacy_file.exists(), str(legacy_file))
    check("无 kb_mind_legacy 残留废文件", len(legacy_globs) == 0, str(legacy_globs))
    check("backend/knowledge/kb_mind 包目录存在", pkg_dir.is_dir(), str(pkg_dir))

    actual_files = sorted(p.name for p in pkg_dir.glob("*.py"))
    check(
        "包内子模块集合精确匹配预期",
        actual_files == sorted(EXPECTED_SUBMODULES),
        f"actual={actual_files}",
    )

    check(
        "import backend.knowledge.kb_mind 与 from backend.knowledge import kb_mind 100% 等价",
        kb_mind_pkg is kb_mind
        and pathlib.Path(kb_mind.__file__).resolve() == (pkg_dir / "__init__.py").resolve(),
        str(getattr(kb_mind, "__file__", None)),
    )

    # ---------- 2. 单文件行数目标 <= 450 行 ----------
    oversized = []
    empty_files = []
    for fname in EXPECTED_SUBMODULES:
        p = pkg_dir / fname
        n = len(p.read_text(encoding="utf-8").splitlines())
        if n == 0:
            empty_files.append(fname)
        if n > MAX_LINES:
            oversized.append((fname, n))
    check(
        f"所有子模块非空且单文件行数 <= {MAX_LINES}",
        not empty_files and not oversized,
        f"empty={empty_files}, oversized={oversized}",
    )

    # ---------- 3. PyInstaller 静态导入与 FileButler.spec 兼容 ----------
    spec_text = (_REPO_ROOT / "FileButler.spec").read_text(encoding="utf-8")
    check("FileButler.spec 引用 backend.knowledge.kb_mind", "'backend.knowledge.kb_mind'" in spec_text)
    init_tree = ast.parse((pkg_dir / "__init__.py").read_text(encoding="utf-8"))
    static_submods = set()
    for node in init_tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                static_submods.add(node.module)
            else:
                for alias in node.names:
                    static_submods.add(alias.name)
    non_init = {f[:-3] for f in EXPECTED_SUBMODULES if f != "__init__.py"}
    check(
        "__init__.py 静态导入全部子模块（保障 PyInstaller 自动收集）",
        non_init.issubset(static_submods),
        f"missing={sorted(non_init - static_submods)}",
    )

    # ---------- 4. 零循环导入（AST 依赖图 + 冷启动单子模块导入） ----------
    dep_graph = {}
    for fname in EXPECTED_SUBMODULES:
        if fname == "__init__.py":
            continue
        mod = fname[:-3]
        tree = ast.parse((pkg_dir / fname).read_text(encoding="utf-8"))
        deps = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module:
                    deps.add(node.module.split(".")[0])
                else:
                    for alias in node.names:
                        if alias.name in non_init:
                            deps.add(alias.name)
        dep_graph[mod] = sorted(deps)
    cycle = _detect_cycle(dep_graph)
    check("包内子模块依赖图为 DAG（零循环导入）", cycle is None, f"cycle={cycle}, graph={dep_graph}")

    cold_failures = []
    for mod in sorted(non_init):
        cmd = [sys.executable, "-c", f"import backend.knowledge.kb_mind.{mod}"]
        env = dict(os.environ, PYTHONUTF8="1", APPDATA=_SANDBOX)
        proc = subprocess.run(cmd, cwd=str(_REPO_ROOT), env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            cold_failures.append((mod, proc.stderr.strip()))
    check("全部子模块支持独立冷启动导入", not cold_failures, str(cold_failures))

    # ---------- 5. 导出完备性与子模块职责归属 ----------
    missing_exports = []
    wrong_owner = []
    for submod, names in EXPECTED_OWNERSHIP.items():
        expected_mod = f"backend.knowledge.kb_mind.{submod}"
        for name in names:
            if not hasattr(kb_mind, name):
                missing_exports.append(name)
                continue
            obj = getattr(kb_mind, name)
            if not callable(obj):
                wrong_owner.append((name, "not_callable"))
                continue
            if getattr(obj, "__module__", "") != expected_mod:
                wrong_owner.append((name, obj.__module__, expected_mod))
    missing_consts = [c for c in EXPECTED_CONSTANTS if not hasattr(kb_mind, c)]
    missing_deps = [d for d in ("db", "llm", "parsers") if not hasattr(kb_mind, d)]
    check(
        "全部公开/内部函数在 kb_mind 顶层完整导出",
        not missing_exports and not missing_consts and not missing_deps,
        f"funcs={missing_exports}, consts={missing_consts}, deps={missing_deps}",
    )
    check("各函数 __module__ 精准归属对应职责子模块", not wrong_owner, str(wrong_owner))

    # 校验仓库内所有后端引用点（api.py / rag.py / indexer.py）在 kb_mind 上均可解析
    missing_repo_refs = []
    for rel in ("backend/api.py", "backend/knowledge/rag.py", "backend/knowledge/indexer.py"):
        tree = ast.parse((_REPO_ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "kb_mind":
                if not hasattr(kb_mind, node.attr):
                    missing_repo_refs.append((rel, node.lineno, node.attr))
    check("后端调用方（api/rag/indexer）引用的全部 kb_mind 符号均存在", not missing_repo_refs, str(missing_repo_refs))

    # ---------- 6. Monkeypatch 兼容性实测（隔离沙盒） ----------
    _init_sandbox_db()

    # 6a) monkeypatch kb_mind.llm（整模块替换）命中 extract_shadow_from_qa 与 _try_embed_one
    class _FakeChat:
        def chat(self, *a, **kw):
            return '[{"topic":"测试","tier":"core","text":"模块化拆分保障 monkeypatch 兼容","quote":"保障 monkeypatch 兼容","source_index":1}]'

    class _FakeEmbed:
        def embed_one(self, text):
            return [0.6, 0.8, 0.0, 0.0]

    class _FakeLLM:
        @staticmethod
        def chat_available():
            return True

        @staticmethod
        def get_chat_client():
            return _FakeChat()

        @staticmethod
        def embed_available():
            return True

        @staticmethod
        def get_embed_client():
            return _FakeEmbed()

    orig_kb_llm = kb_mind.llm
    try:
        kb_mind.llm = _FakeLLM()
        vec = kb_mind._try_embed_one("probe")
        ext = kb_mind.extract_shadow_from_qa(
            "为什么要保证 monkeypatch 兼容？",
            "模块化拆分保障 monkeypatch 兼容。",
            sources=[{"index": 1, "file": "spec.md", "snippet": "保障 monkeypatch 兼容"}],
        )
        check(
            "monkeypatch kb_mind.llm 穿透至 _shared/_try_embed_one 与 shadow/extract_shadow_from_qa",
            vec == [0.6, 0.8, 0.0, 0.0] and ext.get("ok") is True and ext.get("added") == 1,
            f"vec={vec}, ext={ext}",
        )
    finally:
        kb_mind.llm = orig_kb_llm

    # 6b) monkeypatch kb_mind.add_fact 穿透至 shadow.approve_shadow
    sh = kb_mind.enqueue_shadow("ADD", "验证顶层函数 monkeypatch 转发", topic="兼容")
    called = []
    orig_add_fact = kb_mind.add_fact

    def _spy_add_fact(*a, **kw):
        called.append((a, kw))
        return orig_add_fact(*a, **kw)

    try:
        kb_mind.add_fact = _spy_add_fact
        ap_res = kb_mind.approve_shadow(sh["item"]["id"])
        check(
            "monkeypatch kb_mind.add_fact 穿透至 shadow.approve_shadow",
            ap_res.get("ok") is True and len(called) == 1,
            f"ap_res={ap_res}, called={len(called)}",
        )
    finally:
        kb_mind.add_fact = orig_add_fact

    # 6c) monkeypatch kb_mind.doctor 穿透至 facts.context_card 与 graph.build_graph
    sentinel_doc = {
        "ok": True, "events": 99, "total": 99, "active": 9, "pinned": 1,
        "superseded": 0, "dead": 0, "links": 0, "collections": 0,
        "shadow_pending": 0, "fts_synced": True, "replayed": False,
    }
    orig_doctor = kb_mind.doctor
    try:
        kb_mind.doctor = lambda: sentinel_doc
        card = kb_mind.context_card()
        g = kb_mind.build_graph()
        check(
            "monkeypatch kb_mind.doctor 穿透至 context_card 与 build_graph",
            card["doctor"] is sentinel_doc and g["doctor"] is sentinel_doc and g["stats"]["active"] == 9,
            f"card_doc={card.get('doctor')}, g_stats={g.get('stats')}",
        )
    finally:
        kb_mind.doctor = orig_doctor

    # 6d) mock.patch.object(llm, ...) 原方式依然 100% 生效
    with mock.patch.object(llm, "embed_available", return_value=False):
        r = kb_mind.add_fact("原方式 patch backend.llm.embed_available 保持兼容", topic="回归")
        check("mock.patch.object(backend.llm, ...) 保持 100% 兼容", r.get("ok") is True, str(r))

    # 6e) monkeypatch kb_mind.db 穿透至 collections.list_collections
    db_hits = []

    class _ProxyDB:
        def get_conn(self):
            db_hits.append(True)
            return db.get_conn()

    orig_kb_db = kb_mind.db
    try:
        kb_mind.db = _ProxyDB()
        cols = kb_mind.list_collections()
        check(
            "monkeypatch kb_mind.db 穿透至 collections.list_collections",
            isinstance(cols, list) and len(db_hits) == 1,
            f"hits={len(db_hits)}",
        )
    finally:
        kb_mind.db = orig_kb_db

    shutil.rmtree(_SANDBOX, ignore_errors=True)
    print(f"\n{'ALL PASS' if FAIL == 0 else 'SOME FAILED'} ({PASS} passed, {FAIL} failed)")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
