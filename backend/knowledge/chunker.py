"""文本切块：按段落聚合，约 800 字符一块，相邻块重叠 120 字符。

Markdown 标题行（# 开头）与幻灯片页标记（[第N页]）是硬边界；每块首行前置
「文件名 · 所在标题」，块向量因此携带文档与章节上下文——跨块指代、
检索排序都受益（成熟 RAG 的标准做法，无额外成本）。title 传文件名即可。"""


def chunk_text(text, target=800, overlap=120, title=""):
    """返回文本块列表。中文场景按字符切分即可保持语义完整。"""
    text = text.strip()
    if not text:
        return []
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    raw = []      # (内容, 所在标题)；内容不含前缀，最后统一加
    buf = ""
    loc = ""      # 页码或工作表标记（[第N页] / [工作表 X]）
    sec = ""      # 章节标题（# 标题）
    sheet_hdr = ""  # 当前 Excel 工作表的首行表头（续接块自动前置，防后续块只剩裸数字）
    sheet_chunks = 0

    def cur_heading():
        if loc and sec:
            return f"{loc} {sec}"
        return loc or sec

    def flush():
        nonlocal buf, sheet_chunks
        if buf:
            content = buf
            if loc.startswith("[工作表 ") and sheet_hdr and sheet_chunks > 0:
                if not content.startswith("表头：") and not content.startswith(sheet_hdr):
                    content = f"表头：{sheet_hdr}\n{content}"
            raw.append((content, cur_heading()))
            if loc.startswith("[工作表 "):
                sheet_chunks += 1
            buf = ""

    for p in paras:
        if p.startswith("[第") or p.startswith("[工作表 "):
            flush()
            loc = p.strip()
            sec = ""
            sheet_hdr = ""
            sheet_chunks = 0
            continue
        if p.startswith("#"):
            flush()
            sec = p.lstrip("#").strip()
            continue
        if loc.startswith("[工作表 ") and not sheet_hdr and " | " in p:
            sheet_hdr = p[:300]
        # 超长段落硬切
        while len(p) > target * 2:
            if buf:
                flush()
            raw.append((p[:target * 2], cur_heading()))
            if loc.startswith("[工作表 "):
                sheet_chunks += 1
            p = p[target * 2:]
        if len(buf) + len(p) + 1 <= target:
            buf = (buf + "\n" + p) if buf else p
        else:
            flush()
            # 携带上一块尾部作为重叠上下文
            buf = (raw[-1][0][-overlap:] + "\n" + p) if raw and overlap else p
            if len(buf) > target * 2:
                raw.append((buf[:target * 2], cur_heading()))
                if loc.startswith("[工作表 "):
                    sheet_chunks += 1
                buf = buf[target * 2:]
    flush()

    out = []
    for content, h in raw:
        head = f"{title} · {h}" if h else title
        out.append((head + "\n" + content) if head else content)
    return out
