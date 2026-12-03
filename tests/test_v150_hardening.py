"""v1.5.0 全栈加固与 P0 安全/解析/一致性回归套件（零外部 AI 依赖）。"""
import io
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import webbrowser

_SANDBOX = tempfile.mkdtemp(prefix="fb_v150_hardening_")
os.environ["APPDATA"] = _SANDBOX
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import api as api_mod, db, dpapi, fileindex, llm, thumbserver  # noqa: E402
from backend.core import dedupe  # noqa: E402
from backend.knowledge import chunker, parsers, rag, reranker  # noqa: E402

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
    conn = db.get_conn()
    try:
        conn.executescript(fileindex.SCHEMA_EXTRA)
        conn.commit()
    finally:
        conn.close()
    db.init_db()
    work = tempfile.mkdtemp(prefix="fb_v150_work_")
    srv = None
    try:
        ap = api_mod.Api()

        # ---------- 1. Windows DPAPI 凭据加密与旧明文兼容 ----------
        secret = "sk-test-key-v150-987654321"
        enc = dpapi.protect(secret)
        if dpapi.available():
            check("DPAPI protect 返回 dpapi: 前缀密文",
                  enc.startswith(dpapi.PREFIX) and secret not in enc, enc[:40])
            plain, ok = dpapi.unprotect(enc)
            check("DPAPI unprotect 精确还原明文", ok and plain == secret, f"ok={ok}")
        plain_legacy, ok_legacy = dpapi.unprotect("sk-legacy-plaintext")
        check("DPAPI 兼容无前缀历史明文", ok_legacy and plain_legacy == "sk-legacy-plaintext")
        bad_plain, bad_ok = dpapi.unprotect("dpapi:not_valid_base64!!!")
        check("DPAPI 损坏密文安全降级返回 ('', False)", not bad_ok and bad_plain == "")

        stored_val = llm.save_api_key(secret)
        if dpapi.available():
            check("llm.save_api_key 落盘密文非明文",
                  stored_val.startswith(dpapi.PREFIX) and db.get_setting("api_key", "").startswith(dpapi.PREFIX))
        check("llm.api_key 自动解密读回原值", llm.api_key() == secret)
        db.set_setting("llm_mode", "api")
        db.set_setting("api_base", "https://example.com/v1")
        db.set_setting("api_chat_model", "test-model")
        summary = llm.provider_summary()
        check("provider_summary 返回打码密钥且不含明文",
              secret not in str(summary) and "4321" in str(summary), str(summary))
        db.set_setting("api_key", "dpapi:corrupted_blob_xx")
        check("损坏库密文触发 api_key_unreadable() 标记",
              llm.api_key() == "" and llm.api_key_unreadable() is True)
        llm.save_api_key("")
        db.set_setting("llm_mode", "ollama")

        # ---------- 2. ThumbServer Token 隔离 / 安全头 / 大文件 Range ----------
        root_res = fileindex.add_root(work)
        check("注册测试工作目录", root_res.get("ok") is True, str(root_res))
        srv = thumbserver.ThumbServer(token="tok_v150_sec")
        port = srv.start()
        ap.thumb.port = port
        ap.thumb.token = "tok_v150_sec"

        svg_path = os.path.join(work, "diagram.svg")
        with open(svg_path, "w", encoding="utf-8") as f:
            f.write('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>')

        from urllib.parse import quote
        q_svg = quote(svg_path)
        for label, bad_url in [
            ("无 token 请求被拒 (403)", f"http://127.0.0.1:{port}/preview?p={q_svg}"),
            ("错误 token 请求被拒 (403)", f"http://127.0.0.1:{port}/t/wrong_tok/preview?p={q_svg}"),
        ]:
            got_403 = False
            try:
                urllib.request.urlopen(bad_url, timeout=3)
            except urllib.error.HTTPError as e:
                got_403 = (e.code == 403)
            check(label, got_403)

        ok_url = f"http://127.0.0.1:{port}/t/tok_v150_sec/preview?p={q_svg}"
        with urllib.request.urlopen(ok_url, timeout=3) as resp:
            csp = resp.headers.get("Content-Security-Policy", "")
            nosniff = resp.headers.get("X-Content-Type-Options", "")
            check("SVG 响应含 nosniff + sandbox CSP",
                  resp.status == 200 and nosniff == "nosniff" and "sandbox" in csp,
                  f"nosniff={nosniff}, csp={csp}")

        # >100MB 媒体 Range（使用尾部写入创建大稀疏文件，测完立即删除）
        big_mp4 = os.path.join(work, "huge_media.mp4")
        big_offset = 110 * 1024 * 1024
        try:
            with open(big_mp4, "wb") as f:
                f.seek(big_offset)
                f.write(b"V150TAIL")
            prev_big = ap.preview_file(big_mp4)
            check("超过 100MB 音视频返回合法带 token 预览 URL",
                  prev_big.get("type") == "video" and "/t/tok_v150_sec/" in prev_big.get("url", ""),
                  str(prev_big))
            req = urllib.request.Request(
                prev_big["url"],
                headers={"Range": f"bytes={big_offset}-{big_offset + 7}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read()
                check(">100MB 视频文件 HTTP 206 Range 精确读取",
                      resp.status == 206 and data == b"V150TAIL", f"status={resp.status}, data={data}")
        finally:
            if os.path.exists(big_mp4):
                os.remove(big_mp4)

        # ---------- 3. Api.open_url 协议白名单校验 ----------
        opened = []
        orig_wb = webbrowser.open
        webbrowser.open = lambda u, *a, **kw: opened.append(u) or True
        try:
            for bad in ("file:///C:/Windows/win.ini", "javascript:alert(1)", r"C:\test.exe", ""):
                r = ap.open_url(bad)
                check(f"open_url 拦截非 HTTP/Mailto URL ({bad[:18]})", r.get("ok") is False)
            check("open_url 放行 https:// 链接",
                  ap.open_url("https://example.com/docs").get("ok") is True and "https://example.com/docs" in opened)
            check("open_url 拦截后未调用 webbrowser.open 打开非法链接", len(opened) == 1)
        finally:
            webbrowser.open = orig_wb

        # ---------- 4. 改名/搬移/删除元数据路径联动 ----------
        from backend.knowledge import kb_mind
        doc_old = os.path.join(work, "sub_a", "plan_old.md")
        doc_new = os.path.join(work, "sub_b", "plan_new.md")
        os.makedirs(os.path.dirname(doc_old), exist_ok=True)
        os.makedirs(os.path.dirname(doc_new), exist_ok=True)
        with open(doc_old, "w", encoding="utf-8") as f:
            f.write("# v1.5\n\n[[target_note]]")
        col = kb_mind.create_collection("路径测试专题", paths=[doc_old])["collection"]
        f_res = kb_mind.add_fact("测试路径联动", topic="路径", tier="note", src_path=doc_old)
        fid = f_res["fact"]["fid"]
        tag_id = ap.add_tag("重要")["id"]
        ap.set_file_tags(doc_old, [tag_id])
        ap.add_favorite(doc_old)
        os.replace(doc_old, doc_new)
        db.sync_path_moved(doc_old, doc_new)

        conn = db.get_conn()
        try:
            in_col = conn.execute("SELECT path FROM kb_collection_files WHERE collection_id=?", (col["id"],)).fetchall()
            f_row = conn.execute("SELECT src_path FROM kb_facts WHERE fid=?", (fid,)).fetchone()
            tag_rows = conn.execute("SELECT path FROM file_tags WHERE tag_id=?", (tag_id,)).fetchall()
            fav_rows = conn.execute("SELECT path FROM favorites").fetchall()
        finally:
            conn.close()
        check("sync_path_moved 同步专题/知识卡/标签/收藏至新路径",
              [r["path"] for r in in_col] == [os.path.abspath(doc_new)]
              and f_row["src_path"] == os.path.abspath(doc_new)
              and os.path.abspath(doc_new) in [r["path"] for r in tag_rows]
              and os.path.abspath(doc_new) in [r["path"] for r in fav_rows])

        db.sync_path_removed(doc_new)
        conn = db.get_conn()
        try:
            rem_col = conn.execute("SELECT COUNT(*) c FROM kb_collection_files WHERE collection_id=?", (col["id"],)).fetchone()["c"]
        finally:
            conn.close()
        check("sync_path_removed 清理专题失效条目", rem_col == 0)

        # ---------- 5. backfill 锁释放与 reranker.delete_model ----------
        # 注入一行缺失拼音的行后触发 backfill_async，确认退出后 _backfill_lock 已释放
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,pinyin,pinyin_ini,photo_time) VALUES(1,?,?,?,?,?,?,NULL,NULL,NULL)",
                (os.path.join(work, "dummy.txt"), "测试文件.txt", "txt", "文档", 10, 1.0),
            )
            conn.commit()
        finally:
            conn.close()
        fileindex._backfilling = False
        fileindex.backfill_async()
        # 等最多 3 秒让后台线程完成并释放锁
        acquired = False
        for _ in range(60):
            if fileindex._backfill_lock.acquire(blocking=False):
                acquired = True
                fileindex._backfill_lock.release()
                break
            threading.Event().wait(0.05)
        check("fileindex.backfill_async 完成后可靠释放 _backfill_lock", acquired)

        del_ok = True
        try:
            reranker.delete_model()
        except Exception as e:
            del_ok = False
            print("reranker delete err:", e)
        check("reranker.delete_model 无全局声明错误", del_ok)

        # ---------- 6. 编码识别 / Word 正文顺序 / Excel 跨块表头 / 混合 PDF 稀疏页 OCR ----------
        for label, enc_name, raw_bytes, expect in [
            ("UTF-8 BOM 识别", "utf-8-sig", "\ufeff项目需求说明书".encode("utf-8"), "项目需求说明书"),
            ("UTF-16 LE BOM 识别", "utf-16", "档案归档清单".encode("utf-16"), "档案归档清单"),
            ("GB18030 中文无乱码识别", "gb18030", "本地知识库检索".encode("gb18030"), "本地知识库检索"),
        ]:
            tp = os.path.join(work, f"enc_{enc_name}.txt")
            with open(tp, "wb") as f:
                f.write(raw_bytes)
            txt = parsers._read_decoded(tp)
            check(label, expect in txt, repr(txt[:30]))

        import docx
        docx_p = os.path.join(work, "order.docx")
        d = docx.Document()
        d.add_heading("第一章 概述", level=1)
        d.add_paragraph("前置导语段落")
        tbl = d.add_table(rows=2, cols=2)
        tbl.cell(0, 0).text = "指标"
        tbl.cell(0, 1).text = "数值"
        tbl.cell(1, 0).text = "QPS"
        tbl.cell(1, 1).text = "1200"
        d.add_paragraph("表格之后结语段落")
        d.save(docx_p)
        parsed_docx = parsers.parse_file(docx_p) or ""
        i1 = parsed_docx.find("前置导语段落")
        i2 = parsed_docx.find("指标 | 数值")
        i3 = parsed_docx.find("表格之后结语段落")
        check("Word 按文档原始流顺序保留段落与表格位置",
              0 <= i1 < i2 < i3, f"idx=({i1},{i2},{i3})")

        xl_txt = "[工作表 营收]\n月份 | 收入 | 备注\n" + "\n".join(
            f"2026-{i:02d} | {100 + i}万 | 主营收入记录说明文字测试长度" for i in range(1, 45)
        )
        xl_chunks = chunker.chunk_text(xl_txt, target=320, overlap=40, title="台账.xlsx")
        check("Excel 跨块切分自动前置表头",
              len(xl_chunks) >= 2 and "表头：月份 | 收入 | 备注" in xl_chunks[1],
              str(xl_chunks[:2]))

        # 混合 PDF：第1页纯文本，第2页插图无字 → 验证只对第2页稀疏图像页调 _ocr_single_pdf_page
        import fitz
        from PIL import Image
        mix_pdf = os.path.join(work, "mixed_scan.pdf")
        img_tmp = os.path.join(work, "stamp.png")
        Image.new("RGB", (60, 40), (200, 40, 40)).save(img_tmp)
        pdf_doc = fitz.open()
        p1 = pdf_doc.new_page()
        p1.insert_text((40, 60), "Native selectable contract clause page one text content enough length.")
        p2 = pdf_doc.new_page()
        p2.insert_image(fitz.Rect(20, 20, 120, 100), filename=img_tmp)
        pdf_doc.save(mix_pdf)
        pdf_doc.close()

        ocr_calls = []
        orig_ocr_page = parsers._ocr_single_pdf_page
        parsers._ocr_single_pdf_page = lambda page: ocr_calls.append(page.number) or "补充盖章页OCR文字"
        try:
            mix_res = parsers._pdf_text_fitz(mix_pdf) or ""
            check("混合扫描 PDF 仅对无字图像页补充单页 OCR",
                  ocr_calls == [1] and "[第1页]" in mix_res and "补充盖章页OCR文字" in mix_res,
                  f"calls={ocr_calls}, res={mix_res[:120]}")
        finally:
            parsers._ocr_single_pdf_page = orig_ocr_page

        # ---------- 7. summarize_file 扫描 PDF 栅格化 PNG 送视觉模型 ----------
        scan_pdf = os.path.join(work, "pure_scan.pdf")
        sd = fitz.open()
        sp1 = sd.new_page()
        sp1.insert_image(fitz.Rect(10, 10, 100, 80), filename=img_tmp)
        sd.save(scan_pdf)
        sd.close()

        import backend.knowledge.imgsearch as imgsearch_mod
        from backend.knowledge import winocr as winocr_mod
        seen_describe_paths = []

        class _FakeChat:
            def describe_image(self, p, model):
                seen_describe_paths.append(p)
                return ("一页扫描件", "OCR提取内容")

        orig_vl = imgsearch_mod.vl_ready
        orig_vlm = imgsearch_mod.vl_model
        orig_wavail = winocr_mod.available
        orig_chat = llm.get_chat_client
        imgsearch_mod.vl_ready = lambda: True
        imgsearch_mod.vl_model = lambda: "fake-vl"
        winocr_mod.available = lambda: False
        llm.get_chat_client = lambda: _FakeChat()
        try:
            sr = ap.summarize_file(scan_pdf)
            check("summarize_file 对无字扫描 PDF 渲染 PNG 送 describe_image",
                  sr.get("ok") and sr.get("source") == "image_ocr"
                  and len(seen_describe_paths) == 1 and seen_describe_paths[0].endswith(".png"),
                  str(sr))
        finally:
            imgsearch_mod.vl_ready = orig_vl
            imgsearch_mod.vl_model = orig_vlm
            winocr_mod.available = orig_wavail
            llm.get_chat_client = orig_chat

        # ---------- 8. rag 列表意图拦截 & dedupe 小文件/消失文件保护 ----------
        check("rag._is_list_intent 区分文件列表查询与普通业务问题",
              rag._is_list_intent("知识库里有哪些文件？") is True
              and rag._is_list_intent("列出所有文件") is True
              and rag._is_list_intent("系统架构有哪些核心模块？") is False
              and rag._is_list_intent("文件权限列表为什么报错") is False)

        dup_dir = os.path.join(work, "dup_test")
        os.makedirs(dup_dir, exist_ok=True)
        d1 = os.path.join(dup_dir, "a.bin")
        d2 = os.path.join(dup_dir, "b.bin")
        d3 = os.path.join(dup_dir, "vanished.bin")
        for dp in (d1, d2, d3):
            with open(dp, "wb") as f:
                f.write(b"SMALL_IDENTICAL_BYTES_" * 50)
        os.remove(d3)
        dups = dedupe.find_duplicates([
            {"path": d1, "size": 1100},
            {"path": d2, "size": 1100},
            {"path": d3, "size": 1100},
        ])
        check("dedupe 识别小文件重复组并安全跳过已消失文件",
              len(dups) == 1 and set(dups[0]["paths"]) == {d1, d2}, str(dups))

        # ---------- 9. CancelToken 实例化与强制关闭活跃响应 ----------
        from backend.ollama_client import CancelToken
        tok = CancelToken()
        closed = []

        class _FakeResp:
            def close(self):
                closed.append("resp")

        fr = _FakeResp()
        tok.attach(fr)
        tok.set()
        check("CancelToken.set() 置位并立即关闭活跃 HTTP 响应",
              tok.is_set() and closed == ["resp"], str(closed))

        print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
        return 0 if FAIL == 0 else 1
    finally:
        if srv:
            srv.stop()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(_SANDBOX, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
