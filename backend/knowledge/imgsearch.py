"""图片语义搜索：视觉模型（qwen2.5vl）生成图片描述 → bge-m3 向量化 → img_index 表。

与文档知识库分开存放，检索时由 rag 融合；搜索「日落」能翻出描述里含日落的照片。
"""
import os
import time

from backend import db, fileindex, idle
from backend import llm
from backend.ollama_client import get_index_perf_config

VL_MODEL = "qwen2.5vl:7b"


def semantic_enabled():
    return db.get_setting("img_semantic", "0") == "1"


def set_semantic(enabled):
    db.set_setting("img_semantic", "1" if enabled else "0")


def vl_model():
    return db.get_setting("vl_model", VL_MODEL)


def vl_ready(client=None):
    """视觉模型就绪判断：API 模式只要对话可用即视为可尝试；本地模式查模型。"""
    if llm.mode() == "api":
        return llm.chat_available()
    client = client or llm.get_chat_client()
    try:
        return client.has_model(vl_model())
    except Exception:
        return False


def describe_files(paths, progress_cb=None, cancel=None, skip_noisy=False):
    """为图片列表生成描述并入库（已描述且未变化的跳过）。
    视觉模型就绪 → 描述+OCR+向量；模型缺失但 Windows OCR 可用 → 仅 OCR
    （descr 空、无向量，关键词图片搜索「搜发票号找截图」照常可用，零模型依赖）。
    支持 cancel (threading.Event) 随时中止，并按性能档位在每张图间插入错峰休眠以降低 GPU 连续占用。
    skip_noisy=True（后台全量队列使用）时自动跳过小图标/UI 贴图；显式指定图片默认不过滤。"""
    paths = [p for p in paths
             if os.path.splitext(p)[1].lstrip(".").lower() in fileindex.IMAGE_EXTS
             and os.path.exists(p)]
    if not paths:
        return {"described": 0, "skipped": 0, "failed": 0}
    if db.is_disk_critical():
        ds = db.disk_watermark_status()
        return {"error": f"数据盘剩余空间不足（仅剩 {ds['free_gb']} GB），已自动暂停图片索引",
                "paused_disk_low": True}

    chat_client = llm.get_chat_client()
    vl_ok = not (llm.mode() == "ollama" and not chat_client.has_model(vl_model()))
    if vl_ok and not llm.embed_available():
        vl_ok = False  # 没有向量模型时描述无法向量化，走 OCR-only

    from backend.knowledge import winocr
    if not vl_ok and not winocr.available():
        return {"error": "视觉模型未安装且系统 OCR 不可用（可在设置页下载视觉模型，"
                         "或在系统设置→语言 中添加 OCR 语言包）"}

    client = chat_client  # 对话/视觉客户端（describe_image 用）
    embed_client = llm.get_embed_client() if vl_ok else None  # 混搭模式下向量客户端可能独立走本地 bge-m3
    existing = db.img_rows_by_paths(paths)
    described = skipped = failed = ocr_only = 0
    cancelled = False
    vl_used = False
    try:
        for i, path in enumerate(paths):
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            if not idle.wait_until_idle(cancel=cancel):
                cancelled = True
                break
            if progress_cb:
                progress_cb(i + 1, len(paths), os.path.basename(path))
            try:
                stt = os.stat(path)
            except OSError:
                continue
            use_vl = vl_ok
            if skip_noisy:
                from backend import ai_scope
                if ai_scope.is_noisy_image(path, size=stt.st_size, check_dimensions=True):
                    # 写入 descr=None 哨兵标记行（区别于纯 OCR 的 descr=''），避免 pending_images 死循环
                    db.upsert_img(path, stt.st_mtime, stt.st_size, None, None, ocr="")
                    skipped += 1
                    continue
                # Win11 自动保存的屏幕截图重复率高，后台自动队列仅走零模型系统 OCR
                # 提取图中文字，避免视觉模型/API 反复白烧算力与 token
                if use_vl and ai_scope.is_screenshot_path(path) and winocr.available():
                    use_vl = False
            old = existing.get(path)
            if old and abs(old["mtime"] - stt.st_mtime) < 1:
                # 噪声图（descr is None）、已有 7B 描述、或本轮仅做纯 OCR 时跳过；
                # 若此前仅由 clip_img 写入了 OCR（descr == ''）且本轮启用 7B 视觉模型，则继续补全描述！
                old_d = old.get("descr")
                if (not use_vl) or (old_d is None) or bool((old_d or "").strip()):
                    skipped += 1
                    continue
            try:
                if use_vl:
                    vl_used = True
                    desc, ocr = client.describe_image(path, vl_model())
                    if not desc:
                        failed += 1
                        continue
                    eff_ocr = (ocr or "").strip() or (old.get("ocr") or "" if old else "")
                    vec = embed_client.embed_one(
                        f"图片描述：{desc}\n图中文字：{eff_ocr}" if eff_ocr else f"图片描述：{desc}")
                    db.upsert_img(path, stt.st_mtime, stt.st_size, desc, vec, ocr=eff_ocr)
                    described += 1
                    # 错峰休眠：避免连续满载轰炸 GPU，让前台桌面/视频保持流畅
                    gap_ms = int(get_index_perf_config().get("img_sleep_ms") or 0)
                    if gap_ms > 0 and i + 1 < len(paths):
                        if cancel is not None and hasattr(cancel, "wait"):
                            if cancel.wait(gap_ms / 1000.0):
                                cancelled = True
                                break
                        else:
                            time.sleep(gap_ms / 1000.0)
                else:
                    # 零模型降级：Windows 系统内置 OCR，只填 ocr 列（无描述/向量）
                    text = winocr.ocr_file(path)
                    db.upsert_img(path, stt.st_mtime, stt.st_size, "", None,
                                  ocr=text or "")
                    if text:
                        ocr_only += 1
                    else:
                        skipped += 1  # 图里本来就没字，不算失败
            except Exception:
                failed += 1
    finally:
        # 索引专用视觉模型用完即卸，避免与日常对话模型叠加占满显存/内存
        if vl_used and hasattr(client, "unload_model"):
            try:
                client.unload_model(vl_model())
            except Exception:
                pass
        if (vl_used and embed_client is not None
                and get_index_perf_config().get("unload_after_batch")
                and hasattr(embed_client, "unload_model")):
            try:
                embed_client.unload_model(embed_client.embed_model())
            except Exception:
                pass
    db.img_vec_index.invalidate()
    result = {"described": described, "skipped": skipped, "failed": failed}
    if cancelled:
        result["cancelled"] = True
    if ocr_only:
        result["ocr_only"] = ocr_only  # 前端可提示"已用系统OCR识别N张图中的文字"
    return result


def pending_images(limit=100000, include_ocr_only=False):
    """AI 精选目录内尚未描述（或已过期）的有效图片路径（自动排除小图标与程序贴图）。
    include_ocr_only=True 时（7B 视觉模型就绪），同步拉出此前仅写入 WinOCR（descr=''）的非截图图片补描。"""
    from backend import ai_scope
    scope_clause, scope_params = ai_scope.sql_scope_clause("f.path")
    extra_cond = " OR (i.descr = '' AND i.vec IS NULL AND COALESCE(i.ocr, '') <> '')" if include_ocr_only else ""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT f.path, f.mtime, f.size, (i.path IS NOT NULL AND ABS(i.mtime - f.mtime) < 1) AS has_ocr "
            "FROM file_index f "
            "LEFT JOIN img_index i ON i.path = f.path "
            f"WHERE {scope_clause} "
            "AND f.ext IN ('jpg','jpeg','png','gif','bmp','webp','heic','heif','tif','tiff') "
            "AND +f.size >= ? "
            f"AND (i.path IS NULL OR ABS(i.mtime - f.mtime) >= 1{extra_cond}) "
            "LIMIT ?",
            scope_params + (ai_scope.MIN_IMG_BYTES, limit),
        ).fetchall()
        out = []
        for r in rows:
            p = r["path"]
            if ai_scope.is_noisy_image(p, size=r["size"], check_dimensions=False):
                continue
            # 截图故意只走免费 OCR，已有新鲜 OCR 行时不重复拉入 7B 队列
            if r["has_ocr"] and ai_scope.is_screenshot_path(p):
                continue
            out.append(p)
        return out
    finally:
        conn.close()
