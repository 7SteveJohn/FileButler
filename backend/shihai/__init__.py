# -*- coding: utf-8 -*-
"""识海（Shihai）长期个人记忆系统。"""

from .adapters import (
    Embedder,
    FunctionLLM,
    LLMClient,
    NGramMockEmbedder,
    NullEmbedder,
    OllamaEmbedder,
    OllamaLLM,
    OpenAIEmbedder,
    OpenAILLM,
)
from .core import (
    CARD_BUDGET,
    CAT_MAP,
    DEFAULT_BOT_NAMES,
    DEFAULT_META_WORDS,
    FLOOR,
    HALF_LIFE,
    HL_CAP,
    HL_STEP,
    IMP,
    PROMOTE_MENTIONS,
    TRUST_WRITE,
    ShihaiConfig,
    ShihaiMemory,
    detail_score,
    parse_candidates,
    strength,
)
from .hub import ShihaiHub, validate_namespace
from .mcp_server import ShihaiMCPServer
from .orchestrator import (
    INLINE_MEMORY_INSTRUCTION,
    SHADOW_PROMPT,
    MemoryOrchestrator,
    NightShiftScheduler,
    RealtimeShadowTrigger,
    extract_inline_block,
    format_recall_speech,
    preview_stream_text,
)
from .server import create_server, start as start_server

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "ShihaiConfig",
    "ShihaiMemory",
    "ShihaiHub",
    "validate_namespace",
    "MemoryOrchestrator",
    "RealtimeShadowTrigger",
    "NightShiftScheduler",
    "SHADOW_PROMPT",
    "INLINE_MEMORY_INSTRUCTION",
    "extract_inline_block",
    "preview_stream_text",
    "format_recall_speech",
    "ShihaiMCPServer",
    "create_server",
    "start_server",
    "Embedder",
    "OllamaEmbedder",
    "OpenAIEmbedder",
    "NullEmbedder",
    "NGramMockEmbedder",
    "LLMClient",
    "OpenAILLM",
    "OllamaLLM",
    "FunctionLLM",
    "HALF_LIFE",
    "IMP",
    "FLOOR",
    "CARD_BUDGET",
    "PROMOTE_MENTIONS",
    "CAT_MAP",
    "HL_CAP",
    "HL_STEP",
    "TRUST_WRITE",
    "DEFAULT_BOT_NAMES",
    "DEFAULT_META_WORDS",
    "detail_score",
    "strength",
    "parse_candidates",
]
