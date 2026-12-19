"""知识库 2.0 识海内核：专题笔记本 · Obsidian 双链与语义反链 · 知识卡事件流 · 影子队列 · 知识星图。

设计原则：
1. 面向所有公开分发用户，零外部依赖、零本机硬编码路径。
2. 无 AI 模型（未装 Ollama 且无云端 API）时，所有组织、笔记、双链、手动知识卡、
   FTS 检索、星图浏览、台账管理与导出全部 100% 可用；接入模型后自动解锁语义关联、
   向量检索与影子队列自动提炼。
3. 事件溯源（kb_fact_events）：知识卡的增/改/钉/档位/替代/作废/恢复均记入事件流，
   原位改字永久保真逐字出处（quote + src_path + locator）。
"""
from backend import db
from backend import llm
from backend.knowledge import parsers

from . import _shared, collections, facts, graph, links, notes, shadow, vault
from ._shared import (
    FACT_TIERS,
    SHADOW_ACTIONS,
    _EXTRACT_FORMAT,
    _fact_to_dict,
    _try_embed_one,
    _vec_bytes,
)
from .collections import (
    create_collection,
    delete_collection,
    list_collections,
    set_collection_files,
)
from .facts import (
    _next_fid,
    _replay_events,
    add_fact,
    context_card,
    delete_fact_permanently,
    doctor,
    edit_fact,
    invalidate_fact,
    list_facts,
    pin_fact,
    purge_archived_facts,
    replay_facts,
    restore_fact,
    search_facts,
    set_fact_tier,
)
from .graph import (
    _CJK_RUN_RE,
    _EN_WORD_RE,
    _GRAPH_STOP_CHARS,
    _GRAPH_STOP_WORDS,
    _extract_graph_keywords,
    build_graph,
)
from .links import (
    _normalize_link_pair,
    _resolve_link_target,
    add_manual_link,
    remove_manual_link,
    sync_md_metadata,
)
from .notes import (
    _atomic_write_utf8,
    _is_under_kb_folders,
    _sync_after_md_write,
    export_facts_markdown,
    save_markdown_note,
    update_markdown_file,
)
from .shadow import (
    _ADJ_ASK,
    _ADJ_NOOP,
    _ADJ_PROMPT,
    _commit_candidate_fact,
    _cos_sim,
    _norm_quote_text,
    _parse_adj_op,
    adjudicate_candidate,
    approve_shadow,
    dismiss_shadow,
    enqueue_shadow,
    extract_shadow_from_qa,
    extract_shadow_from_scope,
    list_shadow,
    verify_quote,
)
from .vault import (
    file_chunks,
    file_outline,
    kb_tree,
    related_docs,
)

__all__ = [
    "FACT_TIERS",
    "SHADOW_ACTIONS",
    "db",
    "llm",
    "parsers",
    "_shared",
    "collections",
    "vault",
    "links",
    "facts",
    "shadow",
    "graph",
    "notes",
    "list_collections",
    "create_collection",
    "delete_collection",
    "set_collection_files",
    "kb_tree",
    "file_outline",
    "file_chunks",
    "sync_md_metadata",
    "related_docs",
    "add_fact",
    "edit_fact",
    "pin_fact",
    "set_fact_tier",
    "invalidate_fact",
    "restore_fact",
    "delete_fact_permanently",
    "purge_archived_facts",
    "list_facts",
    "search_facts",
    "replay_facts",
    "doctor",
    "list_shadow",
    "enqueue_shadow",
    "approve_shadow",
    "dismiss_shadow",
    "verify_quote",
    "adjudicate_candidate",
    "extract_shadow_from_qa",
    "extract_shadow_from_scope",
    "context_card",
    "add_manual_link",
    "remove_manual_link",
    "build_graph",
    "save_markdown_note",
    "update_markdown_file",
    "export_facts_markdown",
]
