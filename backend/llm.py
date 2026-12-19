"""LLM 接入层：本地 Ollama 或 OpenAI 兼容云端 API 二选一，对话与向量化可独立配置。

省钱混搭示例：对话走云端 API（质量好），向量化留本地 bge-m3（免费）。
API 密钥仅保存在本机 SQLite，不经过任何第三方。
"""
import json
import time

import requests

from backend import db
from backend import dpapi
from backend import model_rec
from backend.ollama_client import OllamaClient, http_error_detail, post_retry


def _cloud_models(url):
    cfg = model_rec.CLOUD_RECOMMEND.get(url) or {}
    return [dict(m) for m in cfg.get("models", ())]


# 常见 OpenAI 兼容服务商（填到 /v1 或等价路径为止）
# models: 该服务商 2026-12 兜底推荐模型（与 model_rec.CLOUD_RECOMMEND 保持严格同步）
# local: 本机服务，无需密钥，请求必须绕过系统代理
LMSTUDIO_BASE = "http://127.0.0.1:1234/v1"
STRATA_BASE = "http://127.0.0.1:8080/v1"
API_PRESETS = [
    {"label": "LM Studio（本机）", "value": LMSTUDIO_BASE, "local": True,
     "models": []},
    {"label": "Strata（本机）", "value": STRATA_BASE, "local": True,
     "no_embeddings": True, "models": []},
    # 各家模型 id 随版本漂移，预设只填地址，模型走「拉取模型列表」从服务端取真实 id
    {"label": "小米 MiMo", "value": "https://api.xiaomimimo.com/v1",
     "models": []},
    {"label": "DeepSeek", "value": "https://api.deepseek.com/v1",
     "models": _cloud_models("https://api.deepseek.com/v1")},
    {"label": "智谱 GLM", "value": "https://open.bigmodel.cn/api/paas/v4",
     "models": _cloud_models("https://open.bigmodel.cn/api/paas/v4")},
    {"label": "Kimi / Moonshot", "value": "https://api.moonshot.cn/v1",
     "models": _cloud_models("https://api.moonshot.cn/v1")},
    {"label": "通义千问", "value": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "models": _cloud_models("https://dashscope.aliyuncs.com/compatible-mode/v1")},
    {"label": "硅基流动", "value": "https://api.siliconflow.cn/v1",
     "models": _cloud_models("https://api.siliconflow.cn/v1")},
    {"label": "OpenRouter", "value": "https://openrouter.ai/api/v1",
     "models": _cloud_models("https://openrouter.ai/api/v1")},
    {"label": "OpenAI", "value": "https://api.openai.com/v1",
     "models": _cloud_models("https://api.openai.com/v1")},
]


def mode():
    return db.get_setting("llm_mode", "ollama") or "ollama"  # ollama | api


def embed_source():
    return db.get_setting("embed_source", "follow") or "follow"  # follow | ollama | api


def api_base():
    return (db.get_setting("api_base", "") or "").strip().rstrip("/")


_API_KEY_UNREADABLE = False


def save_api_key(raw_key):
    """安全保存 API Key：Windows 下使用 DPAPI 加密并加 dpapi: 前缀落盘。"""
    global _API_KEY_UNREADABLE
    k = (raw_key or "").strip()
    _API_KEY_UNREADABLE = False
    if not k:
        db.set_setting("api_key", "")
        return ""
    stored = dpapi.protect(k)
    db.set_setting("api_key", stored)
    return stored


def api_key_unreadable():
    """最近一次读取密钥时是否因跨机/换账户 DPAPI 不可解而失效。"""
    api_key()
    return _API_KEY_UNREADABLE


def api_key():
    global _API_KEY_UNREADABLE
    raw = (db.get_setting("api_key", "") or "").strip()
    if not raw:
        _API_KEY_UNREADABLE = False
        return ""
    plain, ok = dpapi.unprotect(raw)
    _API_KEY_UNREADABLE = not ok
    return plain if ok else ""


def api_key_masked():
    """设置页回显用的打码密钥：只露尾 4 位，够用户认出存过哪把钥匙，
    不够还原密钥本身；空串表示还没有已保存的密钥。"""
    k = api_key()
    if not k:
        return ""
    head = "sk-" if k.lower().startswith("sk-") else ""
    tail = k[-4:] if len(k) >= 12 else ""
    return f"{head}****{tail}"


def api_chat_model():
    return (db.get_setting("api_chat_model", "") or "").strip()


def api_embed_model():
    return (db.get_setting("api_embed_model", "") or "").strip()


def _norm_endpoint(base, path):
    if base.endswith(path):
        return base
    return base + path


# 本机直连 session：与 Ollama 客户端同理，系统代理会把 127.0.0.1 的请求
# 也转出去，LM Studio 明明在本机却「连不上/等超时」。
_local_session = requests.Session()
_local_session.trust_env = False


def is_local_base(base):
    """OpenAI 兼容端点是否指向本机（本机服务无需密钥）。"""
    b = (base or "").lower()
    for marker in ("//127.0.0.1", "//localhost", "//[::1]"):
        if marker in b:
            return True
    return False


def _session_for(base):
    return _local_session if is_local_base(base) else requests


class OpenAICompatClient:
    """OpenAI 兼容协议客户端（chat/completions + embeddings，支持 SSE 流式与视觉图片）。"""

    def __init__(self, base="", key="", chat_model="", embed_model=""):
        self.base = base or api_base()
        self.key = key or api_key()
        self._chat_model = chat_model or api_chat_model()
        self._embed_model = embed_model or api_embed_model()

    # ---- 基础 ----

    def _headers(self):
        # LM Studio 等本地服务不需要密钥：无密钥时干脆不发 Authorization，
        # 避免把上一次配置的云端密钥发给本机服务
        h = {"Content-Type": "application/json"}
        if self.key:
            h["Authorization"] = f"Bearer {self.key}"
        return h

    def configured(self):
        # 密钥可空：本机服务（LM Studio）不设密钥
        return bool(self.base and self._chat_model)

    def chat_model(self):
        return self._chat_model

    def embed_model(self):
        return self._embed_model

    # ---- 对话 ----

    def chat(self, messages, stream_cb=None, options=None, think=False, format=None,
             cancel_event=None):
        """format: JSON Schema dict 时发送 response_format（json_schema 模式）做
        结构化输出；服务端 400 不支持时自动去掉该字段重试一次（仅非流式——流式
        只用于对话 UI、结构化输出走分类器的非流式路径，故流式原样透传不降级）。
        cancel_event: threading.Event，流式期间置位即中断生成。"""
        payload = {"model": self._chat_model, "messages": messages,
                   "stream": bool(stream_cb)}
        if format is not None:
            # 优先 json_schema（连 category 枚举都能强约束）；不预先退到宽松的
            # json_object——那样枚举约束就没了，兼容性问题交给 400 降级兜底
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": format},
            }
        if options:
            if "temperature" in options:
                payload["temperature"] = options["temperature"]
            if "num_predict" in options:
                payload["max_tokens"] = options["num_predict"]
        if cancel_event is not None and cancel_event.is_set():
            return ""
        url = _norm_endpoint(self.base, "/chat/completions")
        s = _session_for(self.base)
        if stream_cb:
            # 流式不重试（只对幂等调用重试，见 ollama_client.post_retry）：
            # 断流重发会把已回调给 stream_cb 的 token 重复输出
            r = s.post(url, headers=self._headers(), json=payload,
                       stream=True, timeout=(10, 600))
            try:
                r.raise_for_status()
            except requests.HTTPError as e:
                raise requests.HTTPError(http_error_detail(e)) from e
        else:
            try:
                r = post_retry(s.post, url, headers=self._headers(), json=payload,
                               timeout=(10, 600))
            except requests.HTTPError as e:
                if (payload.get("response_format") is not None
                        and e.response is not None and e.response.status_code == 400):
                    # 服务端不认 response_format/json_schema：去掉该字段重试一次，
                    # 输出格式约束退回提示词 + 解析层正则/json.loads 兜底
                    payload.pop("response_format")
                    try:
                        r = post_retry(s.post, url, headers=self._headers(),
                                       json=payload, timeout=(10, 600))
                    except requests.HTTPError as e2:
                        raise requests.HTTPError(http_error_detail(e2)) from e2
                else:
                    raise requests.HTTPError(http_error_detail(e)) from e
        if not stream_cb:
            data = r.json()
            return data["choices"][0]["message"].get("content") or ""
        full = []
        if cancel_event is not None and hasattr(cancel_event, "attach"):
            cancel_event.attach(r)
        try:
            for line in r.iter_lines():
                if cancel_event is not None and cancel_event.is_set():
                    break
                if not line:
                    continue
                text = line.decode("utf-8", errors="ignore")
                if not text.startswith("data:"):
                    continue
                body = text[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    delta = json.loads(body)["choices"][0].get("delta", {})
                    tok = delta.get("content") or ""
                except Exception:
                    tok = ""
                if tok:
                    full.append(tok)
                    stream_cb(tok)
        except Exception:
            if cancel_event is not None and cancel_event.is_set():
                return "".join(full)
            raise
        finally:
            if cancel_event is not None and hasattr(cancel_event, "detach"):
                cancel_event.detach(r)
            try:
                r.close()
            except Exception:
                pass
        return "".join(full)

    # ---- 向量化 ----

    def embed(self, texts, batch=32):
        # 只对幂等调用重试（embed 无副作用）：连接错误/超时/5xx/429 退避重试，
        # 其余 4xx 直接报错
        s = _session_for(self.base)
        vectors = []
        for i in range(0, len(texts), batch):
            try:
                r = post_retry(s.post, _norm_endpoint(self.base, "/embeddings"),
                               headers=self._headers(),
                               json={"model": self._embed_model,
                                     "input": texts[i:i + batch]},
                               timeout=(10, 300))
            except requests.HTTPError as e:
                raise requests.HTTPError(http_error_detail(e)) from e
            data = r.json()["data"]
            vectors.extend(d["embedding"] for d in sorted(data, key=lambda x: x["index"]))
        return vectors

    def embed_one(self, text):
        return self.embed([text])[0]

    # ---- 视觉 ----

    def describe_image(self, image_path, vl_model=None):
        import base64
        from backend import imgdecode
        # 统一等比预缩放到长边 <= 1024px（不改动原图），大幅降低云端视觉 API 的 token 消耗与上传耗时
        raw, mime = imgdecode.resized_jpeg_bytes(image_path, max_side=1024, quality=85)
        b64 = base64.b64encode(raw).decode("ascii")
        content = [
            {"type": "text", "text":
                "请分析这张图片，严格按以下两部分输出，不要多余内容：\n"
                "描述：用一两句话客观描述图片内容、场景和主体\n"
                "文字：逐字转录图中所有可见文字（含中文/英文/数字），没有文字则写「无」"},
            {"type": "image_url", "image_url": {"url": f"data:image/{mime};base64,{b64}"}},
        ]
        answer = self.chat([{"role": "user", "content": content}],
                           options={"temperature": 0.1, "num_predict": 300})
        return _split_desc_ocr(answer)


def _split_desc_ocr(content):
    """把视觉模型输出拆成 (描述, OCR 文字)。"""
    content = (content or "").strip()
    desc, ocr = content, ""
    if "\n" in content:
        lines = content.splitlines()
        desc_lines, ocr_lines, in_ocr = [], [], False
        for line in lines:
            if line.strip().startswith(("文字", "文字：", "文字:")):
                in_ocr = True
                rest = line.split("：", 1)[-1].split(":", 1)[-1].strip()
                if rest and not rest.startswith("文字"):
                    ocr_lines.append(rest)
                continue
            (ocr_lines if in_ocr else desc_lines).append(line)
        desc = "\n".join(desc_lines).strip() or content
        ocr = "\n".join(ocr_lines).strip()
    return desc, ocr


# ---------- 工厂与可用性 ----------

def list_remote_models(base=None, key=""):
    """拉取 OpenAI 兼容端点的模型列表（LM Studio / 云端服务商通用）。
    返回 {"ok": bool, "models": [id]} 或 {"ok": False, "error": str}。"""
    base = (base or api_base()).strip().rstrip("/")
    if not base:
        return {"ok": False, "error": "服务地址未填写"}
    if not base.lower().startswith(("http://", "https://")):
        return {"ok": False, "error": "服务地址必须以 http:// 或 https:// 开头"}
    if not key and not is_local_base(base):
        key = api_key()  # 前端不回显明文，留空=沿用已保存的；本机服务无需密钥
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        r = _session_for(base).get(_norm_endpoint(base, "/models"),
                                   headers=headers, timeout=(5, 15))
        r.raise_for_status()
        ids = [m.get("id", "") for m in r.json().get("data", [])]
        return {"ok": True, "models": [i for i in ids if i]}
    except requests.HTTPError as e:
        return {"ok": False, "error": http_error_detail(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def list_remote_models_cached(base=None, key="", force=False, ttl_secs=86400):
    """拉取并按 24h TTL 缓存 OpenAI 兼容端点的模型列表，按 chat / embed 能力分组返回。

    缓存写入 settings 表（绝不保存 API Key）；force=True 强制刷新。
    """
    from worker.models import remote_catalog

    target = (base or api_base()).strip().rstrip("/")
    return remote_catalog.fetch_and_cache_models(
        target,
        fetcher=lambda b: list_remote_models(b, key),
        get_setting=db.get_setting,
        set_setting=db.set_setting,
        force=bool(force),
        ttl_secs=ttl_secs,
    )


def detect_local():
    """探测本机 Ollama(11434) 与 LM Studio(1234)，供设置页一键填入。"""
    st = OllamaClient().status()
    r = list_remote_models(LMSTUDIO_BASE, "")
    return {
        "ollama": {"running": st["running"], "models": st["models"],
                   "chat_model": st.get("chat_model", "")},
        "lmstudio": {"running": bool(r["ok"]), "base": LMSTUDIO_BASE,
                     "models": r.get("models", [])},
    }


def get_chat_client():
    if mode() == "api":
        return OpenAICompatClient()
    return OllamaClient()


def get_embed_client():
    es = embed_source()
    if es == "ollama" or (es == "follow" and mode() == "ollama"):
        return OllamaClient()
    return OpenAICompatClient()


def chat_status(fresh=False):
    """{"ok": bool, "code": str, "args": dict, "reason": str} —— 对话模型可用性。

    reason 是中文兜底文案（日志、错误对象里直接用）；界面按 code 取本地化文案，
    这样英文界面不会因为服务端拼好的中文句子漏字。
    """
    if mode() == "api":
        c = OpenAICompatClient()
        if not api_base():
            return {"ok": False, "code": "api_no_base", "reason": "服务地址未配置"}
        if not c.chat_model():
            return {"ok": False, "code": "api_no_model", "reason": "对话模型名未填写"}
        # 云端服务没有密钥必然 401：提前给出可照做的提示，而不是等调用失败
        if not api_key() and not is_local_base(api_base()):
            return {"ok": False, "code": "api_no_key", "reason": "API Key 未填写"}
        return {"ok": True, "code": "api_local" if is_local_base(api_base()) else "api_cloud",
                "reason": "本机服务" if is_local_base(api_base()) else "云端 API"}
    oc = OllamaClient()
    st = oc.status(fresh=True) if fresh else oc.status()
    if not st["running"]:
        return {"ok": False, "code": "ollama_down", "reason": "Ollama 未运行"}
    if not st["chat_ready"]:
        return {"ok": False, "code": "model_missing", "args": {"model": st["chat_model"]},
                "reason": f"本地模型 {st['chat_model']} 未安装"}
    return {"ok": True, "code": "ollama_ok", "args": {"model": st["chat_model"]},
            "reason": f"Ollama · {st['chat_model']}"}


def embed_status():
    es = embed_source()
    using_ollama = es == "ollama" or (es == "follow" and mode() == "ollama")
    if using_ollama:
        oc = OllamaClient()
        st = oc.status()
        if not st["running"]:
            return {"ok": False, "code": "ollama_down", "reason": "Ollama 未运行"}
        if not st["embed_ready"]:
            return {"ok": False, "code": "embed_missing", "reason": "向量模型 bge-m3 未安装"}
        return {"ok": True, "code": "embed_ok", "args": {"model": oc.embed_model()},
                "reason": f"本地 · {oc.embed_model()}"}
    c = OpenAICompatClient()
    if not api_base():
        return {"ok": False, "code": "api_no_base", "reason": "服务地址未配置"}
    if not c.embed_model():
        return {"ok": False, "code": "embed_no_model",
                "reason": "向量模型名未填写（或改用本地 bge-m3）"}
    if not api_key() and not is_local_base(api_base()):
        return {"ok": False, "code": "api_no_key", "reason": "API Key 未填写"}
    local = is_local_base(api_base())
    return {"ok": True, "code": "embed_api_local" if local else "embed_api_cloud",
            "args": {"model": c.embed_model()},
            "reason": ("本机 · " if local else "云端 · ") + c.embed_model()}


def chat_available(fresh=False):
    return chat_status(fresh=fresh)["ok"]


def embed_available():
    return embed_status()["ok"]


def provider_summary():
    cs, es = chat_status(), embed_status()
    key = api_key()
    return {"mode": mode(), "embed_source": embed_source(),
            "api_base": api_base(), "has_key": bool(key),
            "api_key_masked": api_key_masked(),
            "api_key_unreadable": _API_KEY_UNREADABLE,
            "api_chat_model": api_chat_model(), "api_embed_model": api_embed_model(),
            "chat": cs, "embed": es,
            "ollama_running": OllamaClient().status()["running"]}


def test_chat():
    """连通性测试：发一句极短请求，返回延迟与回复。
    不带 temperature：部分兼容服务对精确 0 也报 400，连通性测试没必要带它。
    失败且是 API 模式时，顺带拉一次 /models 把该服务真实支持的模型 id 列出来——
    「Unsupported model xxx」十有八九是模型名和它家的叫法对不上，光报错解决不了。"""
    t0 = time.time()
    try:
        client = get_chat_client()
        reply = client.chat([{"role": "user", "content": "回复两个字：已连通"}],
                            options={"num_predict": 20}, think=False)
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000),
                "reply": reply.strip()[:60], "provider": chat_status()["reason"]}
    except Exception as e:
        err = str(e)
        if mode() == "api" and api_base():
            r = list_remote_models()
            if r.get("ok") and r.get("models"):
                ids = r["models"]
                shown = "、".join(ids[:8]) + ("…" if len(ids) > 8 else "")
                err += f"\n该服务可用模型（{len(ids)} 个）：{shown}"
        return {"ok": False, "error": err[:400],
                "latency_ms": int((time.time() - t0) * 1000)}
