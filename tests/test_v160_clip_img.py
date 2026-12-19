"""v1.6.0 本地轻量中文图文搜索（Chinese-CLIP ONNX）离线单元测试。"""
import os
import shutil
import sys
import tempfile
import time

_SANDBOX = tempfile.mkdtemp(prefix="fb_captest_v160_clip_")
os.environ["APPDATA"] = _SANDBOX

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import db
from backend.knowledge import clip_img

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

    # 1. 状态与运行时检测
    st = clip_img.status()
    check("runtime available (onnxruntime + tokenizers + PIL)", st["runtime"] is True, str(st))
    check("model_ready False in clean sandbox", st["downloaded"] is False)
    check("active False without model", st["active"] is False)

    # 2. 图像预处理维度与范围校验
    from PIL import Image
    import numpy as np
    tmp_img = os.path.join(_SANDBOX, "cat_test.png")
    Image.new("RGB", (400, 300), (220, 140, 60)).save(tmp_img)
    px = clip_img._preprocess_image(tmp_img)
    check("preprocess shape (1,3,224,224) float32",
          px.shape == (1, 3, 224, 224) and px.dtype == np.float32,
          f"{px.shape} {px.dtype}")

    # 3. img_clip 表与 clip_vec_index 向量写入/检索/删除闭环
    v1 = [0.0] * 512
    v1[0] = 1.0
    v2 = [0.0] * 512
    v2[1] = 1.0
    p1 = os.path.join(_SANDBOX, "orange_cat.jpg")
    p2 = os.path.join(_SANDBOX, "starry_sky.jpg")
    now = time.time()
    db.upsert_clip_img(p1, now, 50000, v1)
    db.upsert_clip_img(p2, now, 60000, v2)
    db.clip_vec_index.invalidate()

    hits = db.clip_vec_index.search(v1, k=2)
    rows = db.clip_rows_by_rowids([h[0] for h in hits])
    check("clip_vec_index top1 is orange_cat",
          len(hits) == 2 and rows[hits[0][0]]["path"] == p1 and hits[0][1] > 0.99,
          str(hits))
    check("clip_rows_by_paths returns both",
          len(db.clip_rows_by_paths([p1, p2])) == 2)

    db.remove_clip_img(p1)
    hits2 = db.clip_vec_index.search(v1, k=2)
    rows2 = db.clip_rows_by_rowids([h[0] for h in hits2])
    check("remove_clip_img deletes from db and index",
          all(rows2[rid]["path"] != p1 for rid, _ in hits2),
          str(hits2))

    # 4. sync_path_moved / sync_path_removed / sync_dir_removed 同步清理 img_clip
    p2_moved = os.path.join(_SANDBOX, "starry_sky_renamed.jpg")
    db.sync_path_moved(p2, p2_moved)
    check("sync_path_moved updates img_clip path",
          p2_moved in db.clip_rows_by_paths([p2, p2_moved])
          and p2 not in db.clip_rows_by_paths([p2, p2_moved]))
    db.sync_path_removed(p2_moved)
    check("sync_path_removed deletes img_clip row",
          len(db.clip_rows_by_paths([p2_moved])) == 0)

    sub_dir = os.path.join(_SANDBOX, "album")
    os.makedirs(sub_dir, exist_ok=True)
    p3 = os.path.join(sub_dir, "sunset.jpg")
    db.upsert_clip_img(p3, now, 70000, v1)
    db.sync_dir_removed(sub_dir)
    check("sync_dir_removed deletes img_clip rows under dir",
          len(db.clip_rows_by_paths([p3])) == 0)

    # 5. 开关持久化
    clip_img.set_enabled(False)
    check("set_enabled False", clip_img.enabled() is False)
    clip_img.set_enabled(True)
    check("set_enabled True", clip_img.enabled() is True)

    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        db.close_all_conns()
        shutil.rmtree(_SANDBOX, ignore_errors=True)
