# -*- coding: utf-8 -*-
"""FileButler 个人长期记忆适配层（基于只读上游镜像 backend.shihai）。

架构原则：
1. 底层存储物理隔离在 `<APP_DIR>/shihai/`（由 ShihaiHub(flat_default=True) 托管），
   与文档知识库 `filebutler.db` 分库，避免并发写阻塞。
2. `backend/shihai/` 保持零魔改，所有 FileButler 场景定制全部收拢在本模块：
   - 定制 FILEBUTLER_SHADOW_PROMPT（聚焦输出偏好/整理习惯/项目背景/长期关注，
     排除文档正文与单次找文件指令）；
   - 问答后不触发原版语音闲聊正则：仅显式“记住：...”指令直写主库，普通问答
     走定制影子抽取 + adjudicate() 入待审队列；
   - 低频桌面工具衰减策略：偏好/规则/显式记住默认 hard 或 pinned，初始 hl_scale=2.0；
   - 裁剪夜班/节律/情绪/拟人话术，提供克制专业的中英双语注入卡格式；
   - 支持按 topic 前缀筛选 `get_card(cue=..., topic_prefixes=...)`，供 AI 整理/重命名复用。
3. 无模型可用：未配置或不可用 Embedding 时自动降级为纯关键词（FTS5 + LIKE）召回。
"""
import hashlib
import os
import re
import threading
import time

from backend import db
from backend import llm
from backend.shihai import (
    Embedder,
    FLOOR,
    HL_CAP,
    LLMClient,
    RealtimeShadowTrigger,
    ShihaiConfig,
    ShihaiHub,
    detail_score,
    parse_candidates,
    strength,
)

# ---------- FileButler 专属常量 ----------

SETTING_ENABLED = "user_memory_enabled"
BOT_NAMES = ("FileButler", "文件管家", "你", "助手")
DEFAULT_HL_SCALE = HL_CAP  # 2.0：低频桌面工具，短期项目上下文半衰期翻倍

FILEBUTLER_SHADOW_PROMPT = (
    "你是本地文件管家 FileButler 的个人记忆抽取器。下面是用户与知识库助手的对话。"
    "只提取关于【用户本人】的长期偏好与工作背景，严格聚焦以下 4 类 topic：\n"
    "1. pref:output — 问答排版、语言、风格偏好（如：对比文档优先用表格、用英文回答、回答简洁分点）\n"
    "2. pref:organize — 文件归档、分类目录、重命名习惯（如：发票按年份归档、文件名加日期前缀）\n"
    "3. work:project — 用户的长期项目名称、岗位职责、常用术语背景\n"
    "4. work:focus — 用户长期关注的合同条款、业务指标或风险点\n\n"
    "严格排除以下内容（绝不提取）：\n"
    "- 文档正文里的事实、数据、条款内容（这些属于文档知识库，不属于用户个人记忆）\n"
    "- 单次找文件/搜索指令、一次性问句、寒暄、关于记忆系统本身的讨论\n\n"
    '输出 JSON 数组，每项 {"text":"一句话事实","kind":"hard|general|temp",'
    '"topic":"pref:output:<子主题>|pref:organize:<子主题>|work:project:<子主题>|work:focus:<子主题>"}，没有就输出 []。\n'
    "规则：长期输出偏好和整理习惯用 hard；项目与关注点用 general；临时阶段背景用 temp；"
    "topic 尽量带具体子主题（如 pref:output:表格、pref:organize:发票），不同事项不要共用同一个 topic。\n"
    "只输出 JSON，不要解释。\n\n对话：\n"
)

_CATEGORY_TOPICS = frozenset({
    "pref:output", "pref:organize", "work:project", "work:focus",
})


def _normalize_topic(topic, text):
    """将 4 类粗粒度分类前缀展开为唯一槽位键（如 pref:output:a1b2c3d4），
    避免同分类新增多条偏好/项目记忆时触发 shihai 同 topic 自动 supersede 误覆盖。
    已有细粒度子键（如 pref:output:language）保持原样，仍支持显式同槽冲突替换。"""
    tp = (topic or "").strip()
    if not tp:
        return None
    if tp in _CATEGORY_TOPICS:
        norm = re.sub(r"\s+", "", (text or "").strip().rstrip("。，！").lower())
        if norm:
            digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:8]
            return f"{tp}:{digest}"
    return tp

# 显式“记住”指令匹配（仅匹配句首显式表达，避免误伤文档引用/普通提问）
_EXPLICIT_REMEMBER_CN = re.compile(
    r"^\s*(?:请|帮我)?记住[：:，,\s]+(.+?)\s*$"
)
_EXPLICIT_REMEMBER_EN = re.compile(
    r"^\s*(?:please\s+)?remember(?:\s+that)?[：:,\s]+(.+?)\s*$",
    re.IGNORECASE,
)

_ORGANIZE_KW = ("归档", "分类", "重命名", "命名", "目录", "文件夹", "整理",
                "rename", "organize", "folder", "naming")
_OUTPUT_KW = ("表格", "列表", "英文", "中文", "简洁", "详细", "格式", "排版",
              "语气", "分点", "markdown", "table", "bullet", "concise", "english")
_PROJECT_KW = ("项目", "负责", "术语", "产品", "团队", "客户", "project", "role")


def _infer_topic(text):
    low = (text or "").lower()
    if any(k in low for k in _ORGANIZE_KW):
        return "pref:organize"
    if any(k in low for k in _OUTPUT_KW):
        return "pref:output"
    if any(k in low for k in _PROJECT_KW):
        return "work:project"
    return "work:focus"


def _configured_embed_model_name():
    """返回当前配置的 Embedding 模型标识（用于检测切换并清空旧向量）。"""
    try:
        es = llm.embed_source()
        using_ollama = (es == "ollama") or (es == "follow" and llm.mode() == "ollama")
        if using_ollama:
            client = llm.get_embed_client()
            m = client.embed_model() or "bge-m3"
            return f"ollama:{m}"
        base = llm.api_base()
        m = llm.api_embed_model()
        if base and m:
            return f"api:{base}:{m}"
    except Exception:
        pass
    return "null"


class _FileButlerEmbedder(Embedder):
    """动态桥接 FileButler backend.llm 的向量器，无模型时平滑降级为 NullEmbedder 语义。"""

    @property
    def model_name(self):
        return _configured_embed_model_name()

    def __call__(self, texts, timeout=20):
        if not texts:
            return []
        if not llm.embed_available():
            raise OSError("语义通道已禁用 (FileButler embedder unavailable)")
        client = llm.get_embed_client()
        return client.embed(list(texts))


class _FileButlerLLM(LLMClient):
    """动态桥接 FileButler backend.llm 的对话模型适配器。"""

    def __call__(self, prompt, json_mode=False, system="", messages=None,
                 timeout=90):
        if not llm.chat_available():
            return ""
        if messages is not None:
            msgs = list(messages)
        else:
            msgs = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        client = llm.get_chat_client()
        return client.chat(
            msgs,
            options={"temperature": 0.1, "num_predict": 600},
            think=False,
        )


# ---------- 单例与生命周期管理 ----------

_hub_lock = threading.Lock()
_hub = None
_hub_root = None

_shadow_buf_lock = threading.Lock()
_shadow_turns = []  # [(q, ans)]
_shadow_trigger = RealtimeShadowTrigger(min_turns=3, min_interval_sec=300)


def is_enabled():
    """总开关：默认开启（'1'），设置为 '0' 时不读取也不记录。"""
    try:
        val = db.get_setting(SETTING_ENABLED, "1")
        return str(val).strip() != "0"
    except Exception:
        return True


def set_enabled(enabled):
    """设置个人长期记忆总开关。"""
    db.set_setting(SETTING_ENABLED, "1" if enabled else "0")
    return {"ok": True, "enabled": is_enabled()}


def shihai_dir():
    """当前数据目录下的个人记忆独立目录 `<APP_DIR>/shihai`。"""
    return os.path.join(db.APP_DIR, "shihai")


def _make_config(ns, data_dir):
    return ShihaiConfig(
        data_dir=data_dir,
        embedder=_FileButlerEmbedder(),
        bot_names=BOT_NAMES,
        id_prefix="fbm",
        report_prefix="FileButler记忆",
    )


def get_memory():
    """获取当前数据目录对应的 ShihaiMemory 单例（通过 ShihaiHub 托管）。"""
    global _hub, _hub_root
    target_root = os.path.abspath(shihai_dir())
    with _hub_lock:
        if _hub is not None and _hub_root == target_root:
            return _hub.get()
        _hub = ShihaiHub(
            target_root,
            flat_default=True,
            config_factory=_make_config,
        )
        _hub_root = target_root
        mem = _hub.get()
        # 低频桌面工具：首次建库时把默认 hl_scale 调高到 HL_CAP（2.0）
        try:
            if mem.meta_get("hl_scale") is None:
                mem.meta_set("hl_scale", str(DEFAULT_HL_SCALE))
        except Exception:
            pass
        return mem


def reset_memory():
    """重置内存单例（数据目录切换后调用，确保重新指向新 `<APP_DIR>/shihai`）。"""
    global _hub, _hub_root, _shadow_trigger
    with _hub_lock:
        _hub = None
        _hub_root = None
    with _shadow_buf_lock:
        _shadow_turns.clear()
        _shadow_trigger = RealtimeShadowTrigger(min_turns=3, min_interval_sec=300)


def on_model_changed():
    """设置页切换 LLM / Embedding 模型后触发：若向量模型变化，清空旧 fact_vecs。"""
    try:
        mem = get_memory()
        mem.init()
        return {"ok": True, "vec_model": mem._embed_model_key}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- 注入卡与场景筛选 ----------

def format_memory_section(card_text, is_en=False):
    """格式化为克制专业的中英双语注入分段（不含拟人话术）。"""
    text = (card_text or "").strip()
    if not text:
        return ""
    if is_en:
        return "[User Long-Term Memory (Cross-Session Preferences & Context)]\n" + text
    return "【用户长期记忆（跨会话偏好与背景）】\n" + text


def get_card(cue="", budget=400, topic_prefixes=None, now=None):
    """按语境与可选 topic 前缀组装个人记忆卡。关闭总开关时返回空串。"""
    if not is_enabled():
        return ""
    try:
        mem = get_memory()
        if not topic_prefixes:
            return mem.card(budget=budget, now=now, cue=cue or "")
        if isinstance(topic_prefixes, str):
            prefixes = (topic_prefixes,)
        else:
            prefixes = tuple(p for p in topic_prefixes if p)
        if not prefixes:
            return mem.card(budget=budget, now=now, cue=cue or "")

        fs = [
            f for f in mem.all_active(now)
            if f["score"] >= FLOOR
            and f.get("topic")
            and any(f["topic"].startswith(p) for p in prefixes)
        ]
        if not fs:
            return ""
        toks = set()
        for run in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]+", cue or ""):
            if len(run) < 2:
                continue
            toks.add(run)
            for i in range(len(run) - 1):
                toks.add(run[i:i + 2])

        def _hit(f):
            return any(
                t in f["text"] or (f["topic"] and t in f["topic"])
                for t in toks
            )

        hard = [f for f in fs if f["kind"] == "hard" or f.get("pinned")]
        rest = sorted(
            (f for f in fs if f["kind"] != "hard" and not f.get("pinned")),
            key=lambda f: (0 if _hit(f) else 1, -f["score"]),
        )
        lines, used = [], 0
        for f in hard + rest:
            s = len(f["text"]) + 1
            if used + s > budget and lines:
                break
            lines.append(f["text"])
            used += s
        return "；".join(lines)
    except Exception:
        return ""


# ---------- 问答后处理（零静默污染） ----------

def extract_explicit_remember(query):
    """识别用户显式“记住：...”/“remember: ...”指令，返回待记正文或 None。"""
    q = (query or "").strip()
    if not q:
        return None
    for pat in (_EXPLICIT_REMEMBER_CN, _EXPLICIT_REMEMBER_EN):
        m = pat.match(q)
        if m:
            body = (m.group(1) or "").strip()
            if body:
                return body
    return None


def _run_shadow_extraction(turns, now=None, llm_fn=None):
    """用定制 FILEBUTLER_SHADOW_PROMPT 抽取候选，经 adjudicate() 落影子队列。"""
    if not turns:
        return 0, 0
    if llm_fn is None:
        if not llm.chat_available():
            return -1, -1
        llm_client = _FileButlerLLM()
        llm_fn = lambda p: llm_client(p, json_mode=True)
    conv = "\n".join(
        f"用户：{q[:300]}\n助手：{(a or '')[:240]}" for q, a in turns
    )
    try:
        raw = llm_fn(FILEBUTLER_SHADOW_PROMPT + conv)
        cands = parse_candidates(raw or "")
        if not cands:
            return 0, 0
        for item in cands:
            item["topic"] = _normalize_topic(item.get("topic"), item.get("text"))
        mem = get_memory()
        mem.adjudicate(cands, llm_fn=llm_fn, now=now)
        return mem.shadow_write(cands, now=now)
    except Exception:
        return -1, -1


def on_qa_turn(query, answer, now=None, force_shadow=False, llm_fn=None):
    """RAG 问答完成后钩子（建议在后台守护线程调用）。

    - 显式“记住：...”/“Remember: ...”指令 → 直写主库（kind='hard'，豁免衰减）；
    - 普通问答 → 默认不再静默缓冲或触发后台影子抽取，避免制造待审噪声；
      仅在显式传入 force_shadow=True 时按需执行一次定制影子抽取。
    """
    if not is_enabled():
        return {"ok": False, "skipped": "disabled"}
    now = now if now is not None else time.time()
    mem = get_memory()

    explicit = extract_explicit_remember(query)
    if explicit:
        topic = _normalize_topic(_infer_topic(explicit), explicit)
        ok, reason, replaced = mem.add(
            explicit,
            kind="hard",
            topic=topic,
            source="console",
            now=now,
        )
        return {
            "ok": ok,
            "mode": "explicit",
            "text": explicit,
            "topic": topic,
            "reason": reason,
            "replaced": replaced,
        }

    # 普通问答默认不再静默攒轮次/后台跑影子抽取
    if not force_shadow:
        return {"ok": True, "mode": "ignored"}

    acc, rej = _run_shadow_extraction([(query or "", answer or "")], now=now, llm_fn=llm_fn)
    return {"ok": True, "mode": "shadow", "accepted": acc, "rejected": rej}


# ---------- 透明可控管理接口（供 api.py / 前端使用） ----------

def list_facts(state="active", query="", topic_prefix="", now=None):
    """列出个人记忆（支持 active / forgotten / all，以及关键词与 topic 前缀过滤）。"""
    now = now if now is not None else time.time()
    mem = get_memory()
    with mem._lock:
        c = mem._open()
        try:
            scale = mem._hl_scale(c)
            if state == "all":
                rows = c.execute(
                    "SELECT fid,text,topic,kind,state,imp,mentions,"
                    "first_ts,last_ts,source,due,detail,pinned,quote "
                    "FROM facts ORDER BY pinned DESC, last_ts DESC"
                ).fetchall()
            elif state in ("forgotten", "tombstoned"):
                rows = c.execute(
                    "SELECT fid,text,topic,kind,state,imp,mentions,"
                    "first_ts,last_ts,source,due,detail,pinned,quote "
                    "FROM facts WHERE state='tombstoned' ORDER BY last_ts DESC"
                ).fetchall()
            else:
                st = state or "active"
                rows = c.execute(
                    "SELECT fid,text,topic,kind,state,imp,mentions,"
                    "first_ts,last_ts,source,due,detail,pinned,quote "
                    "FROM facts WHERE state=? ORDER BY pinned DESC, last_ts DESC",
                    (st,),
                ).fetchall()
        finally:
            c.close()

    q_low = (query or "").strip().lower()
    pref = (topic_prefix or "").strip()
    out = []
    for r in rows:
        f = {
            "fid": r[0], "text": r[1], "topic": r[2] or "", "kind": r[3],
            "state": r[4], "imp": r[5], "mentions": r[6], "first_ts": r[7],
            "last_ts": r[8], "source": r[9], "due": r[10], "detail": r[11],
            "pinned": bool(r[12]), "quote": r[13] or "",
        }
        f["score"] = round(strength(f, now, scale), 3)
        f["dscore"] = round(detail_score(f, now), 3)
        if pref and not f["topic"].startswith(pref):
            continue
        if q_low and q_low not in f["text"].lower() and q_low not in f["topic"].lower():
            continue
        out.append(f)
    return out


def add_fact(text, kind="hard", topic=None, pinned=False, force=False, now=None):
    """手动新增一条个人记忆（默认 hard，偏好/规则自动免衰减）。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "记忆内容不能为空"}
    kind = kind if kind in ("hard", "general", "temp") else "hard"
    topic = _normalize_topic(topic, text)
    # 偏好或规则类默认豁免衰减
    if topic and topic.startswith(("pref:", "rule:")) and kind == "general":
        pinned = True
    mem = get_memory()
    ok, reason, replaced = mem.add(
        text, kind=kind, topic=topic, source="console", force=bool(force), now=now
    )
    if not ok:
        return {"ok": False, "error": reason or "写入被拦截", "reason": reason}
    norm_text = text.rstrip("。，！")
    fid = ""
    for f in mem.all_active(now):
        if f["text"] == norm_text:
            fid = f["fid"]
            break
    if pinned and fid:
        mem.pin(fid, True, now=now)
    return {"ok": True, "fid": fid, "replaced": replaced}


def edit_fact(fid, new_text, now=None):
    """原地修改一条个人记忆的文本。"""
    new_text = (new_text or "").strip()
    if not fid or not new_text:
        return {"ok": False, "error": "参数不能为空"}
    mem = get_memory()
    ok = bool(mem.edit_fid(fid, new_text, now=now))
    return {"ok": ok, "error": "" if ok else "修改失败"}


def pin_fact(fid, on=True, now=None):
    """钉住或取消钉住一条个人记忆。"""
    if not fid:
        return {"ok": False, "error": "缺少 fid"}
    mem = get_memory()
    ok = bool(mem.pin(fid, bool(on), now=now))
    return {"ok": ok, "pinned": bool(on), "error": "" if ok else "操作失败"}


def forget_fact(fid, now=None):
    """软遗忘单条记忆（可恢复）。"""
    if not fid:
        return {"ok": False, "error": "缺少 fid"}
    mem = get_memory()
    ok = bool(mem.forget_by_fid(fid, now=now))
    return {"ok": ok, "error": "" if ok else "遗忘失败"}


def restore_fact(fid, now=None):
    """恢复已遗忘的单条记忆。"""
    if not fid:
        return {"ok": False, "error": "缺少 fid"}
    mem = get_memory()
    ok = bool(mem.restore_fid(fid, now=now))
    return {"ok": ok, "error": "" if ok else "恢复失败"}


def forget_all():
    """一键彻底遗忘全部个人记忆（物理清除 + VACUUM）。"""
    global _shadow_trigger
    mem = get_memory()
    mem.forget_all()
    with _shadow_buf_lock:
        _shadow_turns.clear()
        _shadow_trigger = RealtimeShadowTrigger(min_turns=3, min_interval_sec=300)
    return {"ok": True}


def shadow_list():
    """列出待审批的影子候选记忆。"""
    mem = get_memory()
    pend = mem.shadow_pending()
    items = []
    for idx, (_bi, it) in enumerate(pend):
        items.append({
            "idx": idx,
            "text": it.get("text") or "",
            "kind": it.get("kind") or "general",
            "topic": it.get("topic") or "",
            "verdict": it.get("verdict") or "UNDECIDED",
            "similar_fid": it.get("similar_fid") or "",
            "similar_text": it.get("similar_text") or "",
        })
    return items


def shadow_approve(ids=None):
    """审批转正影子候选（ids=None 全部转正，或传序号列表 [0, 1]）。"""
    mem = get_memory()
    if isinstance(ids, int):
        ids = [ids]
    elif isinstance(ids, str):
        if ids == "all":
            ids = None
        elif ids.isdigit():
            ids = [int(ids)]
    ok, skip = mem.approve_shadow(ids=ids)
    return {"ok": True, "approved": ok, "skipped": skip}


def doctor():
    """返回个人记忆库健康诊断报告。"""
    mem = get_memory()
    info = mem.doctor()
    h = mem.health()
    if h.get("ok"):
        info["events"] = h.get("events", 0)
        info["facts"] = h.get("facts", info.get("active", 0))
    else:
        info.setdefault("events", 0)
        info.setdefault("facts", info.get("active", 0))
    info["enabled"] = is_enabled()
    info["vec_model"] = mem._embed_model_key
    info["data_dir"] = mem.data_dir
    return info


def _category_of_topic(topic):
    """将细粒度 topic 槽位（如 pref:output:a1b2c3d4）归一化为分类枢纽标识。"""
    tp = (topic or "").strip()
    if not tp:
        return "other"
    for cat in ("pref:output", "pref:organize", "work:project", "work:focus"):
        if tp == cat or tp.startswith(cat + ":"):
            return cat
    parts = [p for p in tp.split(":") if p]
    if len(parts) >= 2:
        return f"{parts[0]}:{parts[1]}"
    return parts[0] if parts else "other"


def build_graph(state="active", now=None):
    """封装 mem.graph()，将细粒度 topic 槽位按分类枢纽聚类，保留跨记忆关联边。"""
    mem = get_memory()
    raw = mem.graph(now=now)
    raw_nodes = raw.get("nodes") or []
    raw_edges = raw.get("edges") or []
    raw_stats = raw.get("stats") or {}

    st = (state or "active").strip().lower()

    def _keep_state(node_state):
        if st == "all":
            return True
        if st in ("forgotten", "tombstoned"):
            return node_state == "tombstoned"
        return node_state == st

    fact_nodes = []
    kept_fids = set()
    hub_cats = {}

    for n in raw_nodes:
        if n.get("type") != "fact":
            continue
        if not _keep_state(n.get("state") or "active"):
            continue
        fid = n.get("id") or ""
        if not fid:
            continue
        topic = n.get("topic") or ""
        cat = _category_of_topic(topic)
        kept_fids.add(fid)
        hub_cats[cat] = hub_cats.get(cat, 0) + 1
        text = n.get("text") or ""
        fact_nodes.append({
            "id": fid,
            "fid": fid,
            "type": "fact",
            "label": text[:36],
            "text": text,
            "topic": topic,
            "category": cat,
            "kind": n.get("kind") or "general",
            "state": n.get("state") or "active",
            "pinned": bool(n.get("pinned")),
            "score": n.get("score", 0.0),
            "dscore": n.get("dscore", 0.0),
            "mentions": n.get("mentions", 0),
            "first_ts": n.get("first_ts"),
            "last_ts": n.get("last_ts"),
            "source": n.get("source") or "",
            "superseded_by": n.get("superseded_by") or "",
            "quote": n.get("quote") or "",
        })

    nodes = []
    edges = []
    seen_edges = set()

    def _add_edge(src, dst, kind, **extra):
        if not src or not dst or src == dst:
            return
        key = (src, dst, kind)
        rev = (dst, src, kind)
        if kind != "supersede" and (key in seen_edges or rev in seen_edges):
            return
        if key in seen_edges:
            return
        seen_edges.add(key)
        e = {"source": src, "target": dst, "kind": kind}
        e.update(extra)
        edges.append(e)

    # 1. 分类神经枢纽节点
    cat_order = ("pref:output", "pref:organize", "work:project", "work:focus")
    ordered_cats = [c for c in cat_order if c in hub_cats] + sorted(
        c for c in hub_cats if c not in cat_order
    )
    for cat in ordered_cats:
        nodes.append({
            "id": f"hub:cat:{cat}",
            "type": "hub",
            "kind": "hub",
            "category": cat,
            "topic": cat,
            "label": cat,
            "state": "active",
            "score": 1.0,
            "count": hub_cats[cat],
        })

    # 2. 记忆节点及枢纽归属边
    for fn in fact_nodes:
        nodes.append(fn)
        _add_edge(f"hub:cat:{fn['category']}", fn["id"], "contains")

    # 3. 保留跨记忆关联边（cooccur / coattr / semantic / supersede）
    for e in raw_edges:
        ek = e.get("kind")
        if ek == "spoke":
            continue
        a = e.get("a") or e.get("source") or ""
        b = e.get("b") or e.get("target") or ""
        if a not in kept_fids or b not in kept_fids:
            continue
        if ek == "supersede":
            _add_edge(a, b, "supersede")
        elif ek == "co":
            _add_edge(a, b, "cooccur")
        elif ek == "assoc":
            rel = e.get("rel") or "semantic"
            _add_edge(a, b, rel, rel=rel, strength=e.get("strength", 0.5))

    return {
        "ok": True,
        "enabled": is_enabled(),
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "hubs": len(ordered_cats),
            "active": raw_stats.get("active", 0),
            "dead": raw_stats.get("dead", 0),
            "pinned": raw_stats.get("pinned", 0),
            "by_kind": raw_stats.get("by_kind", {}),
            "shown": len(fact_nodes),
        },
    }
