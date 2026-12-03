# -*- coding: utf-8 -*-
"""模块级单实例兼容层：与原版 jarvis/memory.py API 1:1 对齐。

支持直接 `from shihai import compat as memory` 无缝替换旧版 `import memory`，
并保留 `SHIHAI_DATA_DIR`（优先）与旧环境变量 `JARVIS_DATA_DIR` / `AURIN_HOME` 兜底。
"""

import os
import sys

from .adapters import OllamaEmbedder
from .core import (
    CARD_BUDGET,
    CAT_MAP,
    FLOOR,
    HALF_LIFE,
    HL_CAP,
    HL_STEP,
    IMP,
    PROMOTE_MENTIONS,
    TRUST_WRITE,
    ShihaiConfig,
    ShihaiMemory,
    _atomic_write_text,
    _cos,
    _fmt_when,
    _hub_label,
    _pack_vec,
    _parse_due,
    _parse_verdicts,
    _safe_name,
    _trust_of,
    _unpack_vec,
    detail_score,
    parse_candidates,
    strength,
)

_DB = ""
_LOG = lambda *a: None
_BACKUP_DIR = ""
_AUX_KEEP = "0"
_OLLAMA_BASE = "http://127.0.0.1:11434"
_EMBED_MODEL = "bge-m3"
_ASSOC_ON = True
_ASSOC_THRESHOLD = 0.62
_SEM_MARGIN = 0.10
_RHY = {"key": None, "past": [0] * 24}

_INST = None
_LOCK = None
_RAW_LOCK = None
_MD_LOCK = None
_SHADOW_LOCK = None


def _default_embed(texts, timeout=20):
    emb = OllamaEmbedder(
        base=_OLLAMA_BASE, model=_EMBED_MODEL, keep_alive=_AUX_KEEP
    )
    return emb(texts, timeout=timeout)


_embed = _default_embed


class _CompatEmbedProxy:
    """将模块级 `_embed` 代理给 ShihaiMemory 实例，支持测试热替换 `compat._embed`。"""

    @property
    def model_name(self):
        return _EMBED_MODEL

    def __call__(self, texts, timeout=20):
        try:
            return _embed(texts, timeout=timeout)
        except TypeError:
            return _embed(texts)


def _sync_flags():
    if _INST is not None:
        _INST._assoc_on = bool(_ASSOC_ON)
        _INST._assoc_threshold = float(_ASSOC_THRESHOLD)
        _INST._sem_margin = float(_SEM_MARGIN)
        _INST._rhy = _RHY
        _INST._backup_dir = _BACKUP_DIR


def _ensure():
    if _INST is None:
        init(_cli_data_dir())
    _sync_flags()
    return _INST


def _cli_data_dir():
    env = os.environ.get("SHIHAI_DATA_DIR") or os.environ.get("JARVIS_DATA_DIR")
    if env:
        return env
    base = os.environ.get("AURIN_HOME") or os.getcwd()
    return os.path.join(base, "data")


def init(data_dir, logger=None, base=None, model=None, backup_dir=None,
         aux_keep_alive=None, id_prefix="jvs",
         bot_names=("你", "贾维斯", "您", "助手", "AI")):
    """初始化全局单实例兼容层（与原版 memory.init 签名兼容）。"""
    global _DB, _LOG, _OLLAMA_BASE, _EMBED_MODEL, _BACKUP_DIR, _AUX_KEEP
    global _INST, _LOCK, _RAW_LOCK, _MD_LOCK, _SHADOW_LOCK
    if logger:
        _LOG = logger
    if base:
        _OLLAMA_BASE = base.rstrip("/")
    if model:
        _EMBED_MODEL = model
    if backup_dir is not None:
        _BACKUP_DIR = backup_dir
    if aux_keep_alive is not None:
        _AUX_KEEP = aux_keep_alive
    cfg = ShihaiConfig(
        data_dir=data_dir,
        embedder=_CompatEmbedProxy(),
        ollama_base=_OLLAMA_BASE,
        embed_model=_EMBED_MODEL,
        aux_keep_alive=_AUX_KEEP,
        backup_dir=_BACKUP_DIR,
        logger=_LOG,
        bot_names=bot_names,
        id_prefix=id_prefix,
        assoc_enabled=_ASSOC_ON,
        assoc_threshold=_ASSOC_THRESHOLD,
        sem_margin=_SEM_MARGIN,
    )
    _INST = ShihaiMemory(cfg)
    _INST._rhy = _RHY
    _DB = _INST.db_path
    _LOCK = _INST._lock
    _RAW_LOCK = _INST._raw_lock
    _MD_LOCK = _INST._md_lock
    _SHADOW_LOCK = _INST._shadow_lock
    return _INST


def _open():
    return _ensure()._open()


def _gate(text):
    return _ensure().gate(text)


def _shadow_path():
    return _ensure().shadow_path()


def _raw_dir():
    return _ensure().raw_dir()


def _snapshot_dir():
    return _ensure().snapshot_dir()


def _sync_fact_md(fid, now=None):
    return _ensure()._sync_fact_md(fid, now=now)


def _build_assoc_edge(fid, text, topic=None):
    return _ensure()._build_assoc_edge(fid, text, topic=topic)


def _cooccur_edges(fids, now):
    return _ensure()._cooccur_edges(fids, now)


def _rules(q, now, _add=None):
    return _ensure()._rules(q, now, _add=_add)


def _raw_cleanup(keep_days=30):
    return _ensure()._raw_cleanup(keep_days=keep_days)


def _raw_log(q, ans, now):
    return _ensure()._raw_log(q, ans, now)


def _schedule_reviews(c, now):
    return _ensure()._schedule_reviews(c, now)


def praise():
    return _ensure().praise()


def complain():
    return _ensure().complain()


def add(*args, **kwargs):
    return _ensure().add(*args, **kwargs)


def mention(*args, **kwargs):
    return _ensure().mention(*args, **kwargs)


def check_due(*args, **kwargs):
    return _ensure().check_due(*args, **kwargs)


def mark_announced(*args, **kwargs):
    return _ensure().mark_announced(*args, **kwargs)


def restore(*args, **kwargs):
    return _ensure().restore(*args, **kwargs)


def set_tier(*args, **kwargs):
    return _ensure().set_tier(*args, **kwargs)


def edit_fid(*args, **kwargs):
    return _ensure().edit_fid(*args, **kwargs)


def pin(*args, **kwargs):
    return _ensure().pin(*args, **kwargs)


def review_queue(*args, **kwargs):
    return _ensure().review_queue(*args, **kwargs)


def emotional_memories(*args, **kwargs):
    return _ensure().emotional_memories(*args, **kwargs)


def live_note(*args, **kwargs):
    return _ensure().live_note(*args, **kwargs)


def forget_by_fid(*args, **kwargs):
    return _ensure().forget_by_fid(*args, **kwargs)


def restore_fid(*args, **kwargs):
    return _ensure().restore_fid(*args, **kwargs)


def forget(*args, **kwargs):
    return _ensure().forget(*args, **kwargs)


def forget_all():
    return _ensure().forget_all()


def card(*args, **kwargs):
    return _ensure().card(*args, **kwargs)


def all_active(*args, **kwargs):
    return _ensure().all_active(*args, **kwargs)


def named(*args, **kwargs):
    return _ensure().named(*args, **kwargs)


def by_topic_prefix(*args, **kwargs):
    return _ensure().by_topic_prefix(*args, **kwargs)


def recall(*args, **kwargs):
    return _ensure().recall(*args, **kwargs)


def note_mood(*args, **kwargs):
    return _ensure().note_mood(*args, **kwargs)


def observe_turn(*args, **kwargs):
    return _ensure().observe_turn(*args, **kwargs)


def raw_dates():
    return _ensure().raw_dates()


def raw_for_date(*args, **kwargs):
    return _ensure().raw_for_date(*args, **kwargs)


def raw_recent(*args, **kwargs):
    return _ensure().raw_recent(*args, **kwargs)


def rhythm(*args, **kwargs):
    return _ensure().rhythm(*args, **kwargs)


def rhythm_now(*args, **kwargs):
    return _ensure().rhythm_now(*args, **kwargs)


def predict(*args, **kwargs):
    return _ensure().predict(*args, **kwargs)


def recap(*args, **kwargs):
    return _ensure().recap(*args, **kwargs)


def prune_storage(*args, **kwargs):
    return _ensure().prune_storage(*args, **kwargs)


def backup(*args, **kwargs):
    return _ensure().backup(*args, **kwargs)


def schema_ver():
    return _ensure().schema_ver()


def meta_get(*args, **kwargs):
    return _ensure().meta_get(*args, **kwargs)


def meta_set(*args, **kwargs):
    return _ensure().meta_set(*args, **kwargs)


def health():
    return _ensure().health()


def doctor(*args, **kwargs):
    return _ensure().doctor(*args, **kwargs)


def shadow_write(*args, **kwargs):
    return _ensure().shadow_write(*args, **kwargs)


def shadow_report(*args, **kwargs):
    return _ensure().shadow_report(*args, **kwargs)


def adjudicate(*args, **kwargs):
    return _ensure().adjudicate(*args, **kwargs)


def shadow_pending(*args, **kwargs):
    return _ensure().shadow_pending(*args, **kwargs)


def approve_shadow(*args, **kwargs):
    return _ensure().approve_shadow(*args, **kwargs)


def audit(*args, **kwargs):
    return _ensure().audit(*args, **kwargs)


def snapshot_markdown(*args, **kwargs):
    return _ensure().snapshot_markdown(*args, **kwargs)


def morning_report(*args, **kwargs):
    return _ensure().morning_report(*args, **kwargs)


def night_shift(*args, **kwargs):
    return _ensure().night_shift(*args, **kwargs)


def export_jsonl(*args, **kwargs):
    return _ensure().export_jsonl(*args, **kwargs)


def import_jsonl(*args, **kwargs):
    return _ensure().import_jsonl(*args, **kwargs)


def export(*args, **kwargs):
    return _ensure().export(*args, **kwargs)


def due_preview(*args, **kwargs):
    return _ensure().due_preview(*args, **kwargs)


def mark_pre(*args, **kwargs):
    return _ensure().mark_pre(*args, **kwargs)


def upcoming(*args, **kwargs):
    return _ensure().upcoming(*args, **kwargs)


def graph(*args, **kwargs):
    return _ensure().graph(*args, **kwargs)
