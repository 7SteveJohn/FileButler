"""FileButler v2.0.0 统一可插拔视觉图文向量层（VisionEmbedProvider）。

内置实现（对照 v2.0.0 架构方案 §9.1）：
- ``ChineseClipProvider``（默认，~182 MB int8 ONNX）：直接复用
  ``backend.knowledge.clip_img`` 已校准 10/10 的中文 Prompt 模板集成 +
  Hubness 锚点去偏管线（``MIN_SCORE=0.405``, ``MIN_ADJ=0.165``,
  ``HUB_ALPHA=0.65``, ``TOP1_DROP=0.048``）。
- ``SigLip2Provider``（可选，双塔 int8 ONNX，768 维，Sigmoid 损失 + 多语言词表）。
- ``JinaClipV2Provider``（可选高精度，双塔 int8 ONNX，1024 维 MRL，512px）。
- ``EmbeddingGemma2VisionProvider``（v2.1 预留骨架，170M 视觉塔，768 维 MRL，
  统一 ``unified`` 向量空间）。
"""
from abc import ABC, abstractmethod
import math
import os
import threading
from typing import Any, Optional, Sequence

from worker.models.spaces import make_space_id

_MIRROR_BASES = ("https://hf-mirror.com", "https://huggingface.co")


def _l2_norm_list(vec: Any, *, target_dim: Optional[int] = None) -> list[float]:
    import numpy as np

    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if target_dim is not None and target_dim > 0:
        if arr.size < target_dim:
            raise ValueError(f"视觉向量维度不足：得到 {arr.size}，期望至少 {target_dim}")
        arr = arr[:target_dim]
    norm = float(np.linalg.norm(arr))
    if norm > 1e-12:
        arr = arr / norm
    return arr.tolist()


def _preprocess_rgb_nchw(
    path: str,
    *,
    img_size: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
) -> Any:
    """图片 → ``(1, 3, H, W)`` float32 NCHW（统一走 imgdecode 支持 HEIC / EXIF / DCT）。"""
    import numpy as np
    from PIL import Image, ImageOps
    from backend import imgdecode

    with imgdecode.open_image(path) as im:
        if getattr(im, "format", None) == "JPEG":
            try:
                im.draft("RGB", (img_size * 2, img_size * 2))
            except Exception:
                pass
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        im = im.convert("RGB")
        if im.size != (img_size, img_size):
            im = im.resize((img_size, img_size), Image.Resampling.BICUBIC)
        arr = np.asarray(im, dtype=np.float32) * (1.0 / 255.0)
    m = np.array(mean, dtype=np.float32)
    s = np.array(std, dtype=np.float32)
    arr = (arr - m) / s
    arr = np.transpose(arr, (2, 0, 1))
    return np.expand_dims(arr, axis=0)


def _pick_output(outputs: dict[str, Any], prefer_names: Sequence[str], substr: str) -> Any:
    for name in prefer_names:
        if name in outputs and outputs[name] is not None:
            return outputs[name]
    for k, v in outputs.items():
        if substr in k.lower() and v is not None:
            return v
    for v in outputs.values():
        if v is not None:
            return v
    return None


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _runtime_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        from tokenizers import Tokenizer  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


def _default_models_subdir(folder: str) -> str:
    from backend import db

    return os.path.join(db.get_data_dir(), "models", folder)


class VisionEmbedProvider(ABC):
    """统一可插拔视觉图文向量提供者抽象基类。"""

    provider_name: str = "onnx"
    model_name: str = ""
    norm: str = "l2"

    @abstractmethod
    def id(self) -> str:
        """返回规范 ``vector_space_id = "<provider>:<model>:<dim>"``。"""

    @abstractmethod
    def dim(self) -> int:
        """返回输出图文向量维度。"""

    @abstractmethod
    def encode_images(
        self, paths: Sequence[str], batch: int = 8
    ) -> list[Optional[list[float]]]:
        """批量编码图片路径列表，返回与输入等长的 ``[list[float] | None, ...]``。"""

    @abstractmethod
    def encode_query(self, text: str) -> Optional[list[float]]:
        """编码自然语言搜图查询词，失败/空串返回 ``None``。"""

    @abstractmethod
    def score_postprocess(self, raw_scores: Sequence[Any], **kwargs: Any) -> list[Any]:
        """对原始相似度得分执行去偏/校准/阈值/断崖过滤并降序返回。"""

    @abstractmethod
    def delete_model(self) -> dict:
        """删除本地模型文件并清空内存会话与锚点缓存。"""

    def supports_mrl(self) -> bool:
        return False

    def space_id(self) -> str:
        return self.id()

    def model_ready(self) -> bool:
        return False

    def info(self) -> dict:
        return {
            "id": self.id(),
            "provider": self.provider_name,
            "model": self.model_name,
            "dim": self.dim(),
            "supports_mrl": self.supports_mrl(),
            "norm": self.norm,
            "downloaded": self.model_ready(),
        }


class ChineseClipProvider(VisionEmbedProvider):
    """默认中文轻量图文检索提供者：复用 ``backend.knowledge.clip_img`` 管线。

    完整保留 10/10 已校准参数：
    - ``DEFAULT_MIN_SCORE = 0.405``
    - ``DEFAULT_MIN_ADJ = 0.165``
    - ``DEFAULT_HUB_ALPHA = 0.65``
    - ``DEFAULT_TOP1_DROP = 0.048``
    """

    provider_name = "onnx"
    model_name = "chinese-clip-vit-b16"
    DIM = 512

    def __init__(self, clip_module: Any = None):
        self._clip = clip_module

    def _mod(self):
        if self._clip is None:
            from backend.knowledge import clip_img

            self._clip = clip_img
        return self._clip

    @property
    def default_min_score(self) -> float:
        return float(self._mod().DEFAULT_MIN_SCORE)

    @property
    def default_min_adj(self) -> float:
        return float(self._mod().DEFAULT_MIN_ADJ)

    @property
    def default_hub_alpha(self) -> float:
        return float(self._mod().DEFAULT_HUB_ALPHA)

    @property
    def default_top1_drop(self) -> float:
        return float(self._mod().DEFAULT_TOP1_DROP)

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self.DIM)

    def dim(self) -> int:
        return self.DIM

    def model_ready(self) -> bool:
        return bool(self._mod().model_ready())

    def active(self) -> bool:
        return bool(self._mod().active())

    def status(self) -> dict:
        return dict(self._mod().status())

    def get_anchor_vector(self) -> Optional[list[float]]:
        return self._mod()._get_anchor_vec()

    def encode_images(
        self, paths: Sequence[str], batch: int = 8
    ) -> list[Optional[list[float]]]:
        mod = self._mod()
        items = list(paths)
        if not items:
            return []
        bs = max(1, int(batch or 8))
        out: list[Optional[list[float]]] = [None] * len(items)
        for start in range(0, len(items), bs):
            chunk = items[start:start + bs]
            valid_idx = []
            tensors = []
            for offset, p in enumerate(chunk):
                try:
                    tensors.append(mod._preprocess_image(p))
                    valid_idx.append(start + offset)
                except Exception:
                    continue
            if tensors:
                vecs = mod.encode_images_batch(tensors)
                for idx, v in zip(valid_idx, vecs):
                    out[idx] = v
        return out

    def encode_query(self, text: str) -> Optional[list[float]]:
        return self._mod().encode_text_query(text)

    def score_postprocess(
        self,
        raw_scores: Sequence[Any],
        *,
        min_score: Optional[float] = None,
        min_adj: Optional[float] = None,
        hub_alpha: Optional[float] = None,
        top1_drop: Optional[float] = None,
        use_debias: Optional[bool] = None,
    ) -> list[Any]:
        """复刻 ``clip_img.search_images`` 已校准去偏过滤管线。

        输入支持三种常见形态：
        1. ``(rowid, raw_score, adj_score)`` 三元组（与 ``clip_vec_index.search_debiased`` 一致）；
        2. ``(rowid, raw_score)`` 二元组（无去偏分，仅按 ``min_score`` 过滤）；
        3. ``dict``（含 ``score``/``raw_score``，以及可选 ``adj_score`` 或 ``anchor_score``）。
        """
        if not raw_scores:
            return []
        mod = self._mod()
        eff_min = float(mod.DEFAULT_MIN_SCORE if min_score is None else min_score)
        eff_adj = float(mod.DEFAULT_MIN_ADJ if min_adj is None else min_adj)
        eff_alpha = float(mod.DEFAULT_HUB_ALPHA if hub_alpha is None else hub_alpha)
        eff_drop = float(mod.DEFAULT_TOP1_DROP if top1_drop is None else top1_drop)
        debias_flag = (
            ((min_score is None) or (eff_min >= 0.2))
            if use_debias is None
            else bool(use_debias)
        )

        first = raw_scores[0]
        if isinstance(first, dict):
            has_debias = debias_flag and any(
                ("adj_score" in r or "anchor_score" in r) for r in raw_scores
            )
            if has_debias:
                enriched = []
                for r in raw_scores:
                    rs = float(r.get("raw_score", r.get("score", 0.0)))
                    if "adj_score" in r and r["adj_score"] is not None:
                        ajs = float(r["adj_score"])
                    else:
                        anc = float(r.get("anchor_score", 0.0))
                        ajs = rs - eff_alpha * anc
                    if rs >= eff_min and ajs >= eff_adj:
                        item = dict(r)
                        item["score"] = rs
                        item["adj_score"] = ajs
                        enriched.append(item)
                if not enriched:
                    return []
                enriched.sort(key=lambda x: (x["adj_score"], x["score"]), reverse=True)
                min_rel = enriched[0]["adj_score"] - eff_drop
                return [x for x in enriched if x["adj_score"] >= min_rel]
            kept = [
                dict(r) for r in raw_scores
                if float(r.get("raw_score", r.get("score", 0.0))) >= eff_min
            ]
            kept.sort(key=lambda x: float(x.get("raw_score", x.get("score", 0.0))), reverse=True)
            return kept

        if isinstance(first, (tuple, list)) and len(first) >= 3 and debias_flag:
            kept = [
                (item[0], float(item[1]), float(item[2]))
                for item in raw_scores
                if float(item[1]) >= eff_min and float(item[2]) >= eff_adj
            ]
            if not kept:
                return []
            kept.sort(key=lambda x: (x[2], x[1]), reverse=True)
            min_rel = kept[0][2] - eff_drop
            return [(rid, rs) for rid, rs, ajs in kept if ajs >= min_rel]

        if isinstance(first, (tuple, list)) and len(first) >= 2:
            kept_pairs = [
                (item[0], float(item[1]))
                for item in raw_scores
                if float(item[1]) >= eff_min
            ]
            kept_pairs.sort(key=lambda x: x[1], reverse=True)
            return kept_pairs

        # 退化场景：纯 float 分数列表
        kept_vals = [float(s) for s in raw_scores if float(s) >= eff_min]
        kept_vals.sort(reverse=True)
        return kept_vals

    def delete_model(self) -> dict:
        return self._mod().delete_model()

    def search_images(
        self,
        query: str,
        k: int = 12,
        min_score: Optional[float] = None,
        min_adj: Optional[float] = None,
    ) -> list[dict]:
        return self._mod().search_images(
            query, k=k, min_score=min_score, min_adj=min_adj
        )


class _DualTowerOnnxVisionProvider(VisionEmbedProvider):
    """双塔 int8 ONNX 图文适配器公共基类（视觉塔 + 文本塔 + tokenizer.json）。"""

    REPO: str = ""
    MODEL_SUBDIR: str = ""
    FILES: dict[str, tuple[str, str]] = {
        "vision": ("onnx/vision_model_quantized.onnx", "vision_model_quantized.onnx"),
        "text": ("onnx/text_model_quantized.onnx", "text_model_quantized.onnx"),
        "tokenizer": ("tokenizer.json", "tokenizer.json"),
    }
    IMG_SIZE: int = 224
    IMG_MEAN: tuple[float, float, float] = (0.5, 0.5, 0.5)
    IMG_STD: tuple[float, float, float] = (0.5, 0.5, 0.5)
    MAX_TEXT_LEN: int = 64
    PAD_ID: int = 0

    def __init__(
        self,
        *,
        model_dir: Optional[str] = None,
        vision_session: Any = None,
        text_session: Any = None,
        tokenizer: Any = None,
        max_text_len: Optional[int] = None,
    ):
        self._custom_model_dir = model_dir
        self._lock = threading.Lock()
        self._vision_sess = vision_session
        self._text_sess = text_session
        self._tok = tokenizer
        self._vision_inputs = (
            [i.name for i in vision_session.get_inputs()] if vision_session is not None else None
        )
        self._vision_outputs = (
            [o.name for o in vision_session.get_outputs()] if vision_session is not None else None
        )
        self._text_inputs = (
            [i.name for i in text_session.get_inputs()] if text_session is not None else None
        )
        self._text_outputs = (
            [o.name for o in text_session.get_outputs()] if text_session is not None else None
        )
        self._max_text_len = int(max_text_len or self.MAX_TEXT_LEN)
        self._failed = False
        self._load_error = ""

    def model_dir(self) -> str:
        if self._custom_model_dir:
            return os.path.abspath(self._custom_model_dir)
        return _default_models_subdir(self.MODEL_SUBDIR)

    def _file_path(self, key: str) -> str:
        return os.path.join(self.model_dir(), self.FILES[key][1])

    def download_urls(self) -> dict[str, list[str]]:
        """返回各模型文件的镜像下载地址列表（纯元数据，不发起网络请求）。"""
        return {
            key: [f"{base}/{self.REPO}/resolve/main/{rel}" for base in _MIRROR_BASES]
            for key, (rel, _) in self.FILES.items()
        }

    def model_ready(self) -> bool:
        if (
            self._vision_sess is not None
            and self._text_sess is not None
            and self._tok is not None
        ):
            return True
        return all(
            os.path.isfile(self._file_path(k)) and os.path.getsize(self._file_path(k)) > 100
            for k in self.FILES
        )

    def _ensure_loaded(self) -> bool:
        if (
            self._vision_sess is not None
            and self._text_sess is not None
            and self._tok is not None
        ):
            return True
        if self._failed or not self.model_ready():
            return False
        with self._lock:
            if (
                self._vision_sess is not None
                and self._text_sess is not None
                and self._tok is not None
            ):
                return True
            if self._failed or not self.model_ready():
                return False
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer

                so = ort.SessionOptions()
                so.intra_op_num_threads = max(2, min(6, (os.cpu_count() or 4) // 2 or 2))
                so.inter_op_num_threads = 1
                v_sess = ort.InferenceSession(
                    self._file_path("vision"),
                    sess_options=so,
                    providers=["CPUExecutionProvider"],
                )
                t_sess = ort.InferenceSession(
                    self._file_path("text"),
                    sess_options=so,
                    providers=["CPUExecutionProvider"],
                )
                tok = Tokenizer.from_file(self._file_path("tokenizer"))
                tok.enable_truncation(max_length=self._max_text_len)
                tok.enable_padding(length=self._max_text_len, pad_id=self.PAD_ID)
                self._vision_sess = v_sess
                self._text_sess = t_sess
                self._tok = tok
                self._vision_inputs = [i.name for i in v_sess.get_inputs()]
                self._vision_outputs = [o.name for o in v_sess.get_outputs()]
                self._text_inputs = [i.name for i in t_sess.get_inputs()]
                self._text_outputs = [o.name for o in t_sess.get_outputs()]
                return True
            except Exception as exc:
                self._failed = True
                self._load_error = str(exc)[:200]
                return False

    def preprocess_image(self, path: str) -> Any:
        return _preprocess_rgb_nchw(
            path,
            img_size=self.IMG_SIZE,
            mean=self.IMG_MEAN,
            std=self.IMG_STD,
        )

    def _run_vision(self, pixel_batch: Any) -> Any:
        feed = {}
        names = self._vision_inputs or ["pixel_values"]
        for name in names:
            if "pixel" in name.lower() or "image" in name.lower() or len(names) == 1:
                feed[name] = pixel_batch
        if not feed:
            feed[names[0]] = pixel_batch
        out_names = self._vision_outputs or None
        outs = self._vision_sess.run(out_names, feed)
        keys = out_names if out_names else [f"out_{i}" for i in range(len(outs))]
        return _pick_output(
            dict(zip(keys, outs)),
            ("image_embeds", "l2norm_image_embeddings", "pooler_output"),
            "image",
        )

    def _run_text(self, input_ids: Any, attention_mask: Any) -> Any:
        import numpy as np

        feed = {}
        names = self._text_inputs or ["input_ids"]
        for name in names:
            low = name.lower()
            if "input_ids" in low or low == "tokens":
                feed[name] = input_ids
            elif "attention_mask" in low or "mask" in low:
                feed[name] = attention_mask
            elif "token_type_ids" in low:
                feed[name] = np.zeros_like(input_ids, dtype=np.int64)
            elif "position_ids" in low:
                seq_len = input_ids.shape[1]
                pos = np.arange(seq_len, dtype=np.int64)[None, :]
                feed[name] = np.repeat(pos, input_ids.shape[0], axis=0)
        if not feed:
            feed[names[0]] = input_ids
        out_names = self._text_outputs or None
        outs = self._text_sess.run(out_names, feed)
        keys = out_names if out_names else [f"out_{i}" for i in range(len(outs))]
        return _pick_output(
            dict(zip(keys, outs)),
            ("text_embeds", "l2norm_text_embeddings", "pooler_output"),
            "text",
        )

    def _target_mrl_dim(self) -> Optional[int]:
        return self.dim() if self.supports_mrl() else None

    def _prepare_query_text(self, text: str) -> str:
        return str(text or "").strip()

    def encode_images(
        self, paths: Sequence[str], batch: int = 8
    ) -> list[Optional[list[float]]]:
        import numpy as np

        items = list(paths)
        if not items:
            return []
        if not self._ensure_loaded():
            return [None] * len(items)
        bs = max(1, int(batch or 8))
        out: list[Optional[list[float]]] = [None] * len(items)
        tdim = self._target_mrl_dim()
        for start in range(0, len(items), bs):
            chunk = items[start:start + bs]
            valid_idx = []
            tensors = []
            for offset, p in enumerate(chunk):
                try:
                    tensors.append(self.preprocess_image(p))
                    valid_idx.append(start + offset)
                except Exception:
                    continue
            if not tensors:
                continue
            try:
                mat = self._run_vision(np.concatenate(tensors, axis=0))
                if mat is not None and len(mat) == len(tensors):
                    for idx, row in zip(valid_idx, mat):
                        out[idx] = _l2_norm_list(row, target_dim=tdim)
                    continue
            except Exception:
                pass
            # 整批异常时降级逐张编码
            for idx, px in zip(valid_idx, tensors):
                try:
                    mat = self._run_vision(px)
                    if mat is not None:
                        out[idx] = _l2_norm_list(mat[0], target_dim=tdim)
                except Exception:
                    out[idx] = None
        return out

    def encode_query(self, text: str) -> Optional[list[float]]:
        import numpy as np

        q = self._prepare_query_text(text)
        if not q or not self._ensure_loaded():
            return None
        try:
            enc = self._tok.encode(q)
            ids = np.array([enc.ids], dtype=np.int64)
            mask = np.array([enc.attention_mask], dtype=np.int64)
            mat = self._run_text(ids, mask)
            if mat is None:
                return None
            return _l2_norm_list(mat[0], target_dim=self._target_mrl_dim())
        except Exception:
            return None

    def delete_model(self) -> dict:
        for key in self.FILES:
            try:
                os.remove(self._file_path(key))
            except OSError:
                pass
        with self._lock:
            self._vision_sess = None
            self._text_sess = None
            self._tok = None
            self._vision_inputs = None
            self._vision_outputs = None
            self._text_inputs = None
            self._text_outputs = None
            self._failed = False
            self._load_error = ""
        return {"ok": True}

    def status(self) -> dict:
        sizes = 0
        if all(os.path.isfile(self._file_path(k)) for k in self.FILES):
            sizes = sum(os.path.getsize(self._file_path(k)) for k in self.FILES)
        return {
            "id": self.id(),
            "runtime": _runtime_available(),
            "downloaded": self.model_ready(),
            "loaded": self._vision_sess is not None and self._text_sess is not None,
            "failed": self._failed,
            "error": self._load_error,
            "size_bytes": sizes,
            "model_dir": self.model_dir(),
            "repo": self.REPO,
        }


class SigLip2Provider(_DualTowerOnnxVisionProvider):
    """SigLIP 2 Base (Patch16-224) 双塔 int8 ONNX 适配器（768 维，多语言 Gemma 词表）。"""

    provider_name = "onnx"
    model_name = "siglip2-base-patch16-224"
    REPO = "onnx-community/siglip2-base-patch16-224-ONNX"
    MODEL_SUBDIR = "siglip2_base_patch16_224"
    DIM = 768
    IMG_SIZE = 224
    IMG_MEAN = (0.5, 0.5, 0.5)
    IMG_STD = (0.5, 0.5, 0.5)
    MAX_TEXT_LEN = 64
    DEFAULT_MIN_SCORE = 0.12
    DEFAULT_LOGIT_SCALE = 10.0
    DEFAULT_LOGIT_BIAS = -10.0

    def __init__(self, *, lowercase: bool = True, **kwargs: Any):
        super().__init__(**kwargs)
        self.lowercase = bool(lowercase)

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self.DIM)

    def dim(self) -> int:
        return self.DIM

    def _prepare_query_text(self, text: str) -> str:
        q = str(text or "").strip()
        return q.lower() if (q and self.lowercase) else q

    def score_postprocess(
        self,
        raw_scores: Sequence[Any],
        *,
        min_score: Optional[float] = None,
        apply_sigmoid: bool = False,
        logit_scale: Optional[float] = None,
        logit_bias: Optional[float] = None,
    ) -> list[Any]:
        """Sigmoid 损失双塔得分后处理（无需 Hubness 锚点去偏）。"""
        if not raw_scores:
            return []
        eff_min = float(self.DEFAULT_MIN_SCORE if min_score is None else min_score)
        scale = float(self.DEFAULT_LOGIT_SCALE if logit_scale is None else logit_scale)
        bias = float(self.DEFAULT_LOGIT_BIAS if logit_bias is None else logit_bias)

        def _tx(s: float) -> float:
            return _sigmoid(scale * s + bias) if apply_sigmoid else s

        first = raw_scores[0]
        if isinstance(first, dict):
            kept = []
            for r in raw_scores:
                rs = float(r.get("raw_score", r.get("score", 0.0)))
                sc = _tx(rs)
                if sc >= eff_min:
                    item = dict(r)
                    item["raw_score"] = rs
                    item["score"] = sc
                    kept.append(item)
            kept.sort(key=lambda x: x["score"], reverse=True)
            return kept

        if isinstance(first, (tuple, list)) and len(first) >= 2:
            kept_pairs = []
            for item in raw_scores:
                sc = _tx(float(item[1]))
                if sc >= eff_min:
                    kept_pairs.append((item[0], sc))
            kept_pairs.sort(key=lambda x: x[1], reverse=True)
            return kept_pairs

        vals = [_tx(float(s)) for s in raw_scores]
        vals = [v for v in vals if v >= eff_min]
        vals.sort(reverse=True)
        return vals


class JinaClipV2Provider(_DualTowerOnnxVisionProvider):
    """Jina-CLIP v2 双塔 int8 ONNX 适配器（1024 维 MRL，512×512 高清输入）。"""

    provider_name = "onnx"
    model_name = "jina-clip-v2"
    REPO = "jinaai/jina-clip-v2"
    MODEL_SUBDIR = "jina_clip_v2"
    NATIVE_DIM = 1024
    MIN_MRL_DIM = 64
    IMG_SIZE = 512
    IMG_MEAN = (0.48145466, 0.4578275, 0.40821073)
    IMG_STD = (0.26862954, 0.26130258, 0.27577711)
    MAX_TEXT_LEN = 512
    DEFAULT_MIN_SCORE = 0.22
    DEFAULT_QUERY_PREFIX = "Represent the query for retrieving images: "

    def __init__(
        self,
        *,
        output_dim: int = 1024,
        query_prefix: str = DEFAULT_QUERY_PREFIX,
        **kwargs: Any,
    ):
        od = int(output_dim)
        if od < self.MIN_MRL_DIM or od > self.NATIVE_DIM:
            raise ValueError(
                f"Jina-CLIP v2 MRL output_dim 必须在 [{self.MIN_MRL_DIM}, {self.NATIVE_DIM}] 之间，收到 {od}"
            )
        super().__init__(**kwargs)
        self._dim = od
        self.query_prefix = str(query_prefix or "")

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self._dim)

    def dim(self) -> int:
        return self._dim

    def native_dim(self) -> int:
        return self.NATIVE_DIM

    def supports_mrl(self) -> bool:
        return True

    def _prepare_query_text(self, text: str) -> str:
        q = str(text or "").strip()
        if not q:
            return ""
        if self.query_prefix and not q.startswith(self.query_prefix):
            return self.query_prefix + q
        return q

    def score_postprocess(
        self,
        raw_scores: Sequence[Any],
        *,
        min_score: Optional[float] = None,
        top1_drop: Optional[float] = None,
    ) -> list[Any]:
        """余弦相似度阈值 + 可选 Top1 断崖过滤。"""
        if not raw_scores:
            return []
        eff_min = float(self.DEFAULT_MIN_SCORE if min_score is None else min_score)
        drop = None if top1_drop is None else float(top1_drop)

        first = raw_scores[0]
        if isinstance(first, dict):
            kept = [
                dict(r) for r in raw_scores
                if float(r.get("score", r.get("raw_score", 0.0))) >= eff_min
            ]
            if not kept:
                return []
            kept.sort(key=lambda x: float(x.get("score", x.get("raw_score", 0.0))), reverse=True)
            if drop is not None:
                top_s = float(kept[0].get("score", kept[0].get("raw_score", 0.0)))
                kept = [
                    x for x in kept
                    if float(x.get("score", x.get("raw_score", 0.0))) >= top_s - drop
                ]
            return kept

        if isinstance(first, (tuple, list)) and len(first) >= 2:
            kept_pairs = [
                (item[0], float(item[1]))
                for item in raw_scores
                if float(item[1]) >= eff_min
            ]
            if not kept_pairs:
                return []
            kept_pairs.sort(key=lambda x: x[1], reverse=True)
            if drop is not None:
                top_s = kept_pairs[0][1]
                kept_pairs = [(rid, s) for rid, s in kept_pairs if s >= top_s - drop]
            return kept_pairs

        vals = sorted((float(s) for s in raw_scores if float(s) >= eff_min), reverse=True)
        if vals and drop is not None:
            top_s = vals[0]
            vals = [v for v in vals if v >= top_s - drop]
        return vals


class EmbeddingGemma2VisionProvider(VisionEmbedProvider):
    """EmbeddingGemma 2 视觉塔预留骨架（v2.1 插拔，170M 视觉塔，768 维 MRL）。"""

    provider_name = "onnx"
    STATUS = "reserved"
    MODALITY = "unified"
    LICENSE = "Apache-2.0"
    NATIVE_DIM = 768
    VALID_MRL_DIMS = (128, 256, 512, 768)

    def __init__(
        self,
        model: str = "embeddinggemma-2-vision",
        *,
        output_dim: int = 768,
        model_dir: Optional[str] = None,
    ):
        od = int(output_dim)
        if od <= 0 or od > self.NATIVE_DIM:
            raise ValueError(
                f"EmbeddingGemma 2 视觉塔 output_dim 必须在 [1, {self.NATIVE_DIM}] 之间，收到 {od}"
            )
        self.model_name = (model or "embeddinggemma-2-vision").strip()
        self._dim = od
        self.model_dir = model_dir

    def id(self) -> str:
        return make_space_id(self.provider_name, self.model_name, self._dim)

    def dim(self) -> int:
        return self._dim

    def supports_mrl(self) -> bool:
        return True

    def model_ready(self) -> bool:
        return False

    def encode_images(
        self, paths: Sequence[str], batch: int = 8
    ) -> list[Optional[list[float]]]:
        raise NotImplementedError(
            "EmbeddingGemma2VisionProvider 为 v2.1 预留骨架（Apache 2.0 / 768d MRL unified space），"
            "当前版本尚未内置推理权重。"
        )

    def encode_query(self, text: str) -> Optional[list[float]]:
        raise NotImplementedError(
            "EmbeddingGemma2VisionProvider 为 v2.1 预留骨架（Apache 2.0 / 768d MRL unified space），"
            "当前版本尚未内置推理权重。"
        )

    def score_postprocess(self, raw_scores: Sequence[Any], **kwargs: Any) -> list[Any]:
        raise NotImplementedError(
            "EmbeddingGemma2VisionProvider 为 v2.1 预留骨架，当前版本尚未实现得分后处理。"
        )

    def delete_model(self) -> dict:
        return {"ok": True, "reserved": True}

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


def create_vision_provider(
    name: str = "chinese-clip-vit-b16", **kwargs: Any
) -> VisionEmbedProvider:
    """按模型名/别名实例化 ``VisionEmbedProvider``。"""
    key = (name or "chinese-clip-vit-b16").strip().lower()
    if key in ("chinese-clip-vit-b16", "chinese-clip", "chinese_clip", "clip"):
        return ChineseClipProvider(**kwargs)
    if key in ("siglip2-base-patch16-224", "siglip2", "siglip2-base"):
        return SigLip2Provider(**kwargs)
    if key in ("jina-clip-v2", "jina-clip", "jinaclip-v2", "jina_clip_v2"):
        return JinaClipV2Provider(**kwargs)
    if key.startswith("embeddinggemma"):
        return EmbeddingGemma2VisionProvider(model=name, **kwargs)
    raise ValueError(
        f"未知视觉向量模型：{name!r}（支持 chinese-clip-vit-b16 / "
        f"siglip2-base-patch16-224 / jina-clip-v2 / embeddinggemma-2-vision）"
    )


def list_vision_providers() -> list[dict]:
    """列出所有内置与预留视觉图文向量提供者规格。"""
    return [
        {
            "id": "onnx:chinese-clip-vit-b16:512",
            "provider": "onnx",
            "model": "chinese-clip-vit-b16",
            "dim": 512,
            "supports_mrl": False,
            "size_mb": 182,
            "role": "default",
            "status": "ready",
        },
        {
            "id": "onnx:siglip2-base-patch16-224:768",
            "provider": "onnx",
            "model": "siglip2-base-patch16-224",
            "dim": 768,
            "supports_mrl": False,
            "size_mb": 420,
            "role": "optional_multilingual",
            "status": "ready",
        },
        {
            "id": "onnx:jina-clip-v2:1024",
            "provider": "onnx",
            "model": "jina-clip-v2",
            "dim": 1024,
            "supports_mrl": True,
            "size_mb": 860,
            "role": "optional_high_accuracy",
            "status": "ready",
        },
        {
            "id": "onnx:embeddinggemma-2-vision:768",
            "provider": "onnx",
            "model": "embeddinggemma-2-vision",
            "dim": 768,
            "supports_mrl": True,
            "size_mb": 0,
            "role": "reserved_v21",
            "status": "reserved",
        },
    ]
