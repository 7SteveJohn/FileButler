"""v1.5.5 Phase 3 防爆 C 盘与存储瘦身测试：
- float16 落盘与历史 float32 混合兼容及检索精度
- 老库向量原地压缩（compress_legacy_vectors）
- .db.gz 压缩备份与 rotate_backups 兼容
- 磁盘水位预警/熔断及备份/索引自动暂停
- 固定盘符探测与推荐目录
- 缩略图缓存上限配置与 LRU 淘汰
"""
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time

_SANDBOX = tempfile.mkdtemp(prefix="fb_v155_sto_")
os.environ["APPDATA"] = _SANDBOX
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from backend import db, thumbserver  # noqa: E402
from backend.api import Api  # noqa: E402
from backend.knowledge import indexer, imgsearch  # noqa: E402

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
    api = Api()

    # 1. float16 落盘体积减半 + 解码精度 < 1e-3 + 兼容历史 float32
    rng = np.random.default_rng(42)
    vec = rng.normal(size=1024).astype(np.float32)
    f16_blob = db.encode_vec(vec)
    f32_blob = vec.tobytes()
    check("float16 blob is ~half of float32",
          len(f16_blob) == 4 + 1024 * 2 and len(f16_blob) < len(f32_blob) * 0.55,
          f"{len(f16_blob)} vs {len(f32_blob)}")
    dec16 = db.decode_vec(f16_blob)
    dec32 = db.decode_vec(f32_blob)
    cos = float(np.dot(dec16, dec32) / (np.linalg.norm(dec16) * np.linalg.norm(dec32)))
    check("float16 decode returns float32 with cosine > 0.9999",
          dec16.dtype == np.float32 and cos > 0.9999, f"dtype={dec16.dtype}, cos={cos}")

    # 2. VectorIndex 混合加载历史 float32 与新 float16，并原地压缩旧向量
    conn = db.get_conn()
    try:
        conn.execute("INSERT INTO kb_folders(path, added_at) VALUES(?, ?)", ("C:\\dummy", time.time()))
        fid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO kb_files(folder_id, path, mtime, size, status) VALUES(?,?,?,?, 'ok')",
                     (fid, "C:\\dummy\\a.txt", 1.0, 10))
        kf_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        v_a = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v_b = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        conn.execute("INSERT INTO chunks(file_id, seq, text, btext, vec) VALUES(?,?,?,?,?)",
                     (kf_id, 0, "old f32", "old f32", v_a.tobytes()))
        conn.execute("INSERT INTO chunks(file_id, seq, text, btext, vec) VALUES(?,?,?,?,?)",
                     (kf_id, 1, "new f16", "new f16", db.encode_vec(v_b)))
        conn.commit()
    finally:
        conn.close()
    db.vec_index.invalidate()
    hits_a = db.vec_index.search(v_a, k=2)
    hits_b = db.vec_index.search(v_b, k=2)
    check("mixed f32+f16 search finds f32 top1", hits_a and hits_a[0][1] > 0.99, str(hits_a))
    check("mixed f32+f16 search finds f16 top1", hits_b and hits_b[0][1] > 0.99, str(hits_b))

    comp = api.compress_vectors()
    check("compress_vectors converted 1 legacy vector", comp.get("ok") and comp.get("converted") == 1, str(comp))
    comp2 = api.compress_vectors()
    check("compress_vectors is idempotent", comp2.get("converted") == 0, str(comp2))

    # 3. .db.gz 压缩备份与 rotate_backups 兼容
    p_gz = db.backup_db()
    check("backup produces .db.gz", bool(p_gz) and p_gz.endswith(".db.gz") and os.path.isfile(p_gz), str(p_gz))
    with gzip.open(p_gz, "rb") as f:
        header = f.read(16)
    check("gz backup decompresses to valid SQLite header", header.startswith(b"SQLite format 3"), repr(header))
    trunc_gz = p_gz + ".trunc.gz"
    raw_gz = open(p_gz, "rb").read()
    open(trunc_gz, "wb").write(raw_gz[: max(10, len(raw_gz) // 2)])
    res_bad = db.restore_backup(trunc_gz)
    check("truncated .db.gz restore fails gracefully", res_bad.get("ok") is False, str(res_bad))
    os.remove(trunc_gz)

    # 4. 磁盘水位熔断：模拟剩余空间 < critical_gb 时备份与索引自动暂停
    orig_status = db.disk_watermark_status
    try:
        db.disk_watermark_status = lambda path=None: {
            "path": db.get_data_dir(), "drive": "C:", "total": 100 * 1024**3,
            "free": 1 * 1024**3, "free_gb": 1.0, "warn_gb": 10.0, "critical_gb": 3.0,
            "level": "critical", "is_system_drive": True,
        }
        check("backup skipped when disk critical", db.backup_db() is None)
        res_idx = indexer.index_files(["C:\\dummy\\a.txt"])
        check("indexer paused when disk critical", res_idx.get("paused_disk_low") is True, str(res_idx))
        tmp_img = os.path.join(_SANDBOX, "t.jpg")
        open(tmp_img, "wb").write(b"x")
        res_img = imgsearch.describe_files([tmp_img])
        check("imgsearch paused when disk critical", res_img.get("paused_disk_low") is True, str(res_img))
    finally:
        db.disk_watermark_status = orig_status

    # 5. 盘符枚举 API 正常返回
    disks = api.system_disks()
    check("system_disks returns fixed disks", isinstance(disks.get("disks"), list) and len(disks["disks"]) >= 1, str(disks))
    ds = api.disk_status()
    check("disk_status returns level and thumb_cache",
          ds.get("level") in ("ok", "warn", "critical") and "thumb_cache" in ds, str(ds))

    # 6. 缩略图缓存上限配置与 LRU 淘汰
    st_set = api.set_thumb_cache_settings(256)
    check("set_thumb_cache_settings persists 256MB", st_set.get("ok") and st_set.get("limit_mb") == 256, str(st_set))
    tdir = thumbserver.thumb_dir()
    os.makedirs(tdir, exist_ok=True)
    old_f = os.path.join(tdir, "old.jpg")
    new_f = os.path.join(tdir, "new.jpg")
    open(old_f, "wb").write(b"a" * 2048)
    open(new_f, "wb").write(b"b" * 2048)
    os.utime(old_f, (time.time() - 3600, time.time() - 3600))
    freed = thumbserver._run_cleanup(limit_bytes=3000)
    check("LRU cleanup evicts older file first",
          freed == 2048 and not os.path.exists(old_f) and os.path.exists(new_f),
          f"freed={freed}")
    clr = api.clear_thumb_cache()
    check("clear_thumb_cache empties dir", clr.get("ok") and clr.get("count") == 0, str(clr))

    shutil.rmtree(_SANDBOX, ignore_errors=True)
    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
