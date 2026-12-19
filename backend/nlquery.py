"""本地毫秒级大白话自然语言搜索解析器（零模型、< 1ms）。

职责：
1. 完全兼容既有极客搜索语法（ext: / size: / dm: / path: / cat:）；
2. 将日常中文大白话（时间词、大小词、格式/类别词、目录暗示、口语虚词）解析为
   结构化过滤条件 + 核心内容关键词 + 前端可交互的「理解胶囊」；
3. 提供统一的 matches_filters()，供 global_search 将结构化条件下推至
   文件名 + 正文 FTS + 知识库向量 + 图片 OCR/描述 四路结果融合。
"""
import datetime
import os
import re
import time


_CN_NUM = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _parse_int_cn(s):
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    if s in _CN_NUM:
        return _CN_NUM[s]
    if len(s) == 2 and s[0] == "十" and s[1] in _CN_NUM:
        return 10 + _CN_NUM[s[1]]
    if len(s) == 2 and s[1] == "十" and s[0] in _CN_NUM:
        return _CN_NUM[s[0]] * 10
    return None


def _size_to_bytes(num_str, unit_str):
    mult = {
        "": 1, "b": 1,
        "k": 1 << 10, "kb": 1 << 10,
        "m": 1 << 20, "mb": 1 << 20,
        "g": 1 << 30, "gb": 1 << 30,
        "t": 1 << 40, "tb": 1 << 40,
    }.get((unit_str or "").lower(), 1)
    return int(float(num_str) * mult)


def _day_start_ts(dt):
    return time.mktime((dt.year, dt.month, dt.day, 0, 0, 0, 0, 0, -1))


def _resolve_time_range(kind, now_ts, n=None):
    """返回 (mtime_from, mtime_to, label)，区间左闭右开。"""
    dt = datetime.datetime.fromtimestamp(now_ts)
    today = datetime.date(dt.year, dt.month, dt.day)

    if kind == "today":
        t0 = _day_start_ts(today)
        return t0, t0 + 86400, "今天"
    if kind == "yesterday":
        t1 = _day_start_ts(today)
        return t1 - 86400, t1, "昨天"
    if kind == "day_before_yesterday":
        t2 = _day_start_ts(today) - 86400
        return t2 - 86400, t2, "前天"
    if kind == "this_week":
        mon = today - datetime.timedelta(days=today.weekday())
        t0 = _day_start_ts(mon)
        return t0, t0 + 7 * 86400, "本周"
    if kind == "last_week":
        this_mon = today - datetime.timedelta(days=today.weekday())
        last_mon = this_mon - datetime.timedelta(days=7)
        return _day_start_ts(last_mon), _day_start_ts(this_mon), "上周"
    if kind == "this_month":
        first = datetime.date(today.year, today.month, 1)
        if today.month == 12:
            nxt = datetime.date(today.year + 1, 1, 1)
        else:
            nxt = datetime.date(today.year, today.month + 1, 1)
        return _day_start_ts(first), _day_start_ts(nxt), "本月"
    if kind == "last_month":
        first_this = datetime.date(today.year, today.month, 1)
        if today.month == 1:
            first_last = datetime.date(today.year - 1, 12, 1)
        else:
            first_last = datetime.date(today.year, today.month - 1, 1)
        return _day_start_ts(first_last), _day_start_ts(first_this), "上个月"
    if kind == "this_year":
        return (_day_start_ts(datetime.date(today.year, 1, 1)),
                _day_start_ts(datetime.date(today.year + 1, 1, 1)), "今年")
    if kind == "last_year":
        return (_day_start_ts(datetime.date(today.year - 1, 1, 1)),
                _day_start_ts(datetime.date(today.year, 1, 1)), "去年")
    if kind == "recent_days" and n:
        return now_ts - n * 86400, None, f"近{n}天"
    if kind == "recent_weeks" and n:
        return now_ts - n * 7 * 86400, None, f"近{n}周"
    if kind == "recent_months" and n:
        return now_ts - n * 30 * 86400, None, f"近{n}个月"
    return None, None, ""


# 固定时间词（长词在前）
_TIME_PATTERNS = (
    (re.compile(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*个?月"), "recent_months"),
    (re.compile(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*(?:周|星期|礼拜)"), "recent_weeks"),
    (re.compile(r"(?:最近|近|过去)\s*([0-9一二两三四五六七八九十]+)\s*天"), "recent_days"),
    (re.compile(r"([0-9一二两三四五六七八九十]+)\s*天(?:内|以内)"), "recent_days"),
    (re.compile(r"前天"), "day_before_yesterday"),
    (re.compile(r"昨天|昨日"), "yesterday"),
    (re.compile(r"今天|今日"), "today"),
    (re.compile(r"上个?(?:周|星期|礼拜)"), "last_week"),
    (re.compile(r"(?:本|这)个?(?:周|星期|礼拜)"), "this_week"),
    (re.compile(r"上个月|上月"), "last_month"),
    (re.compile(r"本月|这个月"), "this_month"),
    (re.compile(r"去年"), "last_year"),
    (re.compile(r"今年"), "this_year"),
)

# 大小词（单位后不能用 \b：Python 正则中汉字属 \w，"100M视频" 间无 \b，改用非 ASCII 字母数字边界）
_SIZE_MIN_PATTERNS = (
    re.compile(r"(?:大于等于|不小于|大于|超过|高于|至少)\s*(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)(?![a-z0-9_])", re.I),
    re.compile(r"(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)\s*(?:以上|及以上)", re.I),
)
_SIZE_MAX_PATTERNS = (
    re.compile(r"(?:小于等于|不超过|小于|低于|至多)\s*(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)(?![a-z0-9_])", re.I),
    re.compile(r"(\d+(?:\.\d+)?)\s*(tb|gb|mb|kb|t|g|m|k|b)\s*(?:以下|及以下|以内)", re.I),
)

# 格式词（映射到扩展名）
_EXT_PATTERNS = (
    (re.compile(r"(?<![a-z0-9_])pdf(?![a-z0-9_])", re.I), ["pdf"], "PDF"),
    (re.compile(r"(?<![a-z0-9_])(?:word|docx)(?![a-z0-9_])", re.I), ["docx", "doc"], "Word"),
    (re.compile(r"(?<![a-z0-9_])(?:excel|xlsx)(?![a-z0-9_])|电子表格|表格", re.I), ["xlsx", "xls", "csv"], "表格"),
    (re.compile(r"(?<![a-z0-9_])(?:pptx?|powerpoint)(?![a-z0-9_])|幻灯片|演示文稿", re.I), ["pptx", "ppt"], "PPT"),
    (re.compile(r"(?<![a-z0-9_])markdown(?![a-z0-9_])", re.I), ["md"], "Markdown"),
    (re.compile(r"压缩包|(?<![a-z0-9_])(?:zip|rar|7z)(?![a-z0-9_])", re.I), ["zip", "rar", "7z", "tar", "gz"], "压缩包"),
    (re.compile(r"安装包", re.I), ["exe", "msi", "msix"], "安装包"),
)

# 类别词
_CAT_PATTERNS = (
    (re.compile(r"照片|相片|图片|截图|截屏"), "图片", "图片"),
    (re.compile(r"拍摄的|拍的"), "图片", "图片"),
    (re.compile(r"视频|录像|影片"), "视频", "视频"),
    (re.compile(r"录音|音频|音乐"), "音频", "音频"),
)

# 目录暗示（必须搭配方位/结构词，避免误伤"新下载的文档"/"需求文档"等普通文件名）
_DIR_PATTERNS = (
    (re.compile(r"桌面(?:上的?|里的?|目录|文件夹)|(?:^|\s)桌面的"), "Desktop", "桌面"),
    (re.compile(r"下载(?:里的?|目录|文件夹)"), "Downloads", "下载"),
    (re.compile(r"文档(?:里的?|目录|文件夹)"), "Documents", "文档"),
    (re.compile(r"图片(?:里的?|目录|文件夹)|相册(?:里的?|目录|文件夹)"), "Pictures", "图片目录"),
)

# 口语虚词（长词优先；仅在命中自然语言条件或明显口语引导词时剥离）
_FILLER_RE = re.compile(
    r"帮我找一下|帮我查一下|帮我搜一下|帮我找|帮我查|帮我搜|找一下|查一下|搜一下"
    r"|那个|这个|那些|这些|带有|含有|包含|关于|拍摄的|拍的|下载的|保存的|里的|中的|上的"
    r"|文件|资料|东西"
)
_LEADING_PARTICLE_RE = re.compile(r"(?:^|\s)(?:带|含|有|的|里|中|上)(?=\S)")
_TRAILING_PARTICLE_RE = re.compile(r"(?:的|里|中|上)(?=\s|$)")


def _fmt_size_label(num_str, unit_str, prefix):
    u = (unit_str or "B").upper()
    if len(u) == 1 and u != "B":
        u += "B"
    return f"{prefix}{num_str}{u}"


def _resolve_dir_hint(known_label):
    """尽量解析为本机真实目录路径，便于兼容 OneDrive 重定向或非英文路径；失败回退英文目录名。"""
    try:
        from backend import fileindex
        for p, lbl in fileindex.default_roots():
            if lbl.lower() == known_label.lower():
                return p
    except Exception:
        pass
    return known_label


def parse_natural_query(query, now=None, disabled_chips=None):
    """解析自然语言 + 极客语法搜索词，返回结构化条件与前端理解胶囊。"""
    disabled = set(disabled_chips or ())
    raw = query or ""
    filters = {
        "exts": None,
        "min_size": None,
        "max_size": None,
        "mtime_from": None,
        "mtime_to": None,
        "days": None,
        "path_sub": None,
        "category": None,
    }
    chips = []
    if not raw.strip():
        return {"raw": raw, "text": "", "filters": filters, "chips": chips, "natural_hit": False}

    now_ts = float(now) if now is not None else time.time()
    rest = raw
    natural_hit = False

    # 1. 先解析既有极客语法（ext:/size:/dm:/path:/cat:），100% 向后兼容
    for m_tok in re.finditer(r'(\w+):(?:"([^"]+)"|([^\s]+))', raw):
        full_tok = m_tok.group(0)
        k = m_tok.group(1).lower()
        val = m_tok.group(2) if m_tok.group(2) is not None else m_tok.group(3)
        if k == "ext":
            exts = [e.lower().lstrip(".") for e in val.split(",") if e]
            if exts and "ext" not in disabled:
                filters["exts"] = exts
                chips.append({"key": "ext", "type": "ext",
                              "label": f"格式: {','.join(e.upper() for e in exts)}",
                              "value": ",".join(exts)})
            rest = rest.replace(full_tok, " ", 1)
        elif k == "size":
            m = re.match(r'^([<>>=]+)\s*([\d.]+)\s*([kmgt]?b?)$', val.lower())
            if m:
                op, num, unit = m.groups()
                sz = _size_to_bytes(num, unit)
                if "<" in op:
                    if "max_size" not in disabled:
                        filters["max_size"] = sz
                        chips.append({"key": "max_size", "type": "size",
                                      "label": f"大小: {_fmt_size_label(num, unit, '<')}",
                                      "value": sz})
                else:
                    if "min_size" not in disabled:
                        filters["min_size"] = sz
                        chips.append({"key": "min_size", "type": "size",
                                      "label": f"大小: {_fmt_size_label(num, unit, '>')}",
                                      "value": sz})
                rest = rest.replace(full_tok, " ", 1)
        elif k == "dm":
            days_map = {"today": 1, "今天": 1, "yesterday": 2, "昨天": 2,
                        "week": 7, "本周": 7, "month": 30, "本月": 30, "year": 365}
            days = days_map.get(val.lower())
            if days:
                if "time" not in disabled:
                    filters["days"] = days
                    chips.append({"key": "time", "type": "time",
                                  "label": f"时间: 近{days}天", "value": val})
                rest = rest.replace(full_tok, " ", 1)
        elif k == "path":
            if "path" not in disabled:
                filters["path_sub"] = val
                chips.append({"key": "path", "type": "path",
                              "label": f"目录: {val}", "value": val})
            rest = rest.replace(full_tok, " ", 1)
        elif k in ("cat", "category"):
            if "cat" not in disabled:
                filters["category"] = val
                chips.append({"key": "cat", "type": "cat",
                              "label": f"类别: {val}", "value": val})
            rest = rest.replace(full_tok, " ", 1)

    # 2. 自然语言时间词
    if filters["mtime_from"] is None and filters["days"] is None:
        for pat, kind in _TIME_PATTERNS:
            m = pat.search(rest)
            if m:
                n = _parse_int_cn(m.group(1)) if m.lastindex else None
                t_from, t_to, lbl = _resolve_time_range(kind, now_ts, n=n)
                if t_from is not None:
                    natural_hit = True
                    if "time" not in disabled:
                        filters["mtime_from"] = t_from
                        filters["mtime_to"] = t_to
                        chips.append({"key": "time", "type": "time",
                                      "label": f"时间: {lbl}", "value": lbl})
                    rest = rest[:m.start()] + " " + rest[m.end():]
                    break

    # 3. 自然语言大小词
    if filters["min_size"] is None:
        for pat in _SIZE_MIN_PATTERNS:
            m = pat.search(rest)
            if m:
                num, unit = m.group(1), m.group(2)
                sz = _size_to_bytes(num, unit)
                natural_hit = True
                if "min_size" not in disabled:
                    filters["min_size"] = sz
                    chips.append({"key": "min_size", "type": "size",
                                  "label": f"大小: {_fmt_size_label(num, unit, '>')}",
                                  "value": sz})
                rest = rest[:m.start()] + " " + rest[m.end():]
                break

    if filters["max_size"] is None:
        for pat in _SIZE_MAX_PATTERNS:
            m = pat.search(rest)
            if m:
                num, unit = m.group(1), m.group(2)
                sz = _size_to_bytes(num, unit)
                natural_hit = True
                if "max_size" not in disabled:
                    filters["max_size"] = sz
                    chips.append({"key": "max_size", "type": "size",
                                  "label": f"大小: {_fmt_size_label(num, unit, '<')}",
                                  "value": sz})
                rest = rest[:m.start()] + " " + rest[m.end():]
                break

    # 4. 自然语言格式词（PDF / Word / Excel / 表格 / PPT / 压缩包 等）
    if filters["exts"] is None:
        for pat, exts, lbl in _EXT_PATTERNS:
            m = pat.search(rest)
            if m:
                natural_hit = True
                if "ext" not in disabled:
                    filters["exts"] = list(exts)
                    chips.append({"key": "ext", "type": "ext",
                                  "label": f"格式: {lbl}", "value": ",".join(exts)})
                rest = rest[:m.start()] + " " + rest[m.end():]
                break

    # 5. 自然语言类别词（图片/照片/视频/音频）
    if filters["category"] is None and filters["exts"] is None:
        for pat, cat, lbl in _CAT_PATTERNS:
            m = pat.search(rest)
            if m:
                natural_hit = True
                if "cat" not in disabled:
                    filters["category"] = cat
                    chips.append({"key": "cat", "type": "cat",
                                  "label": f"类别: {lbl}", "value": cat})
                rest = rest[:m.start()] + " " + rest[m.end():]
                break

    # 6. 目录暗示（桌面 / 下载 / 文档 / 图片目录）
    if filters["path_sub"] is None:
        for pat, known_lbl, cn_lbl in _DIR_PATTERNS:
            m = pat.search(rest)
            if m:
                natural_hit = True
                if "path" not in disabled:
                    filters["path_sub"] = _resolve_dir_hint(known_lbl)
                    chips.append({"key": "path", "type": "path",
                                  "label": f"目录: {cn_lbl}", "value": cn_lbl})
                rest = rest[:m.start()] + " " + rest[m.end():]
                break

    # 7. 口语虚词剥离（仅在已命中自然语言条件或含明确口语引导词时执行，避免误伤普通文件名）
    has_oral_cue = bool(re.search(r"帮我|那个|找一下|查一下|搜一下|拍的|带有|含有", raw))
    if natural_hit or has_oral_cue:
        cleaned = _FILLER_RE.sub(" ", rest)
        # 清理常见口语衔接字（“带预算表”→“预算表”、“含合同的”→“合同”）
        cleaned = _LEADING_PARTICLE_RE.sub(" ", cleaned)
        cleaned = _TRAILING_PARTICLE_RE.sub(" ", cleaned)
        # 标点归一为空格
        cleaned = re.sub(r"[，。、？！,?!]+", " ", cleaned)
        clean_text = " ".join(cleaned.split())
    else:
        clean_text = " ".join(rest.split())

    return {
        "raw": raw,
        "text": clean_text,
        "filters": filters,
        "chips": chips,
        "natural_hit": natural_hit,
    }


def has_active_filters(filters):
    """是否包含任何结构化过滤条件（用于判断四路结果是否需要下推过滤）。"""
    if not filters:
        return False
    return any(
        filters.get(k) is not None
        for k in ("exts", "min_size", "max_size", "mtime_from", "mtime_to",
                  "days", "path_sub", "category")
    )


def matches_filters(meta, filters, now=None):
    """判断单个文件元数据 dict 是否满足解析出的结构化条件。
    meta 支持字段：path, ext, category, size, mtime, photo_time。"""
    if not filters:
        return True
    path = meta.get("path") or ""
    ext = (meta.get("ext") or os.path.splitext(path)[1].lstrip(".")).lower()

    if filters.get("exts"):
        if ext not in filters["exts"]:
            return False
    if filters.get("category"):
        if (meta.get("category") or "") != filters["category"]:
            return False
    size = meta.get("size")
    if size is not None:
        if filters.get("min_size") is not None and size < filters["min_size"]:
            return False
        if filters.get("max_size") is not None and size > filters["max_size"]:
            return False
    if filters.get("path_sub"):
        if filters["path_sub"].lower() not in path.lower():
            return False

    mtime_from = filters.get("mtime_from")
    mtime_to = filters.get("mtime_to")
    if filters.get("days") and mtime_from is None:
        now_ts = float(now) if now is not None else time.time()
        mtime_from = now_ts - filters["days"] * 86400
    if mtime_from is not None or mtime_to is not None:
        pt = float(meta.get("photo_time") or 0)
        mt = float(meta.get("mtime") or 0)
        eff_t = pt if pt > 0 else mt
        if eff_t > 0:
            if mtime_from is not None and eff_t < mtime_from:
                return False
            if mtime_to is not None and eff_t >= mtime_to:
                return False
    return True
