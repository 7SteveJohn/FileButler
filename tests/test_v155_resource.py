"""v1.5.5 Phase 2 资源优化测试：性能档位、num_gpu=0、图片预缩放、用完即卸、空闲调度、分段向量化。"""
import io
import os
import shutil
import sys
import tempfile
import threading

_SANDBOX = tempfile.mkdtemp(prefix="fb_v155_res_")
os.environ["APPDATA"] = _SANDBOX
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402
from backend import db, idle, imgdecode, ollama_client  # noqa: E402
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

    # 1. 索引性能档位 API 与配置生效
    cfg_default = api.get_index_perf_settings()
    check("default profile is balanced", cfg_default["profile"] == "balanced" and cfg_default["batch"] == 16, str(cfg_default))

    r_low = api.set_index_perf_settings(profile="low", idle_only=True, idle_seconds=60)
    check("low profile uses staggered GPU by default and unloads",
          r_low["ok"] and r_low["batch"] == 6 and r_low["embed_cpu_only"] is False
          and r_low["unload_after_batch"] is True and r_low["index_keep_alive"] == "2m"
          and r_low["idle_only"] is True and r_low["idle_seconds"] == 60,
          str(r_low))

    r_ov = api.set_index_perf_settings(embed_cpu_only=True)
    check("embed_cpu_only manual opt-in works", r_ov["ok"] and r_ov["embed_cpu_only"] is True, str(r_ov))

    # 切回 low 且不传 embed_cpu_only 应重置为跟随档位（默认不走纯 CPU）
    r_low2 = api.set_index_perf_settings(profile="low")
    check("switching profile resets cpu_only override", r_low2["embed_cpu_only"] is False, str(r_low2))
    # 下面测试手动勾选纯 CPU 时同时注入 num_gpu=0 和 num_thread 限核
    api.set_index_perf_settings(embed_cpu_only=True)

    # 2. OllamaClient.embed 按档位传递 num_gpu=0 且分批发送
    calls = []

    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"embeddings": [[0.1, 0.2, 0.3, 0.4] for _ in calls[-1]["json"]["input"]]}

    class FakeSession:
        def post(self, url, json=None, timeout=None):
            calls.append({"url": url, "json": json})
            return FakeResp()

    orig_session_for = ollama_client._session_for
    ollama_client._session_for = lambda _h: FakeSession()
    try:
        cli = ollama_client.OllamaClient("http://127.0.0.1:11434")
        vecs = cli.embed([f"t{i}" for i in range(13)], sleep_ms=0)
        check("embed returned 13 vectors", len(vecs) == 13)
        check("low profile splits 13 into 3 batches of <=6",
              len(calls) == 3 and [len(c["json"]["input"]) for c in calls] == [6, 6, 1],
              str([len(c["json"]["input"]) for c in calls]))
        check("cpu_only passes num_gpu=0 and caps num_thread",
              calls[0]["json"].get("options", {}).get("num_gpu") == 0
              and calls[0]["json"].get("options", {}).get("num_thread", 0) >= 2
              and calls[0]["json"].get("keep_alive") == "2m",
              str(calls[0]["json"]))

        # unload_model 发送 keep_alive=0
        calls.clear()
        ok_unload = cli.unload_model("qwen2.5vl:7b")
        check("unload_model sends keep_alive=0",
              ok_unload and len(calls) == 1 and calls[0]["json"] == {"model": "qwen2.5vl:7b", "keep_alive": 0},
              str(calls))
    finally:
        ollama_client._session_for = orig_session_for

    # 3. 图片入模前预缩放（大图缩小，小图不动原图）
    tmp_dir = tempfile.mkdtemp(prefix="fb_v155_img_")
    big_path = os.path.join(tmp_dir, "big.jpg")
    small_path = os.path.join(tmp_dir, "small.jpg")
    Image.new("RGB", (3000, 2000), (120, 80, 40)).save(big_path, "JPEG")
    Image.new("RGB", (600, 400), (40, 80, 120)).save(small_path, "JPEG")

    raw_big = imgdecode.resized_jpeg_bytes(big_path, max_side=1024)
    with Image.open(io.BytesIO(raw_big)) as im_big:
        check("big image resized to <=1024", max(im_big.size) <= 1024 and im_big.size == (1024, 683), str(im_big.size))
    with Image.open(big_path) as orig_big:
        check("original big image untouched", orig_big.size == (3000, 2000), str(orig_big.size))

    raw_small = imgdecode.resized_jpeg_bytes(small_path, max_side=1024)
    check("small jpeg reused directly", raw_small == open(small_path, "rb").read())

    # 4. 空闲调度：活跃时等待，收到 cancel 立即退出；空闲时直接放行
    db.set_setting("index_only_when_idle", "1")
    db.set_setting("index_idle_seconds", "60")
    orig_idle = idle.get_idle_seconds
    try:
        idle.get_idle_seconds = lambda: 120.0
        check("idle >= threshold passes immediately", idle.wait_until_idle() is True)

        idle.get_idle_seconds = lambda: 5.0
        waited = []
        cancel = threading.Event()
        threading.Timer(0.12, cancel.set).start()
        ok_w = idle.wait_until_idle(cancel=cancel, on_wait=lambda s, t: waited.append((s, t)), poll_interval=0.05)
        check("active state waits and honours cancel", ok_w is False and len(waited) == 1, str(waited))
    finally:
        idle.get_idle_seconds = orig_idle
        db.set_setting("index_only_when_idle", "0")

    # 5. 超大文档分段向量化（>64 块自动分多段 embed）
    seg_calls = []

    class FakeEmbedClient:
        def embed_model(self): return "bge-m3"
        def embed(self, texts):
            seg_calls.append(len(texts))
            return [[0.5, 0.5, 0.5, 0.5] for _ in texts]

    big_txt = os.path.join(tmp_dir, "huge.txt")
    # 造 ~150 块（每块约 500 字）
    with open(big_txt, "w", encoding="utf-8") as f:
        for idx in range(220):
            f.write(f"第{idx}段测试内容：" + ("这是一段用于验证超大文档分段向量化的长文本。" * 18) + "\n\n")
    folder = indexer.add_folder(tmp_dir)
    st = os.stat(big_txt)
    status = indexer._index_file_into_kb(
        FakeEmbedClient(),
        {"path": big_txt, "mtime": st.st_mtime, "size": st.st_size},
        folder["id"],
    )
    check("huge doc indexed ok", status == "ok", str(status))
    check("huge doc embedded in multiple segments <=64",
          len(seg_calls) >= 2 and all(n <= 64 for n in seg_calls), str(seg_calls))

    # 6. 图片批量索引完成后自动卸载视觉模型
    unloaded = []

    class FakeVLClient:
        def has_model(self, _m): return True
        def describe_image(self, p, m): return "蓝天白云", "测试文字"
        def unload_model(self, m): unloaded.append(m); return True

    class FakeEmb:
        def embed_model(self): return "bge-m3"
        def embed_one(self, t): return [0.1, 0.2, 0.3, 0.4]
        def unload_model(self, m): unloaded.append(m); return True

    from backend import llm
    orig_chat, orig_emb, orig_avail, orig_mode = (
        llm.get_chat_client, llm.get_embed_client, llm.embed_available, llm.mode
    )
    llm.get_chat_client = lambda: FakeVLClient()
    llm.get_embed_client = lambda: FakeEmb()
    llm.embed_available = lambda: True
    llm.mode = lambda: "ollama"
    try:
        res = imgsearch.describe_files([small_path])
        check("imgsearch described 1 image", res.get("described") == 1, str(res))
        check("imgsearch unloaded vl_model after batch",
              imgsearch.vl_model() in unloaded, str(unloaded))
        check("imgsearch unloaded embed_model in low profile",
              "bge-m3" in unloaded, str(unloaded))
    finally:
        llm.get_chat_client, llm.get_embed_client, llm.embed_available, llm.mode = (
            orig_chat, orig_emb, orig_avail, orig_mode
        )

    # 7. Windows 保留设备名过滤（防止 os.path.relpath 报 \\.\nul mount 错）
    from backend.core import scanner
    check("scanner skips reserved nul/CON/COM1",
          scanner._is_win_reserved("nul") and scanner._is_win_reserved("CON")
          and scanner._is_win_reserved("com1.txt") and not scanner._is_win_reserved("null_report.txt"))

    # 8. 目录树顶层盘符按 C->D->E->G 自然顺序排（不按文件数乱序）
    import re as _re
    from backend import fileindex
    conn = db.get_conn()
    try:
        conn.executescript(fileindex.SCHEMA_EXTRA)
        conn.executemany(
            "INSERT OR IGNORE INTO watch_roots(path, enabled) VALUES(?, 1)",
            [("G:\\",), ("C:\\",), ("E:\\",), ("D:\\",)],
        )
        conn.commit()
    finally:
        conn.close()
    tree = api._dir_tree_compute(_re)["tree"]
    drives = [n["name"] for n in tree]
    check("dir_tree sorts drives alphabetically", drives == sorted(drives), str(drives))

    shutil.rmtree(tmp_dir, ignore_errors=True)
    shutil.rmtree(_SANDBOX, ignore_errors=True)
    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
