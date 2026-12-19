"""FileButler v2.0.0 统一可插拔文本向量层（EmbedProvider）。

内置实现（对照 v2.0.0 架构方案 §9.1）：
- ``BgeM3Provider``：老用户兼容默认（Ollama ``bge-m3``，1024 维，8K，无 MRL）。
- ``Qwen3EmbedProvider``：新装默认与进阶（Ollama ``qwen3-embedding:0.6b`` 1024d /
  ``qwen3-embedding:4b`` 2560d，32K，支持 MRL，``embed_query`` 自动注入
  ``Instruct: ...\\nQuery: ...`` 前缀，``embed_passages`` 保持原文）。
- ``OpenAICompatEmbedProvider``：OpenAI 兼容 API 向量端点（支持常见模型维度表、
  首次响应自动探测维度、可选 MRL 截断与可选查询指令前缀）。
- ``EmbeddingGemma2Provider``：v2.1 预留骨架（Apache 2.0，740M 模块化 270M 文本塔，
  768 维 MRL，统一 ``unified`` 向量空间）。
"""
from abc import ABC, abstractmethod
import math
from typing import Any, Optional, Sequence

from worker.models.spaces import make_space_id

# Qwen3-Embedding 官方推荐检索指令模板
DEFAULT_QWEN3_QUERY_INSTRUCT = (
    "Given a web search query, retrieve relevant passages that answer the query"
)

QWEN3_EMBED_VARIANTS = {
    "qwen3-embedding:0.6b": {
        "native_dim": 1024,
        "max_tokens": 32768,
        "min_mrl_dim": 32,
        "size_mb": 639,
    },
    "qwen3-embedding:4b": {
        "native_dim": 2560,
        "max_tokens": 32768,
        "min_mrl_dim": 32,
        "size_mb": 2560,
    },
}

_QWEN3_ALIAS = {
    "0.6b": "qwen3-embedding:0.6b",
    "4b": "qwen3-embedding:4b",
    "qwen3-embedding": "qwen3-embedding:0.6b",
}

# 常见 OpenAI 兼容 Embedding 模型默认维度与 MRL 能力表
KNOWN_OPENAI_EMBED_SPECS = {
    "text-embedding-3-small": {"dim": 1536, "max_tokens": 8191, "mrl": True},
    "text-embedding-3-large": {"dim": 3072, "max_tokens": 8191, "mrl": True},
    "text-embedding-ada-002": {"dim": 1536, "max_tokens": 8191, "mrl": False},
    "embedding-3": {"dim": 2048, "max_tokens": 8192, "mrl": True},
    "embedding-2": {"dim": 1024, "max_tokens": 8192, "mrl": False},
    "text-embedding-v3": {"dim": 1024, "max_tokens": 8192, "mrl": True},
    "text-embedding-v4": {"dim": 1024, "max_tokens": 8192, "mrl": True},
    "bge-m3": {"dim": 1024, "max_tokens": 8192, "mrl": False},
    "baai/bge-m3": {"dim": 1024, "max_tokens": 8192, "mrl": False},
    "qwen3-embedding:0.6b": {"dim": 1024, "max_tokens": 32768, "mrl": True},
    "qwen3-embedding:4b": {"dim": 2560, "max_tokens": 32768, "mrl": True},
    "qwen/qwen3-embedding-0.6b": {"dim": 1024, "max_tokens": 32768, "mrl": True},
    "qwen/qwen3-embedding-4b": {"dim": 2560, "max_tokens": 32768, "mrl": True},
}


def l2_normalize(vec: Sequence[float]) -> list[float]:
    """将一维向量做 L2 归一化（零向量原样返回 float 列表）。"""
    arr = [float(x) for x in vec]
    sq = sum(x * x for x in arr)
    if sq <= 1e-24:
        return arr
    inv = 1.0 / math.sqrt(sq)
    return [x * inv for x in arr]


def postprocess_vector(
    vec: Sequence[float],
    *,
    target_dim: Optional[int] = None,
    allow_mrl: bool = False,
    normalize: bool = True,
) -> list[float]:
    """按需执行 MRL 维度截断与 L2 归一化，并校验维度一致性。"""
    arr = [float(x) for x in vec]
    if target_dim is not None and target_dim > 0:
        if len(arr) > target_dim:
            if not allow_mrl:
                raise ValueError(
                    f"模型不支持 MRL 截断：返回 {len(arr)} 维，期望 {target_dim} 维"
                )
            arr = arr[:target_dim]
        elif len(arr) < target_dim:
            raise ValueError(
                f"向量维度不足：返回 {len(arr)} 维，期望至少 {target_dim} 维"
            )
    return l2_normalize(arr) if normalize else arr


def format_instruct_query(text: str, instruction: str) -> str:
    """按 Qwen3-Embedding 规范拼接 ``Instruct: ...\\nQuery: ...``（防重复包裹）。"""
    q = str(text or "").strip()
    if not q:
        raise ValueError("query text cannot be empty")
    if q.startswith("Instruct:") and "\nQuery:" in q:
        return q
    inst = str(instruction or "").strip()
    if not inst:
        return q
    return f"Instruct: {inst}\nQuery: {q}"


def _ollama_embed_with_model(
    client: Any,
    model: str,
    texts: Sequence[str],
    *,
    batch: Optional[int] = None,
) -> list[list[float]]:
    """调用 Ollama 客户端生成指定 ``model`` 的向量（避免误用全局默认模型名）。"""
    items = [str(t) for t in texts]
    if not items:
        return []

    # 1. 支持自定义 stub/扩展客户端直接接收 model 参数
    if hasattr(client, "embed_for_model") and callable(client.embed_for_model):
        return client.embed_for_model(model, items, batch=batch)

    # 2. 对真实 OllamaClient：若默认 embed_model 与目标模型不同，显式向 /api/embed 发送 model
    cur_model = ""
    if hasattr(client, "embed_model") and callable(client.embed_model):
        try:
            cur_model = (client.embed_model() or "").strip()
        except Exception:
            cur_model = ""

    if cur_model == model or not hasattr(client, "host"):
        kwargs = {"batch": batch} if batch is not None else {}
        return client.embed(items, **kwargs)

    # 使用与 OllamaClient 一致的 session 与重试逻辑，确保发出的 model 字段精确匹配
    from backend import ollama_client as _oc

    cfg = _oc.get_index_perf_config()
    bs = max(1, int(batch if batch is not None else cfg["batch"]))
    ka = cfg.get("index_keep_alive") or (
        client._keep_alive() if hasattr(client, "_keep_alive") else "30m"
    )
    opts = None
    if cfg.get("embed_cpu_only"):
        opts = {"num_gpu": 0, "num_thread": int(cfg.get("cpu_threads") or 2)}
    session = _oc._session_for(client.host)
    vectors: list[list[float]] = []
    for i in range(0, len(items), bs):
        chunk = items[i:i + bs]
        payload = {"model": model, "input": chunk, "keep_alive": ka}
        if opts:
            payload["options"] = dict(opts)
        r = _oc.post_retry(
            session.post,
            f"{client.host}/api/embed",
            json=payload,
            timeout=(5, 600),
        )
        vectors.extend(r.json()["embeddings"])
    return vectors


class EmbedProvider(ABC):
    """统一可插拔文本向量提供者抽象基类。"""

    provider_name: str = ""
    model_name: str = ""
    norm: str = "l2"

    @abstractmethod
    def id(self) -> str:
        """返回规范 ``vector_space_id = "<provider>:<model>:<dim>"``。"""

    @abstractmethod
    def dim(self) -> int:
        """返回输出向量维度（尚未探测到时可返回 0）。"""

    @abstractmethod
    def max_tokens(self) -> int:
        """返回单条输入最大 token 窗口。"""

    @abstractmethod
    def supports_mrl(self) -> bool:
        """是否支持 Matryoshka Representation Learning 动态降维。"""

    @abstractmethod
    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        """批量编码文档分块/段落（不附加查询指令前缀）。"""

    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """编码单条检索查询（需要指令前缀的模型在此自动注入）。"""

    def space_id(self) -> str:
        return self.id()

    def is_available(self) -> bool:
        return True

    def info(self) -> dict:
        return {
            "id": self.id() if self.dim() > 0 else f"{self.provider_name}:{self.model_name}:0",
            "provider": self.provider_name,
            "model": self.model_name,
            "dim": self.dim(),
            "max_tokens": self.max_tokens(),
            "supports_mrl": self.supports_mrl(),
            "norm": self.norm,
            "available": self.is_available(),
        }


class BgeM3Provider(EmbedProvider):
    """Ollama ``bge-m3`` 向量提供者（1024 维，8K，老用户兼容默认）。"""

    provider_name = "ollama"
    NATIVE_DIM = 1024
    MAX_TOKENS = 8192

    def __init__(
        self,
        model: str = "bge-m3",
        *,
        client: Any = None,
        host: Optional[str] = None,
        batch: Optional[int] = None,
        normalize: bool = True,
    ):
        self.model_name = (model or "bge-m3").strip()
        self._client = client
        self._host = host
        self._batch = batch
        self._normalize = bool(normalize)
        self.norm = "l2" if self._normalize else "none"

    def _get_client(self):
        if self._client is None:
            from backend.ollama_client import OllamaClient

            self._client = OllamaClient(host=self._host)
        return self._client

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self.NATIVE_DIM)

    def dim(self) -> int:
        return self.NATIVE_DIM

    def max_tokens(self) -> int:
        return self.MAX_TOKENS

    def supports_mrl(self) -> bool:
        return False

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t) for t in texts]
        if not items:
            return []
        raw = _ollama_embed_with_model(
            self._get_client(), self.model_name, items, batch=self._batch
        )
        return [
            postprocess_vector(
                v, target_dim=self.NATIVE_DIM, allow_mrl=False, normalize=self._normalize
            )
            for v in raw
        ]

    def embed_query(self, text: str) -> list[float]:
        q = str(text or "").strip()
        if not q:
            raise ValueError("query text cannot be empty")
        return self.embed_passages([q])[0]


class Qwen3EmbedProvider(EmbedProvider):
    """Ollama ``qwen3-embedding`` 向量提供者（支持 ``:0.6b`` 1024d 与 ``:4b`` 2560d）。

    特性：
    - 支持 MRL 动态截断（截断后自动重新 L2 归一化）。
    - ``embed_query`` 自动注入 ``Instruct: ...\\nQuery: ...`` 前缀（防重复包裹）。
    - ``embed_passages`` 严格保持原文不加前缀。
    """

    provider_name = "ollama"

    def __init__(
        self,
        model: str = "qwen3-embedding:0.6b",
        *,
        output_dim: Optional[int] = None,
        instruction: str = DEFAULT_QWEN3_QUERY_INSTRUCT,
        client: Any = None,
        host: Optional[str] = None,
        batch: Optional[int] = None,
        normalize: bool = True,
    ):
        raw_name = (model or "qwen3-embedding:0.6b").strip().lower()
        canonical = _QWEN3_ALIAS.get(raw_name, raw_name)
        if canonical not in QWEN3_EMBED_VARIANTS:
            raise ValueError(
                f"不支持的 Qwen3-Embedding 变体：{model!r}，"
                f"可选 {sorted(QWEN3_EMBED_VARIANTS)}"
            )
        spec = QWEN3_EMBED_VARIANTS[canonical]
        self.model_name = canonical
        self._native_dim = int(spec["native_dim"])
        self._max_tokens = int(spec["max_tokens"])
        min_dim = int(spec["min_mrl_dim"])

        if output_dim is None:
            self._dim = self._native_dim
        else:
            od = int(output_dim)
            if od < min_dim or od > self._native_dim:
                raise ValueError(
                    f"{canonical} 的 MRL output_dim 必须在 [{min_dim}, {self._native_dim}] 之间，收到 {od}"
                )
            self._dim = od

        self.instruction = str(instruction or DEFAULT_QWEN3_QUERY_INSTRUCT).strip()
        self._client = client
        self._host = host
        self._batch = batch
        self._normalize = bool(normalize)
        self.norm = "l2" if self._normalize else "none"

    def _get_client(self):
        if self._client is None:
            from backend.ollama_client import OllamaClient

            self._client = OllamaClient(host=self._host)
        return self._client

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self._dim)

    def dim(self) -> int:
        return self._dim

    def native_dim(self) -> int:
        return self._native_dim

    def max_tokens(self) -> int:
        return self._max_tokens

    def supports_mrl(self) -> bool:
        return True

    def format_query(self, text: str, instruction: Optional[str] = None) -> str:
        inst = self.instruction if instruction is None else instruction
        return format_instruct_query(text, inst)

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t) for t in texts]
        if not items:
            return []
        raw = _ollama_embed_with_model(
            self._get_client(), self.model_name, items, batch=self._batch
        )
        return [
            postprocess_vector(
                v, target_dim=self._dim, allow_mrl=True, normalize=self._normalize
            )
            for v in raw
        ]

    def embed_query(self, text: str, *, instruction: Optional[str] = None) -> list[float]:
        formatted = self.format_query(text, instruction=instruction)
        return self.embed_passages([formatted])[0]


class OpenAICompatEmbedProvider(EmbedProvider):
    """OpenAI 兼容 ``/v1/embeddings`` 向量提供者。"""

    def __init__(
        self,
        model: str = "",
        *,
        base: str = "",
        key: str = "",
        dim: Optional[int] = None,
        max_tokens: Optional[int] = None,
        mrl: Optional[bool] = None,
        query_instruct: str = "",
        provider_name: str = "openai",
        client: Any = None,
        batch: int = 32,
        normalize: bool = True,
    ):
        self.provider_name = (provider_name or "openai").strip().lower()
        self._client = client
        self._base = (base or "").strip()
        self._key = (key or "").strip()
        resolved_model = (model or "").strip()
        if not resolved_model and client is not None and hasattr(client, "embed_model"):
            resolved_model = (client.embed_model() or "").strip()
        if not resolved_model:
            raise ValueError("OpenAICompatEmbedProvider 必须指定 model")
        self.model_name = resolved_model

        spec = KNOWN_OPENAI_EMBED_SPECS.get(resolved_model.lower(), {})
        if dim is not None:
            d = int(dim)
            if d <= 0:
                raise ValueError(f"dim 必须为正整数，收到 {d}")
            self._dim = d
            self._explicit_dim = True
        else:
            self._dim = int(spec.get("dim", 0))
            self._explicit_dim = False

        self._max_tokens = int(max_tokens or spec.get("max_tokens", 8192))
        self._mrl = bool(spec.get("mrl", False)) if mrl is None else bool(mrl)
        self.query_instruct = str(query_instruct or "").strip()
        self._batch = max(1, int(batch or 32))
        self._normalize = bool(normalize)
        self.norm = "l2" if self._normalize else "none"

    def _get_client(self):
        if self._client is None:
            from backend.llm import OpenAICompatClient

            self._client = OpenAICompatClient(
                base=self._base,
                key=self._key,
                embed_model=self.model_name,
            )
        return self._client

    def id(self) -> str:
        if self._dim <= 0:
            raise ValueError(
                f"模型 {self.model_name!r} 维度未知，请显式传入 dim 或先执行一次 embed 探测"
            )
        return make_space_id(self.provider_name, self.model_name, self._dim)

    def dim(self) -> int:
        return self._dim

    def max_tokens(self) -> int:
        return self._max_tokens

    def supports_mrl(self) -> bool:
        return self._mrl

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t) for t in texts]
        if not items:
            return []
        raw = self._get_client().embed(items, batch=self._batch)
        if not raw:
            return []
        if self._dim <= 0:
            self._dim = len(raw[0])
        return [
            postprocess_vector(
                v,
                target_dim=self._dim,
                allow_mrl=self._mrl and self._explicit_dim,
                normalize=self._normalize,
            )
            for v in raw
        ]

    def embed_query(self, text: str) -> list[float]:
        q = str(text or "").strip()
        if not q:
            raise ValueError("query text cannot be empty")
        if self.query_instruct:
            q = format_instruct_query(q, self.query_instruct)
        return self.embed_passages([q])[0]


class EmbeddingGemma2Provider(EmbedProvider):
    """EmbeddingGemma 2 文本塔预留骨架（v2.1 插拔，不改数据库表结构）。

    规格（对照架构方案 §9.1）：
    - Apache 2.0，740M 模块化架构（270M 文本 + 170M 视觉 + 300M 音频）
    - 原生 768 维 MRL（支持 128 / 256 / 512 / 768）
    - 与视觉/音频塔共享 ``unified`` 统一向量空间
    """

    provider_name = "onnx"
    STATUS = "reserved"
    MODALITY = "unified"
    LICENSE = "Apache-2.0"
    NATIVE_DIM = 768
    VALID_MRL_DIMS = (128, 256, 512, 768)
    MAX_TOKENS = 2048

    def __init__(
        self,
        model: str = "embeddinggemma-2-text",
        *,
        output_dim: int = 768,
        model_dir: Optional[str] = None,
    ):
        od = int(output_dim)
        if od <= 0 or od > self.NATIVE_DIM:
            raise ValueError(
                f"EmbeddingGemma 2 output_dim 必须在 [1, {self.NATIVE_DIM}] 之间，收到 {od}"
            )
        self.model_name = (model or "embeddinggemma-2-text").strip()
        self._dim = od
        self.model_dir = model_dir
        self.norm = "l2"

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self._dim)

    def dim(self) -> int:
        return self._dim

    def max_tokens(self) -> int:
        return self.MAX_TOKENS

    def supports_mrl(self) -> bool:
        return True

    def is_available(self) -> bool:
        return False

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        raise NotImplementedError(
            "EmbeddingGemma2Provider 为 v2.1 预留骨架（Apache 2.0 / 768d MRL unified space），"
            "当前版本尚未内置推理权重。"
        )

    def embed_query(self, text: str) -> list[float]:
        raise NotImplementedError(
            "EmbeddingGemma2Provider 为 v2.1 预留骨架（Apache 2.0 / 768d MRL unified space），"
            "当前版本尚未内置推理权重。"
        )

    def info(self) -> dict:
        data = super().info()
        data.update({
            "status": self.STATUS,
            "modality": self.MODALITY,
            "license": self.LICENSE,
            "native_dim": self.NATIVE_DIM,
            "valid_mrl_dims": list(self.VALID_MRL_DIMS),
        })
        return data


def create_embed_provider(
    model: str = "qwen3-embedding:0.6b",
    *,
    provider: Optional[str] = None,
    **kwargs: Any,
) -> EmbedProvider:
    """按模型名与提供者类型实例化 ``EmbedProvider``。"""
    mdl = (model or "").strip()
    prov = (provider or "").strip().lower()
    low = mdl.lower()

    if prov == "openai" or prov == "api":
        return OpenAICompatEmbedProvider(model=mdl, **kwargs)
    if low.startswith("embeddinggemma"):
        return EmbeddingGemma2Provider(model=mdl, **kwargs)
    if low in _QWEN3_ALIAS or low in QWEN3_EMBED_VARIANTS or low.startswith("qwen3-embedding"):
        return Qwen3EmbedProvider(model=mdl, **kwargs)
    if low == "bge-m3" or low.startswith("bge-m3:"):
        return BgeM3Provider(model=mdl, **kwargs)
    if prov in ("", "ollama"):
        # 未知的 Ollama 模型按显式维度 OpenAI/自定义或拒绝，避免误报 1024 维
        raise ValueError(
            f"未内置的本地文本向量模型：{model!r}（内置支持 bge-m3 / qwen3-embedding:0.6b / "
            f"qwen3-embedding:4b，云端请传 provider='openai'）"
        )
    raise ValueError(f"未知向量提供者：{provider!r}")


def list_embed_providers() -> list[dict]:
    """列出所有内置与预留文本向量提供者规格。"""
    return [
        {
            "id": "ollama:qwen3-embedding:0.6b:1024",
            "provider": "ollama",
            "model": "qwen3-embedding:0.6b",
            "dim": 1024,
            "max_tokens": 32768,
            "supports_mrl": True,
            "size_mb": 639,
            "role": "default_new",
            "status": "ready",
        },
        {
            "id": "ollama:qwen3-embedding:4b:2560",
            "provider": "ollama",
            "model": "qwen3-embedding:4b",
            "dim": 2560,
            "max_tokens": 32768,
            "supports_mrl": True,
            "size_mb": 2560,
            "role": "advanced",
            "status": "ready",
        },
        {
            "id": "ollama:bge-m3:1024",
            "provider": "ollama",
            "model": "bge-m3",
            "dim": 1024,
            "max_tokens": 8192,
            "supports_mrl": False,
            "size_mb": 1200,
            "role": "legacy_default",
            "status": "ready",
        },
        {
            "id": "onnx:embeddinggemma-2-text:768",
            "provider": "onnx",
            "model": "embeddinggemma-2-text",
            "dim": 768,
            "max_tokens": 2048,
            "supports_mrl": True,
            "size_mb": 0,
            "role": "reserved_v21",
            "status": "reserved",
        },
    ]
