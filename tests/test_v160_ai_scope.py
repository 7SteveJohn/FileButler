"""v1.6.0 AI 语义层「精准圈地」+ 图片智能降噪过滤测试。"""
import os
import shutil
import sys
import tempfile
import time

_SANDBOX = tempfile.mkdtemp(prefix="fb_captest_v160_scope_")
os.environ["APPDATA"] = _SANDBOX

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import ai_scope, contentindex, db, fileindex
from backend.knowledge import imgsearch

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
    contentindex.ensure()

    work = os.path.join(_SANDBOX, "workspace")
    in_dir = os.path.join(work, "MyDocs")
    out_dir = os.path.join(work, "GameFolder")
    icon_dir = os.path.join(in_dir, "icons")
    os.makedirs(in_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(icon_dir, exist_ok=True)

    # 1. 设置精准圈地白名单为 in_dir
    saved = ai_scope.set_scope_dirs([in_dir])
    check("set_scope_dirs persisted", len(saved) == 1 and os.path.normcase(saved[0]) == os.path.normcase(in_dir))
    check("in_scope inside", ai_scope.in_scope(os.path.join(in_dir, "a.txt")))
    check("in_scope outside rejected", not ai_scope.in_scope(os.path.join(out_dir, "b.txt")))
    check("in_scope prefix boundary", not ai_scope.in_scope(in_dir + "2\\c.txt"))

    # 2. 图片智能降噪过滤测试
    from PIL import Image
    big_img = os.path.join(in_dir, "photo.png")
    small_dim_img = os.path.join(in_dir, "tiny_btn.png")
    icon_path_img = os.path.join(icon_dir, "app_logo.png")
    out_img = os.path.join(out_dir, "game_bg.png")

    # 造一张正常大图（>= 128px 且 >= 15KB，用随机噪声防 PNG 压缩过小）
    im_big = Image.effect_noise((300, 300), 64).convert("RGB")
    im_big.save(big_img)
    im_big.save(icon_path_img)
    im_big.save(out_img)

    # 造一张小尺寸图（64x64）
    im_small = Image.effect_noise((64, 64), 64).convert("RGB")
    im_small.save(small_dim_img)

    check("big photo passes noise filter",
          os.path.getsize(big_img) >= ai_scope.MIN_IMG_BYTES
          and not ai_scope.is_noisy_image(big_img),
          f"size={os.path.getsize(big_img)}")
    check("small dim image rejected", ai_scope.is_noisy_image(small_dim_img))
    check("icons dir image rejected", ai_scope.is_noisy_image(icon_path_img))
    check("small byte size rejected", ai_scope.is_noisy_image(big_img, size=4096, check_dimensions=False))

    # 3. 写入 file_index 后验证 contentindex.plan() 和 imgsearch.pending_images() 严格遵守白名单
    doc_in = os.path.join(in_dir, "report.txt")
    doc_out = os.path.join(out_dir, "readme.txt")
    for p in (doc_in, doc_out):
        with open(p, "w", encoding="utf-8") as f:
            f.write("测试正文内容 FileButler v1.6.0")

    now = time.time()
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM file_index")
        conn.executemany(
            "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime) VALUES(?,?,?,?,?,?,?)",
            [
                (1, doc_in, "report.txt", "txt", "文档", os.path.getsize(doc_in), now),
                (1, doc_out, "readme.txt", "txt", "文档", os.path.getsize(doc_out), now),
                (1, big_img, "photo.png", "png", "图片", os.path.getsize(big_img), now),
                (1, icon_path_img, "app_logo.png", "png", "图片", os.path.getsize(icon_path_img), now),
                (1, out_img, "game_bg.png", "png", "图片", os.path.getsize(out_img), now),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    plan = contentindex.plan()
    check("contentindex scoped to white-list only", plan["candidates"] == 1, str(plan))

    pending = imgsearch.pending_images()
    check("imgsearch pending_images scoped & denoised",
          len(pending) == 1 and os.path.normcase(pending[0]) == os.path.normcase(big_img),
          str(pending))

    # 4. scope_overview 返回统计与耗时估算
    ov = ai_scope.scope_overview()
    check("scope_overview stats",
          ov["custom"] is True and ov["total_docs"] == 1 and ov["total_imgs"] >= 1,
          str(ov))

    # 5. cleanup_orphan_kb_folders 与 ai_scope 一致：保留自定义 ai_scope，清理盘符根/孤儿 auto 目录
    from backend.knowledge import indexer
    indexer.add_folder(in_dir, source="auto")
    indexer.add_folder("G:\\", source="auto")
    removed_n = fileindex.cleanup_orphan_kb_folders()
    auto_paths = [os.path.normcase(f["path"]) for f in indexer.list_folders() if f.get("source") == "auto"]
    check("cleanup_orphan_kb_folders keeps custom ai_scope & removes drive root",
          removed_n == 1
          and os.path.normcase(in_dir) in auto_paths
          and os.path.normcase("G:\\") not in auto_paths,
          f"removed={removed_n} paths={auto_paths}")

    # 6. mem_index.scope_counts 与 SQL 回退统计完全一致
    from backend.memindex import mem_index
    mem_index.load_sync()
    ov_mem = ai_scope.scope_overview()
    check("scope_overview via mem_index matches SQL fallback",
          ov_mem["total_docs"] == ov["total_docs"] and ov_mem["total_imgs"] == ov["total_imgs"],
          f"mem={ov_mem['total_docs']}/{ov_mem['total_imgs']} sql={ov['total_docs']}/{ov['total_imgs']}")

    # 7. 纯 OCR 写入不屏蔽 7B 补描，噪声图 (descr=None) 不触发 pending 死循环
    db.upsert_img(big_img, now, os.path.getsize(big_img), "", None, ocr="发票 2026")
    check("pending_images(include_ocr_only=False) skips fresh OCR row",
          len(imgsearch.pending_images(include_ocr_only=False)) == 0)
    check("pending_images(include_ocr_only=True) includes non-screenshot OCR row for 7B",
          len(imgsearch.pending_images(include_ocr_only=True)) == 1)
    db.upsert_img(big_img, now, os.path.getsize(big_img), None, None, ocr="")
    check("pending_images(include_ocr_only=True) skips noise sentinel (descr=None)",
          len(imgsearch.pending_images(include_ocr_only=True)) == 0)

    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        db.close_all_conns()
        shutil.rmtree(_SANDBOX, ignore_errors=True)
