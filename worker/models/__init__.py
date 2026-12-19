"""FileButler v2.0.0 统一可插拔多模态模型层。

模块组成：
- ``embed``：文本向量 ``EmbedProvider``（BGE-M3 / Qwen3-Embedding 0.6b & 4b /
  OpenAI 兼容 API / EmbeddingGemma 2 预留骨架）
- ``vision``：视觉图文 ``VisionEmbedProvider``（Chinese-CLIP ViT-B/16 /
  SigLIP 2 Base / Jina-CLIP v2 / EmbeddingGemma 2 视觉塔预留骨架）
- ``spaces``：``VectorSpaceRegistry``（``vector_space_id = "<provider>:<model>:<dim>"``，
  对接 ``knowledge.db`` ``vector_spaces`` 表，杜绝换模型混检）
- ``remote_catalog``：``/v1/models`` 24h TTL 缓存 + 能力分组过滤 +
  可选轻量远程 ``models.json`` 拉取（离线静默跳过、失败回落内置表）
"""
from worker.models.embed import (
    DEFAULT_QWEN3_QUERY_INSTRUCT,
    KNOWN_OPENAI_EMBED_SPECS,
    QWEN3_EMBED_VARIANTS,
    BgeM3Provider,
    EmbeddingGemma2Provider,
    EmbedProvider,
    OpenAICompatEmbedProvider,
    Qwen3EmbedProvider,
    create_embed_provider,
    format_instruct_query,
    l2_normalize,
    list_embed_providers,
    postprocess_vector,
)
from worker.models.remote_catalog import (
    CACHE_SETTING_KEY,
    DEFAULT_TTL_SECS,
    MANIFEST_CACHE_SETTING_KEY,
    OFFLINE_SETTING_KEY,
    builtin_catalog,
    classify_model_capability,
    clear_models_cache,
    fetch_and_cache_models,
    fetch_remote_catalog,
    group_models,
    normalize_base_url,
    validate_catalog_payload,
)
from worker.models.spaces import (
    DEFAULT_CLIP_SPACE_ID,
    DEFAULT_LEGACY_EMBED_SPACE_ID,
    DEFAULT_NEW_EMBED_SPACE_ID,
    VALID_MODALITIES,
    VALID_NORMS,
    VectorSpace,
    VectorSpaceError,
    VectorSpaceMismatchError,
    VectorSpaceRegistry,
    is_compatible_space,
    make_space_id,
    parse_space_id,
)
from worker.models.vision import (
    ChineseClipProvider,
    EmbeddingGemma2VisionProvider,
    JinaClipV2Provider,
    SigLip2Provider,
    VisionEmbedProvider,
    create_vision_provider,
    list_vision_providers,
)

__all__ = [
    # embed
    "DEFAULT_QWEN3_QUERY_INSTRUCT",
    "KNOWN_OPENAI_EMBED_SPECS",
    "QWEN3_EMBED_VARIANTS",
    "EmbedProvider",
    "BgeM3Provider",
    "Qwen3EmbedProvider",
    "OpenAICompatEmbedProvider",
    "EmbeddingGemma2Provider",
    "create_embed_provider",
    "list_embed_providers",
    "format_instruct_query",
    "l2_normalize",
    "postprocess_vector",
    # vision
    "VisionEmbedProvider",
    "ChineseClipProvider",
    "SigLip2Provider",
    "JinaClipV2Provider",
    "EmbeddingGemma2VisionProvider",
    "create_vision_provider",
    "list_vision_providers",
    # spaces
    "DEFAULT_CLIP_SPACE_ID",
    "DEFAULT_LEGACY_EMBED_SPACE_ID",
    "DEFAULT_NEW_EMBED_SPACE_ID",
    "VALID_MODALITIES",
    "VALID_NORMS",
    "VectorSpace",
    "VectorSpaceError",
    "VectorSpaceMismatchError",
    "VectorSpaceRegistry",
    "make_space_id",
    "parse_space_id",
    "is_compatible_space",
    # remote_catalog
    "DEFAULT_TTL_SECS",
    "CACHE_SETTING_KEY",
    "MANIFEST_CACHE_SETTING_KEY",
    "OFFLINE_SETTING_KEY",
    "normalize_base_url",
    "classify_model_capability",
    "group_models",
    "fetch_and_cache_models",
    "clear_models_cache",
    "builtin_catalog",
    "validate_catalog_payload",
    "fetch_remote_catalog",
]
