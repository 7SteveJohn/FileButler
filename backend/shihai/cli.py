# -*- coding: utf-8 -*-
"""识海统一命令行入口：`python -m shihai [--data-dir DIR] [--ns NS] <command>`。"""

import argparse
import json
import os
import sys
import time

from .adapters import NullEmbedder
from .hub import ShihaiHub
from .mcp_server import ShihaiMCPServer
from .server import DEFAULT_HOST, DEFAULT_PORT, start as start_server


def _default_data_dir():
    return (
        os.environ.get("SHIHAI_DATA_DIR")
        or os.environ.get("JARVIS_DATA_DIR")
        or os.path.join(os.getcwd(), "shihai_data")
    )


def _build_parser():
    ap = argparse.ArgumentParser(
        prog="shihai",
        description="识海（Shihai）长期个人记忆系统 CLI · 100% 纯 Python 标准库",
    )
    ap.add_argument("--data-dir", default=_default_data_dir(),
                    help="数据目录（默认读取 SHIHAI_DATA_DIR 或 ./shihai_data）")
    ap.add_argument("--ns", default="", help="命名空间（省略则使用 default）")
    ap.add_argument("--no-semantic", action="store_true",
                    help="禁用语义向量化，仅用纯关键词（FTS5 + LIKE）")

    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("status", help="查看活跃记忆列表与库状态（默认命令）")

    p_add = sub.add_parser("add", help="记住一条事实")
    p_add.add_argument("text", nargs="+", help="事实文本")
    p_add.add_argument("--kind", default="general",
                       choices=["hard", "general", "note", "temp"])
    p_add.add_argument("--topic", default=None)
    p_add.add_argument("--force", action="store_true")

    p_rec = sub.add_parser("recall", help="按关键词/语义召回记忆")
    p_rec.add_argument("query", nargs="+")

    p_card = sub.add_parser("card", help="输出当前记忆注入卡")
    p_card.add_argument("--cue", default="")
    p_card.add_argument("--budget", type=int, default=1200)

    p_fgt = sub.add_parser("forget", help="选择性遗忘（墓碑，可恢复）")
    p_fgt.add_argument("word", nargs="+")

    p_rst = sub.add_parser("restore", help="从墓碑恢复记忆")
    p_rst.add_argument("word", nargs="+")

    sub.add_parser("doctor", help="运行只读体检")
    sub.add_parser("health", help="查看健康摘要")

    p_aud = sub.add_parser("audit", help="重放原文日志审计漏记")
    p_aud.add_argument("--days", type=int, default=30)

    p_bak = sub.add_parser("backup", help="立即执行 SQLite 在线备份")
    p_bak.add_argument("--keep", type=int, default=7)

    sub.add_parser("night", help="执行一次夜班（备份→排期→快照→清理→晨报）")
    sub.add_parser("prune", help="清理过期影子日志与导出文件")

    p_exp = sub.add_parser("export", help="导出可读 Markdown 档案")
    p_exp.add_argument("--out", default=None)

    p_exj = sub.add_parser("export-jsonl", help="导出全量事件流 JSONL（无损迁移）")
    p_exj.add_argument("--out", default=None)

    p_imj = sub.add_parser("import-jsonl", help="从事件流 JSONL 导入并重放")
    p_imj.add_argument("path", help="JSONL 文件路径")

    p_sr = sub.add_parser("shadow-report", help="查看影子通道通过率与裁决分布")
    p_sr.add_argument("--days", type=int, default=3)

    p_sa = sub.add_parser("shadow-approve", help="查看或转正影子候选")
    p_sa.add_argument("targets", nargs="*", help="'all' 或序号列表；不传则仅列出待审项")

    sub.add_parser("namespaces", help="列出全部命名空间")

    p_srv = sub.add_parser("serve", help="启动 HTTP REST API + 记忆星图工作台")
    p_srv.add_argument("--host", default=DEFAULT_HOST)
    p_srv.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_srv.add_argument("--api-key", default=os.environ.get("SHIHAI_API_KEY", ""))
    p_srv.add_argument("--cors", default="")
    p_srv.add_argument("--open", action="store_true", help="启动后自动打开浏览器")

    sub.add_parser("mcp", help="启动 MCP Server（stdio JSON-RPC 2.0）")

    p_ev = sub.add_parser("eval", help="运行 LongMemEval-mini 六维 25 题评测")
    p_ev.add_argument("--mock", action="store_true")
    p_ev.add_argument("--llm", action="store_true")

    return ap


def main(argv=None):
    ap = _build_parser()
    args = ap.parse_args(argv)
    cmd = args.cmd or "status"

    if cmd == "eval":
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        eval_dir = os.path.join(root, "eval")
        if eval_dir not in sys.path:
            sys.path.insert(0, eval_dir)
        import eval25  # noqa: E402
        mode = "llm" if args.llm else ("mock" if args.mock else "offline")
        return eval25.run(mode)

    hub_kwargs = {}
    if args.no_semantic:
        hub_kwargs["embedder"] = NullEmbedder()
        hub_kwargs["assoc_enabled"] = False
    hub = ShihaiHub(args.data_dir, flat_default=True, **hub_kwargs)

    if cmd == "mcp":
        ShihaiMCPServer(hub).serve_stdio()
        return 0

    if cmd == "serve":
        srv, url = start_server(
            hub, host=args.host, port=args.port,
            api_key=args.api_key, cors_origin=args.cors,
            open_browser=args.open,
            logger=lambda s: print(s, flush=True),
        )
        print("识海星图与 REST API：%s （Ctrl+C 退出）" % url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            srv.shutdown()
            print("\n服务已停止")
        return 0

    if cmd == "namespaces":
        print(json.dumps({"namespaces": hub.list_namespaces()},
                         ensure_ascii=False, indent=2))
        return 0

    mem = hub.get(args.ns or None)

    if cmd == "add":
        ok, reason, rep = mem.add(
            " ".join(args.text), kind=args.kind, topic=args.topic,
            source="console", force=args.force,
        )
        if ok:
            print("已记住" + ("（顶替：%s）" % "、".join(rep) if rep else ""))
            return 0
        print("未写入（%s）" % reason)
        return 1

    if cmd == "recall":
        items = mem.recall(" ".join(args.query), semantic=not args.no_semantic)
        for f in items:
            via = (" [%s]" % f["via"]) if f.get("via") else ""
            print("%s [%s]%s %s" % (f["fid"], f["kind"], via, f["text"]))
        if not items:
            print("(无匹配记忆)")
        return 0

    if cmd == "card":
        print(mem.card(budget=args.budget, cue=args.cue) or "(空)")
        return 0

    if cmd == "forget":
        n = mem.forget(" ".join(args.word))
        print("作废 %d 条（墓碑，可用 restore 恢复）" % n)
        return 0

    if cmd == "restore":
        n, texts = mem.restore(" ".join(args.word))
        print("恢复 %d 条：%s" % (n, "；".join(texts) if texts else "(无)"))
        return 0

    if cmd == "doctor":
        print(json.dumps(mem.doctor(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "health":
        print(json.dumps(mem.health(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "audit":
        rep = mem.audit(days=args.days)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    if cmd == "backup":
        p = mem.backup(keep=args.keep)
        print("备份完成：%s" % p if p else "备份失败")
        return 0 if p else 1

    if cmd == "night":
        rep = mem.night_shift()
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    if cmd == "prune":
        print(json.dumps(mem.prune_storage(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "export":
        print("已导出：" + mem.export(path=args.out))
        return 0

    if cmd == "export-jsonl":
        p, n = mem.export_jsonl(path=args.out)
        print("迁移导出 %d 条事件 → %s" % (n, p))
        return 0

    if cmd == "import-jsonl":
        n, fa = mem.import_jsonl(args.path)
        print("迁移导入 %d 条事件，重放 facts %d 条" % (n, fa))
        return 0

    if cmd == "shadow-report":
        print(json.dumps(mem.shadow_report(days=args.days),
                         ensure_ascii=False, indent=2))
        return 0

    if cmd == "shadow-approve":
        pend = mem.shadow_pending()
        if not args.targets:
            for i, (_bi, it) in enumerate(pend):
                print("%d. [%s] %s ← 相似旧条：%s" % (
                    i, it.get("verdict") or "?", it["text"],
                    it.get("similar_text") or "（无）",
                ))
            if not pend:
                print("无待转正候选")
            else:
                print("执行 python -m shihai shadow-approve all|序号… 转正")
            return 0
        ids = (None if args.targets[0] == "all"
               else [int(x) for x in args.targets])
        ok_n, skip_n = mem.approve_shadow(ids)
        print("转正 %d 条，跳过 %d 条" % (ok_n, skip_n))
        return 0

    # status (default)
    fs = mem.all_active()
    print("事实 %d 条（活跃）· schema v%s · ns=%s" % (
        len(fs), mem.schema_ver() or "?", args.ns or "default"
    ))
    for f in fs:
        print("%s [%s/%s] %s" % (f["fid"], f["kind"], f["source"], f["text"]))
        print("   分数 %.2f · 细节 %.2f · 提及 %d" % (
            f["score"], f["dscore"], f["mentions"]
        ))
    return 0
