"""kb_mind 共享常量、依赖解析、路径规范化、FTS 辅助与向量工具。"""
import math
import os
import re
import sys

from backend import db
from backend import llm
from backend.knowledge import parsers

_PKG_NAME = "backend.knowledge.kb_mind"

FACT_TIERS = ("core", "note", "temp")
SHADOW_ACTIONS = ("ADD", "UPDATE", "SUPERSEDE")

_EXTRACT_FORMAT = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "tier": {"type": "string", "enum": list(FACT_TIERS)},
            "text": {"type": "string"},
            "quote": {"type": "string"},
            "source_index": {"type": "integer"},
        },
        "required": ["topic", "tier", "text", "quote", "source_index"],
    },
}


def resolve_symbol(local_val, default_val, attr_name):
    """按 子模块 patch -> 顶层 kb_mind 包 patch -> 默认值 的顺序解析依赖，保障 monkeypatch 兼容。"""
    if local_val is not None and local_val is not default_val:
        return local_val
    pkg = sys.modules.get(_PKG_NAME)
    if pkg is not None:
        pkg_val = getattr(pkg, attr_name, default_val)
        if pkg_val is not default_val:
            return pkg_val
    return default_val


def get_db(local_db=None):
    return resolve_symbol(local_db, db, "db")


def get_llm(local_llm=None):
    return resolve_symbol(local_llm, llm, "llm")


def get_parsers(local_parsers=None):
    return resolve_symbol(local_parsers, parsers, "parsers")


def norm_abs_path(path):
    """规范化为绝对路径；空字符串返回空串。"""
    return os.path.abspath(path) if (path or "").strip() else ""


def norm_path_key(path):
    """用于字典键/集合比对的平台无关大小写规范路径。"""
    return os.path.normcase(path)


def clean_topic(topic):
    return (topic or "通用").strip()[:40] or "通用"


def clean_tier(tier):
    return tier if tier in FACT_TIERS else "note"


def clean_quote(quote, limit=500):
    return (quote or "").strip()[:limit]


def clean_locator(locator):
    return (locator or "").strip()[:80]


def fact_btext(topic, text, quote="", db_mod=None):
    """生成知识卡 FTS 分词检索文本。"""
    return get_db(db_mod).chunk_btext(f"{topic} {text} {quote}")


def sync_facts_fts(conn, db_mod=None):
    """校验并同步 kb_facts 与 kb_facts_fts 一致性。"""
    get_db(db_mod)._check_kb_facts_fts_consistency(conn)


def _vec_bytes(vec):
    if vec is None:
        return None
    import numpy as np
    return np.asarray(vec, dtype=np.float32).tobytes()


def _try_embed_one(text):
    """模型就绪时算向量（在 DB 写事务之外调用），不可用或异常返回 None。"""
    llm_mod = get_llm()
    if not text or not llm_mod.embed_available():
        return None
    try:
        return llm_mod.get_embed_client().embed_one(text)
    except Exception:
        return None


def _cos_sim(u, v):
    if not u or not v:
        return 0.0
    dot = sum(a * b for a, b in zip(u, v))
    nu = sum(a * a for a in u) ** 0.5
    nv = sum(b * b for b in v) ** 0.5
    if not (math.isfinite(dot) and math.isfinite(nu) and math.isfinite(nv)):
        return 0.0
    if nu < 1e-12 or nv < 1e-12:
        return 0.0
    r = dot / (nu * nv)
    return r if math.isfinite(r) else 0.0


def _norm_quote_text(s):
    return re.sub(r"\s+", "", (s or "").lower())


def _fact_to_dict(r):
    d = dict(r)
    d.pop("vec", None)
    d.pop("btext", None)
    d["pinned"] = bool(d.get("pinned"))
    return d
