"""v1.6.0 本地毫秒级大白话自然语言解析 + 四路下推融合测试。"""
import datetime
import os
import shutil
import sys
import tempfile
import time

_SANDBOX = tempfile.mkdtemp(prefix="fb_captest_v160_nlq_")
os.environ["APPDATA"] = _SANDBOX

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import db, nlquery

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def main():
    # 固定参考时间：2026-12-07 15:00:00（周一）
    fixed_now = time.mktime((2026, 12, 7, 15, 0, 0, 0, 0, -1))

    # 1. 核心示例 1：上周那个带预算表的 PDF 项目方案
    p1 = nlquery.parse_natural_query("上周那个带预算表的 PDF 项目方案", now=fixed_now)
    check("nlq1 exts=pdf", p1["filters"]["exts"] == ["pdf"], str(p1["filters"]))
    check("nlq1 time=last_week",
          p1["filters"]["mtime_from"] is not None and p1["filters"]["mtime_to"] is not None
          and abs((p1["filters"]["mtime_to"] - p1["filters"]["mtime_from"]) - 7 * 86400) < 2,
          str(p1["filters"]))
    check("nlq1 clean keywords", "预算表" in p1["text"] and "项目方案" in p1["text"] and "那个" not in p1["text"],
          repr(p1["text"]))
    check("nlq1 chips generated", len(p1["chips"]) >= 2, str(p1["chips"]))

    # 2. 核心示例 2：昨天拍的发票
    p2 = nlquery.parse_natural_query("昨天拍的发票", now=fixed_now)
    check("nlq2 cat=图片", p2["filters"]["category"] == "图片", str(p2["filters"]))
    check("nlq2 time=yesterday",
          p2["filters"]["mtime_from"] is not None and p2["filters"]["mtime_to"] is not None
          and abs((p2["filters"]["mtime_to"] - p2["filters"]["mtime_from"]) - 86400) < 2,
          str(p2["filters"]))
    check("nlq2 keyword=发票", p2["text"] == "发票", repr(p2["text"]))

    # 3. 核心示例 3：大于100M视频
    p3 = nlquery.parse_natural_query("大于100M视频", now=fixed_now)
    check("nlq3 min_size=100MB", p3["filters"]["min_size"] == 100 * 1024 * 1024, str(p3["filters"]))
    check("nlq3 cat=视频", p3["filters"]["category"] == "视频", str(p3["filters"]))

    # 4. 近7天 + 压缩包 + 50MB以下
    p4 = nlquery.parse_natural_query("近7天小于50MB的压缩包", now=fixed_now)
    check("nlq4 max_size=50MB", p4["filters"]["max_size"] == 50 * 1024 * 1024, str(p4["filters"]))
    check("nlq4 exts has zip", "zip" in (p4["filters"]["exts"] or []), str(p4["filters"]))
    check("nlq4 recent 7d", abs((fixed_now - p4["filters"]["mtime_from"]) - 7 * 86400) < 2, str(p4["filters"]))

    # 5. disabled_chips 剔除某个理解胶囊
    p5 = nlquery.parse_natural_query("上周那个带预算表的 PDF 项目方案", now=fixed_now, disabled_chips=["ext"])
    check("nlq5 disabled ext chip", p5["filters"]["exts"] is None and p5["filters"]["mtime_from"] is not None,
          str(p5["filters"]))

    # 6. 极客语法 100% 向后兼容
    p6 = nlquery.parse_natural_query("ext:pdf,docx size:>10mb dm:week 合同", now=fixed_now)
    check("nlq6 geek syntax compat",
          p6["filters"]["exts"] == ["pdf", "docx"]
          and p6["filters"]["min_size"] == 10 * 1024 * 1024
          and p6["filters"]["days"] == 7
          and p6["text"] == "合同",
          str(p6))

    # 7. 纯普通文件名不被误剥离（含"下载"/"文档"字样但不带目录方位词）
    p7 = nlquery.parse_natural_query("关于我们", now=fixed_now)
    check("nlq7 plain filename intact", p7["text"] == "关于我们" and not p7["chips"], str(p7))
    p7b = nlquery.parse_natural_query("新下载的文档", now=fixed_now)
    check("nlq7b '新下载的文档' does not trigger dir filter",
          p7b["text"] == "新下载的文档" and not p7b["chips"], str(p7b))
    p7c = nlquery.parse_natural_query("桌面上的合同", now=fixed_now)
    check("nlq7c '桌面上的合同' triggers Desktop dir filter",
          p7c["filters"]["path_sub"] is not None and p7c["text"] == "合同", str(p7c))

    # 8. 毫秒级性能校验（1000 次解析应远小于 1s，即单次 < 1ms）
    t0 = time.perf_counter()
    for _ in range(1000):
        nlquery.parse_natural_query("上周那个带预算表的 PDF 项目方案", now=fixed_now)
    per_ms = (time.perf_counter() - t0)
    check("nlq8 parse speed < 1ms", per_ms < 1.0, f"per_call={per_ms:.3f}ms")

    # 9. matches_filters 四路下推过滤校验
    meta_ok = {"path": r"D:\Docs\预算.pdf", "ext": "pdf", "category": "文档",
               "size": 5 * 1024 * 1024, "mtime": p1["filters"]["mtime_from"] + 3600, "photo_time": 0}
    meta_wrong_ext = dict(meta_ok, ext="docx", path=r"D:\Docs\预算.docx")
    meta_wrong_time = dict(meta_ok, mtime=fixed_now)  # 本周，不在上周区间内
    check("matches_filters hit", nlquery.matches_filters(meta_ok, p1["filters"], now=fixed_now))
    check("matches_filters reject ext", not nlquery.matches_filters(meta_wrong_ext, p1["filters"], now=fixed_now))
    check("matches_filters reject time", not nlquery.matches_filters(meta_wrong_time, p1["filters"], now=fixed_now))

    # 10. Api._filter_results_by_meta 兼容 file_path 键（contentindex/rag 返回格式）
    from backend import api as api_mod, fileindex
    db.init_db()
    fileindex.ensure_default_roots()
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO file_index(root_id,path,name,ext,category,size,mtime,photo_time) "
            "VALUES(1,?,?,?,?,?,?,0)",
            (meta_ok["path"], "预算.pdf", "pdf", "文档", meta_ok["size"], meta_ok["mtime"]),
        )
        conn.execute(
            "INSERT OR REPLACE INTO file_index(root_id,path,name,ext,category,size,mtime,photo_time) "
            "VALUES(1,?,?,?,?,?,?,0)",
            (meta_wrong_ext["path"], "预算.docx", "docx", "文档", meta_wrong_ext["size"], meta_wrong_ext["mtime"]),
        )
        conn.commit()
    finally:
        conn.close()
    dummy_api = object.__new__(api_mod.Api)
    filtered = dummy_api._filter_results_by_meta(
        [{"file_path": meta_ok["path"]}, {"file_path": meta_wrong_ext["path"]}],
        p1["filters"],
    )
    check("_filter_results_by_meta supports file_path key",
          len(filtered) == 1 and filtered[0]["file_path"] == meta_ok["path"],
          str(filtered))

    # 11. db.vacuum() 磁盘空间不足早退也必须触发 on_done 回调
    import shutil as _sh
    from collections import namedtuple
    _DU = namedtuple("usage", "total used free")
    orig_du = _sh.disk_usage
    done_box = []
    _sh.disk_usage = lambda _p: _DU(1000, 1000, 0)
    try:
        vr = db.vacuum(on_done=lambda r: done_box.append(r))
    finally:
        _sh.disk_usage = orig_du
    check("db.vacuum low-space still calls on_done",
          vr.get("ok") is False and len(done_box) == 1 and done_box[0].get("ok") is False,
          f"vr={vr} done={done_box}")

    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        db.close_all_conns()
        shutil.rmtree(_SANDBOX, ignore_errors=True)
