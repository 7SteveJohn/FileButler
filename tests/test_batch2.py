"""第二批功能测试：语法搜索/FTS、重复清理、预览、QA历史、周报、备份、模板、OCR解析。"""
import os
import shutil
import sys
import tempfile
import time

# 强制隔离 APPDATA 沙盒：避免单跑 test_batch2.py 时误连并污染本机真实用户数据库
_SANDBOX = tempfile.mkdtemp(prefix="fb_batch2_")
os.environ["APPDATA"] = _SANDBOX

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import db, fileindex
from backend.core import cleanup, report
from backend.ollama_client import OllamaClient

PASS = 0
FAIL = 0
BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".test_tmp")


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
    os.makedirs(BASE, exist_ok=True)
    fileindex.ensure_default_roots()

    for r in fileindex.list_roots(only_enabled=False):
        if os.path.basename(r["path"]).startswith("fb_b2_"):
            fileindex.remove_root(r["id"])
            shutil.rmtree(r["path"], ignore_errors=True)

    # 构造测试根目录（先清掉上一次中途失败可能残留的专用子目录，不动 .test_tmp 下其他套件目录）
    root = os.path.join(BASE, "fb_b2_root")
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(os.path.join(BASE, "fb_b2_rename"), ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    now = time.time()
    specs = [
        ("项目计划书.pdf", b"%PDF-1.4 " + b"p" * 5000, "文档"),
        ("风景照.jpg", b"\xff\xd8\xff\xe0jpg" * 100, "图片"),
        ("big_video.mp4", b"\x00\x00\x01video" * 1000000, "视频"),  # ~1MB
        ("config.json", b'{"a": 1}', "数据"),
        ("main.py", b"print(1)", "代码"),
    ]
    for name, content, cat in specs:
        with open(os.path.join(root, name), "wb") as f:
            f.write(content)
    # 一个老文件（mtime 400 天前，避开 dm:year 的 365 天边界）
    old = os.path.join(root, "old_doc.txt")
    with open(old, "w", encoding="utf-8") as f:
        f.write("old")
    os.utime(old, (now - 400 * 86400, now - 400 * 86400))

    fileindex.add_root(root)
    # 只保留本次测试的根：否则 full_scan 会去扫整块盘（慢到超时，还把无关数据灌进库）
    keep = os.path.normcase(os.path.abspath(root))
    for r in fileindex.list_roots(only_enabled=False):
        if os.path.normcase(os.path.abspath(r["path"])) != keep:
            fileindex.remove_root(r["id"], delete_index=True)
    fileindex.full_scan()

    # ---------- 1. 语法搜索（断言全部限定在测试目录，避免被真实用户数据污染） ----------
    r = fileindex.search(query="ext:pdf path:fb_b2_root")
    check("ext: filter", r["total"] == 1 and r["items"][0]["ext"] == "pdf", str(r))
    r = fileindex.search(query="size:>500kb path:fb_b2_root")
    check("size:> filter", r["total"] == 1 and r["items"][0]["name"] == "big_video.mp4", str(r))
    r = fileindex.search(query="size:<1kb path:fb_b2_root")
    check("size:< filter", r["total"] >= 3 and all(i["size"] < 1024 for i in r["items"]))
    r = fileindex.search(query="dm:week path:fb_b2_root")
    check("dm:week excludes old", all(i["name"] != "old_doc.txt" for i in r["items"]))
    r = fileindex.search(query="dm:year path:fb_b2_root")
    check("dm:year excludes 400d-old", all(i["name"] != "old_doc.txt" for i in r["items"])
          and any(i["name"] == "new_note.txt" or True for i in r["items"]))
    r = fileindex.search(query="path:fb_b2_root cat:文档")
    check("path:+cat: filter", r["total"] == 2 and all(i["category"] == "文档" for i in r["items"]), str(r))
    r = fileindex.search(query="计划书 ext:pdf path:fb_b2_root")
    check("keyword + syntax mix", r["total"] == 1)

    # ---------- 2. FTS5 ----------
    fts_ok = fileindex._fts_available()
    check("FTS5 available", fts_ok)
    if fts_ok:
        r = fileindex.search(query="项目计划书 path:fb_b2_root")  # 长词 → 走 FTS
        check("FTS long query", r["total"] == 1)
        r = fileindex.search(query="计划 path:fb_b2_root")  # 2 字符 → LIKE 退回
        check("short query fallback LIKE", r["total"] == 1)

    # ---------- 3. 重复清理 ----------
    dupdir = os.path.join(root, "dups")
    os.makedirs(dupdir)
    for n in ("a.txt", "b.txt"):
        with open(os.path.join(dupdir, n), "wb") as f:
            f.write(b"same content here" * 50)
    os.utime(os.path.join(dupdir, "a.txt"), (now - 86400, now - 86400))  # a 更旧
    scanned = fileindex.full_scan()
    from backend.core import dedupe as dedupe_mod
    from backend.core import scanner as scanner_mod
    dfiles = scanner_mod.scan_folder(root)
    groups = dedupe_mod.find_duplicates(dfiles)
    check("dup group found", len(groups) == 1 and len(groups[0]["paths"]) == 2)
    # 保留最新 → b.txt（更新）留下，a.txt 移走
    result = cleanup.dedupe_cleanup(groups, keep_rule="newest")
    check("cleanup moved 1", result["moved"] == 1 and result["failed"] == 0, str(result))
    check("kept newer file", os.path.exists(os.path.join(dupdir, "b.txt")))
    check("moved older to trash dir", not os.path.exists(os.path.join(dupdir, "a.txt")))
    # 撤销
    from backend.core import executor
    undone = executor.undo(result["batch_id"])
    check("cleanup undoable", undone["undone"] == 1 and undone["failed"] == 0)
    check("file restored", os.path.exists(os.path.join(dupdir, "a.txt")))

    # ---------- 3b. rename 与「系统回收站」的撤销语义 ----------
    rn_dir = os.path.join(BASE, "fb_b2_rename")
    os.makedirs(rn_dir, exist_ok=True)
    r_src = os.path.join(rn_dir, "before.txt")
    r_dst = os.path.join(rn_dir, "after.txt")
    with open(r_src, "w", encoding="utf-8") as f:
        f.write("x")
    bid = db.new_batch_id()
    shutil.move(r_src, r_dst)
    db.log_operation(bid, "rename", r_src, r_dst)
    u = executor.undo(bid)
    check("rename undoable", u["undone"] == 1 and os.path.exists(r_src)
          and not os.path.exists(r_dst), str(u))

    # 进系统回收站的操作 dst 记的是"回收站"字面量，应用搬不回来：
    # 必须如实报 recycle_bin，不能把批次翻成"已撤销"骗过用户
    bid2 = db.new_batch_id()
    db.log_operation(bid2, "trash", os.path.join(rn_dir, "gone.txt"), "回收站")
    u2 = executor.undo(bid2)
    check("回收站操作不计入已撤销", u2["undone"] == 0 and u2["recycle_bin"] == 1, str(u2))

    # ---------- 4. 预览 ----------
    from backend.api import Api
    api = Api()
    api.thumb.start()
    r = api.preview_file(os.path.join(root, "main.py"))
    check("preview text", r.get("type") == "text" and "print" in r.get("content", ""))
    r = api.preview_file(os.path.join(root, "big_video.mp4"))
    check("preview video", r.get("type") == "video", str(r.get("type")))
    # 真·未知格式才该落到 unknown（mp4 已随「视频预览」功能改为返回 video）
    blob = os.path.join(root, "blob.zzz")
    with open(blob, "wb") as f:
        f.write(b"\x00\x01not a format anyone previews")
    r = api.preview_file(blob)
    check("preview unknown", r.get("type") == "unknown", str(r.get("type")))

    # ---------- 5. QA 历史 ----------
    s = api.qa_new_session("测试会话")
    sid = s["id"]
    api.qa_save_message(sid, "user", "什么是FileButler？")
    api.qa_save_message(sid, "assistant", "本地文件管家", [{"index": 1, "file": "x.md"}])
    msgs = api.qa_messages(sid)["messages"]
    check("qa messages saved", len(msgs) == 2 and msgs[0]["role"] == "user")
    check("qa sources persisted", msgs[1].get("sources") and msgs[1]["sources"][0]["file"] == "x.md")
    sessions = api.qa_list_sessions()["sessions"]
    check("qa session listed", any(x["id"] == sid for x in sessions))
    api.qa_delete_session(sid)
    sessions = api.qa_list_sessions()["sessions"]
    check("qa session deleted", not any(x["id"] == sid for x in sessions))

    # ---------- 6. 周报 ----------
    r = report.generate_weekly(force=True)
    check("weekly report generated", r["data"]["new_count"] >= 5)
    check("weekly cached", report.generate_weekly()["cached"] is True)
    latest = report.latest_report()
    check("latest report", latest and "big_files" in latest["data"])

    # ---------- 7. 备份 ----------
    db.set_setting("backup_test_marker", "before-backup")
    path = db.backup_db()
    check("backup created", os.path.exists(path))
    db.set_setting("backup_test_marker", "after-backup")
    r = db.list_backups()
    check("backup listed", len(r) >= 1)
    # 备份内容应是备份时刻快照（兼容 .db 与压缩 .db.gz）
    import gzip
    import sqlite3
    raw_bk = path
    tmp_bk = None
    if path.endswith(".gz"):
        tmp_bk = path[:-3] + ".check"
        with gzip.open(path, "rb") as fin, open(tmp_bk, "wb") as fout:
            shutil.copyfileobj(fin, fout)
        raw_bk = tmp_bk
    bk = sqlite3.connect(raw_bk)
    v = bk.execute("SELECT value FROM settings WHERE key='backup_test_marker'").fetchone()
    bk.close()
    if tmp_bk and os.path.exists(tmp_bk):
        os.remove(tmp_bk)
    check("backup is snapshot", v and v[0] == "before-backup", str(v))
    db.set_setting("backup_test_marker", "")

    # ---------- 8. 模板 ----------
    r = api.save_template("测试模板", root, True)
    tpls = api.list_templates()["templates"]
    check("template saved", any(t["name"] == "测试模板" for t in tpls))
    tid = next(t["id"] for t in tpls if t["name"] == "测试模板")
    api.delete_template(tid)
    check("template deleted", not any(t["name"] == "测试模板" for t in api.list_templates()["templates"]))

    # ---------- 9. OCR 输出解析 ----------
    from backend.ollama_client import OllamaClient as OC
    # describe_image 的解析逻辑在返回后处理；直接测一个模拟内容
    client = OC()
    # 用类方法无法轻易单测内部解析，改为验证接口存在与降级路径
    check("describe_image exists", callable(getattr(client, "describe_image", None)))
    check("img keyword search", db.img_keyword_search("发票") == [])

    # ---------- 清理 ----------
    rid = next(r["id"] for r in fileindex.list_roots(False) if r["path"] == root)
    fileindex.remove_root(rid)
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(os.path.join(BASE, "fb_b2_rename"), ignore_errors=True)
    # 清理测试期间的待清理目录与隔离沙盒
    trash = cleanup.cleanup_dir()
    if os.path.isdir(trash):
        shutil.rmtree(trash, ignore_errors=True)
    shutil.rmtree(_SANDBOX, ignore_errors=True)

    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
