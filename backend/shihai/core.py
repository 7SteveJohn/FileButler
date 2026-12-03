# -*- coding: utf-8 -*-
"""识海（Shihai）长期个人记忆核心引擎（纯 Python 标准库，面向对象解耦版）。

核心机制（100% 保留原版语义）：
1. Append-only 事件流（events）+ 物化视图（facts）+ 启动全量重放自愈
2. SQLite WAL + FTS5 trigram + fp16 单位向量持久化缓存（fact_vecs）
3. I×R 遗忘曲线 + D 轴细节完整度 + 双向自适应校准（praise/complain）+ pinned 豁免
4. 三道写入门（门 1 内容过滤 + 门 2 来源信任防注入 + quote 原文逐字校验）
5. 同 topic 冲突裁决（supersede 双时间线 valid_at/invalid_at）
6. 三路建边（共现 cooccur / 语义 semantic / 共属性 coattr）+ 一跳联想扩散
7. 影子抽取 / 裁决四操作（ADD/UPDATE/SUPERSEDE/NOOP）/ 人工转正闭环
8. L0 原文日志 / 24-bin 节律直方图 / 时段预判 / 昨日对话回顾 / 审计重放
9. 实时 Markdown 双落盘（memory_md/）+ 夜班快照（memory_snapshot/）+ 晨报 + 备份双写
10. 被遗忘权两级分权（单条墓碑可恢复；forget_all 全链路物理清除 + VACUUM）
11. 事件流 JSONL 无损迁移（export_jsonl / import_jsonl）

严格锁序（无环）：_shadow_lock -> _raw_lock -> _md_lock -> _lock
"""

from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import threading
import time

from .adapters import OllamaEmbedder


# ---------- 公共常量（均衡档） ----------

HALF_LIFE = {"hard": None, "general": 3.0, "note": 3.0, "temp": 1.5}
IMP = {"hard": 1.0, "general": 0.6, "note": 0.5, "temp": 0.3}
FLOOR = 0.18          # 低于此分数不进注入卡
CARD_BUDGET = 1200    # 注入卡字数预算
PROMOTE_MENTIONS = 3  # temp 被提及几次升 general

CAT_MAP = {"person": "hard", "pref": "general", "event": "temp", "note": "note"}

HL_CAP = 2.0          # 自适应上限：最多把记性调长到 2 倍
HL_STEP = 1.15        # 每次投诉调长 15%

DEFAULT_META_WORDS = ("记忆系统", "识海", "注入方案", "memory.db", "事件流")
DEFAULT_BOT_NAMES = ("你", "您", "助手", "AI")

_UNCERTAIN_WORDS = ("好像", "可能", "大概", "听说", "也许", "估计", "说不定")
_TRANSIENT_RE = re.compile(
    r"^(晚安|早安|早上好|晚上好|吃了|好困|睡了|在吗|嗯+|哦+|好滴|好的|行)+[。！~]*$"
)
_PREF_RE = re.compile(
    r"(?P<neg>我不太喜欢|不太喜欢|我不喜欢|不喜欢|不爱吃|我不吃|不吃|讨厌)"
    r"(?P<eat>吃)?(?P<x>[\u4e00-\u9fa5]{1,8})"
)
_BIRTHDAY_RE = re.compile(
    r"(?:我的生日是|我生日是|我生日)(?P<v>[0-9]{1,2}月[0-9]{1,2}[日号]?)"
)
_ALLERGY_RE = re.compile(r"我对(?P<x>[\u4e00-\u9fa5]{1,6})过敏")
_STUDY_RE = re.compile(r"我在学(?P<v>[\u4e00-\u9fa5A-Za-z0-9]{1,10})")
_PET_RE = re.compile(r"我(?:养了|养)(?:一只|一只小|只)?(?P<v>[\u4e00-\u9fa5]{1,8})")
_WHEN_RE = (
    r"(?P<when>大后天|后天|明天|(?:下{1,2})?[周星][一二三四五六日天]"
    r"|[0-9一二两三四五六七八九十]+天[之后后])"
)
_DUE_RE = re.compile(
    _WHEN_RE + r"(?:要|得|需要|得去|要去|去)(?P<v>[\u4e00-\u9fa5A-Za-z0-9]{1,12})"
)
_DUE_ENTRUST_RE = re.compile(
    r"(?:别忘[了记]|记得|别忘了要)" + _WHEN_RE
    + r"(?:要|得|需要|得去|要去|去)?(?P<v>[\u4e00-\u9fa5A-Za-z0-9]{1,12})"
)
_CN_DAY = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_TRUST = {
    "voice_owner": 2, "console": 2, "im_owner": 1, "model": 1,
    "im_other": 0, "dream": -1,
}
_TRUST_OF_SOURCE = {
    "voice": "voice_owner", "rule": "voice_owner",
    "migrate": "voice_owner", "remote": "voice_owner",
    "console": "console", "model": "model",
    "api": "console", "mcp": "console",
}
TRUST_WRITE = (1, 2)

_ALTER_COLS = [
    ("due", "REAL"), ("detail", "REAL"),
    ("valid_at", "REAL"), ("invalid_at", "REAL"),
    ("source_trust", "TEXT"), ("pinned", "INTEGER"),
    ("emotion", "REAL"), ("context_tag", "TEXT"),
    ("labile_until", "REAL"), ("confidence", "REAL"),
    ("review_due", "REAL"),
]

_REVIEW_STEPS = (1, 3, 7, 21)
_VALID_KIND = ("hard", "general", "temp")

_ADJ_NOOP = 0.92
_ADJ_ASK = 0.85

_ADJUDICATE_PROMPT = (
    "你是记忆裁决器。对每组「新候选事实 vs 已有旧事实」判断：信息完全相同"
    "→NOOP；旧事实缺细节、新候选是补充→UPDATE；新旧矛盾（同主语同属性、"
    "取值不同，如食物口味/设备型号变了）→SUPERSEDE；相关但不同的事实→ADD。"
    "输出 JSON 数组，每项 {\"i\":序号,\"op\":\"ADD|UPDATE|SUPERSEDE|NOOP\"}，"
    "只输出 JSON，不要解释。\n\n待裁决：\n"
)

_HUB_LABEL = {"person": "称呼", "birthday": "生日"}


# ---------- 纯函数与工具 ----------

def _atomic_write_text(dst, text):
    tmp = "%s.%d.%d.tmp" % (dst, os.getpid(), threading.get_ident())
    try:
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, dst)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _parse_due(when, now):
    """when 字段 → epoch（默认上午九点）；解析不了返回 None。"""
    lt = time.localtime(now)
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 9, 0, 0, 0, 0, -1))
    try:
        if when == "明天":
            return day0 + 86400
        if when == "后天":
            return day0 + 2 * 86400
        if when == "大后天":
            return day0 + 3 * 86400
        if when.endswith("天") and when not in ("明天", "后天", "大后天"):
            num = when[:-2]
            n = int(num) if num.isdigit() else _CN_DAY.get(num, 0)
            return day0 + n * 86400 if n else None
        m = re.search(r"[周星]([一二三四五六日天])$", when)
        if m:
            target = "一二三四五六日天".index(m.group(1))
            if m.group(0).startswith("下"):
                target += 7
            days = (target - lt.tm_wday) % 7
            due = day0 + days * 86400
            if due <= now:
                due += 7 * 86400
            return due
    except Exception:
        return None
    return None


def detail_score(f, now=None):
    """细节完整度 D：随时间衰减（7 天半衰），hard 恒 1.0。纯函数，now 可注入。"""
    now = now if now is not None else time.time()
    if f.get("kind") == "hard":
        return 1.0
    days = max(0.0, (now - f["last_ts"]) / 86400.0)
    return 0.5 ** (days / 7.0)


def strength(f, now=None, scale=1.0):
    """单条事实当前分数 = I × R。hard 恒为 imp，pinned 地板 0.5。纯函数。"""
    now = now if now is not None else time.time()
    hl = HALF_LIFE.get(f["kind"], 3.0)
    if not hl:
        return f["imp"]
    days = max(0.0, (now - f["last_ts"]) / 86400.0)
    s = f["imp"] * (0.5 ** (days / (hl * scale)))
    return max(s, 0.5) if f.get("pinned") else s


def _trust_of(source):
    """来源字符串 → 信任级档位（门 2 唯一依据）。"""
    return _TRUST_OF_SOURCE.get(source, "im_other")


def _cos(u, v):
    """余弦相似度（零向量/NaN/Inf 安全归 0.0）。"""
    if not u or not v:
        return 0.0
    dot = sum(a * b for a, b in zip(u, v))
    nu = sum(a * a for a in u) ** 0.5
    nv = sum(b * b for b in v) ** 0.5
    if not (math.isfinite(dot) and math.isfinite(nu) and math.isfinite(nv)):
        return 0.0
    if nu < 1e-12 or nv < 1e-12:
        return 0.0
    res = dot / (nu * nv)
    return res if math.isfinite(res) else 0.0


def _pack_vec(v):
    """归一化为单位向量并打包小端 fp16 BLOB；空/NaN/Inf/零向量返回 b""。"""
    if not v:
        return b""
    try:
        vals = [float(x) for x in v]
    except (TypeError, ValueError):
        return b""
    if not all(math.isfinite(x) for x in vals):
        return b""
    norm = math.sqrt(sum(x * x for x in vals))
    if not math.isfinite(norm) or norm < 1e-12:
        return b""
    inv = 1.0 / norm
    u = [x * inv for x in vals]
    return struct.pack("<%de" % len(u), *u)


def _unpack_vec(blob, dim):
    """解包小端 fp16 单位向量；尺寸不匹配或空返回 ()。"""
    if not blob or not isinstance(dim, int) or dim <= 0 or len(blob) != dim * 2:
        return ()
    return struct.unpack("<%de" % dim, blob)


def parse_candidates(raw):
    """从模型回复里抠 JSON 数组（容忍 ```json 围栏、前后废话、对象包裹）。"""
    try:
        s = raw[raw.index("["):raw.rindex("]") + 1]
        arr = json.loads(s)
    except Exception:
        arr = None
    if not isinstance(arr, list):
        try:
            obj = json.loads(raw)
        except Exception:
            return []
        if isinstance(obj, dict):
            arr = next((v for v in obj.values() if isinstance(v, list)), None)
        if not isinstance(arr, list):
            return []
    out = []
    for x in arr:
        if not isinstance(x, dict):
            continue
        t = str(x.get("text") or "").strip()
        if not t:
            continue
        k = str(x.get("kind") or "general")
        due = x.get("due")
        out.append({
            "text": t[:60],
            "kind": k if k in _VALID_KIND else "general",
            "topic": str(x.get("topic") or "").strip() or None,
            "due": float(due) if isinstance(due, (int, float)) else None,
        })
        if len(out) >= 20:
            break
    return out


def _parse_verdicts(raw):
    """裁决 JSON 数组解析（容忍围栏/前后废话），坏输出→[]。"""
    try:
        s = raw[raw.index("["):raw.rindex("]") + 1]
        arr = json.loads(s)
    except Exception:
        return []
    out = []
    for x in arr if isinstance(arr, list) else []:
        if isinstance(x, dict) and x.get("op") in (
                "ADD", "UPDATE", "SUPERSEDE", "NOOP"):
            try:
                out.append({"i": int(x.get("i", -1)), "op": x["op"]})
            except (TypeError, ValueError):
                continue
    return out


def _safe_name(s):
    """topic → 文件名（Windows 非法字符替换；pref:香菜 → pref_香菜）。"""
    return re.sub(r'[\\/:*?"<>|]', "_", s or "") or "杂记"


def _hub_label(topic):
    """枢纽的显示名：person→称呼，pref:X→偏好·X，其余原样。"""
    if topic in _HUB_LABEL:
        return _HUB_LABEL[topic]
    if topic and topic.startswith("pref:"):
        return "偏好·" + topic[5:]
    return topic or "杂记"


def _fmt_when(due, now=None):
    """due → 人话时间（"明天上午9点"/"周五下午2点半"）。"""
    now = now if now is not None else time.time()
    lt, ln = time.localtime(due), time.localtime(now)
    day = (lt.tm_yday - ln.tm_yday) % 365
    h = lt.tm_hour
    hm = "%d点%s" % (
        h if h else 12,
        ("半" if lt.tm_min == 30 else ("%02d分" % lt.tm_min) if lt.tm_min else ""),
    )
    phase = ("凌晨" if h < 6 else
             ("上午" if h < 12 else ("下午" if h < 18 else "晚上")))
    day_cn = {0: "今天", 1: "明天", 2: "后天"}.get(day)
    if not day_cn:
        wd = "周" + "一二三四五六日"[lt.tm_wday % 7]
        day_cn = wd if day < 7 else time.strftime("%m月%d日", lt)
    return "%s%s%s" % (day_cn, phase, hm)


# ---------- 配置与核心引擎 ----------

@dataclass
class ShihaiConfig:
    """识海记忆实例配置。"""
    data_dir: str = ""
    embedder: object = None
    ollama_base: str = "http://127.0.0.1:11434"
    embed_model: str = "bge-m3"
    aux_keep_alive: str = "0"
    backup_dir: str = ""
    logger: object = None
    bot_names: tuple = DEFAULT_BOT_NAMES
    meta_words: tuple = DEFAULT_META_WORDS
    id_prefix: str = "shh"
    report_prefix: str = "识海"
    assoc_enabled: bool = True
    assoc_threshold: float = 0.62
    sem_margin: float = 0.10


class ShihaiMemory:
    """识海长期个人记忆引擎（完全实例化，零全局状态，同进程支持任意多实例）。"""

    def __init__(self, data_dir_or_config, **kwargs):
        if isinstance(data_dir_or_config, ShihaiConfig):
            cfg = data_dir_or_config
        else:
            cfg = ShihaiConfig(data_dir=str(data_dir_or_config), **kwargs)
        self.config = cfg
        self.data_dir = os.path.abspath(cfg.data_dir) if cfg.data_dir else ""
        self.db_path = os.path.join(self.data_dir, "memory.db") if self.data_dir else ""
        self._log = cfg.logger if callable(cfg.logger) else (lambda *a: None)
        self._backup_dir = cfg.backup_dir or ""

        if cfg.embedder is not None:
            self.embedder = cfg.embedder
        else:
            self.embedder = OllamaEmbedder(
                base=cfg.ollama_base,
                model=cfg.embed_model,
                keep_alive=cfg.aux_keep_alive,
            )

        # 严格锁序（无环）：_shadow_lock -> _raw_lock -> _md_lock -> _lock
        self._shadow_lock = threading.Lock()
        self._raw_lock = threading.Lock()
        self._md_lock = threading.Lock()
        self._lock = threading.Lock()

        self._rhy = {"key": None, "past": [0] * 24}
        self._assoc_on = bool(cfg.assoc_enabled)
        self._assoc_threshold = float(cfg.assoc_threshold)
        self._sem_margin = float(cfg.sem_margin)

        names = [re.escape(str(n)) for n in (cfg.bot_names or DEFAULT_BOT_NAMES) if n]
        self._bot_pref_re = (
            re.compile(r"^(%s)(喜欢|爱吃|爱用|想要)" % "|".join(names))
            if names else None
        )
        self._meta_words = tuple(cfg.meta_words or DEFAULT_META_WORDS)

        if self.db_path:
            self.init()

    @property
    def _embed_model_key(self):
        name = getattr(self.embedder, "model_name", None)
        if name:
            return str(name)
        return self.config.embed_model or "custom"

    def _embed(self, texts, timeout=20):
        if not texts:
            return []
        try:
            return self.embedder(texts, timeout=timeout)
        except TypeError:
            return self.embedder(texts)

    # ---------- 路径原语 ----------

    def raw_dir(self):
        return os.path.join(os.path.dirname(self.db_path), "memory_raw")

    def shadow_path(self):
        return os.path.join(os.path.dirname(self.db_path), "memory_shadow.jsonl")

    def snapshot_dir(self):
        return os.path.join(os.path.dirname(self.db_path), "memory_snapshot")

    def md_dir(self):
        return os.path.join(os.path.dirname(self.db_path), "memory_md")

    # ---------- 初始化与存储原语 ----------

    def init(self):
        """打开库、建表、重放、迁移旧 profile.json。幂等。"""
        with self._lock:
            c = self._open()
            try:
                old_m = c.execute(
                    "SELECT v FROM meta WHERE k='vec_model'"
                ).fetchone()
                cur_m = self._embed_model_key
                if old_m and old_m[0] != cur_m:
                    c.execute("DELETE FROM fact_vecs")
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES('vec_model',?)",
                    (cur_m,),
                )
                self._replay(c)
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES('schema_ver','2')"
                )
                c.commit()
            finally:
                c.close()
        self._migrate_profile(self.data_dir)

    def _open(self):
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.executescript("""
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL, kind TEXT NOT NULL,
                    fid TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS facts(
                    fid TEXT PRIMARY KEY, text TEXT NOT NULL, topic TEXT,
                    kind TEXT NOT NULL, state TEXT NOT NULL,
                    imp REAL NOT NULL, mentions INTEGER NOT NULL DEFAULT 1,
                    first_ts REAL NOT NULL, last_ts REAL NOT NULL,
                    source TEXT NOT NULL, quote TEXT, superseded_by TEXT,
                    due REAL, detail REAL);
                CREATE TABLE IF NOT EXISTS edges(
                    a_fid TEXT NOT NULL, b_fid TEXT NOT NULL,
                    strength REAL NOT NULL, ts REAL NOT NULL,
                    rel TEXT,
                    PRIMARY KEY(a_fid, b_fid));
                CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS fact_vecs(
                    fid TEXT PRIMARY KEY, dim INTEGER NOT NULL, vec BLOB NOT NULL);
                CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts
                    USING fts5(text, content='facts', content_rowid='rowid',
                               tokenize='trigram');
                CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
                    INSERT INTO facts_fts(rowid, text) VALUES(new.rowid, new.text); END;
                CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
                    INSERT INTO facts_fts(facts_fts, rowid, text)
                        VALUES('delete', old.rowid, old.text); END;
                CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE OF text ON facts BEGIN
                    INSERT INTO facts_fts(facts_fts, rowid, text)
                        VALUES('delete', old.rowid, old.text);
                    INSERT INTO facts_fts(rowid, text) VALUES(new.rowid, new.text); END;
            """)
            for col, typ in _ALTER_COLS:
                try:
                    c.execute("SELECT %s FROM facts LIMIT 1" % col)
                except sqlite3.OperationalError:
                    c.execute("ALTER TABLE facts ADD COLUMN %s %s" % (col, typ))
            try:
                c.execute("SELECT rel FROM edges LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE edges ADD COLUMN rel TEXT")
        except Exception:
            c.close()
            raise
        return c

    def _event(self, c, kind, fid="", data=None, now=None):
        c.execute(
            "INSERT INTO events(ts,kind,fid,data) VALUES(?,?,?,?)",
            (now if now is not None else time.time(), kind, fid,
             json.dumps(data or {}, ensure_ascii=False)),
        )

    def _fold(self, c, ev, ts):
        k, fid, d = ev["kind"], ev["fid"], json.loads(ev["data"] or "{}")
        if k == "fact_add":
            c.execute(
                "INSERT OR REPLACE INTO facts(fid,text,topic,kind,state,imp,"
                "mentions,first_ts,last_ts,source,quote,superseded_by,due,"
                "detail,valid_at,invalid_at,source_trust,pinned,emotion,"
                "context_tag,labile_until,confidence,review_due) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fid, d["text"], d.get("topic"), d["kind"], "active",
                 d["imp"], 1, ts, ts, d["source"], d.get("quote", ""), "",
                 d.get("due"), d.get("detail", 1.0),
                 d.get("valid_at", ts), None, d.get("source_trust"),
                 d.get("pinned", 0), d.get("emotion"), d.get("context_tag"),
                 d.get("labile_until"), d.get("confidence"),
                 d.get("review_due")),
            )
        elif k == "mention":
            c.execute(
                "UPDATE facts SET last_ts=?, mentions=mentions+1, "
                "detail=min(1.0, COALESCE(detail,1.0)+0.15) WHERE fid=?",
                (ts, fid),
            )
        elif k == "tier":
            c.execute("UPDATE facts SET kind=? WHERE fid=?", (d["kind"], fid))
        elif k == "edit":
            txt = (d.get("text") or "").strip()
            if txt:
                c.execute(
                    "UPDATE facts SET text=?, last_ts=? WHERE fid=?",
                    (txt, ts, fid),
                )
                c.execute("DELETE FROM fact_vecs WHERE fid=?", (fid,))
        elif k == "invalidate":
            c.execute(
                "UPDATE facts SET state='tombstoned', invalid_at=? WHERE fid=?",
                (ts, fid),
            )
            c.execute("DELETE FROM fact_vecs WHERE fid=?", (fid,))
        elif k == "restore":
            c.execute(
                "UPDATE facts SET state='active', invalid_at=NULL WHERE fid=?",
                (fid,),
            )
        elif k == "supersede":
            c.execute(
                "UPDATE facts SET state='superseded', superseded_by=?, "
                "invalid_at=? WHERE fid=?",
                (d.get("by"), ts, fid),
            )
            c.execute("DELETE FROM fact_vecs WHERE fid=?", (fid,))
        elif k == "pin":
            c.execute("UPDATE facts SET pinned=1 WHERE fid=?", (fid,))
        elif k == "unpin":
            c.execute("UPDATE facts SET pinned=0 WHERE fid=?", (fid,))
        elif k == "review":
            c.execute(
                "UPDATE facts SET review_due=? WHERE fid=?",
                (d.get("due"), fid),
            )
        elif k == "mood":
            c.execute(
                "UPDATE facts SET emotion=? WHERE fid=?",
                (d.get("e"), fid),
            )
        elif k == "announce":
            c.execute(
                "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                ("ann:" + fid, str(ts)),
            )
        elif k == "forget_all":
            c.execute("DELETE FROM facts")
            c.execute("DELETE FROM fact_vecs")

    def _replay(self, c):
        c.execute("DELETE FROM facts")
        evs = c.execute(
            "SELECT ts,kind,fid,data FROM events ORDER BY id"
        ).fetchall()
        for ts, kind, fid, data in evs:
            self._fold(c, {"kind": kind, "fid": fid, "data": data}, ts)
        self._sync_fts(c)
        c.execute(
            "INSERT OR REPLACE INTO meta(k,v) VALUES('folded_event_id',?)",
            (str(len(evs)),),
        )

    def _sync_fts(self, c):
        c.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")

    def _next_fid(self, c, now):
        prefix = self.config.id_prefix or "shh"
        d = time.strftime("%y%m%d", time.localtime(now if now else time.time()))
        n = c.execute(
            "SELECT COUNT(*) FROM events WHERE kind='fact_add' AND fid LIKE ?",
            (prefix + "-" + d + "-%",),
        ).fetchone()[0]
        return "%s-%s-%03d" % (prefix, d, n + 1)

    # ---------- 双向自适应校准 ----------

    def _hl_scale(self, c):
        row = c.execute("SELECT v FROM meta WHERE k='hl_scale'").fetchone()
        try:
            return min(HL_CAP, max(1.0, float(row[0]))) if row else 1.0
        except (TypeError, ValueError):
            return 1.0

    def praise(self):
        """用户夸"记得不错"：保质期回调 5%（下限 1.0）。"""
        with self._lock:
            c = self._open()
            try:
                s = max(1.0, self._hl_scale(c) * 0.95)
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES('hl_scale',?)",
                    (str(round(s, 4)),),
                )
                c.commit()
                self._log("记忆表扬：半衰期系数回调至 %.2f" % s)
                return s
            finally:
                c.close()

    def complain(self):
        """用户抱怨"你怎么忘了"：保质期调长 15%（上限 2.0）。"""
        with self._lock:
            c = self._open()
            try:
                s = min(HL_CAP, self._hl_scale(c) * HL_STEP)
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES('hl_scale',?)",
                    (str(round(s, 4)),),
                )
                c.commit()
                self._log("遗忘投诉：半衰期系数调至 %.2f" % s)
                return s
            finally:
                c.close()

    # ---------- 写入门与写入原语 ----------

    def gate(self, text):
        """门 1 内容写入门：返回原因码，空串=放行。宁漏勿错。"""
        t = (text or "").strip()
        if any(w in t for w in self._meta_words):
            return "meta"
        if t.startswith(("[引用", "转发", "他说", "她说", "他们说")):
            return "quoted"
        if any(w in t for w in _UNCERTAIN_WORDS):
            return "uncertain"
        if _TRANSIENT_RE.match(t):
            return "transient"
        if self._bot_pref_re and self._bot_pref_re.match(t):
            return "botPref"
        if len(t) < 3:
            return "thin"
        return ""

    def add(self, text, kind="general", topic=None, source="voice", quote="",
            q="", now=None, force=False, due=None, trust=None):
        """新增一条事实。返回 (ok, reason, replaced)。"""
        text = (text or "").strip().rstrip("。，！")
        reason = "" if force else self.gate(text)
        if reason:
            return False, reason, []
        tlabel = trust if trust in _TRUST else _trust_of(source)
        if _TRUST[tlabel] not in TRUST_WRITE:
            return False, "trust", []
        now = now if now is not None else time.time()
        if quote and q and quote not in q:
            return False, "quote", []
        with self._lock:
            c = self._open()
            try:
                dup = c.execute(
                    "SELECT fid FROM facts WHERE state='active' AND text=?",
                    (text,),
                ).fetchone()
                if dup:
                    c.execute(
                        "INSERT INTO events(ts,kind,fid,data) VALUES(?,?,?,?)",
                        (now, "mention", dup[0],
                         json.dumps({"via": "dup"}, ensure_ascii=False)),
                    )
                    c.execute(
                        "UPDATE facts SET last_ts=?, mentions=mentions+1 "
                        "WHERE fid=?",
                        (now, dup[0]),
                    )
                    c.commit()
                    return False, "dup", []
                fid = self._next_fid(c, now)
                payload = {
                    "text": text, "topic": topic, "kind": kind,
                    "imp": IMP.get(kind, 0.6), "source": source,
                    "quote": quote, "due": due, "detail": 1.0,
                    "valid_at": now,
                    "source_trust": tlabel,
                }
                self._event(c, "fact_add", fid, payload, now)
                self._fold(c, {"kind": "fact_add", "fid": fid,
                               "data": json.dumps(payload, ensure_ascii=False)},
                           now)
                replaced = []
                old_fids = []
                if topic:
                    old = c.execute(
                        "SELECT fid,text FROM facts WHERE topic=? AND "
                        "state='active' AND fid!=?",
                        (topic, fid),
                    ).fetchall()
                    for old_fid, old_text in old:
                        self._event(c, "supersede", old_fid, {"by": fid}, now)
                        self._fold(c, {"kind": "supersede", "fid": old_fid,
                                       "data": json.dumps({"by": fid})}, now)
                        replaced.append(old_text)
                        old_fids.append(old_fid)
                c.commit()
                self._log("记住[%s] %s" % (kind, text))
                self._md_async(fid, *old_fids)
                if source in ("rule", "voice", "console", "api", "mcp"):
                    threading.Thread(
                        target=self._build_assoc_edge,
                        args=(fid, text, topic),
                        daemon=True,
                    ).start()
                return True, "", replaced
            finally:
                c.close()

    def mention(self, fid, now=None):
        """刷新保持度，temp 攒够次数升 general。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                self._event(c, "mention", fid, {}, now)
                self._fold(c, {"kind": "mention", "fid": fid, "data": "{}"}, now)
                row = c.execute(
                    "SELECT kind,mentions FROM facts WHERE fid=?", (fid,)
                ).fetchone()
                if row and row[0] == "temp" and row[1] + 1 >= PROMOTE_MENTIONS:
                    self._event(c, "tier", fid, {"kind": "general"}, now)
                    self._fold(c, {"kind": "tier", "fid": fid,
                                   "data": json.dumps({"kind": "general"})}, now)
                c.commit()
            finally:
                c.close()

    def check_due(self, now=None):
        """到点未播的事实（due≤now、6 小时内、未播过）。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text FROM facts WHERE state='active' "
                    "AND due IS NOT NULL AND due<=? AND due>? "
                    "AND NOT EXISTS (SELECT 1 FROM meta WHERE k='ann:'||fid) "
                    "ORDER BY due",
                    (now, now - 6 * 3600),
                ).fetchall()
                return [{"fid": r[0], "text": r[1]} for r in rows]
            finally:
                c.close()

    def mark_announced(self, fid, now=None):
        """标记一条 due 事实已播报过（事件流可重放）。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                self._event(c, "announce", fid, {}, now)
                self._fold(c, {"kind": "announce", "fid": fid, "data": "{}"}, now)
                c.commit()
            finally:
                c.close()

    def restore(self, word, now=None):
        """反悔：把墓碑里沾 word 的捞回 active。返回 (条数, 文本列表)。"""
        word = (word or "").strip()
        if len(word) < 2:
            return 0, []
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text FROM facts WHERE state='tombstoned' AND "
                    "(text LIKE '%'||?||'%' OR "
                    "(topic IS NOT NULL AND topic LIKE '%'||?||'%'))",
                    (word, word),
                ).fetchall()
                actives = {
                    r[0] for r in c.execute(
                        "SELECT text FROM facts WHERE state='active'"
                    ).fetchall()
                }
                done = []
                for fid, text in rows:
                    if text in actives:
                        continue
                    self._event(c, "restore", fid, {"word": word}, now)
                    self._fold(c, {"kind": "restore", "fid": fid,
                                   "data": json.dumps({"word": word})}, now)
                    done.append(text)
                c.commit()
                if done:
                    self._log("恢复 %d 条记忆（%s）" % (len(done), word))
                self._md_async(*[r[0] for r in rows])
                return len(done), done
            finally:
                c.close()

    # ---------- 三路建边与异步双落盘 ----------

    def _md_async(self, *fids):
        if fids:
            threading.Thread(
                target=lambda: [self._sync_fact_md(f) for f in fids],
                daemon=True,
            ).start()

    def _build_assoc_edge(self, fid, text, topic=None):
        """同前缀共属性边（纯 SQL）+ 最强语义邻居边（锁外 embed）。"""
        try:
            t = topic or self._topic_of(fid)
            if t and ":" in t:
                prefix = t.split(":", 1)[0].replace("%", "").replace("_", "")
                now0 = time.time()
                with self._lock:
                    c = self._open()
                    try:
                        rows = c.execute(
                            "SELECT fid FROM facts WHERE state='active' AND "
                            "topic LIKE ? AND fid!=? ORDER BY first_ts DESC "
                            "LIMIT 3",
                            (prefix + ":%", fid),
                        ).fetchall()
                        for (nb,) in rows:
                            a, b = sorted((fid, nb))
                            if not c.execute(
                                "SELECT 1 FROM edges WHERE a_fid=? AND b_fid=?",
                                (a, b),
                            ).fetchone():
                                c.execute(
                                    "INSERT OR REPLACE INTO "
                                    "edges(a_fid,b_fid,strength,ts,rel) "
                                    "VALUES(?,?,?,?, 'coattr')",
                                    (a, b, 0.25, now0),
                                )
                        c.commit()
                    finally:
                        c.close()
        except Exception as e:
            self._log("共属性边失败(%s)" % e.__class__.__name__)
        if not self._assoc_on:
            return
        try:
            others = []
            with self._lock:
                c = self._open()
                try:
                    others = c.execute(
                        "SELECT fid,text FROM facts WHERE state='active' "
                        "AND fid!=?",
                        (fid,),
                    ).fetchall()
                finally:
                    c.close()
            if not others:
                return
            vecs = self._embed([text] + [t for _f, t in others])
            if not vecs or len(vecs) < len(others) + 1:
                return
            qv = vecs[0]
            best, best_s = None, self._assoc_threshold
            for v, (ofid, _t) in zip(vecs[1:], others):
                s = _cos(qv, v)
                if s >= best_s:
                    best, best_s = ofid, s
            if not best:
                return
            now = time.time()
            with self._lock:
                c = self._open()
                try:
                    c.execute(
                        "INSERT OR REPLACE INTO edges(a_fid,b_fid,strength,ts,rel) "
                        "VALUES(?,?,?,?, 'semantic')",
                        (fid, best, best_s, now),
                    )
                    c.commit()
                finally:
                    c.close()
            self._log("联想边：%s ↔ %s（%.2f）" % (fid, best, best_s))
        except Exception as e:
            self._log("联想边失败(%s)" % e.__class__.__name__)

    def _cooccur_edges(self, fids, now):
        if len(fids) < 2:
            return
        with self._lock:
            c = self._open()
            try:
                for i in range(len(fids)):
                    for j in range(i + 1, len(fids)):
                        a, b = sorted((fids[i], fids[j]))
                        old = c.execute(
                            "SELECT strength FROM edges WHERE a_fid=? AND b_fid=?",
                            (a, b),
                        ).fetchone()
                        s = min(1.0, (old[0] + 0.1) if old else 0.3)
                        c.execute(
                            "INSERT OR REPLACE INTO edges(a_fid,b_fid,strength,ts,rel) "
                            "VALUES(?,?,?,?, 'cooccur')",
                            (a, b, s, now),
                        )
                c.commit()
            finally:
                c.close()

    def _neighbors_c(self, c, fid):
        rows = c.execute(
            "SELECT CASE WHEN a_fid=? THEN b_fid ELSE a_fid END AS nb, "
            "strength FROM edges WHERE a_fid=? OR b_fid=? "
            "ORDER BY strength DESC LIMIT 2",
            (fid, fid, fid),
        ).fetchall()
        return [r[0] for r in rows]

    # ---------- 单条编辑与管理 ----------

    def set_tier(self, fid, kind, now=None):
        """改档位（hard/general/temp/note）。"""
        if kind not in ("hard", "general", "temp", "note"):
            return False
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                if not c.execute(
                    "SELECT 1 FROM facts WHERE fid=?", (fid,)
                ).fetchone():
                    return False
                self._event(c, "tier", fid, {"kind": kind}, now)
                self._fold(c, {"kind": "tier", "fid": fid,
                               "data": json.dumps({"kind": kind})}, now)
                c.commit()
                self._log("档位调整 %s → %s" % (fid, kind))
                self._md_async(fid)
                return True
            finally:
                c.close()

    def edit_fid(self, fid, new_text, now=None):
        """原地改字：修正事实文本而保留 fid/topic/quote/pinned。"""
        clean = (new_text or "").strip()
        if not fid or not (2 <= len(clean) <= 240):
            return False
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                if not c.execute(
                    "SELECT 1 FROM facts WHERE fid=?", (fid,)
                ).fetchone():
                    return False
                self._event(c, "edit", fid, {"text": clean}, now)
                self._fold(c, {"kind": "edit", "fid": fid,
                               "data": json.dumps({"text": clean},
                                                  ensure_ascii=False)}, now)
                c.commit()
                self._log("记忆改字 %s → %s" % (fid, clean))
                self._md_async(fid)
                return True
            finally:
                c.close()

    def pin(self, fid, on=True, now=None):
        """钉住/解除钉住（豁免衰减与失效裁决）。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                if not c.execute(
                    "SELECT 1 FROM facts WHERE fid=? AND state='active'", (fid,)
                ).fetchone():
                    return False
                k = "pin" if on else "unpin"
                self._event(c, k, fid, {}, now)
                self._fold(c, {"kind": k, "fid": fid, "data": "{}"}, now)
                c.commit()
                self._log("%s %s" % ("钉住" if on else "解除钉住", fid))
                self._md_async(fid)
                return True
            finally:
                c.close()

    def _schedule_reviews(self, c, now):
        rows = c.execute(
            "SELECT fid,mentions,last_ts FROM facts "
            "WHERE state='active' AND pinned=1 "
            "AND (review_due IS NULL OR review_due<=?)",
            (now,),
        ).fetchall()
        n = 0
        for fid, mentions, last_ts in rows:
            step = _REVIEW_STEPS[min(len(_REVIEW_STEPS) - 1, max(0, mentions - 1))]
            due = last_ts + step * 86400.0
            self._event(c, "review", fid, {"due": due}, now)
            self._fold(c, {"kind": "review", "fid": fid,
                           "data": json.dumps({"due": due})}, now)
            n += 1
        return n

    def review_queue(self, now=None):
        """到期该自然带回的 pinned 事实。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text,review_due FROM facts WHERE state='active' "
                    "AND pinned=1 AND review_due IS NOT NULL AND review_due<=? "
                    "ORDER BY review_due",
                    (now,),
                ).fetchall()
                return [{"fid": r[0], "text": r[1], "due": r[2]} for r in rows]
            finally:
                c.close()

    def emotional_memories(self, now=None, days=7, min_abs=0.5):
        """最近带情绪色彩的记忆。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text,emotion,last_ts FROM facts WHERE "
                    "state='active' AND emotion IS NOT NULL AND ABS(emotion)>=? "
                    "AND last_ts>=? ORDER BY ABS(emotion) DESC LIMIT 5",
                    (min_abs, now - days * 86400),
                ).fetchall()
                return [{"fid": r[0], "text": r[1], "emotion": r[2],
                         "last_ts": r[3]} for r in rows]
            finally:
                c.close()

    def live_note(self, now=None):
        """活人感素材：近 7 天强情绪记忆 + 到期复习的钉住事。"""
        now = now if now is not None else time.time()
        out = []
        for m in self.emotional_memories(now):
            out.append({
                "fid": m["fid"], "text": m["text"], "kind": "mood",
                "emotion": m["emotion"],
                "days": round((now - m["last_ts"]) / 86400.0),
            })
        for r in self.review_queue(now)[:2]:
            if any(o["fid"] == r["fid"] for o in out):
                continue
            out.append({
                "fid": r["fid"], "text": r["text"], "kind": "review",
                "emotion": None, "days": None,
            })
        return out

    def forget_by_fid(self, fid, now=None):
        """按 fid 精确作废。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                if not c.execute(
                    "SELECT 1 FROM facts WHERE fid=? AND state='active'", (fid,)
                ).fetchone():
                    return False
                self._event(c, "invalidate", fid, {"via": "panel"}, now)
                self._fold(c, {"kind": "invalidate", "fid": fid,
                               "data": json.dumps({"via": "panel"})}, now)
                c.commit()
                self._md_async(fid)
                return True
            finally:
                c.close()

    def restore_fid(self, fid, now=None):
        """按 fid 精确恢复墓碑。"""
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                if not c.execute(
                    "SELECT 1 FROM facts WHERE fid=? AND state='tombstoned'",
                    (fid,),
                ).fetchone():
                    return False
                self._event(c, "restore", fid, {"via": "panel"}, now)
                self._fold(c, {"kind": "restore", "fid": fid,
                               "data": json.dumps({"via": "panel"})}, now)
                c.commit()
                self._md_async(fid)
                return True
            finally:
                c.close()

    def forget(self, word, now=None):
        """选择性遗忘：把沾 word 的活跃事实作废成墓碑。返回忘掉的条数。"""
        word = (word or "").strip()
        if len(word) < 2:
            return 0
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text FROM facts WHERE state='active' AND "
                    "(text LIKE '%'||?||'%' OR "
                    "(topic IS NOT NULL AND topic LIKE '%'||?||'%'))",
                    (word, word),
                ).fetchall()
                for fid, _text in rows:
                    self._event(c, "invalidate", fid, {"word": word}, now)
                    self._fold(c, {"kind": "invalidate", "fid": fid,
                                   "data": json.dumps({"word": word})}, now)
                c.commit()
                if rows:
                    self._log("选择性遗忘 %d 条（%s）" % (len(rows), word))
                self._md_async(*[r[0] for r in rows])
                return len(rows)
            finally:
                c.close()

    def forget_all(self):
        """"忘了我吧"：物理删除（facts + events + 原文日志 + 影子 + memory_md + VACUUM）。"""
        with self._shadow_lock, self._raw_lock, self._md_lock, self._lock:
            c = self._open()
            try:
                rows = c.execute("SELECT text FROM facts").fetchall()
                digest = hashlib.sha256(
                    "；".join(r[0] for r in rows).encode("utf-8")
                ).hexdigest()[:16]
                c.execute("DELETE FROM facts")
                c.execute("DELETE FROM fact_vecs")
                c.execute("DELETE FROM edges")
                c.execute("DELETE FROM events")
                c.execute("DELETE FROM meta WHERE k='hl_scale'")
                self._event(c, "forget_all", "",
                            {"sha": digest, "count": len(rows)})
                c.commit()
                c.execute("VACUUM")
                self._rhy["key"] = None
                self._rhy["past"] = [0] * 24
                n_raw = 0
                rd = self.raw_dir()
                if os.path.isdir(rd):
                    for name in os.listdir(rd):
                        try:
                            os.remove(os.path.join(rd, name))
                            n_raw += 1
                        except OSError:
                            pass
                try:
                    os.remove(self.shadow_path())
                except OSError:
                    pass
                mdd = self.md_dir()
                if os.path.isdir(mdd):
                    for name in os.listdir(mdd):
                        p = os.path.join(mdd, name)
                        try:
                            if os.path.isdir(p):
                                shutil.rmtree(p)
                            else:
                                os.remove(p)
                        except OSError:
                            pass
                self._log("个人记忆已物理清除(facts %d条, 原文日 %d个, 摘要%s)"
                          % (len(rows), n_raw, digest))
            finally:
                c.close()

    # ---------- 读取与召回 ----------

    def _active(self, c, now):
        now = now if now is not None else time.time()
        scale = self._hl_scale(c)
        rows = c.execute(
            "SELECT fid,text,topic,kind,state,imp,mentions,"
            "first_ts,last_ts,source,due,detail,pinned,quote "
            "FROM facts WHERE state='active'"
        ).fetchall()
        out = []
        for r in rows:
            f = {
                "fid": r[0], "text": r[1], "topic": r[2], "kind": r[3],
                "state": r[4], "imp": r[5], "mentions": r[6], "first_ts": r[7],
                "last_ts": r[8], "source": r[9], "due": r[10], "detail": r[11],
                "pinned": r[12] or 0, "quote": r[13] or "",
            }
            f["score"] = strength(f, now, scale)
            f["dscore"] = detail_score(f, now)
            out.append(f)
        return out

    def all_active(self, now=None):
        with self._lock:
            c = self._open()
            try:
                return self._active(c, now)
            finally:
                c.close()

    def card(self, budget=CARD_BUDGET, now=None, cue=""):
        """注入卡：hard 全收，其余按 cue 命中优先 + 分数降序填预算。"""
        try:
            fs = [f for f in self.all_active(now) if f["score"] >= FLOOR]
            toks = set()
            for run in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]+", cue or ""):
                if len(run) < 2:
                    continue
                toks.add(run)
                for i in range(len(run) - 1):
                    toks.add(run[i:i + 2])

            def hit(f):
                return any(
                    t in f["text"] or (f["topic"] and t in f["topic"])
                    for t in toks
                )

            hard = [f for f in fs if f["kind"] == "hard"]
            rest = sorted(
                (f for f in fs if f["kind"] != "hard"),
                key=lambda f: (0 if hit(f) else 1, -f["score"]),
            )
            lines, used = [], 0
            for f in hard + rest:
                s = len(f["text"]) + 1
                if used + s > budget and lines:
                    break
                lines.append(f["text"])
                used += s
            return "；".join(lines)
        except Exception as e:
            self._log("记忆卡失败(%s)" % e.__class__.__name__)
            return ""

    def named(self, now=None):
        """用户称呼（topic=person 的 hard 事实），没有返回 None。"""
        for f in self.all_active(now):
            if f["topic"] == "person" and f["text"].startswith("用户叫"):
                return f["text"][3:]
        return None

    def by_topic_prefix(self, prefix, now=None):
        """同前缀 topic 的活跃事实。"""
        return [
            f for f in self.all_active(now)
            if f["topic"] and f["topic"].startswith(prefix)
        ]

    def recall(self, word, now=None, semantic=True):
        """召回：FTS5 + LIKE 关键词优先（+ 联想扩散），空结果时走锁外语义召回。"""
        if not (word or "").strip():
            return []
        kw, actives, cached_raw = [], [], {}
        with self._lock:
            c = self._open()
            try:
                ids = set()
                try:
                    expr = '"%s"' % word.replace('"', '""')
                    ids = {
                        r[0] for r in c.execute(
                            "SELECT f.fid FROM facts_fts JOIN facts f "
                            "ON f.rowid=facts_fts.rowid WHERE facts_fts MATCH ? "
                            "LIMIT 20",
                            (expr,),
                        )
                    }
                except sqlite3.Error:
                    pass
                seen = set()
                for f in self._active(c, now):
                    if word in f["text"] or f["fid"] in ids:
                        if f["fid"] not in seen:
                            seen.add(f["fid"])
                            kw.append(f)
                kw.sort(key=lambda f: -f["score"])
                if kw:
                    if semantic:
                        seen_fids = {f["fid"] for f in kw}
                        scale = self._hl_scale(c)
                        extra = []
                        for f in kw[:2]:
                            for nb in self._neighbors_c(c, f["fid"]):
                                if nb in seen_fids:
                                    continue
                                row = c.execute(
                                    "SELECT fid,text,topic,kind,state,imp,mentions,"
                                    "first_ts,last_ts,source,due,detail,pinned "
                                    "FROM facts WHERE fid=? AND state='active'",
                                    (nb,),
                                ).fetchone()
                                if not row:
                                    continue
                                nf = {
                                    "fid": row[0], "text": row[1], "topic": row[2],
                                    "kind": row[3], "state": row[4], "imp": row[5],
                                    "mentions": row[6], "first_ts": row[7],
                                    "last_ts": row[8], "source": row[9],
                                    "due": row[10], "detail": row[11],
                                    "pinned": row[12] or 0,
                                }
                                nf["score"] = strength(nf, now, scale)
                                nf["dscore"] = detail_score(nf, now)
                                nf["via"] = "联想"
                                seen_fids.add(nb)
                                extra.append(nf)
                        kw.extend(extra[:2])
                    return kw
                if not semantic:
                    return []
                actives = self._active(c, now)
                if actives:
                    act_fids = {f["fid"] for f in actives}
                    cached_raw = {
                        r[0]: (r[1], r[2])
                        for r in c.execute(
                            "SELECT fid,dim,vec FROM fact_vecs "
                            "WHERE fid IN (SELECT fid FROM facts WHERE state='active')"
                        ).fetchall()
                        if r[0] in act_fids
                    }
            finally:
                c.close()
        if not actives:
            return []
        try:
            cached_vecs = {}
            for fid, (dim, blob) in cached_raw.items():
                uv = _unpack_vec(blob, dim)
                if uv:
                    cached_vecs[fid] = uv
            missing = [f for f in actives if f["fid"] not in cached_vecs]
            vecs = self._embed([word] + [f["text"] for f in missing])
            if not vecs or len(vecs) < 1 + len(missing) or not vecs[0]:
                return []
            qv = vecs[0]
            qdim = len(qv)
            to_save = []
            for f, raw_v in zip(missing, vecs[1:]):
                if len(raw_v) != qdim:
                    cached_vecs[f["fid"]] = ()
                    continue
                blob = _pack_vec(raw_v)
                if blob:
                    cached_vecs[f["fid"]] = _unpack_vec(blob, qdim)
                    to_save.append((f["fid"], qdim, blob, f["text"]))
                else:
                    cached_vecs[f["fid"]] = ()
            bad_dim = [
                f for f in actives
                if f["fid"] in cached_vecs
                and cached_vecs[f["fid"]]
                and len(cached_vecs[f["fid"]]) != qdim
            ]
            if bad_dim:
                re_vecs = self._embed([f["text"] for f in bad_dim])
                if not re_vecs or len(re_vecs) < len(bad_dim):
                    return []
                for f, raw_v in zip(bad_dim, re_vecs):
                    if len(raw_v) != qdim:
                        cached_vecs[f["fid"]] = ()
                        continue
                    blob = _pack_vec(raw_v)
                    if blob:
                        cached_vecs[f["fid"]] = _unpack_vec(blob, qdim)
                        to_save.append((f["fid"], qdim, blob, f["text"]))
                    else:
                        cached_vecs[f["fid"]] = ()
            if to_save:
                with self._lock:
                    c = self._open()
                    try:
                        for fid, dim, blob, snap_txt in to_save:
                            c.execute(
                                "INSERT OR REPLACE INTO fact_vecs(fid,dim,vec) "
                                "SELECT ?,?,? WHERE EXISTS ("
                                "SELECT 1 FROM facts WHERE fid=? AND state='active' AND text=?)",
                                (fid, dim, blob, fid, snap_txt),
                            )
                        c.commit()
                    finally:
                        c.close()
            sims = sorted(
                ((_cos(qv, cached_vecs.get(f["fid"], ())), f) for f in actives),
                key=lambda p: -p[0],
            )
            if sims and sims[0][0] < sum(s for s, _ in sims) / len(sims) + self._sem_margin:
                return []
            out = [f for s, f in sims if s >= 0.45][:3]
            for f in out:
                f["via"] = "语义"
            return out
        except Exception as e:
            self._log("语义召回不可用(%s)，退化关键词" % e.__class__.__name__)
            return []

    def note_mood(self, fids, emotion, now=None):
        """给本轮涉及的记忆着色（-1.0~1.0 价效值）。"""
        fids = [f for f in fids if f and abs(emotion or 0) >= 0.1]
        if not fids:
            return
        now = now if now is not None else time.time()
        with self._lock:
            c = self._open()
            try:
                for f in fids:
                    self._event(c, "mood", f, {"e": round(emotion, 2)}, now)
                    self._fold(c, {"kind": "mood", "fid": f,
                                   "data": json.dumps({"e": round(emotion, 2)})},
                               now)
                c.commit()
            finally:
                c.close()

    def observe_turn(self, q, ans, now=None, source="voice", mood=None):
        """对话回合入口：L0 原文日志 + 规则抽取 + 既有事实提及刷新 + 情绪着色。"""
        now = now if now is not None else time.time()
        try:
            self._raw_log(q, ans, now)
            if _TRUST.get(_trust_of(source), 0) not in TRUST_WRITE:
                return
            hits = self._mentions(q, ans, now)
            if mood:
                self.note_mood(hits, mood, now)
            self._rules(q, now)
        except Exception as e:
            self._log("记忆观察失败(%s)" % e.__class__.__name__)

    # ---------- L0 原文日志 / 节律 / 预判 / 回顾 ----------

    def _raw_log(self, q, ans, now):
        try:
            with self._raw_lock:
                d = self.raw_dir()
                os.makedirs(d, exist_ok=True)
                path = os.path.join(
                    d, time.strftime("%Y-%m-%d", time.localtime(now)) + ".jsonl"
                )
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(
                        {"ts": round(now, 3), "q": q or "", "a": ans or ""},
                        ensure_ascii=False,
                    ) + "\n")
        except OSError as e:
            self._log("原文日志写失败(%s)" % e.__class__.__name__)

    def raw_dates(self):
        try:
            d = self.raw_dir()
            names = sorted(os.listdir(d)) if os.path.isdir(d) else []
        except OSError:
            return []
        return [n[:-6] for n in names if n.endswith(".jsonl")]

    def raw_for_date(self, date):
        out = []
        try:
            with open(os.path.join(self.raw_dir(), date + ".jsonl"),
                      encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    q = (rec.get("q") or "").strip()
                    if len(q) >= 2:
                        out.append(q)
        except OSError:
            pass
        return out

    def raw_recent(self, days=2):
        out = []
        for date in self.raw_dates()[-max(1, days):]:
            out.extend(self.raw_for_date(date))
        return out

    def _raw_cleanup(self, keep_days=30):
        with self._raw_lock:
            try:
                d = self.raw_dir()
                names = os.listdir(d) if os.path.isdir(d) else []
            except OSError:
                return
            cut = time.time() - keep_days * 86400
            for name in names:
                p = os.path.join(d, name)
                try:
                    if os.path.getmtime(p) < cut:
                        os.remove(p)
                except OSError:
                    pass

    def _raw_records(self, date):
        out = []
        try:
            with open(os.path.join(self.raw_dir(), date + ".jsonl"),
                      encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(rec, dict):
                        out.append(rec)
        except OSError:
            pass
        return out

    def rhythm(self, days=14, now=None):
        """近 N 天（含今日）的 24-bin 活动直方图。"""
        now = now if now is not None else time.time()
        lt = time.localtime(now)
        today = time.strftime("%Y-%m-%d", lt)
        with self._raw_lock:
            dates = self.raw_dates()
            key = (today, days, len(dates))
            if self._rhy["key"] != key:
                past = [0] * 24
                all_past = [x for x in dates if x < today]
                for date in (all_past[-(days - 1):] if days > 1 else []):
                    for rec in self._raw_records(date):
                        try:
                            past[time.localtime(float(rec.get("ts"))).tm_hour] += 1
                        except Exception:
                            pass
                self._rhy["key"] = key
                self._rhy["past"] = past
            hist = list(self._rhy["past"])
            today_recs = self._raw_records(today)
        for rec in today_recs:
            try:
                hist[time.localtime(float(rec.get("ts"))).tm_hour] += 1
            except Exception:
                pass
        return hist

    def rhythm_now(self, days=14, now=None):
        """当前小时是否属于历史活跃时段（无数据/异常默认放行 True）。"""
        try:
            hist = self.rhythm(days, now=now)
            if not any(hist):
                return True
            lt = time.localtime(now if now is not None else time.time())
            return hist[lt.tm_hour] > 0
        except Exception:
            return True

    def predict(self, now=None, days=14, top=2, min_count=2, max_len=14):
        """当前时段预判：近 N 天同一小时最常说的短指令 TopN。"""
        now = now if now is not None else time.time()
        try:
            lt = time.localtime(now)
            hour = lt.tm_hour
            today = time.strftime("%Y-%m-%d", lt)
            all_past = [x for x in self.raw_dates() if x < today]
            dates = all_past[-(days - 1):] if days > 1 else []
            cnt = {}
            for date in dates:
                for rec in self._raw_records(date):
                    try:
                        if time.localtime(float(rec.get("ts"))).tm_hour != hour:
                            continue
                        q = (rec.get("q") or "").strip()
                        if not q or len(q) > max_len:
                            continue
                        cnt[q] = cnt.get(q, 0) + 1
                    except Exception:
                        pass
            ranked = sorted(cnt.items(), key=lambda x: (-x[1], -len(x[0])))
            out = []
            for q, c in ranked:
                if c < min_count:
                    break
                if any(o["cmd"] != q and o["cmd"].startswith(q) for o in out):
                    continue
                out.append({"cmd": q, "count": c})
                if len(out) >= top:
                    break
            return out
        except Exception:
            return []

    def recap(self, date=None, now=None, max_quotes=3):
        """某天的对话回顾（零模型）：轮次数 / 活跃时段 / 原话片段。"""
        now = now if now is not None else time.time()
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        dates = self.raw_dates()
        if date:
            if date not in dates:
                return None
        else:
            past = [x for x in dates if x < today]
            if not past:
                return None
            date = past[-1]
        recs = [
            r for r in self._raw_records(date)
            if len((r.get("q") or "").strip()) >= 2
        ]
        if not recs:
            return None
        ts = []
        for r in recs:
            try:
                ts.append(float(r.get("ts")))
            except Exception:
                pass
        if not ts:
            return None
        quotes, seen = [], set()
        for r in recs:
            q = (r.get("q") or "").strip()
            key = q[:6]
            if key in seen:
                continue
            seen.add(key)
            quotes.append(q if len(q) <= 28 else q[:16] + "…")
            if len(quotes) >= max_quotes:
                break
        return {
            "date": date,
            "turns": len(recs),
            "span": "%s–%s" % (
                time.strftime("%H:%M", time.localtime(min(ts))),
                time.strftime("%H:%M", time.localtime(max(ts))),
            ),
            "quotes": quotes,
        }

    # ---------- 实时 Markdown 双落盘与数据卫生 ----------

    def _sync_fact_md(self, fid, now=None):
        now = now if now is not None else time.time()
        try:
            with self._md_lock:
                with self._lock:
                    c = self._open()
                    try:
                        row = c.execute(
                            "SELECT text,topic,kind,state,source,quote,superseded_by,"
                            "pinned,first_ts,last_ts FROM facts WHERE fid=?",
                            (fid,),
                        ).fetchone()
                    finally:
                        c.close()
                if not row:
                    return
                (text, topic, kind, state, source, quote, sup_by,
                 pinned, first, _last) = row
                d = os.path.join(self.md_dir(), _safe_name(topic))
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, fid + ".md")
                state_cn = {
                    "active": "现行", "tombstoned": "已作废", "superseded": "被顶替"
                }.get(state, state)
                lines = [
                    "---",
                    "fid: %s" % fid,
                    "state: %s" % state_cn,
                    "kind: %s · %s%s" % (kind, source, " · 📌" if pinned else ""),
                    "first: %s" % time.strftime("%Y-%m-%d", time.localtime(first)),
                    "---",
                    "",
                    text,
                    "",
                ]
                if quote:
                    lines.append("> 原话：「%s」" % quote)
                if state == "superseded" and sup_by:
                    lines.append("")
                    lines.append("（被 `%s` 顶替）" % sup_by)
                new_md = "\n".join(lines) + "\n"
                if os.path.exists(p):
                    try:
                        with open(p, encoding="utf-8") as fh:
                            if fh.read() == new_md:
                                return
                    except OSError:
                        pass
                _atomic_write_text(p, new_md)
        except (OSError, sqlite3.Error) as e:
            self._log("实时双落盘失败(%s)" % e.__class__.__name__)

    def prune_storage(self, now=None):
        """影子日志滚动清理（已批准且超 7 天）+ export 目录 30 天清理。"""
        now = now if now is not None else time.time()
        rep = {"shadow_removed": 0, "export_removed": 0}
        try:
            with self._shadow_lock:
                recs = self._shadow_load_unlocked()
                if recs:
                    keep = []
                    cut = now - 7 * 86400
                    for r in recs:
                        items = r.get("items") or []
                        pending = [
                            it for it in items
                            if it.get("ok") and not it.get("approved")
                        ]
                        if not pending and r.get("ts", 0) < cut:
                            rep["shadow_removed"] += 1
                            continue
                        keep.append(r)
                    if len(keep) != len(recs):
                        _atomic_write_text(
                            self.shadow_path(),
                            "".join(
                                json.dumps(r, ensure_ascii=False) + "\n"
                                for r in keep
                            ),
                        )
        except Exception as e:
            self._log("影子日志清理失败(%s)" % e.__class__.__name__)
        try:
            dd = os.path.join(os.path.dirname(self.db_path), "export")
            names = os.listdir(dd) if os.path.isdir(dd) else []
        except OSError:
            return rep
        cut = now - 30 * 86400
        rp = self.config.report_prefix or "识海"
        prefixes = (rp + "晨报-", rp + "-", "识海晨报-", "识海-")
        for name in names:
            if not any(name.startswith(pf) for pf in prefixes):
                continue
            p = os.path.join(dd, name)
            try:
                if os.path.getmtime(p) < cut:
                    os.remove(p)
                    rep["export_removed"] += 1
            except OSError:
                pass
        return rep

    # ---------- 提及刷新与高精度规则抽取 ----------

    def _mentions(self, q, ans, now):
        text = (q or "") + (ans or "")
        if len(text) < 2:
            return []
        hits = []
        for f in self.all_active(now):
            if f["text"] in text:
                self.mention(f["fid"], now)
                hits.append(f["fid"])
        if len(hits) >= 2:
            self._cooccur_edges(hits, now)
        return hits

    def _rules(self, q, now, _add=None):
        if not q:
            return
        if any(w in q for w in _UNCERTAIN_WORDS):
            return
        _put = _add or self.add
        m = _BIRTHDAY_RE.search(q)
        if m:
            _put("生日是" + m.group("v"), kind="hard", topic="birthday",
                 source="rule", quote=m.group(0), q=q, now=now)
        m = _ALLERGY_RE.search(q)
        if m:
            x = re.sub(r"[了呢啊哦嘛]$", "", m.group("x"))
            _put("对" + x + "过敏", kind="hard", topic="allergy:" + x,
                 source="rule", quote=m.group(0), q=q, now=now)
        m = _PREF_RE.search(q)
        if m:
            x = re.sub(r"[了呢啊哦嘛]$", "", m.group("x"))
            stem = ("不吃" if m.group("eat") or "喜欢" not in m.group("neg")
                    else "不喜欢")
            _put(stem + x, kind="general", topic="pref:" + x,
                 source="rule", quote=m.group(0), q=q, now=now)
        m = _STUDY_RE.search(q)
        if m:
            _put("在学" + re.sub(r"[了呢啊哦嘛]$", "", m.group("v")),
                 kind="general", source="rule", quote=m.group(0), q=q, now=now)
        m = _PET_RE.search(q)
        if m:
            _put("养了" + re.sub(r"[了呢啊哦嘛]$", "", m.group("v")),
                 kind="general", source="rule", quote=m.group(0), q=q, now=now)
        m = _DUE_RE.search(q)
        if m:
            due = _parse_due(m.group("when"), now)
            if due:
                _put(m.group("v") + "（" + m.group("when") + "）",
                     kind="general", source="rule", due=due,
                     quote=m.group(0), q=q, now=now)
        m = _DUE_ENTRUST_RE.search(q)
        if m:
            due = _parse_due(m.group("when"), now)
            if due:
                _put(m.group("v") + "（" + m.group("when") + "）",
                     kind="general", source="rule", due=due,
                     quote=m.group(0), q=q, now=now)

    # ---------- 旧 profile.json 迁移 ----------

    def _migrate_profile(self, data_dir):
        if not data_dir:
            return
        path = os.path.join(data_dir, "profile.json")
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                facts = (json.load(f) or {}).get("facts") or []
        except Exception as e:
            self._log("profile.json 读取失败(%s)，保留原文件不迁移"
                      % e.__class__.__name__)
            return
        n = 0
        for x in facts:
            s = str(x.get("text") if isinstance(x, dict) else x).strip()
            if len(s) < 2:
                continue
            cat = (str(x.get("cat") or "event") if isinstance(x, dict) else (
                "person" if s.startswith("用户叫") else
                "pref" if s.startswith("喜欢") else "event"
            ))
            kind = CAT_MAP.get(cat, "temp")
            ts = x.get("ts", "") if isinstance(x, dict) else ""
            first = time.time()
            if ts:
                try:
                    first = time.mktime(time.strptime(
                        "%s-%s" % (time.strftime("%Y"), ts), "%Y-%m-%d"
                    ))
                except ValueError:
                    pass
            topic = None
            if kind == "hard" and s.startswith("用户叫"):
                topic = "person"
            elif cat == "pref" and s.startswith("喜欢"):
                topic = "pref:" + s[2:]
            self.add(s, kind=kind, topic=topic, source="migrate", now=first)
            n += 1
        try:
            os.replace(path, path + ".imported")
            self._log("旧 profile.json 已迁移(%d条) → memory.db，原文件改名 .imported"
                      % n)
        except OSError:
            self._log("profile.json 改名失败，可能重复迁移，跳过")

    # ---------- 备份 / 元数据 / 体检 ----------

    def backup(self, keep=7, now=None):
        """SQLite backup API 快照 + 可选双写第二位置，滚动保留 keep 份。"""
        try:
            bdir = os.path.join(os.path.dirname(self.db_path), "backup")
            os.makedirs(bdir, exist_ok=True)
            name = time.strftime(
                "memory-%Y%m%d-%H%M%S.db",
                time.localtime(now if now is not None else time.time()),
            )
            dst = os.path.join(bdir, name)
            with self._lock:
                src = self._open()
                try:
                    out = sqlite3.connect(dst)
                    try:
                        src.backup(out)
                    finally:
                        out.close()
                finally:
                    src.close()
            snaps = sorted(n for n in os.listdir(bdir) if n.startswith("memory-"))
            for n in snaps[:-keep]:
                try:
                    os.remove(os.path.join(bdir, n))
                except OSError:
                    pass
            if self._backup_dir:
                try:
                    os.makedirs(self._backup_dir, exist_ok=True)
                    dst2 = os.path.join(self._backup_dir, name)
                    shutil.copy2(dst, dst2)
                    snaps2 = sorted(
                        n for n in os.listdir(self._backup_dir)
                        if n.startswith("memory-")
                    )
                    for n in snaps2[:-keep]:
                        try:
                            os.remove(os.path.join(self._backup_dir, n))
                        except OSError:
                            pass
                    self._log("备份双写 → %s" % self._backup_dir)
                except OSError as e:
                    self._log("备份双写失败(%s)" % e.__class__.__name__)
            self._log("备份完成 %s" % name)
            return dst
        except Exception as e:
            self._log("备份失败(%s)" % e.__class__.__name__)
            return ""

    def schema_ver(self):
        with self._lock:
            c = self._open()
            try:
                r = c.execute(
                    "SELECT v FROM meta WHERE k='schema_ver'"
                ).fetchone()
                return r[0] if r else None
            finally:
                c.close()

    def meta_get(self, key, default=None):
        with self._lock:
            c = self._open()
            try:
                r = c.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
                return r[0] if r else default
            finally:
                c.close()

    def meta_set(self, key, value):
        with self._lock:
            c = self._open()
            try:
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                    (key, str(value)),
                )
                c.commit()
            finally:
                c.close()

    def health(self):
        try:
            with self._lock:
                c = self._open()
                try:
                    ev = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                    fa = c.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
                    act = c.execute(
                        "SELECT COUNT(*) FROM facts WHERE state='active'"
                    ).fetchone()[0]
                finally:
                    c.close()
            return {"ok": True, "events": ev, "facts": fa, "active": act,
                    "db": self.db_path}
        except Exception as e:
            return {"ok": False, "err": "%s: %s" % (e.__class__.__name__, e)}

    def doctor(self, now=None):
        """体检（只报告不修）。"""
        rep = {"ok": True, "issues": []}
        h = self.health()
        if not h.get("ok"):
            return {"ok": False, "issues": [h.get("err", "库打不开")]}
        with self._lock:
            c = self._open()
            try:
                last_forget = c.execute(
                    "SELECT MAX(id) FROM events WHERE kind='forget_all'"
                ).fetchone()[0] or 0
                expected = c.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='fact_add' AND id>?",
                    (last_forget,),
                ).fetchone()[0]
                live = c.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
                if live != expected:
                    rep["issues"].append(
                        "facts(%d) 与事件流预期(%d)不符，下次启动自动重放修复"
                        % (live, expected)
                    )
                zombies = c.execute(
                    "SELECT COUNT(*) FROM edges e WHERE NOT EXISTS "
                    "(SELECT 1 FROM facts f WHERE f.fid=e.a_fid) OR NOT EXISTS "
                    "(SELECT 1 FROM facts f WHERE f.fid=e.b_fid)"
                ).fetchone()[0]
                if zombies:
                    rep["issues"].append(
                        "%d 条僵尸联想边（指向已消失的事实，重放后自清）" % zombies
                    )
                multi = c.execute(
                    "SELECT COUNT(*) FROM (SELECT topic FROM facts "
                    "WHERE state='active' AND topic IS NOT NULL "
                    "GROUP BY topic HAVING COUNT(*)>1)"
                ).fetchone()[0]
                if multi:
                    rep["issues"].append(
                        "%d 个主题存在多条现行事实（同 topic 应只一条，外力改动征兆）"
                        % multi
                    )
                rep["quick_check"] = c.execute("PRAGMA quick_check").fetchone()[0]
                if rep["quick_check"] != "ok":
                    rep["issues"].append(
                        "库完整性 quick_check=%s（下次启动重放自愈）"
                        % rep["quick_check"]
                    )
            finally:
                c.close()
        ddir = os.path.dirname(self.db_path)
        for key, p in (("db_mb", self.db_path), ("wal_mb", self.db_path + "-wal"),
                       ("shadow_mb", self.shadow_path())):
            try:
                rep[key] = (round(os.path.getsize(p) / 1048576.0, 2)
                            if os.path.exists(p) else 0)
            except OSError:
                rep[key] = 0
        if rep["shadow_mb"] > 5:
            rep["issues"].append(
                "影子日志 %.1fMB 偏大（跑 python -m shihai prune）"
                % rep["shadow_mb"]
            )
        for key, sub in (("raw_files", "memory_raw"),
                         ("snapshot_files", "memory_snapshot"),
                         ("export_files", "export")):
            try:
                rep[key] = len(list(os.listdir(os.path.join(ddir, sub))))
            except OSError:
                rep[key] = 0
        fs = self.all_active(now)
        stale = [f for f in fs if f["kind"] != "hard" and f["score"] < FLOOR]
        if stale:
            rep["issues"].append(
                "%d 条事实分数低于门槛（不再注入，保留在库）" % len(stale)
            )
        rep["active"] = len(fs)
        rep["schema"] = self.schema_ver()
        return rep

    # ---------- 影子通道 / 裁决四操作 / 转正 ----------

    def shadow_write(self, cands, now=None):
        """候选过门后仅落影子日志，永不直接碰 facts/events。"""
        now = now if now is not None else time.time()
        acc = rej = 0
        items = []
        with self._shadow_lock:
            actives = {f["text"] for f in self.all_active(now)}
            for c in cands:
                text = (c.get("text") or "").strip().rstrip("。，！")
                reason = self.gate(text)
                if not reason and text in actives:
                    reason = "dup"
                if not reason:
                    acc += 1
                else:
                    rej += 1
                items.append({
                    "text": text, "kind": c.get("kind"),
                    "topic": c.get("topic"), "ok": not reason,
                    "reason": reason, "verdict": c.get("verdict", "UNDECIDED"),
                    "similar_fid": c.get("similar_fid"),
                    "similar_text": c.get("similar_text"),
                    "due": c.get("due"),
                })
            try:
                p = self.shadow_path()
                os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
                with open(p, "a", encoding="utf-8") as f:
                    f.write(json.dumps(
                        {"ts": now, "accepted": acc, "rejected": rej,
                         "items": items},
                        ensure_ascii=False,
                    ) + "\n")
            except OSError as e:
                self._log("影子日志写失败(%s)" % e.__class__.__name__)
        return acc, rej

    def shadow_report(self, days=3, now=None):
        path = self.shadow_path()
        try:
            with self._shadow_lock:
                with open(path, encoding="utf-8") as f:
                    recs = []
                    for x in f:
                        if not x.strip():
                            continue
                        try:
                            recs.append(json.loads(x))
                        except ValueError:
                            continue
        except FileNotFoundError:
            return {"runs": 0, "accepted": 0, "rejected": 0}
        except Exception as e:
            return {"runs": 0, "err": "%s: %s" % (e.__class__.__name__, e)}
        cut = (now if now is not None else time.time()) - days * 86400.0
        recs = [r for r in recs if r.get("ts", 0) >= cut]
        acc = sum(r.get("accepted", 0) for r in recs)
        rej = sum(r.get("rejected", 0) for r in recs)
        reasons, samples, verdicts, n_approved = {}, [], {}, 0
        for r in recs:
            for it in r.get("items", []):
                v = it.get("verdict") or "UNDECIDED"
                verdicts[v] = verdicts.get(v, 0) + 1
                if it.get("approved"):
                    n_approved += 1
                if not it.get("ok"):
                    reasons[it.get("reason") or "?"] = (
                        reasons.get(it.get("reason") or "?", 0) + 1
                    )
                elif len(samples) < 8:
                    samples.append(it["text"])
        return {
            "runs": len(recs), "accepted": acc, "rejected": rej,
            "accept_rate": round(acc / max(1, acc + rej), 3),
            "reject_reasons": reasons, "samples": samples,
            "verdicts": verdicts, "approved": n_approved,
        }

    def _topic_of(self, fid):
        with self._lock:
            c = self._open()
            try:
                r = c.execute(
                    "SELECT topic FROM facts WHERE fid=?", (fid,)
                ).fetchone()
                return r[0] if r else None
            finally:
                c.close()

    def adjudicate(self, cands, llm_fn=None, now=None):
        """裁决四操作：ADD / UPDATE / SUPERSEDE / NOOP / UNDECIDED（全程锁外网络）。"""
        now = now if now is not None else time.time()
        for c in cands:
            c.setdefault("verdict", "UNDECIDED")
            c.setdefault("similar", 0.0)
        try:
            actives = self.all_active(now)
        except Exception:
            return cands
        if not actives:
            for c in cands:
                c["verdict"] = "ADD"
            return cands
        try:
            vecs = self._embed(
                [c.get("text") or "" for c in cands]
                + [f["text"] for f in actives]
            )
            if not vecs or len(vecs) < len(cands) + len(actives):
                return cands
        except Exception as e:
            self._log("裁决相似度不可用(%s)，候选留影子" % e.__class__.__name__)
            return cands
        ask = []
        n = len(cands)
        for i, c in enumerate(cands):
            best_s, best_f = 0.0, None
            for v, f in zip(vecs[n:], actives):
                s = _cos(vecs[i], v)
                if s > best_s:
                    best_s, best_f = s, f
            c["similar"] = round(best_s, 4)
            if best_f:
                c["similar_fid"], c["similar_text"] = best_f["fid"], best_f["text"]
            if best_s >= _ADJ_NOOP:
                c["verdict"] = "NOOP"
            elif best_s >= _ADJ_ASK:
                ask.append((i, c))
            else:
                c["verdict"] = "ADD"
        if ask and llm_fn:
            try:
                lines = [
                    "%d. 新：「%s」 旧：「%s」"
                    % (j, c["text"], c["similar_text"] or "?")
                    for j, (_i, c) in enumerate(ask)
                ]
                ops = {
                    v["i"]: v["op"]
                    for v in _parse_verdicts(llm_fn(_ADJUDICATE_PROMPT + "\n".join(lines)))
                }
                for j, (_i, c) in enumerate(ask):
                    if j in ops:
                        c["verdict"] = ops[j]
            except Exception as e:
                self._log("LLM 裁决失败(%s)，中间带候选留待人工"
                          % e.__class__.__name__)
        return cands

    def _shadow_load_unlocked(self):
        try:
            with open(self.shadow_path(), encoding="utf-8") as f:
                out = []
                for x in f:
                    if not x.strip():
                        continue
                    try:
                        out.append(json.loads(x))
                    except ValueError:
                        continue
                return out
        except FileNotFoundError:
            return []
        except Exception as e:
            self._log("影子日志读取失败(%s)" % e.__class__.__name__)
            return []

    def _shadow_load(self):
        with self._shadow_lock:
            return self._shadow_load_unlocked()

    def shadow_pending(self, now=None):
        """过门未转正的影子候选：[(批内序号, 条目)]。"""
        return [
            (bi, it)
            for bi, r in enumerate(self._shadow_load())
            for it in r.get("items", [])
            if it.get("ok") and not it.get("approved")
        ]

    def approve_shadow(self, ids=None, now=None):
        """影子转正（幂等）：返回 (落库数, 跳过数)。"""
        now = now if now is not None else time.time()
        with self._shadow_lock:
            recs = self._shadow_load_unlocked()
            if not recs:
                return 0, 0
            pend = [
                (bi, it)
                for bi, r in enumerate(recs)
                for it in r.get("items", [])
                if it.get("ok") and not it.get("approved")
            ]
            todo = (
                pend if ids is None
                else [pend[i] for i in ids
                      if isinstance(i, int) and 0 <= i < len(pend)]
            )
            ok = skip = 0
            for _bi, it in todo:
                op = it.get("verdict")
                if op == "NOOP":
                    if it.get("similar_fid"):
                        self.mention(it["similar_fid"], now)
                    it["approved"] = "mention"
                    ok += 1
                    continue
                if (op in ("UPDATE", "SUPERSEDE") and not it.get("topic")
                        and it.get("similar_fid")):
                    it["topic"] = self._topic_of(it["similar_fid"])
                if op in ("ADD", "UPDATE", "SUPERSEDE") or ids is not None:
                    res = self.add(
                        it["text"], kind=it.get("kind") or "general",
                        topic=it.get("topic"), source="model", now=now,
                        due=it.get("due"),
                    )
                    if res[0]:
                        it["approved"] = "add"
                        ok += 1
                    else:
                        it["approved"] = "rejected:" + (res[1] or "?")
                        skip += 1
                else:
                    skip += 1
            try:
                _atomic_write_text(
                    self.shadow_path(),
                    "".join(
                        json.dumps(r, ensure_ascii=False) + "\n" for r in recs
                    ),
                )
            except OSError as e:
                self._log("影子日志回写失败(%s)" % e.__class__.__name__)
        if ok:
            self._log("影子转正 %d 条（跳过 %d）" % (ok, skip))
        return ok, skip

    # ---------- 审计 / Markdown 快照 / 晨报 / 夜班 ----------

    def audit(self, days=30, now=None):
        """审计：把原文日志按当前抽取规则重放，与库内比对。"""
        now = now if now is not None else time.time()
        cut = now - days * 86400
        recs = []
        try:
            rd = self.raw_dir()
            for name in sorted(os.listdir(rd) if os.path.isdir(rd) else []):
                try:
                    with open(os.path.join(rd, name), encoding="utf-8") as f:
                        for line in f:
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            q = (rec.get("q") or "").strip()
                            if q and rec.get("ts", 0) >= cut:
                                recs.append((rec["ts"], q))
                except OSError:
                    continue
        except OSError:
            pass
        cands = []
        seen = set()

        def _recorder(text, kind="general", topic=None, source="audit",
                      quote="", q="", now=None, force=False, due=None,
                      trust=None):
            if text not in seen:
                seen.add(text)
                cands.append((text, q))
            return True, "", []

        for ts, q in recs:
            try:
                self._rules(q, ts, _add=_recorder)
            except Exception:
                continue
        with self._lock:
            c = self._open()
            try:
                actives = {
                    r[0] for r in c.execute(
                        "SELECT text FROM facts WHERE state='active'"
                    ).fetchall()
                }
                tombs = {
                    r[0] for r in c.execute(
                        "SELECT text FROM facts WHERE state='tombstoned'"
                    ).fetchall()
                }
            finally:
                c.close()
        covered, forgotten, missing = [], [], []

        def _in_pool(text, pool):
            return any(text in a or a in text for a in pool)

        for text, q in cands:
            if _in_pool(text, actives):
                covered.append(text)
            elif _in_pool(text, tombs):
                forgotten.append(text)
            else:
                missing.append({"text": text, "q": q})
        rule_src = [f["text"] for f in self.all_active(now) if f["source"] == "rule"]
        extra = [t for t in rule_src if t not in covered and t not in forgotten]
        return {
            "window_days": days, "raw_turns": len(recs),
            "candidates": len(cands), "covered": covered,
            "forgotten": forgotten, "missing": missing,
            "extra_rule_facts": extra,
        }

    def snapshot_markdown(self, now=None):
        """把现行层事实按主题折叠成 memory_snapshot/<主题>.md。"""
        now = now if now is not None else time.time()
        fs = self.all_active(now)
        d = self.snapshot_dir()
        try:
            os.makedirs(d, exist_ok=True)
            for name in os.listdir(d):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass
            by_topic = {}
            for f in fs:
                by_topic.setdefault(_hub_label(f["topic"]), []).append(f)
            for label, items in by_topic.items():
                path = os.path.join(d, _safe_name(label) + ".md")
                lines = [
                    "# %s" % label,
                    "",
                    "> 更新于 %s · %d 条" % (
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(now)),
                        len(items),
                    ),
                    "",
                ]
                for f in sorted(items, key=lambda x: -x["score"]):
                    lines.append("- %s" % f["text"])
                    meta = "%s · %s · 分数 %.2f · 首次 %s" % (
                        f["kind"], f["source"], f["score"],
                        time.strftime("%y-%m-%d", time.localtime(f["first_ts"])),
                    )
                    if f.get("pinned"):
                        meta += " · 📌"
                    lines.append("  - `%s`" % meta)
                    if f.get("quote"):
                        lines.append("  > 原话：「%s」" % f["quote"])
                lines.append("")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
            return d
        except OSError as e:
            self._log("记忆快照写失败(%s)" % e.__class__.__name__)
            return ""

    def morning_report(self, now=None, backup_path="", snapshot_dir=""):
        """生成晨报 Markdown，落 export/<prefix>晨报-YYYYMMDD.md。"""
        now = now if now is not None else time.time()
        try:
            shadow = self.shadow_report(days=1, now=now)
            pend = self.shadow_pending()
            doc = self.doctor(now)
            reviews = self.review_queue(now)
            up = self.upcoming(now, 7)
            rp = self.config.report_prefix or "识海"
            lines = [
                "# %s · 晨报" % rp,
                "",
                time.strftime("> 整理于 %Y-%m-%d %H:%M · "),
                "",
                "## 昨夜整理",
                "- 备份：%s" % (os.path.basename(backup_path)
                                 if backup_path else "（未执行）"),
            ]
            if snapshot_dir:
                try:
                    n = len([x for x in os.listdir(snapshot_dir)
                             if x.endswith(".md")])
                    lines.append(
                        "- Markdown 快照：%d 个主题（memory_snapshot/）" % n
                    )
                except OSError:
                    pass
            lines.append(
                "- 影子抽取：通过 %d · 拦下 %d · 裁决分布 %s"
                % (shadow.get("accepted", 0), shadow.get("rejected", 0),
                   shadow.get("verdicts") or "—")
            )
            issues = doc.get("issues") or []
            lines.append("- 体检：%s" % ("；".join(issues) if issues else "无异常"))
            lines.append("")
            if pend:
                lines.append("## 待确认（影子转正队列）")
                for i, (_bi, it) in enumerate(pend[:10]):
                    lines.append("- %d. [%s] %s%s" % (
                        i, it.get("verdict") or "?", it["text"],
                        ("（相似旧条：%s）" % it["similar_text"])
                        if it.get("similar_text") else "",
                    ))
                lines.append("")
                lines.append(
                    "> 点头：`python -m shihai shadow-approve all`"
                    " 或 `shadow-approve 序号…`"
                )
                lines.append("")
            if reviews:
                lines.append("## 值得自然带回（间隔重复到期）")
                for r in reviews[:5]:
                    lines.append("- %s" % r["text"])
                lines.append("")
            if up:
                lines.append("## 近期要紧事")
                for s in up[:5]:
                    lines.append("- " + s)
                lines.append("")
            rc = self.recap(now=now)
            if rc:
                lines.append("## 昨日对话回顾")
                lines.append("- %s 聊了 %d 轮（%s）"
                             % (rc["date"], rc["turns"], rc["span"]))
                if rc["quotes"]:
                    lines.append("- 聊过：" + "；".join(
                        "『%s』" % q for q in rc["quotes"]
                    ))
                lines.append("")
            dd = os.path.join(os.path.dirname(self.db_path), "export")
            os.makedirs(dd, exist_ok=True)
            path = os.path.join(
                dd, "%s晨报-%s.md" % (
                    rp, time.strftime("%Y%m%d", time.localtime(now))
                ),
            )
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            return path
        except Exception as e:
            self._log("晨报生成失败(%s)" % e.__class__.__name__)
            return ""

    def night_shift(self, now=None, shadow_fn=None):
        """夜班序列：备份→影子抽取→复习排期→快照→原文清理+prune→[周日integrity]→晨报。"""
        now = now if now is not None else time.time()
        rep = {"backup": self.backup(now=now)}
        if shadow_fn:
            try:
                rep["shadow"] = shadow_fn()
            except Exception as e:
                self._log("夜班影子抽取失败(%s)" % e.__class__.__name__)
                rep["shadow"] = None
        try:
            with self._lock:
                c = self._open()
                try:
                    rep["reviews"] = self._schedule_reviews(c, now)
                    c.commit()
                finally:
                    c.close()
        except Exception as e:
            self._log("复习排期失败(%s)" % e.__class__.__name__)
            rep["reviews"] = 0
        rep["snapshot"] = self.snapshot_markdown(now=now)
        try:
            self._raw_cleanup(30)
            rep["prune"] = self.prune_storage(now=now)
        except Exception:
            pass
        try:
            if time.localtime(now).tm_wday == 6:
                with self._lock:
                    c = self._open()
                    try:
                        row = c.execute("PRAGMA integrity_check").fetchone()
                        if row and row[0] != "ok":
                            self._log("库完整性异常：%s" % row[0])
                            rep["integrity"] = row[0]
                        else:
                            rep["integrity"] = "ok"
                    finally:
                        c.close()
        except Exception:
            pass
        rep["morning"] = self.morning_report(
            now=now, backup_path=rep["backup"], snapshot_dir=rep["snapshot"]
        )
        self._log(
            "夜班完成：备份%s · 排期%d · 晨报%s"
            % ("✓" if rep["backup"] else "✗", rep.get("reviews", 0),
               "✓" if rep["morning"] else "✗")
        )
        return rep

    # ---------- 迁移与导出 ----------

    def export_jsonl(self, path=None):
        """全量事件流迁移导出。返回 (路径, 条数)。"""
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT id,ts,kind,fid,data FROM events ORDER BY id"
                ).fetchall()
            finally:
                c.close()
        if not path:
            dd = os.path.join(os.path.dirname(self.db_path), "export")
            os.makedirs(dd, exist_ok=True)
            rp = self.config.report_prefix or "识海"
            path = os.path.join(
                dd, time.strftime("%s迁移-%%Y%%m%%d-%%H%%M.jsonl" % rp)
            )
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for rid, ts, kind, fid, data in rows:
                f.write(json.dumps(
                    {"id": rid, "ts": ts, "kind": kind,
                     "fid": fid, "data": data},
                    ensure_ascii=False,
                ) + "\n")
        self._log("迁移导出 %d 条事件 → %s" % (len(rows), path))
        return path, len(rows)

    def import_jsonl(self, path):
        """幂等导入事件流 JSONL 并全量重放。返回 (导入条数, 重放后 facts 条数)。"""
        n = 0
        with self._lock:
            c = self._open()
            try:
                have = {
                    r[0] for r in c.execute("SELECT id FROM events").fetchall()
                }
                with open(path, encoding="utf-8") as f:
                    for line in f:
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        if r.get("id") in have:
                            continue
                        c.execute(
                            "INSERT INTO events(id,ts,kind,fid,data) "
                            "VALUES(?,?,?,?,?)",
                            (r["id"], r["ts"], r["kind"],
                             r.get("fid") or "", r.get("data") or "{}"),
                        )
                        n += 1
                self._replay(c)
                c.commit()
                fa = c.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            finally:
                c.close()
        self._log("迁移导入 %d 条事件，重放 facts %d 条" % (n, fa))
        return n, fa

    def export(self, path=None, now=None):
        """渲染 Markdown 导出报告，返回路径。"""
        now = now if now is not None else time.time()
        fs = self.all_active(now)
        with self._lock:
            c = self._open()
            try:
                gone = c.execute(
                    "SELECT text,kind,state,superseded_by,first_ts FROM facts "
                    "WHERE state!='active' ORDER BY last_ts DESC"
                ).fetchall()
                fid2text = dict(c.execute("SELECT fid,text FROM facts").fetchall())
            finally:
                c.close()
        due = self.upcoming(now, 7)
        rp = self.config.report_prefix or "识海"
        if not path:
            dd = os.path.join(os.path.dirname(self.db_path), "export")
            os.makedirs(dd, exist_ok=True)
            path = os.path.join(
                dd, time.strftime("%s-%%Y%%m%%d-%%H%%M.md" % rp)
            )
        lines = [
            "# %s · 记忆导出" % rp,
            "",
            time.strftime("> 导出于 %Y-%m-%d %H:%M · "),
            "> 活跃 %d 条 · 消亡 %d 条 · 待办 %d 条"
            % (len(fs), len(gone), len(due)),
            "",
        ]
        by_kind = {}
        for f in fs:
            by_kind.setdefault(f["kind"], []).append(f)
        for kind, title in (("hard", "硬事实（永不遗忘）"), ("general", "一般"),
                            ("note", "笔记"), ("temp", "临时")):
            if not by_kind.get(kind):
                continue
            lines.append("## %s" % title)
            for f in by_kind[kind]:
                d = time.strftime("%m-%d", time.localtime(f["first_ts"]))
                lines.append(
                    "- %s · 分数 %.2f · 首次 %s · 被想起 %d 次"
                    % (f["text"], f["score"], d, f["mentions"])
                )
            lines.append("")
        if gone:
            lines.append("## 已忘 / 被顶掉")
            for text, _kind, state, sup_by, _ft in gone:
                why = (
                    ("被「%s」顶掉" % fid2text.get(sup_by, sup_by or "?"))
                    if state == "superseded" else "已作废"
                )
                lines.append("- ~~%s~~（%s）" % (text, why))
            lines.append("")
        if due:
            lines.append("## 快到期的待办")
            for s in due:
                lines.append("- " + s)
            lines.append("")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self._log("记忆已导出：%s" % path)
        return path

    # ---------- 主动想起与预告 ----------

    def due_preview(self, now=None, horizon_h=24, min_h=2):
        """未来 horizon_h 小时内到点且未预告过的约定。"""
        now = now if now is not None else time.time()
        lo, hi = now + min_h * 3600, now + horizon_h * 3600
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT fid,text,due FROM facts WHERE state='active' "
                    "AND due IS NOT NULL AND due>? AND due<=? ORDER BY due",
                    (lo, hi),
                ).fetchall()
                out = []
                for fid, text, due in rows:
                    pre = c.execute(
                        "SELECT v FROM meta WHERE k=?", ("pre:" + fid,)
                    ).fetchone()
                    if pre and abs(float(pre[0]) - due) < 60:
                        continue
                    out.append({
                        "fid": fid, "text": text, "due": due,
                        "when": _fmt_when(due, now),
                    })
                return out
            finally:
                c.close()

    def mark_pre(self, fid, due, now=None):
        with self._lock:
            c = self._open()
            try:
                c.execute(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                    ("pre:" + fid, str(due)),
                )
                c.commit()
            finally:
                c.close()

    def upcoming(self, now=None, horizon_days=2):
        """快到期的约定 + 7 天内生日，返回人话串列表。"""
        now = now if now is not None else time.time()
        horizon = now + horizon_days * 86400
        out = []
        with self._lock:
            c = self._open()
            try:
                rows = c.execute(
                    "SELECT text,due FROM facts WHERE state='active' "
                    "AND due IS NOT NULL AND due>? AND due<=? ORDER BY due",
                    (now - 6 * 3600, horizon),
                ).fetchall()
            finally:
                c.close()
        out.extend(text for text, _due in rows)
        for f in self.all_active(now):
            if f["topic"] != "birthday":
                continue
            m = re.search(r"(\d{1,2})月(\d{1,2})日?", f["text"])
            if not m:
                continue
            lt = time.localtime(now)
            try:
                b = time.mktime((lt.tm_year, int(m.group(1)), int(m.group(2)),
                                 9, 0, 0, 0, 0, -1))
                if b <= now:
                    b = time.mktime((lt.tm_year + 1, int(m.group(1)),
                                     int(m.group(2)), 9, 0, 0, 0, 0, -1))
            except (ValueError, OverflowError):
                continue
            if b - now <= 7 * 86400:
                out.append("生日快到了（%s，还有 %d 天）"
                           % (m.group(0), max(1, round((b - now) / 86400))))
        return out

    # ---------- 星图数据（只读） ----------

    def graph(self, now=None):
        """星图数据：事实节点 + 主题枢纽 + 四类边（spoke/supersede/co/assoc）。"""
        now = now if now is not None else time.time()
        scale = 1.0
        ev_quotes = {}
        try:
            with self._lock:
                c = self._open()
                try:
                    scale = self._hl_scale(c)
                    rows = c.execute(
                        "SELECT fid,text,topic,kind,state,imp,mentions,"
                        "first_ts,last_ts,source,superseded_by,detail,pinned,quote "
                        "FROM facts"
                    ).fetchall()
                    for efid, edata in c.execute(
                        "SELECT fid, data FROM events WHERE kind='fact_add'"
                    ):
                        if not efid or not edata:
                            continue
                        try:
                            ed = json.loads(edata)
                            if isinstance(ed, dict):
                                qstr = (ed.get("quote") or ed.get("q") or "").strip()
                                if qstr:
                                    ev_quotes[efid] = qstr
                        except Exception:
                            pass
                    assoc = c.execute(
                        "SELECT a_fid,b_fid,strength,rel FROM edges "
                        "ORDER BY strength DESC"
                    ).fetchall()
                finally:
                    c.close()
        except Exception as e:
            self._log("星图数据失败(%s)" % e.__class__.__name__)
            return {
                "nodes": [], "edges": [],
                "stats": {"active": 0, "dead": 0, "pinned": 0, "by_kind": {}},
            }
        nodes, edges, hubs = [], [], {}
        day_map, topic_of, by_kind = {}, {}, {}
        active = dead = 0
        for (fid, text, topic, kind, state, imp, mentions, first_ts, last_ts,
             source, sup_by, _detail, pinned, f_quote) in rows:
            f = {"fid": fid, "kind": kind, "imp": imp, "last_ts": last_ts,
                 "pinned": pinned or 0}
            quote_val = ev_quotes.get(fid) or (f_quote or "").strip()
            nodes.append({
                "id": fid, "type": "fact", "text": text, "kind": kind,
                "state": state, "score": round(strength(f, now, scale), 4),
                "dscore": round(detail_score(f, now), 4),
                "first_ts": first_ts, "last_ts": last_ts,
                "source": source, "mentions": mentions,
                "superseded_by": sup_by or "",
                "pinned": bool(pinned), "topic": topic or "",
                "quote": quote_val,
            })
            if state == "active":
                active += 1
            else:
                dead += 1
            by_kind[kind] = by_kind.get(kind, 0) + 1
            hub = "hub:" + (topic or "杂记")
            hubs[hub] = _hub_label(topic)
            topic_of[fid] = topic or "杂记"
            edges.append({"a": fid, "b": hub, "kind": "spoke"})
            day_map.setdefault(
                time.strftime("%Y-%m-%d", time.localtime(first_ts)), []
            ).append(fid)
            if state == "superseded" and sup_by:
                edges.append({"a": fid, "b": sup_by, "kind": "supersede"})
        for hub_id, label in hubs.items():
            nodes.append({
                "id": hub_id, "type": "hub", "text": label,
                "kind": "hub", "state": "active", "score": 1.0,
            })
        for _day, fids in day_map.items():
            if len(fids) < 2:
                continue
            for i in range(len(fids)):
                for j in range(i + 1, len(fids)):
                    if topic_of[fids[i]] != topic_of[fids[j]]:
                        edges.append({"a": fids[i], "b": fids[j], "kind": "co"})
        for a_fid, b_fid, s, rel in assoc:
            edges.append({
                "a": a_fid, "b": b_fid, "kind": "assoc",
                "rel": rel or "semantic", "strength": round(s, 4),
            })
        pinned_cnt = sum(1 for r in rows if r[4] == "active" and r[12])
        return {
            "nodes": nodes, "edges": edges,
            "stats": {"active": active, "dead": dead, "pinned": pinned_cnt,
                      "by_kind": by_kind},
        }
