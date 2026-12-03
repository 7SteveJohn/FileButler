"""v1.5.0 知识库 2.0（kb_mind）离线全流程回归套件（无 Ollama/API 也可 100% 运行）。"""
import os
import shutil
import sys
import tempfile

_SANDBOX = tempfile.mkdtemp(prefix="fb_v150_kbmind_")
os.environ["APPDATA"] = _SANDBOX
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import api as api_mod, db, fileindex, llm  # noqa: E402
from backend.knowledge import indexer, kb_mind, parsers  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def main():
    db.init_db()
    conn = db.get_conn()
    try:
        conn.executescript(fileindex.SCHEMA_EXTRA)
        conn.commit()
    finally:
        conn.close()
    db.init_db()
    vault = tempfile.mkdtemp(prefix="fb_v150_vault_")
    outside = tempfile.mkdtemp(prefix="fb_v150_outside_")
    try:
        ap = api_mod.Api()
        # 确保离线环境不请求本机真实 Ollama
        db.set_setting("llm_mode", "ollama")
        db.set_setting("ollama_host", "http://127.0.0.1:1")

        # ---------- 1. 创建知识库目录与 Obsidian Markdown 笔记（含无 AI 直写入库） ----------
        fld_res = indexer.add_folder(vault, source="manual")
        fid = fld_res["id"]

        note_b = kb_mind.save_markdown_note(
            fid,
            "Architecture.md",
            "---\ntitle: 架构白皮书\ntags: [arch, core]\n---\n\n# 核心引擎\n\n采用 SQLite WAL + FTS5 + Float32 向量索引。\n",
        )
        check("save_markdown_note 在白名单内创建并入库 .md",
              note_b.get("ok") is True and os.path.isfile(note_b["path"]), str(note_b))

        note_a = kb_mind.save_markdown_note(
            fid,
            "Meeting.md",
            "---\ntags: obsidian\n---\n\n# 周会纪要\n\n确认重构方案详见 [[Architecture|架构白皮书]] #release 。\n",
        )
        check("save_markdown_note 解析双链 [[Architecture]] 笔记",
              note_a.get("ok") is True and os.path.isfile(note_a["path"]), str(note_a))

        # 更新笔记 + 路径安全拦截
        upd_ok = kb_mind.update_markdown_file(
            note_b["path"],
            "---\ntitle: 架构白皮书\ntags: [arch, core]\n---\n\n# 核心引擎\n\n## 内存与向量\n\n采用 Float32 向量与事件溯源账本。\n",
        )
        check("update_markdown_file 原位写回合法 .md", upd_ok.get("ok") is True)

        trav = kb_mind.save_markdown_note(fid, "../evil.md", "# bad")
        check("save_markdown_note 拦截 ../ 路径穿越", trav.get("ok") is False, str(trav))
        out_md = os.path.join(outside, "leak.md")
        with open(out_md, "w", encoding="utf-8") as f:
            f.write("# external")
        out_upd = kb_mind.update_markdown_file(out_md, "# modified")
        check("update_markdown_file 拦截知识库白名单外路径", out_upd.get("ok") is False, str(out_upd))
        non_md = os.path.join(vault, "plain.txt")
        with open(non_md, "w", encoding="utf-8") as f:
            f.write("text")
        non_md_upd = kb_mind.update_markdown_file(non_md, "new text")
        check("update_markdown_file 仅允许编辑 .md 文件", non_md_upd.get("ok") is False)

        # ---------- 2. Obsidian 元数据、大纲、分块检视与正反向双链 ----------
        meta_a = parsers.extract_md_meta(open(note_a["path"], encoding="utf-8").read())
        check("parsers.extract_md_meta 提取 tags 与 wikilink",
              "obsidian" in meta_a["tags"] and "release" in meta_a["tags"]
              and any(l["target"] == "Architecture" for l in meta_a["links"]), str(meta_a))

        outline_b = parsers.extract_outline(note_b["path"])
        check("parsers.extract_outline 提取多级标题大纲",
              len(outline_b) >= 2 and outline_b[0]["title"] == "核心引擎" and outline_b[1]["level"] == 2,
              str(outline_b))

        rel_b = kb_mind.related_docs(note_b["path"], limit=6)
        check("related_docs 为目标笔记生成反链 backlinks",
              any(os.path.normcase(b["path"]) == os.path.normcase(note_a["path"]) for b in rel_b["backlinks"]),
              str(rel_b))

        rel_a = kb_mind.related_docs(note_a["path"], limit=6)
        check("related_docs 为源笔记解析出链 outlinks",
              any(os.path.normcase(o["path"]) == os.path.normcase(note_b["path"]) for o in rel_a["outlinks"]),
              str(rel_a))

        fc = kb_mind.file_chunks(note_b["path"])
        check("file_chunks 返回无向量分块明细与大纲",
              fc.get("indexed") is True and len(fc["chunks"]) >= 1 and fc["chunks"][0]["has_vec"] in (0, False),
              str(fc))

        # ---------- 3. 专题笔记本与多维作用域精确过滤 ----------
        col_res = kb_mind.create_collection("架构专题", description="仅含架构白皮书", paths=[note_b["path"]])
        check("create_collection 创建专题笔记本并关联文件", col_res.get("ok") is True)
        cid = col_res["collection"]["id"]

        empty_col = kb_mind.create_collection("空专题")["collection"]
        cids_col = db.chunk_ids_in_scope({"collection_id": cid})
        cids_empty = db.chunk_ids_in_scope({"collection_id": empty_col["id"]})
        cids_paths = db.chunk_ids_in_scope({"paths": [note_a["path"]]})
        arch_tag = next((x["id"] for x in ap.list_tags()["tags"] if x["name"] == "arch"), None)
        cids_tags = db.chunk_ids_in_scope({"tag_ids": [arch_tag]}) if arch_tag else set()

        check("chunk_ids_in_scope 专题/多路径/标签均精准返回且互不越界",
              bool(cids_col) and bool(cids_paths) and cids_col.isdisjoint(cids_paths) and bool(cids_tags))
        check("chunk_ids_in_scope 空专题返回空集而不回退全库",
              cids_empty is not None and len(cids_empty) == 0, str(cids_empty))

        kb_mind.set_collection_files(cid, [note_a["path"]], mode="add")
        kb_mind.set_collection_files(cid, [note_a["path"]], mode="remove")
        cols_after = kb_mind.list_collections()
        tgt_c = next(c for c in cols_after if c["id"] == cid)
        check("set_collection_files 支持 add/remove 且计数准确", tgt_c["n_files"] == 1, str(tgt_c))

        # ---------- 4. 知识卡事件流：新增 / 原位改字保真 / 替代链 / 作废恢复 / FTS / doctor ----------
        raw_quote = "原文逐字依据：必须坚持数据 100% 本机落盘，不经中转服务器。"
        f1 = kb_mind.add_fact(
            "所有文件与索引仅存本机应用目录", topic="隐私架构", tier="core",
            quote=raw_quote, src_path=note_b["path"], locator="# 核心引擎", pinned=True,
        )
        check("add_fact 成功生成 kb-xxx 编号且置顶",
              f1.get("ok") and f1["fact"]["fid"].startswith("kb-") and f1["fact"]["pinned"] in (1, True), str(f1))
        fid1 = f1["fact"]["fid"]

        edited = kb_mind.edit_fact(fid1, "所有文件、分块向量与账本严格留存用户本机", topic="隐私与安全")
        check("edit_fact 原位改字保留原 fid、原出处 quote 与置顶态",
              edited.get("ok") and edited["fact"]["fid"] == fid1
              and edited["fact"]["quote"] == raw_quote
              and edited["fact"]["src_path"] == os.path.abspath(note_b["path"])
              and edited["fact"]["pinned"] == 1,
              str(edited))

        f2 = kb_mind.add_fact(
            "检索索引升级为三视图联合工作台架构", topic="隐私与安全", tier="core",
            src_path=note_b["path"], supersede_fid=fid1,
        )
        fid2 = f2["fact"]["fid"]
        old_after = next(x for x in kb_mind.list_facts(limit=50) if x["fid"] == fid1)
        check("supersede 使旧卡状态变为 superseded 并记录 superseded_by",
              old_after["state"] == "superseded" and old_after["superseded_by"] == fid2 and old_after["pinned"] == 0,
              str(old_after))

        kb_mind.invalidate_fact(fid2)
        dead_row = next(x for x in kb_mind.list_facts(state="dead") if x["fid"] == fid2)
        check("invalidate_fact 将知识卡标为 dead", dead_row["state"] == "dead")
        kb_mind.restore_fact(fid2)
        act_row = next(x for x in kb_mind.list_facts(state="active") if x["fid"] == fid2)
        check("restore_fact 恢复知识卡为 active", act_row["state"] == "active")

        fts_hits = kb_mind.search_facts("三视图 工作台", limit=5)
        check("search_facts 无向量时走 kb_facts_fts 召回活跃知识卡",
              any(h["fid"] == fid2 for h in fts_hits), str(fts_hits))

        doc = kb_mind.doctor()
        check("doctor 校验事件流与 FTS 一致且计数准确",
              doc["ok"] is True and doc["fts_synced"] is True
              and doc["events"] >= 4 and doc["superseded"] == 1 and doc["active"] >= 1,
              str(doc))

        # ---------- 5. 影子待转正队列（ADD / UPDATE / SUPERSEDE / approve / dismiss） ----------
        sh1 = kb_mind.enqueue_shadow("ADD", "支持一键导出 Obsidian 笔记档案", topic="导出", tier="note", reason="测试新增")
        sh2 = kb_mind.enqueue_shadow("UPDATE", "升级为 v1.5.0 三视图工作台架构", topic="隐私与安全", target_fid=fid2)
        sh3 = kb_mind.enqueue_shadow("ADD", "待忽略的噪声条目", topic="杂项", tier="temp")
        check("enqueue_shadow 入队 3 条待审条目",
              len(kb_mind.list_shadow("pending")) == 3 and sh1["ok"] and sh2["ok"] and sh3["ok"])

        ap_one = kb_mind.approve_shadow(sh2["item"]["id"])
        updated_f2 = next(x for x in kb_mind.list_facts(state="active") if x["fid"] == fid2)
        check("approve_shadow(UPDATE) 原位更新目标知识卡并保留 fid",
              ap_one.get("ok") and "v1.5.0" in updated_f2["text"], str(updated_f2))

        dis = kb_mind.dismiss_shadow(sh3["item"]["id"])
        check("dismiss_shadow 忽略单条后队列仅剩 1 条",
              dis.get("ok") and len(kb_mind.list_shadow("pending")) == 1)

        ap_all = kb_mind.approve_shadow("all")
        check("approve_shadow('all') 转正剩余条目并清空 pending",
              ap_all.get("ok") and ap_all["approved"] == 1 and len(kb_mind.list_shadow("pending")) == 0)

        # ---------- 6. 知识树 / 识海图谱 / 上下文注入卡 / Obsidian Markdown 导出 / Api 全链路 ----------
        tree = ap.kb_tree(collection_id=None, tag_ids=None)
        check("Api.kb_tree 返回目录树与文件分块/知识卡计数",
              bool(tree["folders"]) and tree["folders"][0]["n_files"] >= 2)

        graph = ap.kb_graph()
        kinds = {n["kind"] for n in graph["nodes"]}
        ekinds = {e["kind"] for e in graph["edges"]}
        check("Api.kb_graph 构建 hub/doc/fact 节点与 wikilink/supersede/contains 边",
              {"hub", "doc", "fact"}.issubset(kinds)
              and {"contains", "wikilink", "supersede"}.issubset(ekinds),
              f"kinds={kinds}, ekinds={ekinds}")

        kb_mind.pin_fact(fid2, True)
        ov = ap.kb_overview()
        check("Api.kb_overview 返回含置顶卡的上下文注入卡与 doctor",
              ov.get("ok") and len(ov["card"]["pinned"]) >= 1 and "三视图" in ov["card"]["text"],
              str(ov.get("card")))

        exp = ap.kb_export_facts_md(folder_id=fid)
        check("Api.kb_export_facts_md 导出 Obsidian Markdown 至 FileButler-知识卡归档",
              exp.get("ok") and exp["count"] >= 2 and bool(exp["written"])
              and all(os.path.isfile(p) for p in exp["written"]),
              str(exp))

        kb_mind.delete_collection(cid)
        kb_mind.delete_collection(empty_col["id"])
        check("delete_collection 清理专题不影响本地磁盘文件",
              os.path.isfile(note_a["path"]) and os.path.isfile(note_b["path"]))

        # ---------- 7. 实跑 kb_action(compare/overview/extract)、kb_extract_from_scope、ask_cancel ----------
        class _FakeActionChat:
            def chat(self, messages, stream_cb=None, **kw):
                txt = '[{"topic":"架构","tier":"core","text":"采用 SQLite WAL 与 Float32 向量","quote":"SQLite WAL","source_index":1}]'
                if stream_cb:
                    stream_cb("对比结论 [1]")
                    return "对比结论 [1]"
                return txt

        orig_avail = llm.chat_available
        orig_client = llm.get_chat_client
        llm.chat_available = lambda *a, **kw: True
        llm.get_chat_client = lambda: _FakeActionChat()
        try:
            for act in ("overview", "compare", "extract"):
                ar = ap.kb_action(act, None)
                check(f"Api.kb_action('{act}') 真实链路无 NameError 并返回回答",
                      "error" not in ar and bool(ar.get("answer")), str(ar))
            er = ap.kb_extract_from_scope(None, 5)
            check("Api.kb_extract_from_scope 真实链路提炼入队",
                  er.get("ok") is True and er.get("added", 0) >= 1, str(er))
        finally:
            llm.chat_available = orig_avail
            llm.get_chat_client = orig_client

        # ---------- 8. 全仓后端 AST 作用域未定义符号守卫（彻底防 NameError） ----------
        import ast
        import builtins
        import glob

        _BUILTINS = set(dir(builtins)) | {
            "__file__", "__name__", "__doc__", "__package__", "__spec__", "__cached__", "__builtins__",
        }
        _COMP_TYPES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        _MATCH_AS = getattr(ast, "MatchAs", ())
        _MATCH_STAR = getattr(ast, "MatchStar", ())
        _MATCH_MAPPING = getattr(ast, "MatchMapping", ())

        def _collect_args(args):
            names = {a.arg for a in (args.posonlyargs + args.args + args.kwonlyargs)}
            if args.vararg:
                names.add(args.vararg.arg)
            if args.kwarg:
                names.add(args.kwarg.arg)
            return names

        def _collect_walrus(node):
            """收集表达式/推导式内穿透到当前非推导式作用域的 := 目标，不穿透 Lambda/def/class。"""
            names = set()

            def _w(n):
                if isinstance(n, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    return
                if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                    names.add(n.target.id)
                for child in ast.iter_child_nodes(n):
                    _w(child)

            _w(node)
            return names

        def _collect_globals(stmts):
            globs = set()

            def _w(n):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    return
                if isinstance(n, ast.Global):
                    globs.update(n.names)
                    return
                for child in ast.iter_child_nodes(n):
                    _w(child)

            for s in stmts:
                _w(s)
            return globs

        def _collect_local_defs(stmts):
            defs = set()

            def _walk(n):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defs.add(n.name)
                    return
                if isinstance(n, ast.Lambda):
                    return
                if isinstance(n, _COMP_TYPES):
                    # 海象运算符 (:=) 在推导式中绑定到最近的外层非推导式作用域，但不穿透内部 Lambda
                    defs.update(_collect_walrus(n))
                    return
                if isinstance(n, ast.Import):
                    for a in n.names:
                        defs.add(a.asname or a.name.split(".")[0])
                elif isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        if a.name != "*":
                            defs.add(a.asname or a.name)
                elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    defs.add(n.id)
                elif _MATCH_AS and isinstance(n, _MATCH_AS) and n.name:
                    defs.add(n.name)
                elif _MATCH_STAR and isinstance(n, _MATCH_STAR) and n.name:
                    defs.add(n.name)
                elif _MATCH_MAPPING and isinstance(n, _MATCH_MAPPING) and n.rest:
                    defs.add(n.rest)
                for child in ast.iter_child_nodes(n):
                    _walk(child)

            for s in stmts:
                _walk(s)
            return defs

        def _find_undefined_names(src, label):
            tree = ast.parse(src, filename=label)
            future_ann = any(
                isinstance(s, ast.ImportFrom) and s.module == "__future__"
                and any(a.name == "annotations" for a in s.names)
                for s in tree.body
            )
            mvis = _BUILTINS | _collect_local_defs(tree.body)
            hits = []

            def _check(node, visible, enclosing):
                if node is None:
                    return
                if isinstance(node, ast.Name):
                    if isinstance(node.ctx, (ast.Load, ast.Del)) and node.id not in visible:
                        hits.append((label, node.lineno, node.id))
                    return
                if isinstance(node, ast.ExceptHandler):
                    _check(node.type, visible, enclosing)
                    if node.name:
                        evis = visible | {node.name}
                        eenc = evis if visible is enclosing else enclosing
                    else:
                        evis, eenc = visible, enclosing
                    for st in node.body:
                        _check(st, evis, eenc)
                    return
                if isinstance(node, ast.Lambda):
                    for d in node.args.defaults:
                        _check(d, visible, enclosing)
                    for d in node.args.kw_defaults:
                        _check(d, visible, enclosing)
                    lvis = enclosing | _collect_args(node.args) | _collect_walrus(node.body)
                    _check(node.body, lvis, lvis)
                    return
                if isinstance(node, _COMP_TYPES):
                    cvis = set(enclosing) | _collect_walrus(node)
                    for i, g in enumerate(node.generators):
                        if i == 0:
                            _check(g.iter, visible, enclosing)
                        else:
                            _check(g.iter, cvis, cvis)
                        for sub in ast.walk(g.target):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                cvis.add(sub.id)
                        _check(g.target, cvis, cvis)
                        for ifc in g.ifs:
                            _check(ifc, cvis, cvis)
                    if isinstance(node, ast.DictComp):
                        _check(node.key, cvis, cvis)
                        _check(node.value, cvis, cvis)
                    else:
                        _check(node.elt, cvis, cvis)
                    return
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for d in node.decorator_list:
                        _check(d, visible, enclosing)
                    for d in node.args.defaults:
                        _check(d, visible, enclosing)
                    for d in node.args.kw_defaults:
                        _check(d, visible, enclosing)
                    tparams = {tp.name for tp in getattr(node, "type_params", ())}
                    if not future_ann:
                        ann_vis = visible | tparams
                        ann_enc = enclosing | tparams
                        for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs):
                            _check(a.annotation, ann_vis, ann_enc)
                        if node.args.vararg:
                            _check(node.args.vararg.annotation, ann_vis, ann_enc)
                        if node.args.kwarg:
                            _check(node.args.kwarg.annotation, ann_vis, ann_enc)
                        _check(node.returns, ann_vis, ann_enc)
                    globs = _collect_globals(node.body)
                    local_defs = _collect_local_defs(node.body) - globs
                    fvis = ((enclosing - globs) | (globs & mvis)) | tparams | _collect_args(node.args) | local_defs
                    for st in node.body:
                        _check(st, fvis, fvis)
                    return
                if isinstance(node, ast.ClassDef):
                    for d in node.decorator_list:
                        _check(d, visible, enclosing)
                    tparams = {tp.name for tp in getattr(node, "type_params", ())}
                    base_vis = visible | tparams
                    base_enc = enclosing | tparams
                    for b in node.bases:
                        _check(b, base_vis, base_enc)
                    for kw in node.keywords:
                        _check(kw.value, base_vis, base_enc)
                    globs = _collect_globals(node.body)
                    local_defs = _collect_local_defs(node.body) - globs
                    cvis = ((enclosing - globs) | (globs & mvis)) | tparams | local_defs
                    cls_enclosing = enclosing | tparams | {"__class__"}
                    for st in node.body:
                        _check(st, cvis, cls_enclosing)
                    return
                if isinstance(node, ast.AnnAssign) and future_ann:
                    _check(node.target, visible, enclosing)
                    _check(node.value, visible, enclosing)
                    return
                for child in ast.iter_child_nodes(node):
                    _check(child, visible, enclosing)

            for st in tree.body:
                _check(st, mvis, mvis)
            return hits

        # 守卫自检：确保扫描器能检出真实未定义符号，且不误报嵌套函数/类方法参数/嵌套推导式与 lambda
        _self_test_bad = (
            "class A:\n"
            "    cls_var = 10\n"
            "    def m1(self):\n"
            "        x = 1\n"
            "        fns = [lambda y: x + y + i for i in range(3)]\n"
            "        nested = [[i + j for j in range(2)] for i in range(2)]\n"
            "        wlam = lambda: (wy := 1) + wy\n"
            "        return fns, nested, wlam\n"
            "    def m2(self):\n"
            "        def inner(p):\n"
            "            return p + missing_in_inner\n"
            "        return inner(x) + cls_var\n"
            "def f_edge():\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as exc_leak:\n"
            "        _ = exc_leak\n"
            "    outer_v = 1\n"
            "    def g_inner():\n"
            "        global outer_v\n"
            "        return outer_v\n"
            "    bad_comp = [lam_y for _i in [1] if (lambda: (lam_y := 1))()]\n"
            "    del bad_del\n"
            "    return exc_leak, g_inner, bad_comp\n"
        )
        _bad_names = {name for _, _, name in _find_undefined_names(_self_test_bad, "<selftest>")}
        check("AST 守卫自检：精准捕获跨方法/嵌套函数/类变量/except泄漏/global/walrus/del 未定义符号且零误报",
              _bad_names == {"missing_in_inner", "x", "cls_var", "exc_leak", "outer_v", "lam_y", "bad_del"},
              str(_bad_names))

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        py_files = [os.path.join(repo_root, "main.py")] + sorted(
            glob.glob(os.path.join(repo_root, "backend", "**", "*.py"), recursive=True)
        )
        undef_hits = []
        for pf in py_files:
            with open(pf, encoding="utf-8") as _f:
                src = _f.read()
            undef_hits.extend(_find_undefined_names(src, os.path.relpath(pf, repo_root)))
        check("全仓 main.py + backend/**/*.py 零未定义符号 (防 NameError)",
              not undef_hits, str(undef_hits[:10]))

        print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
        return 0 if FAIL == 0 else 1
    finally:
        shutil.rmtree(vault, ignore_errors=True)
        shutil.rmtree(outside, ignore_errors=True)
        shutil.rmtree(_SANDBOX, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
