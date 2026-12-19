"""v1.6.0 内存极速索引 + FTS5 瘦身 + 数据库空洞率巡检测试。"""
import os
import shutil
import sys
import tempfile
import time

_SANDBOX = tempfile.mkdtemp(prefix="fb_captest_v160_mem_")
os.environ["APPDATA"] = _SANDBOX

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import db, fileindex
from backend.memindex import mem_index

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
    db.init_db()
    fileindex.ensure_default_roots()

    # 1. FTS5 瘦身结构校验：必须含 parent_name，不应再包含完整 path 列
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='file_fts'"
        ).fetchone()
        fts_sql = (row["sql"] or "") if row else ""
    finally:
        conn.close()
    check("fts5 slimmed has parent_name", "parent_name" in fts_sql, fts_sql)
    check("fts5 slimmed drops full path", ", path," not in fts_sql and "(name, path" not in fts_sql, fts_sql)

    # 2. 写入测试文件并加载内存索引
    now = time.time()
    base = os.path.join(_SANDBOX, "work")
    os.makedirs(os.path.join(base, "预算项目"), exist_ok=True)
    os.makedirs(os.path.join(base, "照片"), exist_ok=True)
    f1 = os.path.join(base, "预算项目", "2026项目预算方案.pdf")
    f2 = os.path.join(base, "照片", "昨日发票.jpg")
    f3 = os.path.join(base, "预算项目", "大视频演示.mp4")
    for p, sz in ((f1, 2048), (f2, 50000), (f3, 200 * 1024 * 1024)):
        with open(p, "wb") as fp:
            fp.write(b"x" * min(sz, 1024))

    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM file_index")
        conn.executemany(
            "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,"
            "pinyin,pinyin_ini,photo_time,parent_name) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, f1, "2026项目预算方案.pdf", "pdf", "文档", 2048, now - 3600,
                 "2026xiangmuyusuanfangan.pdf", "2026xmysfa.pdf", 0, "预算项目"),
                (1, f2, "昨日发票.jpg", "jpg", "图片", 50000, now - 86400 * 10,
                 "zuorifapiao.jpg", "zrfp.jpg", now - 3600, "照片"),
                (1, f3, "大视频演示.mp4", "mp4", "视频", 200 * 1024 * 1024, now - 7200,
                 "dashipinyanshi.mp4", "dspys.mp4", 0, "预算项目"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    n = mem_index.load_sync()
    check("memindex load_sync count", n == 3 and mem_index.is_ready(), str(n))

    # 3. 两字短词 / 拼音首字母 / 多词 AND / 末级目录匹配
    r_short = fileindex.search(query="预算", limit=10)
    check("memindex 2-char chinese", r_short["total"] == 2, str(r_short["total"]))

    r_py = fileindex.search(query="xmys", limit=10)
    check("memindex pinyin initials", r_py["total"] == 1 and r_py["items"][0]["name"] == "2026项目预算方案.pdf")

    r_and = fileindex.search(query="预算 方案", limit=10)
    check("memindex multi-token AND", r_and["total"] == 1 and r_and["items"][0]["ext"] == "pdf")

    # 4. EXIF 拍摄时间优先过滤（f2 的 mtime 是 10 天前，但 photo_time 是 1 小时前）
    r_pt = fileindex.search(mtime_from=now - 7200, is_image=True, limit=10)
    check("memindex photo_time priority", r_pt["total"] == 1 and r_pt["items"][0]["name"] == "昨日发票.jpg")

    # 5. 增量同步：upsert / remove_path / remove_under
    f4 = os.path.join(base, "预算项目", "新增合同.docx")
    mem_index.upsert_one(f4, "新增合同.docx", "docx", "文档", 4096, now,
                         "xinzenghetong.docx", "xzht.docx", 0)
    check("memindex incremental upsert", fileindex.search(query="新增合同")["total"] == 1)

    mem_index.remove_path(f4)
    check("memindex incremental remove_path", fileindex.search(query="新增合同")["total"] == 0)

    mem_index.remove_under(os.path.join(base, "照片"))
    check("memindex incremental remove_under", fileindex.search(query="发票")["total"] == 0)

    # 6. 性能基准：写入 20,000 条模拟文件验证毫秒级搜索与低内存
    bulk = [
        (f"D:\\Data\\Folder{i % 200}\\项目文档_{i}_预算.pdf",
         f"项目文档_{i}_预算.pdf", "pdf", "文档", 1024 * (i % 500 + 1),
         now - i, f"xiangmuwendang_{i}_yusuan.pdf", f"xmwd_{i}_ys.pdf", 0.0)
        for i in range(20000)
    ]
    mem_index.upsert_batch(bulk)
    t0 = time.perf_counter()
    r_fast = mem_index.quick_search(text="预算 1999", exts=["pdf"], limit=8)
    dt_ms = (time.perf_counter() - t0) * 1000
    st = mem_index.stats()
    check("memindex 20k quick_search < 100ms", r_fast["total"] >= 1 and dt_ms < 100,
          f"dt={dt_ms:.2f}ms total={r_fast['total']}")
    check("memindex stats estimated_mb reasonable", st["count"] >= 20000 and st["estimated_mb"] < 15,
          str(st))

    # 7. 数据库空洞率巡检接口
    frag = db.db_fragmentation()
    check("db_fragmentation keys",
          all(k in frag for k in ("page_count", "freelist_count", "waste_ratio", "suggest_vacuum")),
          str(frag))

    mem_index.invalidate()
    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        db.close_all_conns()
        shutil.rmtree(_SANDBOX, ignore_errors=True)
