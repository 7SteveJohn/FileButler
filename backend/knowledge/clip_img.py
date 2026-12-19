"""本地轻量中文图文检索引擎：Chinese-CLIP ViT-B/16 int8 ONNX（CPU 推理，离线零 token）。

职责：
1. 模型管理：按需从国内镜像（hf-mirror.com 优先，回退 huggingface.co）下载
   Xenova/chinese-clip-vit-base-patch16 的 int8 量化模型（~182 MB）与 tokenizer.json；
2. 极速图像向量化：纯 onnxruntime + Pillow + numpy，0 GPU 占用，每秒编码多张图片，
   结果以 float16 紧凑落盘至 img_clip 表；
3. 毫秒级自然语言搜图：输入「窗台上的橘猫」「海边日落」「穿蓝白运动服的女生」等
   任意中文自然语言，~20ms 内直接通过图文向量余弦相似度召回最匹配画面，完全不依赖
   Ollama 对话/视觉模型，绝不与后台任务抢队列。
"""
import os
import threading
import time

import requests

from backend import db, fileindex, idle

_REPO = "Xenova/chinese-clip-vit-base-patch16"
_BASES = ("https://hf-mirror.com", "https://huggingface.co")
_FILES = {
    "model": ("onnx/model_quantized.onnx", "model_quantized.onnx"),
    "tokenizer": ("tokenizer.json", "tokenizer.json"),
}

IMG_SIZE = 224
IMG_MEAN = (0.48145466, 0.4578275, 0.40821073)
IMG_STD = (0.26862954, 0.26130258, 0.27577711)
MAX_TEXT_LEN = 52
# Chinese-CLIP 检索默认阈值（经 1,446 张真实混合图库 + Prompt 集成 + Hubness 去偏校准）：
# - 正样本（橘猫/樱花树/游戏地图/代码）：raw 0.42~0.47, adj 0.166~0.238
# - 负样本 / Hubness 万金油壁纸（搜猫/汽车/日落时的无关图）：adj 0.132~0.156
DEFAULT_MIN_SCORE = 0.405
DEFAULT_MIN_ADJ = 0.165
DEFAULT_HUB_ALPHA = 0.65
DEFAULT_TOP1_DROP = 0.048
_ANCHOR_PROMPTS = (
    "一张照片", "一张图片", "壁纸", "风景",
    "电脑截图", "插画", "日常照片", "东西",
)

_lock = threading.Lock()
_sess = None
_tok = None
_input_names = None
_output_names = None
_anchor_vec = None
_failed = False
_load_error = ""

_dl_lock = threading.Lock()
_dl_prog = {
    "downloading": False, "pct": 0, "done_bytes": 0, "total_bytes": 0,
    "error": "", "finished_at": 0.0,
}


def model_dir():
    from backend.knowledge import model_paths
    return model_paths.resolve_model_subdir("chinese_clip", [v[1] for v in _FILES.values()])


def _model_path(key):
    return os.path.join(model_dir(), _FILES[key][1])


def model_ready():
    return all(os.path.isfile(_model_path(k)) and os.path.getsize(_model_path(k)) > 100
               for k in _FILES)


def runtime_available():
    try:
        import onnxruntime  # noqa: F401
        from tokenizers import Tokenizer  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


def enabled():
    # 下载好模型后默认开启，用户也可在设置页关闭
    return db.get_setting("clip_img_enabled", "1") == "1"


def set_enabled(on):
    db.set_setting("clip_img_enabled", "1" if on else "0")


def active():
    return bool(enabled() and model_ready() and runtime_available() and not _failed)


def _indexed_count():
    try:
        conn = db.get_conn()
        try:
            r = conn.execute(
                "SELECT COUNT(*) c FROM img_clip WHERE vec IS NOT NULL"
            ).fetchone()
            return int(r["c"] if r else 0)
        finally:
            conn.close()
    except Exception:
        return 0


def pending_images(limit=100000):
    """AI 精选目录内尚未做 Chinese-CLIP 向量编码的有效图片（自动排除小图标与程序贴图）。"""
    from backend import ai_scope
    scope_clause, scope_params = ai_scope.sql_scope_clause("f.path")
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT f.path, f.mtime, f.size FROM file_index f "
            "LEFT JOIN img_clip c ON c.path = f.path "
            f"WHERE {scope_clause} "
            "AND f.ext IN ('jpg','jpeg','png','gif','bmp','webp','heic','heif','tif','tiff') "
            "AND +f.size >= ? "
            "AND (c.path IS NULL OR ABS(c.mtime - f.mtime) >= 1) "
            "LIMIT ?",
            scope_params + (ai_scope.MIN_IMG_BYTES, limit),
        ).fetchall()
        return [
            r["path"] for r in rows
            if not ai_scope.is_noisy_image(r["path"], size=r["size"], check_dimensions=False)
        ]
    finally:
        conn.close()


def status():
    sizes = 0
    if model_ready():
        sizes = sum(os.path.getsize(_model_path(k)) for k in _FILES)
    return {
        "enabled": enabled(),
        "runtime": runtime_available(),
        "downloaded": model_ready(),
        "active": active(),
        "loaded": _sess is not None,
        "failed": _failed,
        "error": _load_error,
        "size_bytes": sizes,
        "indexed": _indexed_count(),
        "pending": len(pending_images(limit=50000)) if model_ready() else 0,
        "model_dir": model_dir(),
        "download": dict(_dl_prog),
    }


# ---------- 模型下载与删除 ----------

def start_download():
    with _dl_lock:
        if _dl_prog["downloading"]:
            return {"ok": True, "already": True}
        if model_ready():
            return {"ok": True, "ready": True}
        _dl_prog.update({
            "downloading": True, "pct": 0, "done_bytes": 0, "total_bytes": 0,
            "error": "", "finished_at": 0.0,
        })
    threading.Thread(target=_download_run, daemon=True, name="fb-clip-dl").start()
    return {"ok": True}


def _download_run():
    global _failed, _load_error
    try:
        os.makedirs(model_dir(), exist_ok=True)
        for key, (remote_rel, local_name) in _FILES.items():
            dest = os.path.join(model_dir(), local_name + ".part")
            total = done = 0
            r = None
            for base in _BASES:
                url = f"{base}/{_REPO}/resolve/main/{remote_rel}"
                try:
                    r = requests.get(url, stream=True, timeout=(10, 60))
                    r.raise_for_status()
                    total = int(r.headers.get("Content-Length") or 0)
                    break
                except Exception:
                    r = None
            if r is None:
                raise RuntimeError("所有镜像均不可达，请检查网络后重试")
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if key == "model":
                        _dl_prog.update({
                            "done_bytes": done,
                            "total_bytes": total,
                            "pct": int(done * 100 / total) if total else 0,
                        })
            os.replace(dest, _model_path(key))
        _failed = False
        _load_error = ""
        set_enabled(True)
        _dl_prog.update({"downloading": False, "pct": 100, "finished_at": time.time()})
    except Exception as e:
        _dl_prog.update({"downloading": False, "error": str(e)[:200], "finished_at": time.time()})


def unload_model():
    """仅释放内存中的 ONNX 会话与缓存句柄（不删除磁盘文件，供切换/搬迁模型目录前调用）。"""
    global _sess, _tok, _input_names, _output_names, _anchor_vec, _failed, _load_error
    with _lock:
        _sess = None
        _tok = None
        _input_names = None
        _output_names = None
        _anchor_vec = None
        _failed = False
        _load_error = ""


def delete_model():
    global _sess, _tok, _input_names, _output_names, _anchor_vec, _failed, _load_error
    unload_model()
    for key in _FILES:
        try:
            os.remove(_model_path(key))
        except OSError:
            pass
    return {"ok": True}


# ---------- ONNX 推理（图像 / 文本双塔编码） ----------

def _load():
    global _sess, _tok, _input_names, _output_names, _failed, _load_error
    if _sess is not None:
        return True
    if _failed or not model_ready():
        return False
    with _lock:
        if _sess is not None:
            return True
        if _failed or not model_ready():
            return False
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
            so = ort.SessionOptions()
            # 适度分配 CPU 线程：兼顾建库吞吐与前台流畅
            so.intra_op_num_threads = max(2, min(6, (os.cpu_count() or 4) // 2 or 2))
            so.inter_op_num_threads = 1
            sess = ort.InferenceSession(
                _model_path("model"),
                sess_options=so,
                providers=["CPUExecutionProvider"],
            )
            tok = Tokenizer.from_file(_model_path("tokenizer"))
            tok.enable_truncation(max_length=MAX_TEXT_LEN)
            tok.enable_padding(length=MAX_TEXT_LEN, pad_id=0)
            _sess = sess
            _tok = tok
            _input_names = [i.name for i in sess.get_inputs()]
            _output_names = [o.name for o in sess.get_outputs()]
            return True
        except Exception as e:
            _failed = True
            _load_error = str(e)[:200]
            print("[clip_img] load failed:", e)
            return False


def _preprocess_image(path):
    """图片 → (1, 3, 224, 224) float32 NCHW，走 imgdecode 统一支持 HEIC、JPEG DCT 降采样与 EXIF 方向矫正。"""
    import numpy as np
    from PIL import Image, ImageOps
    from backend import imgdecode
    with imgdecode.open_image(path) as im:
        # JPEG 大图启用 libjpeg 原生 DCT 降采样，4K 照片解码提速 5~8× 且省 90% 内存
        if getattr(im, "format", None) == "JPEG":
            try:
                im.draft("RGB", (IMG_SIZE * 2, IMG_SIZE * 2))
            except Exception:
                pass
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        im = im.convert("RGB")
        if im.size != (IMG_SIZE, IMG_SIZE):
            im = im.resize((IMG_SIZE, IMG_SIZE), Image.Resampling.BICUBIC)
        arr = np.asarray(im, dtype=np.float32) * (1.0 / 255.0)
    mean = np.array(IMG_MEAN, dtype=np.float32)
    std = np.array(IMG_STD, dtype=np.float32)
    arr = (arr - mean) / std
    arr = np.transpose(arr, (2, 0, 1))
    return np.expand_dims(arr, axis=0)


def _l2_norm(v):
    import numpy as np
    arr = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(arr))
    return (arr / n) if n > 1e-12 else arr


def _run_feed(pixel_values=None, input_ids=None, attention_mask=None, want=None):
    import numpy as np
    if pixel_values is None:
        pixel_values = np.zeros((1, 3, IMG_SIZE, IMG_SIZE), dtype=np.float32)
    if input_ids is None:
        input_ids = np.zeros((1, 2), dtype=np.int64)
        input_ids[0, 0] = 101
        input_ids[0, 1] = 102
    if attention_mask is None:
        attention_mask = np.ones_like(input_ids, dtype=np.int64)
    feed = {}
    for name in _input_names:
        if name == "pixel_values":
            feed[name] = pixel_values
        elif name == "input_ids":
            feed[name] = input_ids
        elif name == "attention_mask":
            feed[name] = attention_mask
        elif name == "token_type_ids":
            feed[name] = np.zeros_like(input_ids, dtype=np.int64)
    out_names = [want] if (want and want in _output_names) else _output_names
    outs = _sess.run(out_names, feed)
    return dict(zip(out_names, outs))


def _pick_embed(res, prefer, substr):
    vec = res.get(prefer)
    if vec is not None:
        return vec
    for k, v in res.items():
        if substr in k:
            return v
    return None


def encode_image(path):
    """编码单张图片为 L2 归一化 512 维 float32 向量；失败返回 None。"""
    if not _load():
        return None
    try:
        px = _preprocess_image(path)
        res = _run_feed(pixel_values=px, want="image_embeds")
        vec = _pick_embed(res, "image_embeds", "image")
        if vec is None:
            return None
        return _l2_norm(vec[0]).tolist()
    except Exception:
        return None


def encode_images_batch(tensors):
    """批量编码已预处理的 (1,3,224,224) 图像张量列表，返回 [list|None, ...]。
    整批异常时自动降级逐张编码，单张异常绝不影响同批其余图片。"""
    import numpy as np
    if not tensors or not _load():
        return [None] * len(tensors)
    try:
        batch_px = np.concatenate(tensors, axis=0)
        res = _run_feed(pixel_values=batch_px, want="image_embeds")
        mat = _pick_embed(res, "image_embeds", "image")
        if mat is not None and len(mat) == len(tensors):
            return [_l2_norm(mat[i]).tolist() for i in range(len(tensors))]
    except Exception:
        pass
    out = []
    for px in tensors:
        try:
            res = _run_feed(pixel_values=px, want="image_embeds")
            v = _pick_embed(res, "image_embeds", "image")
            out.append(_l2_norm(v[0]).tolist() if v is not None else None)
        except Exception:
            out.append(None)
    return out


def encode_text(text):
    """编码单句中文/英文自然语言为 L2 归一化 512 维 float32 向量；失败返回 None。"""
    import numpy as np
    q = (text or "").strip()
    if not q or not _load():
        return None
    try:
        enc = _tok.encode(q)
        ids = np.array([enc.ids], dtype=np.int64)
        mask = np.array([enc.attention_mask], dtype=np.int64)
        res = _run_feed(input_ids=ids, attention_mask=mask, want="text_embeds")
        vec = _pick_embed(res, "text_embeds", "text")
        if vec is None:
            return None
        return _l2_norm(vec[0]).tolist()
    except Exception:
        return None


def index_images(paths, progress_cb=None, cancel=None, skip_noisy=True,
                 respect_idle=False, with_ocr=False, batch_size=8):
    """批量用 Chinese-CLIP 编码图片并落盘 img_clip。

    - respect_idle: 手动点击「扫描图片画面」传 False（立即全速完成，不再动鼠标就静默卡停 120s）；
      watcher 后台自动增量钩子传 True。
    - with_ocr: 存量千张大扫描默认 False（避免每张 0.5~2s 的 WinOCR 拖慢画面建库 10~30×）；
      watcher 单张增量可传 True 顺带补齐免费 OCR。
    - 并发预解码 + batch_size=8 批量 ONNX 推理 + 每 16 张单事务落盘（带 locked 重试）
      + 每 64 张刷新内存向量索引（边扫边可搜）。
    """
    from concurrent.futures import ThreadPoolExecutor
    if not active():
        return {"error": "请先下载本地轻量搜图模型（Chinese-CLIP，约 182 MB）"}
    if db.is_disk_critical():
        ds = db.disk_watermark_status()
        return {"error": f"数据盘剩余空间不足（仅剩 {ds['free_gb']} GB），已暂停图片索引",
                "paused_disk_low": True}
    if not _load():
        return {"error": f"本地搜图模型加载失败：{_load_error or '未知错误'}"}

    paths = [
        p for p in paths
        if os.path.splitext(p)[1].lstrip(".").lower() in fileindex.IMAGE_EXTS
        and os.path.exists(p)
    ]
    if not paths:
        return {"indexed": 0, "skipped": 0, "failed": 0}

    existing = db.clip_rows_by_paths(paths)
    ocr_ok = False
    existing_ocr = {}
    if with_ocr:
        from backend.knowledge import winocr
        ocr_ok = winocr.available()
        if ocr_ok:
            existing_ocr = db.img_rows_by_paths(paths)

    indexed = skipped = failed = 0
    processed = 0
    total = len(paths)
    cancelled = False
    paused_disk = False
    from backend import ai_scope

    write_buf = []
    since_invalidate = 0
    bs = max(1, int(batch_size or 8))

    def _flush_buf(force_invalidate=False):
        nonlocal since_invalidate
        if write_buf:
            try:
                db.upsert_clip_img_batch(write_buf)
            except Exception as e:
                print("[clip_img] batch upsert failed:", e)
            write_buf.clear()
        if force_invalidate or since_invalidate >= 64:
            db.clip_vec_index.invalidate()
            since_invalidate = 0

    def _prep_one(path):
        try:
            stt = os.stat(path)
        except OSError:
            return ("missing", path, 0.0, 0, None)
        old = existing.get(path)
        if old and abs(old["mtime"] - stt.st_mtime) < 1:
            return ("skip", path, stt.st_mtime, stt.st_size, None)
        if skip_noisy and ai_scope.is_noisy_image(path, size=stt.st_size, check_dimensions=True):
            return ("noisy", path, stt.st_mtime, stt.st_size, None)
        try:
            px = _preprocess_image(path)
            return ("ok", path, stt.st_mtime, stt.st_size, px)
        except Exception:
            return ("fail", path, stt.st_mtime, stt.st_size, None)

    workers = max(1, min(4, (os.cpu_count() or 2)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fb-clip-dec") as pool:
        for start in range(0, total, bs):
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            if respect_idle and not idle.wait_until_idle(cancel=cancel):
                cancelled = True
                break
            if start > 0 and start % 128 == 0 and db.is_disk_critical():
                paused_disk = True
                break

            chunk = paths[start:start + bs]
            prepped = list(pool.map(_prep_one, chunk))

            ready_meta = []
            ready_px = []
            for kind, path, mt, sz, px in prepped:
                if kind == "missing":
                    continue
                if kind == "skip":
                    skipped += 1
                elif kind == "noisy":
                    write_buf.append((path, mt, sz, None))
                    skipped += 1
                elif kind == "fail":
                    # 编码/解码失败不写永久占位行，允许文件解锁或修复依赖后下次重试
                    failed += 1
                else:
                    ready_meta.append((path, mt, sz))
                    ready_px.append(px)

            if ready_px:
                vecs = encode_images_batch(ready_px)
                for (path, mt, sz), vec in zip(ready_meta, vecs):
                    if vec is not None:
                        write_buf.append((path, mt, sz, vec))
                        indexed += 1
                        since_invalidate += 1
                        if ocr_ok:
                            old_o = existing_ocr.get(path)
                            has_fresh_row = bool(old_o and abs(old_o["mtime"] - mt) < 1)
                            has_descr = bool(old_o and (old_o.get("descr") or "").strip())
                            if not has_fresh_row and not has_descr:
                                try:
                                    from backend.knowledge import winocr
                                    txt = (winocr.ocr_file(path) or "").strip()
                                    if txt:
                                        db.upsert_img(path, mt, sz, "", None, ocr=txt)
                                except Exception:
                                    pass
                    else:
                        failed += 1

            processed = min(total, start + len(chunk))
            if len(write_buf) >= 16:
                _flush_buf()
            if progress_cb:
                try:
                    progress_cb(processed, total, os.path.basename(chunk[-1]))
                except Exception:
                    pass

    _flush_buf(force_invalidate=True)
    res = {"indexed": indexed, "skipped": skipped, "failed": failed}
    if cancelled:
        res["cancelled"] = True
    if paused_disk:
        ds = db.disk_watermark_status()
        res["paused_disk_low"] = True
        res["error"] = f"数据盘剩余空间不足（仅剩 {ds['free_gb']} GB），已暂停图片索引"
    return res


def encode_texts_batch(texts):
    """批量编码多句中文/英文文本，返回 L2 归一化 512 维 float32 ndarray (N, D) 或 None。"""
    import numpy as np
    clean = [(t or "").strip() for t in texts if (t or "").strip()]
    if not clean or not _load():
        return None
    try:
        encs = [_tok.encode(t) for t in clean]
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        res = _run_feed(input_ids=ids, attention_mask=mask, want="text_embeds")
        mat = _pick_embed(res, "text_embeds", "text")
        if mat is None or len(mat) != len(clean):
            return None
        arr = np.asarray(mat, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        return arr / np.maximum(norms, 1e-12)
    except Exception:
        return None


def encode_text_query(query):
    """使用中文 Prompt 模板集成编码检索词，显著拉开短词（如「猫」「橘猫」）正负样本差距。"""
    import numpy as np
    q = (query or "").strip()
    if not q:
        return None
    # 短词扩展 3 模板，长句扩展 2 模板（单次 ONNX batch 推理 ~65ms）
    if len(q) <= 4:
        prompts = [q, f"一张{q}的照片", f"画面中有{q}"]
    else:
        prompts = [q, f"一张{q}的照片"]
    mat = encode_texts_batch(prompts)
    if mat is None:
        return encode_text(q)
    return _l2_norm(mat.mean(axis=0)).tolist()


def _get_anchor_vec():
    """懒加载并缓存通用背景/照片锚点均值向量，用于扣除 Hubness 枢纽偏置。"""
    global _anchor_vec
    if _anchor_vec is not None:
        return _anchor_vec
    if not _load():
        return None
    with _lock:
        if _anchor_vec is not None:
            return _anchor_vec
        mat = encode_texts_batch(_ANCHOR_PROMPTS)
        if mat is not None:
            _anchor_vec = _l2_norm(mat.mean(axis=0)).tolist()
        return _anchor_vec


def search_images(query, k=12, min_score=None, min_adj=None):
    """毫秒级中文自然语言文搜图（Prompt 模板集成 + Hubness 去偏 + 相对 Top1 断崖过滤）。
    返回 [{type:'image', file_path, score, source:'clip', ...}]。"""
    if not active():
        return []
    eff_min = DEFAULT_MIN_SCORE if min_score is None else float(min_score)
    use_debias = (min_score is None) or (eff_min >= 0.2)
    eff_adj = DEFAULT_MIN_ADJ if min_adj is None else float(min_adj)

    qv = encode_text_query(query)
    if qv is None:
        return []
    anchor = _get_anchor_vec() if use_debias else None

    if anchor is not None:
        raw_hits = db.clip_vec_index.search_debiased(
            qv, anchor, alpha=DEFAULT_HUB_ALPHA, k=max(k * 3, 24)
        )
        if not raw_hits:
            return []
        # 1. 绝对阈值过滤（同时要求原始余弦与去偏净分过线）
        kept = [(rid, rs, ajs) for rid, rs, ajs in raw_hits
                if rs >= eff_min and ajs >= eff_adj]
        if not kept:
            return []
        # 2. 相对 Top1 断崖过滤：高置信唯一命中时，自动剔除远落后于第 1 名的凑数长尾
        top_adj = kept[0][2]
        min_rel = top_adj - DEFAULT_TOP1_DROP
        hits = [(rid, rs) for rid, rs, ajs in kept if ajs >= min_rel]
    else:
        raw_hits = db.clip_vec_index.search(qv, k=max(k * 2, k))
        hits = [(rid, sc) for rid, sc in raw_hits if sc >= eff_min]
    if not hits:
        return []
    rows = db.clip_rows_by_rowids([h[0] for h in hits])
    out = []
    stale = []
    for rid, sc in hits:
        r = rows.get(rid)
        if not r:
            continue
        p = r["path"]
        if not os.path.exists(p):
            stale.append(p)
            continue
        out.append({
            "type": "image",
            "source": "clip",
            "file_path": p,
            "path": p,
            "text": f"画面匹配度 {int(round(sc * 100))}%",
            "descr": f"画面匹配度 {int(round(sc * 100))}%",
            "ocr": "",
            "score": round(sc, 4),
        })
        if len(out) >= k:
            break
    if stale:
        for p in stale:
            try:
                db.remove_clip_img(p)
            except Exception:
                pass
    return out
