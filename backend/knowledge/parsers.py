"""文档解析：各格式 → 纯文本。解析失败返回 None（不中断索引）。
扫描版 PDF（文字提取为空但有内容）：专用 OCR 模型（设置项 ocr_model）优先，
其次 Windows 系统 OCR，最后回退 VL 模型。"""
import os

from html.parser import HTMLParser as _HTMLParser

from backend.core.scanner import TEXT_EXTS

# 解析管线基础版本：解析行为变化（PDF 主通道、docx 标题等）时 +1，
# indexer 据此让旧索引在下次索引时自动按新管线重解析。
# 生效版本见 parse_ver()：基础版本之外还会带上 OCR 模型设置，
# 启停/更换 OCR 模型无需动这里也会触发扫描件重解析
# v3: HTML 从「整文件按文本读」改为剥标签取正文；新增 eml 邮件解析
# v4: 文本型 PDF 也按页加 [第N页] 标记（此前只有扫描件/PPT 有），问答来源才能给页码
# v5: Word 段落与表格原序交错提取、混合扫描 PDF 稀疏页逐页 OCR、纯文本/CSV GB18030/UTF-16 解码
PARSE_VER = "5"

# 知识库支持的扩展名（doc 是旧版二进制 Word，无法按文本安全解析，不列入）
SUPPORTED = {
    "pdf", "docx", "pptx", "xlsx", "md", "markdown", "txt", "csv",
} | TEXT_EXTS | {"eml"}

# 扫描件 OCR 可选的专用视觉模型（设置项 ocr_model，Ollama 模型名）。
# 空 = 不启用（维持系统 OCR 优先的现状链路）；非空且模型就绪时优先于系统 OCR。
XIAOMI_OCR_PROMPT = (
    "Extract all information from the main body of the document image and represent it "
    "in markdown format, ignoring headers and footers. Tables should be expressed in OTSL "
    "format, formulas in the document should be represented using LATEX format, and the "
    "parsing should be organized according to the reading order."
)
XIAOMI_OCR_NUM_PREDICT = 4096   # 整页 markdown 输出上限（官方示例同值）
XIAOMI_OCR_NUM_CTX = 16384      # 官方评测同款上下文；Ollama 带图请求不注入全局 num_ctx，须显式给

# VL 模型兜底链路的通用转录提示词（不走结构化解析）
_VL_TRANSCRIBE_PROMPT = "请逐字转录此页中的所有文字，保持原始排版格式。如果没有文字则回复「无」。"


def ocr_model():
    """扫描件 OCR 模型设置（空 = 不启用）。"""
    from backend import db
    return (db.get_setting("ocr_model", "") or "").strip()


def parse_ver():
    """生效解析版本 = 基础版本 + OCR 模型设置：启停或更换 OCR 模型都会让
    扫描件在下轮索引时按新链路自动重解析（indexer 的比对与写入都用它）。"""
    model = ocr_model()
    return PARSE_VER + ("+ocr:" + model if model else "")


def parse_file(path):
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    try:
        if ext == "pdf":
            return _parse_pdf(path)
        if ext == "docx":
            return _parse_docx(path)
        if ext == "pptx":
            return _parse_pptx(path)
        if ext == "xlsx":
            return _parse_xlsx(path)
        if ext == "csv":
            return _parse_csv(path)
        if ext == "eml":
            return _parse_eml(path)
        if ext in ("html", "htm"):
            return _parse_html(path)
        if ext in TEXT_EXTS:
            return _parse_text(path)
        return None
    except Exception:
        return None


class _HTMLTextExtractor(_HTMLParser):
    """剥标签取正文：<script>/<style> 整段丢弃，块级标签换行，
    h1-h3 转 md 标题行（chunker 据此按章节切块）。"""

    _BLOCK = {"p", "div", "section", "article", "li", "tr", "table",
              "ul", "ol", "br", "blockquote", "pre", "header", "footer", "hr"}
    _HEAD = {"h1": "# ", "h2": "## ", "h3": "### "}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif self._skip:
            return
        elif tag in self._HEAD:
            self.parts.append("\n" + self._HEAD[tag])
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            if self._skip:
                self._skip -= 1
        elif not self._skip and tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data)


def _read_decoded(path, limit=2_000_000):
    """读文件前 limit 字节并自动探测编码：UTF-8 BOM / UTF-16 BOM → UTF-8 → GB18030。"""
    with open(path, "rb") as f:
        raw = f.read(limit)
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="ignore")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _html_to_text(html):
    """HTML 字符串 → 压缩空行后的正文；解析失败返回 None。"""
    p = _HTMLTextExtractor()
    try:
        p.feed(html)
        p.close()
    except Exception:
        return None
    lines = [ln.strip() for ln in "".join(p.parts).splitlines()]
    out = "\n".join(ln for ln in lines if ln)
    return out.strip() or None


def _parse_html(path):
    """HTML → 正文：剥 script/style 与标签（旧实现整文件按文本读，
    标签与脚本噪音全进向量与 FTS，检索质量明显受害）。"""
    return _html_to_text(_read_decoded(path))


def _parse_eml(path):
    """eml 邮件 → 主题/发件人/日期 + 各 text/plain 正文段；
    纯 HTML 邮件复用剥标签逻辑。附件（非 text 部分）不进正文。"""
    import email
    from email import policy
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=policy.default)
    parts = []
    for key, label in (("Subject", "主题"), ("From", "发件人"), ("Date", "日期")):
        v = str(msg.get(key, "") or "").strip()
        if v:
            parts.append(f"{label}: {v}")
    bodies, html_bodies = [], []
    for part in msg.walk():
        if part.get_content_maintype() != "text":
            continue
        try:
            body = part.get_content()
        except Exception:
            continue
        if part.get_content_subtype() == "html":
            html_bodies.append(body)
        else:
            bodies.append(body)
    text = "\n\n".join(bodies).strip()
    if not text and html_bodies:
        text = (_html_to_text("\n".join(html_bodies)) or "").strip()
    if text:
        parts.append(text)
    return "\n\n".join(parts).strip() or None


def _parse_pdf(path):
    """主通道 PyMuPDF（阅读顺序/双栏/表格文本明显好于 pypdf，且已在依赖里）；
    fitz 打不开（加密/损坏）时 pypdf 兜底；两者都抽不出文字视为扫描件走 OCR。"""
    text = _pdf_text_fitz(path)
    if not text or len(text) < 20:
        text = _pdf_text_pypdf(path)
    if not text or len(text) < 20:
        return _ocr_scanned_pdf(path)
    return text


def _ocr_single_pdf_page(page):
    """单页扫描 PDF 页 OCR（专用 OCR 模型 → winocr → VL 模型），失败返回空串。"""
    try:
        from backend import llm
        model = ocr_model()
        if model and llm.mode() == "ollama":
            client = llm.get_chat_client()
            if client.has_model(model):
                import base64
                pix = page.get_pixmap(dpi=200)
                b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
                r = client.chat(
                    messages=[{"role": "user", "content": XIAOMI_OCR_PROMPT, "images": [b64]}],
                    model=model,
                    options={"temperature": 0.1, "num_predict": XIAOMI_OCR_NUM_PREDICT,
                             "num_ctx": XIAOMI_OCR_NUM_CTX},
                    think=False,
                )
                if r and r.strip() != "无":
                    return _otsl_to_text(r.strip())
        from backend.knowledge import winocr
        if winocr.available():
            import tempfile
            pix = page.get_pixmap(dpi=200)
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                pix.save(tmp)
                t = winocr.ocr_file(tmp)
                return (t or "").strip()
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        from backend.knowledge import imgsearch
        if llm.chat_available() and imgsearch.vl_ready():
            import base64
            pix = page.get_pixmap(dpi=200)
            b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
            r = llm.get_chat_client().chat(
                messages=[{"role": "user", "content": _VL_TRANSCRIBE_PROMPT, "images": [b64]}],
                model=imgsearch.vl_model(),
                options={"temperature": 0.1, "num_predict": 1024},
                think=False,
            )
            if r and r.strip() != "无":
                return _otsl_to_text(r.strip())
    except Exception:
        pass
    return ""


def _pdf_text_fitz(path):
    # 逐页加 [第N页] 标记：chunker 把它当块标题，rag._locator 据此给出页码。
    # 只给有文字的页加，否则空白 PDF 会因标记本身凑够长度而被误判成文本版。
    # 混合扫描 PDF（部分页是文本，个别盖章/图片页无字）：仅对含图像的稀疏页补充 OCR。
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(path)
        try:
            page_texts = []
            sparse_img_pages = []
            for i, page in enumerate(doc):
                t = (page.get_text(sort=True) or "").strip()
                page_texts.append(t)
                if len(t) < 15 and i < 30:
                    try:
                        if page.get_images(full=False):
                            sparse_img_pages.append(i)
                    except Exception:
                        pass
            has_any_text = any(len(t) >= 15 for t in page_texts)
            if has_any_text and sparse_img_pages:
                for idx in sparse_img_pages:
                    ocr_t = _ocr_single_pdf_page(doc[idx])
                    if ocr_t:
                        page_texts[idx] = (page_texts[idx] + "\n" + ocr_t).strip() if page_texts[idx] else ocr_t
            parts = []
            for i, t in enumerate(page_texts):
                if t:
                    parts.append(f"[第{i + 1}页]\n{t}")
            return "\n\n".join(parts).strip()
        finally:
            doc.close()
    except Exception:
        return ""


def _pdf_text_pypdf(path):
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        parts = []
        for i, p in enumerate(reader.pages):
            t = (p.extract_text() or "").strip()
            if t:
                parts.append(f"[第{i + 1}页]\n{t}")
        return "\n\n".join(parts).strip()
    except Exception:
        return ""


def _ocr_scanned_pdf(path):
    """扫描版 PDF OCR：配置了专用模型（设置项 ocr_model）且就绪时优先
    （表格/公式结构化质量最好）；否则 Windows 系统 OCR（实测 ~0.3s/页、
    无需模型、中文识别质量好）；系统 OCR 也不可用时回退 VL 模型。
    两者都不可用返回 None。"""
    try:
        import fitz  # noqa: F401  仅探测可导入性
    except ImportError:
        return None
    try:
        from backend import llm
        model = ocr_model()
        if model and llm.mode() == "ollama":
            client = llm.get_chat_client()
            if client.has_model(model):
                return _ocr_pdf_by_vlm(path, client, model, XIAOMI_OCR_PROMPT,
                                       num_predict=XIAOMI_OCR_NUM_PREDICT,
                                       num_ctx=XIAOMI_OCR_NUM_CTX)
        from backend.knowledge import winocr
        if winocr.available():
            return winocr.ocr_pdf(path, max_pages=30, dpi=200)
        # 回退：VL 模型逐页转录（需 qwen2.5vl；慢且依赖模型就绪）
        from backend.knowledge import imgsearch
        if llm.chat_available() and imgsearch.vl_ready():
            return _ocr_pdf_by_vlm(path, llm.get_chat_client(), imgsearch.vl_model(),
                                   _VL_TRANSCRIBE_PROMPT, num_predict=1024)
        return None
    except Exception:
        return None


def _ocr_pdf_by_vlm(path, client, model, prompt, num_predict=1024, num_ctx=None):
    """视觉模型逐页 OCR：fitz 渲染 200dpi → base64 → chat。最多 30 页，
    输出加 [第N页] 标记（rag 的 _locator 依赖它定位原文）。
    num_ctx：Ollama 对带图请求不注入全局上下文窗口（防 OOM），长输出模型需显式给。"""
    import fitz
    import base64
    options = {"temperature": 0.1, "num_predict": num_predict}
    if num_ctx:
        options["num_ctx"] = num_ctx
    doc = fitz.open(path)
    all_text = []
    try:
        for page_num in range(min(len(doc), 30)):  # 最多 30 页
            page = doc[page_num]
            pix = page.get_pixmap(dpi=200)
            img_data = pix.tobytes("png")
            b64 = base64.b64encode(img_data).decode("ascii")
            try:
                r = client.chat(
                    messages=[{
                        "role": "user",
                        "content": prompt,
                        "images": [b64],
                    }],
                    model=model,
                    options=options,
                    think=False,
                )
                if r and r.strip() != "无":
                    all_text.append(f"[第{page_num + 1}页]\n{_otsl_to_text(r.strip())}")
            except Exception:
                continue
        return "\n\n".join(all_text).strip() or None
    finally:
        doc.close()


def _otsl_to_text(text):
    """OTSL 表格标记 → 制表符分隔的行文本（供 RAG 检索与引用展示）。
    fcel=新单元格，ecel/lcel/ucel/xcel=空/延续单元格（各自成格），nl=换行；
    无标记或不含表格时原样返回。"""
    import re
    if "<fcel>" not in text and "<ecel>" not in text:
        return text
    rows, prose = [], []
    for seg in re.split(r"<nl>", text):
        cells, loose = [], []
        for tok in re.split(r"(<fcel>|<ecel>|<lcel>|<ucel>|<xcel>)", seg):
            if tok in ("<fcel>", "<ecel>", "<lcel>", "<ucel>", "<xcel>"):
                cells.append("")
            elif cells:
                cells[-1] += tok
            elif tok.strip():
                loose.append(tok.strip())
        if cells:
            if loose:
                prose.append(" ".join(loose))
            rows.append("\t".join(c.strip() for c in cells))
        elif loose:
            prose.append(" ".join(loose))
    return "\n".join(prose + rows)


def _docx_iter_blocks(doc):
    """按 Word 文档原始流顺序迭代段落和表格（兼容 python-docx 底层 body）。"""
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    body = doc.element.body
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            yield "p", Paragraph(child, doc)
        elif tag == "tbl":
            yield "t", Table(child, doc)


def _parse_docx(path):
    import docx
    doc = docx.Document(path)
    parts = []
    for kind, item in _docx_iter_blocks(doc):
        if kind == "p":
            t = item.text.strip()
            if not t:
                continue
            # 标题样式输出为 md 风格标题行，chunker 据此按章节切块
            style = getattr(item.style, "name", "") or ""
            if style.startswith(("Heading", "标题")):
                parts.append("# " + t)
            else:
                parts.append(t)
        else:
            for row in item.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
    return "\n".join(parts).strip() or None


def _parse_pptx(path):
    from pptx import Presentation
    prs = Presentation(path)
    parts = []
    for i, slide in enumerate(prs.slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                t = shape.text_frame.text.strip()
                if t:
                    texts.append(t)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        texts.append(" | ".join(cells))
        if texts:
            parts.append(f"[第{i}页]\n" + "\n".join(texts))
    return "\n\n".join(parts).strip() or None


def _parse_xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        lines = []
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None and str(c).strip()]
            if cells:
                lines.append(" | ".join(cells))
            if len(lines) >= 500:  # 超大表截断
                break
        if lines:
            parts.append(f"[工作表 {ws.title}]\n" + "\n".join(lines))
    wb.close()
    return "\n".join(parts).strip() or None


def _parse_csv(path):
    return _parse_text(path)


def _parse_text(path):
    text = _read_decoded(path, limit=2_000_000)  # 单文件最多读 2MB 文本，自动识别 UTF-8/UTF-16/GB18030
    return text.strip() or None


# ---------- Obsidian 元数据（Frontmatter / 标签 / [[双链]]）与文档大纲 ----------

def _parse_frontmatter(text):
    """纯标准库轻量解析 Markdown 顶部 YAML Frontmatter。
    返回 (meta_dict, body_without_frontmatter)。"""
    import re as _re
    if not text or not text.startswith("---"):
        return {}, text or ""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = -1
    for i in range(1, min(len(lines), 80)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end < 0:
        return {}, text
    meta = {}
    cur_list_key = None
    for ln in lines[1:end]:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- ") and cur_list_key:
            item = s[2:].strip().strip("\"'")
            if item:
                meta.setdefault(cur_list_key, []).append(item)
            continue
        cur_list_key = None
        m = _re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", s)
        if not m:
            continue
        k = m.group(1).lower()
        v = m.group(2).strip()
        if not v:
            meta[k] = []
            cur_list_key = k
        elif v.startswith("[") and v.endswith("]"):
            items = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
            meta[k] = items
        else:
            meta[k] = v.strip("\"'")
    body = "\n".join(lines[end + 1:])
    return meta, body


def extract_md_meta(text_or_path):
    """提取 Markdown 文档的 YAML Frontmatter、正文 #标签、[[wikilink]] 与相对 .md 链接。
    返回 {"title": str, "tags": [str], "aliases": [str], "links": [{"target", "alias", "kind"}]}。"""
    import re as _re
    if not text_or_path:
        return {"title": "", "tags": [], "aliases": [], "links": []}
    if "\n" not in text_or_path and len(text_or_path) < 512 and os.path.isfile(text_or_path):
        raw = _read_decoded(text_or_path)
    else:
        raw = text_or_path
    fm, body = _parse_frontmatter(raw)
    title = fm.get("title", "") if isinstance(fm.get("title"), str) else ""
    tags, seen_tags = [], set()

    def _add_tag(t):
        t = str(t or "").strip().lstrip("#").strip()
        if t and len(t) <= 40 and not t.isdigit() and t not in seen_tags:
            seen_tags.add(t)
            tags.append(t)

    fm_tags = fm.get("tags") or fm.get("tag")
    if isinstance(fm_tags, list):
        for t in fm_tags:
            _add_tag(t)
    elif isinstance(fm_tags, str):
        for t in _re.split(r"[,，\s]+", fm_tags):
            _add_tag(t)

    aliases = []
    fm_aliases = fm.get("aliases") or fm.get("alias")
    if isinstance(fm_aliases, list):
        aliases = [str(a).strip() for a in fm_aliases if str(a).strip()]
    elif isinstance(fm_aliases, str) and fm_aliases.strip():
        aliases = [a.strip() for a in fm_aliases.split(",") if a.strip()]

    # 剥去代码块后再扫正文标签和双链，避免代码注释里的 # 误入标签
    clean_body = _re.sub(r"```[\s\S]*?```", "", body)
    clean_body = _re.sub(r"`[^`\n]+`", "", clean_body)
    for m in _re.finditer(r"(?:^|[\s，。（(])#([\w\u4e00-\u9fa5/-]{1,32})", clean_body, _re.M):
        _add_tag(m.group(1))

    links, seen_links = [], set()
    for m in _re.finditer(r"(!?)\[\[([^\]\n]+)\]\]", clean_body):
        is_embed = bool(m.group(1))
        inner = m.group(2).strip()
        target, _, alias = inner.partition("|")
        target = target.split("#", 1)[0].strip()
        if target and (target, "wikilink") not in seen_links:
            seen_links.add((target, "wikilink"))
            links.append({"target": target, "alias": alias.strip(),
                          "kind": "embed" if is_embed else "wikilink"})
    for m in _re.finditer(r"\[([^\]]+)\]\(([^)\s]+)\)", clean_body):
        href = m.group(2).strip()
        if href.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target = href.split("#", 1)[0].strip()
        if target and (target, "mdlink") not in seen_links:
            seen_links.add((target, "mdlink"))
            links.append({"target": target, "alias": m.group(1).strip(), "kind": "mdlink"})

    return {"title": title, "tags": tags, "aliases": aliases, "links": links}


def extract_outline(path, parsed_text=None):
    """提取文档大纲目录：[{level, title, locator, line}]。
    支持 Markdown # 标题、Word 标题、PDF/PPT [第N页]、Excel [工作表 X]。"""
    import re as _re
    text = parsed_text if parsed_text is not None else (parse_file(path) or "")
    if not text:
        return []
    outline = []
    cur_loc = ""
    for idx, ln in enumerate(text.splitlines(), 1):
        s = ln.strip()
        if not s:
            continue
        mp = _re.match(r"^\[第(\d+)页\]$", s)
        if mp:
            cur_loc = f"第{mp.group(1)}页"
            outline.append({"level": 1, "title": f"第 {mp.group(1)} 页",
                            "locator": cur_loc, "line": idx, "page": int(mp.group(1))})
            continue
        ms = _re.match(r"^\[工作表\s+([^\]]+)\]$", s)
        if ms:
            cur_loc = f"工作表 {ms.group(1).strip()}"
            outline.append({"level": 1, "title": ms.group(1).strip(),
                            "locator": cur_loc, "line": idx, "page": 0})
            continue
        mh = _re.match(r"^(#{1,4})\s+(.+)$", s)
        if mh:
            outline.append({"level": len(mh.group(1)), "title": mh.group(2).strip()[:80],
                            "locator": cur_loc, "line": idx, "page": 0})
            if len(outline) >= 120:
                break
    return outline
