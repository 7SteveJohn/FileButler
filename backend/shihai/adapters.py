# -*- coding: utf-8 -*-
"""可插拔 Embedding 与 LLM 适配器（100% 纯 Python 标准库）。

支持：
- Embedder: OllamaEmbedder, OpenAIEmbedder (兼容 OpenAI/DeepSeek/硅基流动等),
            NullEmbedder, NGramMockEmbedder
- LLMClient: OpenAILLM, OllamaLLM, FunctionLLM
"""

import json
import urllib.request
import zlib


# 空 ProxyHandler 强制直连：系统 HTTP_PROXY 会把 127.0.0.1 请求塞进代理
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Embedder:
    """向量化适配器基类。"""

    model_name = "custom"

    def __call__(self, texts, timeout=20):
        raise NotImplementedError


class OllamaEmbedder(Embedder):
    """本地 Ollama `/api/embed` 适配器（默认 bge-m3，直连绕过系统代理）。"""

    def __init__(self, base="http://127.0.0.1:11434", model="bge-m3",
                 keep_alive="0"):
        self.base = (base or "http://127.0.0.1:11434").rstrip("/")
        self.model = model or "bge-m3"
        self.keep_alive = keep_alive
        self.model_name = "ollama:%s" % self.model

    def __call__(self, texts, timeout=20):
        if not texts:
            return []
        payload = {"model": self.model, "input": list(texts)}
        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive
        req = urllib.request.Request(
            self.base + "/api/embed",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with _DIRECT_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("embeddings") or []


class OpenAIEmbedder(Embedder):
    """OpenAI 兼容 `/embeddings` 适配器（支持 OpenAI / 硅基流动 / vLLM 等）。"""

    def __init__(self, api_key="", base="https://api.openai.com/v1",
                 model="text-embedding-3-small", headers=None,
                 bypass_proxy=False):
        self.api_key = api_key or ""
        self.base = (base or "https://api.openai.com/v1").rstrip("/")
        self.model = model or "text-embedding-3-small"
        self.extra_headers = dict(headers or {})
        self.bypass_proxy = bypass_proxy
        self.model_name = "openai:%s" % self.model

    def __call__(self, texts, timeout=20):
        if not texts:
            return []
        hdrs = {"Content-Type": "application/json"}
        if self.api_key:
            hdrs["Authorization"] = "Bearer " + self.api_key
        hdrs.update(self.extra_headers)
        req = urllib.request.Request(
            self.base + "/embeddings",
            data=json.dumps({
                "model": self.model,
                "input": list(texts),
            }).encode("utf-8"),
            headers=hdrs,
        )
        opener = _DIRECT_OPENER if self.bypass_proxy else urllib.request.urlopen
        if self.bypass_proxy:
            ctx = _DIRECT_OPENER.open(req, timeout=timeout)
        else:
            ctx = opener(req, timeout=timeout)
        with ctx as r:
            body = json.loads(r.read().decode("utf-8"))
        items = sorted(body.get("data") or [], key=lambda x: x.get("index", 0))
        return [it.get("embedding") or [] for it in items]


class NullEmbedder(Embedder):
    """空向量器：禁用语义召回，强制退化为纯关键词（FTS5 + LIKE）检索。"""

    model_name = "null"

    def __call__(self, texts, timeout=20):
        raise OSError("语义通道已禁用 (NullEmbedder)")


class NGramMockEmbedder(Embedder):
    """确定性 2-gram 伪向量器（crc32 哈希，零网络依赖，供离线测试与 --mock 评测）。"""

    def __init__(self, dim=64):
        self.dim = max(8, int(dim))
        self.model_name = "ngram-mock-%d" % self.dim

    def __call__(self, texts, timeout=20):
        out = []
        d = self.dim
        for t in texts:
            s = str(t or "")
            v = [0.0] * d
            grams = {s[i:i + 2] for i in range(max(0, len(s) - 1))}
            if s:
                grams.add(s)
            for g in grams:
                v[zlib.crc32(g.encode("utf-8")) % d] += 1.0
            norm = sum(x * x for x in v) ** 0.5 or 1.0
            out.append([x / norm for x in v])
        return out


class LLMClient:
    """LLM 文本生成适配器基类。"""

    def __call__(self, prompt, json_mode=False, system="", messages=None,
                 timeout=90):
        raise NotImplementedError


class OpenAILLM(LLMClient):
    """OpenAI 兼容 `/chat/completions` 适配器（支持 DeepSeek / OpenAI / 硅基流动等）。"""

    def __init__(self, api_key="", base="https://api.deepseek.com",
                 model="deepseek-chat", temperature=None, headers=None,
                 bypass_proxy=False):
        self.api_key = api_key or ""
        self.base = (base or "https://api.deepseek.com").rstrip("/")
        self.model = model or "deepseek-chat"
        self.temperature = temperature
        self.extra_headers = dict(headers or {})
        self.bypass_proxy = bypass_proxy

    def __call__(self, prompt, json_mode=False, system="", messages=None,
                 timeout=90):
        if messages is not None:
            msgs = list(messages)
        else:
            msgs = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        payload = {"model": self.model, "messages": msgs}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        hdrs = {"Content-Type": "application/json"}
        if self.api_key:
            hdrs["Authorization"] = "Bearer " + self.api_key
        hdrs.update(self.extra_headers)
        req = urllib.request.Request(
            self.base + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=hdrs,
        )
        ctx = (_DIRECT_OPENER.open(req, timeout=timeout)
               if self.bypass_proxy
               else urllib.request.urlopen(req, timeout=timeout))
        with ctx as r:
            data = json.loads(r.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


class OllamaLLM(LLMClient):
    """本地 Ollama `/api/chat` 适配器（直连绕过系统代理）。"""

    def __init__(self, base="http://127.0.0.1:11434", model="qwen3:8b",
                 think=False, num_predict=400):
        self.base = (base or "http://127.0.0.1:11434").rstrip("/")
        self.model = model or "qwen3:8b"
        self.think = think
        self.num_predict = num_predict

    def __call__(self, prompt, json_mode=False, system="", messages=None,
                 timeout=90):
        if messages is not None:
            msgs = list(messages)
        else:
            msgs = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        payload = {
            "model": self.model,
            "stream": False,
            "think": self.think,
            "options": {"num_predict": self.num_predict},
            "messages": msgs,
        }
        if json_mode:
            payload["format"] = "json"
        req = urllib.request.Request(
            self.base + "/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with _DIRECT_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data["message"]["content"]


class FunctionLLM(LLMClient):
    """将任意 callable(prompt) -> str 包装为 LLMClient。"""

    def __init__(self, fn):
        self.fn = fn

    def __call__(self, prompt, json_mode=False, system="", messages=None,
                 timeout=90):
        if messages is not None and not prompt:
            prompt = "\n".join(str(m.get("content") or "") for m in messages)
        try:
            return self.fn(prompt, json_mode=json_mode)
        except TypeError:
            return self.fn(prompt)
