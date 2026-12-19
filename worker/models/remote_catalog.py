"""远程模型目录：`/v1/models` 24h TTL 缓存 + 能力分组过滤 + 可选远程 `models.json`。

安全与离线原则：
1. 缓存只保存归一化后的 ``base_url`` 与模型 ID 分组结果，**绝不落盘任何 API Key**。
2. 远程 ``models.json`` 为可选增强：离线模式（``offline=True`` 或 ``offline_mode=1``）
   静默跳过，不发起任何网络请求；拉取失败或 JSON 校验不通过时静默回落内置推荐表。
"""
import copy
import json
import re
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

DEFAULT_TTL_SECS = 86400  # 24h
CACHE_SETTING_KEY = "remote_models_cache"
MANIFEST_CACHE_SETTING_KEY = "remote_catalog_cache"
MANIFEST_URLS_SETTING_KEY = "remote_catalog_urls"
OFFLINE_SETTING_KEY = "offline_mode"
MAX_CACHED_BASES = 32

# 默认留空：仅在显式配置主/镜像地址时尝试拉取轻量 models.json，避免无配置时静默外联
DEFAULT_MANIFEST_URLS: tuple[str, ...] = ()

_EMBED_PATTERNS = re.compile(
    r"(?:^|[/:\-_])(?:"
    r"embed(?:ding)?s?|bge-(?:m3|large|base|small)|gte-(?:large|base|small|multilingual|qwen)|"
    r"e5-(?:large|base|small|mistral)|nomic-embed|mxbai-embed|snowflake-arctic-embed|"
    r"jina-embeddings?|embeddinggemma|text-embedding|embedding-[0-9]"
    r")(?:$|[/:\-_0-9.])",
    re.IGNORECASE,
)

_OTHER_PATTERNS = re.compile(
    r"(?:^|[/:\-_])(?:"
    r"rerank(?:er)?|bge-reranker|whisper|tts|dall-e|gpt-image|cogview|cogvideo|"
    r"flux|stable-diffusion|sdxl|kolors|wanx|sora|moderation|transcribe|"
    r"cosyvoice|fish-speech|sensevoice|paraformer|audio-preview|realtime-preview"
    r")(?:$|[/:\-_0-9.])",
    re.IGNORECASE,
)


def normalize_base_url(base: str) -> str:
    """规范化 OpenAI 兼容服务端点 URL（scheme/host 小写，去掉尾部斜杠）。"""
    raw = str(base or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return raw
        path = parts.path.rstrip("/")
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))
    except Exception:
        return raw


def is_valid_http_base(base: str) -> bool:
    low = str(base or "").strip().lower()
    return low.startswith(("http://", "https://"))


def classify_model_capability(model_id: str, meta: Optional[dict] = None) -> str:
    """按模型 ID 与可选元数据判定能力分组：``'embed'`` | ``'chat'`` | ``'other'``。"""
    if isinstance(meta, dict):
        mtype = str(meta.get("type") or meta.get("object_type") or "").strip().lower()
        if mtype in ("embed", "embedding", "embeddings"):
            return "embed"
        if mtype in ("rerank", "reranker", "audio", "tts", "stt", "image", "video", "moderation"):
            return "other"
        if mtype in ("chat", "completion", "llm", "vlm"):
            return "chat"
        caps = meta.get("capabilities")
        if isinstance(caps, (list, tuple, set)):
            clow = {str(c).strip().lower() for c in caps}
            if "embedding" in clow or "embeddings" in clow:
                return "embed"
            if "chat" in clow:
                return "chat"

    mid = str(model_id or "").strip()
    if not mid:
        return "other"
    if _OTHER_PATTERNS.search(mid):
        return "other"
    if _EMBED_PATTERNS.search(mid):
        return "embed"
    return "chat"


def group_models(models: Sequence[Any]) -> dict[str, list[str]]:
    """去重保序并按 ``chat`` / ``embed`` / ``other`` 分组。

    ``models`` 支持字符串 ID 列表，或 OpenAI ``/v1/models`` ``data`` dict 列表。
    """
    all_ids: list[str] = []
    chat: list[str] = []
    embed: list[str] = []
    other: list[str] = []
    seen: set[str] = set()

    for item in models or ():
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
            meta = item
        else:
            mid = str(item or "").strip()
            meta = None
        if not mid or mid in seen:
            continue
        seen.add(mid)
        all_ids.append(mid)
        cap = classify_model_capability(mid, meta)
        if cap == "embed":
            embed.append(mid)
        elif cap == "other":
            other.append(mid)
        else:
            chat.append(mid)

    return {
        "models": all_ids,
        "chat": chat,
        "embed": embed,
        "other": other,
    }


def _load_json_setting(get_setting: Optional[Callable[[str, str], Any]], key: str) -> dict:
    if get_setting is None:
        return {}
    try:
        raw = get_setting(key, "")
    except Exception:
        return {}
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _save_json_setting(
    set_setting: Optional[Callable[[str, str], Any]],
    key: str,
    payload: dict,
) -> None:
    if set_setting is None:
        return
    set_setting(key, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _trim_cache_buckets(cache: dict, max_entries: int = MAX_CACHED_BASES) -> dict:
    if len(cache) <= max_entries:
        return cache
    ranked = sorted(
        cache.items(),
        key=lambda kv: float(kv[1].get("fetched_at", 0.0)) if isinstance(kv[1], dict) else 0.0,
        reverse=True,
    )
    return dict(ranked[:max_entries])


def _is_offline(
    offline: Optional[bool],
    get_setting: Optional[Callable[[str, str], Any]],
) -> bool:
    if offline is not None:
        return bool(offline)
    if get_setting is None:
        return False
    try:
        val = str(get_setting(OFFLINE_SETTING_KEY, "0") or "").strip().lower()
        return val in ("1", "true", "yes", "on")
    except Exception:
        return False


def fetch_and_cache_models(
    base: str,
    *,
    fetcher: Callable[[str], dict],
    get_setting: Optional[Callable[[str, str], Any]] = None,
    set_setting: Optional[Callable[[str, str], Any]] = None,
    force: bool = False,
    ttl_secs: int = DEFAULT_TTL_SECS,
    now_fn: Optional[Callable[[], float]] = None,
) -> dict:
    """带 24h TTL 缓存与能力分组过滤的 ``/v1/models`` 拉取。"""
    raw_base = str(base or "").strip()
    if not raw_base:
        return {"ok": False, "error": "服务地址未填写"}
    if not is_valid_http_base(raw_base):
        return {"ok": False, "error": "服务地址必须以 http:// 或 https:// 开头"}

    norm = normalize_base_url(raw_base)
    ttl = max(0, int(ttl_secs))
    now = float((now_fn or time.time)())

    cache = _load_json_setting(get_setting, CACHE_SETTING_KEY)
    entry = cache.get(norm) if isinstance(cache.get(norm), dict) else None

    if (
        not force
        and ttl > 0
        and entry is not None
        and isinstance(entry.get("models"), list)
        and (now - float(entry.get("fetched_at", 0.0))) < ttl
    ):
        grouped = {
            "models": list(entry.get("models", [])),
            "chat": list(entry.get("chat", [])),
            "embed": list(entry.get("embed", [])),
            "other": list(entry.get("other", [])),
        }
        if not grouped["chat"] and not grouped["embed"] and not grouped["other"] and grouped["models"]:
            grouped = group_models(grouped["models"])
        return {
            "ok": True,
            "base": norm,
            **grouped,
            "cached": True,
            "stale": False,
            "fetched_at": float(entry.get("fetched_at", 0.0)),
            "ttl_secs": ttl,
        }

    res = fetcher(norm)
    if res and res.get("ok"):
        source_items = res.get("raw") if isinstance(res.get("raw"), list) else res.get("models", [])
        grouped = group_models(source_items)
        new_entry = {
            **grouped,
            "fetched_at": now,
        }
        cache[norm] = new_entry
        cache = _trim_cache_buckets(cache)
        _save_json_setting(set_setting, CACHE_SETTING_KEY, cache)
        return {
            "ok": True,
            "base": norm,
            **grouped,
            "cached": False,
            "stale": False,
            "fetched_at": now,
            "ttl_secs": ttl,
        }

    err = str((res or {}).get("error") or "拉取模型列表失败")
    out: dict[str, Any] = {
        "ok": False,
        "base": norm,
        "error": err,
        "cached": False,
        "stale": False,
        "ttl_secs": ttl,
    }
    if entry is not None and isinstance(entry.get("models"), list):
        out.update({
            "stale": True,
            "models": list(entry.get("models", [])),
            "chat": list(entry.get("chat", [])),
            "embed": list(entry.get("embed", [])),
            "other": list(entry.get("other", [])),
            "fetched_at": float(entry.get("fetched_at", 0.0)),
        })
    return out


def clear_models_cache(
    base: Optional[str] = None,
    *,
    get_setting: Optional[Callable[[str, str], Any]] = None,
    set_setting: Optional[Callable[[str, str], Any]] = None,
) -> bool:
    """清除指定端点或全部 ``/v1/models`` 缓存。"""
    if base is None:
        _save_json_setting(set_setting, CACHE_SETTING_KEY, {})
        return True
    norm = normalize_base_url(base)
    cache = _load_json_setting(get_setting, CACHE_SETTING_KEY)
    removed = norm in cache
    cache.pop(norm, None)
    _save_json_setting(set_setting, CACHE_SETTING_KEY, cache)
    return removed


# ---------- 可选轻量远程 models.json 推荐清单 ----------


def builtin_catalog() -> dict:
    """从 ``backend.model_rec`` 组装权威内置推荐表副本。"""
    from backend import model_rec

    return {
        "version": getattr(model_rec, "CATALOG_VERSION", "2026-12"),
        "local_gpu_tiers": copy.deepcopy(model_rec.LOCAL_GPU_TIERS),
        "local_cpu_tiers": copy.deepcopy(model_rec.LOCAL_CPU_TIERS),
        "advanced_local_models": copy.deepcopy(
            getattr(model_rec, "ADVANCED_LOCAL_MODELS", [])
        ),
        "dedicated": {
            "embed": model_rec.EMBED_MODEL,
            "embed_new": getattr(model_rec, "EMBED_MODEL_NEW", model_rec.EMBED_MODEL),
            "embed_optional": list(
                getattr(model_rec, "EMBED_MODELS_OPTIONAL", (model_rec.EMBED_MODEL,))
            ),
            "vl": model_rec.VL_MODEL,
            "vl_legacy": getattr(model_rec, "VL_MODEL_LEGACY", "qwen2.5vl:7b"),
            "vl_advanced": getattr(model_rec, "VL_MODEL_ADVANCED", model_rec.VL_MODEL),
            "ocr": model_rec.OCR_MODEL,
            "ocr_fallback": getattr(model_rec, "OCR_MODEL_FALLBACK", ""),
        },
        "cloud": copy.deepcopy(model_rec.CLOUD_RECOMMEND),
    }


def validate_catalog_payload(data: Any) -> Optional[dict]:
    """校验远程 ``models.json`` 载荷；不合法返回 ``None``。"""
    if not isinstance(data, dict):
        return None
    cleaned: dict[str, Any] = {}
    if "version" in data:
        if not isinstance(data["version"], str) or not data["version"].strip():
            return None
        cleaned["version"] = data["version"].strip()
    if "updated_at" in data:
        if not isinstance(data["updated_at"], (str, int, float)):
            return None
        cleaned["updated_at"] = data["updated_at"]

    if "cloud" in data:
        cloud = data["cloud"]
        if not isinstance(cloud, dict):
            return None
        valid_cloud = {}
        for url, cfg in cloud.items():
            if not is_valid_http_base(url) or not isinstance(cfg, dict):
                return None
            rec = cfg.get("recommend", "")
            models = cfg.get("models", [])
            if not isinstance(rec, str) or not isinstance(models, list):
                return None
            norm_models = []
            for m in models:
                if not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip():
                    return None
                norm_models.append({
                    "name": m["name"].strip(),
                    "note": str(m.get("note") or "").strip(),
                })
            valid_cloud[str(url).strip().rstrip("/")] = {
                "recommend": rec.strip(),
                "models": norm_models,
            }
        cleaned["cloud"] = valid_cloud

    if "advanced_local_models" in data:
        adv = data["advanced_local_models"]
        if not isinstance(adv, list):
            return None
        valid_adv = []
        for item in adv:
            if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not item["model"].strip():
                return None
            valid_adv.append(copy.deepcopy(item))
        cleaned["advanced_local_models"] = valid_adv

    if "dedicated" in data:
        ded = data["dedicated"]
        if not isinstance(ded, dict):
            return None
        cleaned["dedicated"] = copy.deepcopy(ded)

    # 至少包含一个有效业务段才视为合法 manifest
    if not any(k in cleaned for k in ("cloud", "advanced_local_models", "dedicated")):
        return None
    return cleaned


def _merge_catalog(base: dict, remote: dict) -> dict:
    merged = copy.deepcopy(base)
    if "version" in remote:
        merged["version"] = remote["version"]
    if "updated_at" in remote:
        merged["updated_at"] = remote["updated_at"]
    if "cloud" in remote:
        cloud = merged.setdefault("cloud", {})
        for url, cfg in remote["cloud"].items():
            cloud[url] = copy.deepcopy(cfg)
    if "advanced_local_models" in remote:
        merged["advanced_local_models"] = copy.deepcopy(remote["advanced_local_models"])
    if "dedicated" in remote:
        merged.setdefault("dedicated", {}).update(copy.deepcopy(remote["dedicated"]))
    return merged


def _resolve_manifest_urls(
    urls: Optional[Sequence[str]],
    get_setting: Optional[Callable[[str, str], Any]],
) -> list[str]:
    if urls is not None:
        cand = list(urls)
    else:
        cand = []
        if get_setting is not None:
            try:
                raw = str(get_setting(MANIFEST_URLS_SETTING_KEY, "") or "").strip()
            except Exception:
                raw = ""
            if raw:
                if raw.startswith("["):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, list):
                            cand = [str(u) for u in parsed]
                    except Exception:
                        cand = []
                else:
                    cand = [u.strip() for u in raw.split(",") if u.strip()]
        if not cand:
            cand = list(DEFAULT_MANIFEST_URLS)
    return [str(u).strip() for u in cand if is_valid_http_base(str(u or ""))]


def fetch_remote_catalog(
    *,
    urls: Optional[Sequence[str]] = None,
    offline: Optional[bool] = None,
    force: bool = False,
    ttl_secs: int = DEFAULT_TTL_SECS,
    timeout: tuple[float, float] = (3.0, 8.0),
    http_get: Optional[Callable[..., Any]] = None,
    get_setting: Optional[Callable[[str, str], Any]] = None,
    set_setting: Optional[Callable[[str, str], Any]] = None,
    now_fn: Optional[Callable[[], float]] = None,
) -> dict:
    """拉取可选轻量远程 ``models.json``（离线静默跳过，失败回落内置表）。"""
    base_cat = builtin_catalog()
    ttl = max(0, int(ttl_secs))
    now = float((now_fn or time.time)())

    if _is_offline(offline, get_setting):
        return {
            "ok": True,
            "source": "builtin",
            "offline": True,
            "skipped": True,
            "cached": False,
            "fallback": False,
            "error": "",
            "catalog": base_cat,
        }

    cached_entry = _load_json_setting(get_setting, MANIFEST_CACHE_SETTING_KEY)
    if (
        not force
        and ttl > 0
        and isinstance(cached_entry.get("payload"), dict)
        and (now - float(cached_entry.get("fetched_at", 0.0))) < ttl
    ):
        validated = validate_catalog_payload(cached_entry["payload"])
        if validated is not None:
            return {
                "ok": True,
                "source": "cache",
                "offline": False,
                "skipped": False,
                "cached": True,
                "fallback": False,
                "url": str(cached_entry.get("url") or ""),
                "fetched_at": float(cached_entry.get("fetched_at", 0.0)),
                "error": "",
                "catalog": _merge_catalog(base_cat, validated),
            }

    target_urls = _resolve_manifest_urls(urls, get_setting)
    if not target_urls:
        return {
            "ok": True,
            "source": "builtin",
            "offline": False,
            "skipped": True,
            "cached": False,
            "fallback": False,
            "error": "",
            "catalog": base_cat,
        }

    getter = http_get
    if getter is None:
        import requests

        getter = requests.get

    last_err = ""
    for url in target_urls:
        try:
            resp = getter(url, timeout=timeout)
            resp.raise_for_status()
            payload = validate_catalog_payload(resp.json())
            if payload is None:
                last_err = "远程 models.json 格式校验失败"
                continue
            _save_json_setting(
                set_setting,
                MANIFEST_CACHE_SETTING_KEY,
                {"url": url, "fetched_at": now, "payload": payload},
            )
            return {
                "ok": True,
                "source": "remote",
                "offline": False,
                "skipped": False,
                "cached": False,
                "fallback": False,
                "url": url,
                "fetched_at": now,
                "error": "",
                "catalog": _merge_catalog(base_cat, payload),
            }
        except Exception as exc:
            last_err = str(exc)[:200]

    # 所有远程地址均失败：静默回落内置推荐表，绝不抛异常阻断调用方
    return {
        "ok": True,
        "source": "builtin",
        "offline": False,
        "skipped": False,
        "cached": False,
        "fallback": True,
        "error": last_err,
        "catalog": base_cat,
    }
