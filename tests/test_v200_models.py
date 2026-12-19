"""FileButler v2.0.0 Phase 4 Lane A 离线单元测试套件：
覆盖统一可插拔多模态模型层（EmbedProvider / VisionEmbedProvider /
VectorSpaceRegistry / remote_catalog）、2026-12 优雅留白推荐表、
Strata 预设与不盲扫 8080、list_remote_models_cached 24h TTL 缓存、
describe_image think=False HTTP 400 降级重试、clip_img.delete_model 清空 _anchor_vec。

全程使用独立临时沙盒目录与本地回环 / mock HTTP，零真实外网请求，
严禁读写 F:\\filebutler\\ 或真实 %APPDATA%\\FileButler\\。
"""
import copy
import json
import math
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import numpy as np
from PIL import Image

_SANDBOX = tempfile.mkdtemp(prefix="fb_captest_v200_models_")
os.environ["APPDATA"] = _SANDBOX

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend import db, llm, model_rec, ollama_client  # noqa: E402
from backend.knowledge import clip_img  # noqa: E402
from worker.models import (  # noqa: E402
    DEFAULT_CLIP_SPACE_ID,
    DEFAULT_QWEN3_QUERY_INSTRUCT,
    DEFAULT_TTL_SECS,
    BgeM3Provider,
    ChineseClipProvider,
    EmbeddingGemma2Provider,
    EmbeddingGemma2VisionProvider,
    EmbedProvider,
    JinaClipV2Provider,
    OpenAICompatEmbedProvider,
    Qwen3EmbedProvider,
    SigLip2Provider,
    VectorSpaceError,
    VectorSpaceMismatchError,
    VectorSpaceRegistry,
    VisionEmbedProvider,
    builtin_catalog,
    classify_model_capability,
    clear_models_cache,
    create_embed_provider,
    create_vision_provider,
    fetch_and_cache_models,
    fetch_remote_catalog,
    group_models,
    list_embed_providers,
    list_vision_providers,
    make_space_id,
    parse_space_id,
    validate_catalog_payload,
)
from worker.storage.multi_db import MultiDbStore, ReadOnlyViolationError  # noqa: E402
from worker.storage.schema import init_all  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def _approx_norm1(vec, tol=1e-4):
    n = math.sqrt(sum(float(x) * float(x) for x in vec))
    return abs(n - 1.0) <= tol


def _raises(exc_cls, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        return False, None
    except exc_cls as exc:
        return True, exc
    except Exception as exc:
        return False, exc


class _FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.t = float(start)

    def now(self):
        return self.t

    def advance(self, secs):
        self.t += float(secs)


class _StubEmbedClient:
    def __init__(self, out_dim):
        self.out_dim = out_dim
        self.calls = []

    def embed_for_model(self, model, texts, batch=None):
        self.calls.append((model, list(texts), batch))
        res = []
        for idx, t in enumerate(texts):
            v = [0.0] * self.out_dim
            v[0] = float(len(t) + 1)
            v[1] = float(idx + 2)
            if self.out_dim > 2:
                v[2] = 0.5
            res.append(v)
        return res

    def embed(self, texts, batch=32):
        return self.embed_for_model("stub", texts, batch=batch)


class _FakeIO:
    def __init__(self, name):
        self.name = name


class _FakeTokenizer:
    def __init__(self, seq_len=16):
        self.seq_len = seq_len
        self.encoded_texts = []

    def encode(self, text):
        self.encoded_texts.append(text)
        ids = [1] + [((ord(ch) % 200) + 2) for ch in text[: self.seq_len - 2]] + [2]
        mask = [1] * len(ids)
        while len(ids) < self.seq_len:
            ids.append(0)
            mask.append(0)
        return SimpleNamespace(ids=ids, attention_mask=mask)


class _FakeOnnxSession:
    def __init__(self, in_names, out_name, out_dim, fail_batch_gt1=False):
        self._in_names = list(in_names)
        self._out_name = out_name
        self._out_dim = out_dim
        self.fail_batch_gt1 = fail_batch_gt1
        self.feeds = []

    def get_inputs(self):
        return [_FakeIO(n) for n in self._in_names]

    def get_outputs(self):
        return [_FakeIO(self._out_name)]

    def run(self, out_names, feed):
        first_arr = next(iter(feed.values()))
        bsz = int(first_arr.shape[0])
        self.feeds.append({k: tuple(v.shape) for k, v in feed.items()})
        if self.fail_batch_gt1 and bsz > 1:
            raise RuntimeError("simulated batch failure")
        mat = np.zeros((bsz, self._out_dim), dtype=np.float32)
        for i in range(bsz):
            mat[i, 0] = 3.0 + i
            mat[i, 1] = 4.0
            mat[i, self._out_dim - 1] = 10.0  # 供验证 MRL 截断后重新 L2 归一化
        return [mat]


class _FakeLocalServer:
    """本地回环假服务：同时模拟 Ollama（/api/embed, /api/chat）与 OpenAI（/v1/models, /v1/embeddings）。"""

    def __init__(self):
        self.embed_reqs = []
        self.chat_reqs = []
        self.models_reqs = 0
        self.reject_think_400 = False
        self.always_400 = False
        self.chat_status = 200
        self.chat_reply = "描述：窗台上的橘猫在晒太阳\n文字：无"
        self.models_payload = [
            {"id": "deepseek-flash", "object": "model"},
            {"id": "deepseek-v4-pro", "object": "model"},
            {"id": "qwen3-embedding:0.6b", "object": "model"},
            {"id": "text-embedding-3-small", "object": "model"},
            {"id": "bge-reranker-v2-m3", "object": "model"},
            {"id": "whisper-large-v3", "object": "model"},
        ]
        self.fail_models = False

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith("/v1/models"):
                    outer.models_reqs += 1
                    if outer.fail_models:
                        self._json(503, {"error": {"message": "upstream unavailable"}})
                        return
                    self._json(200, {"data": outer.models_payload})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n)) if n else {}
                if self.path.endswith("/api/embed"):
                    outer.embed_reqs.append(body)
                    model = body.get("model", "")
                    dim = 2560 if "4b" in model else 1024
                    inp = body.get("input", [])
                    vecs = [[float(i + 1)] + [0.0] * (dim - 1) for i in range(len(inp))]
                    self._json(200, {"embeddings": vecs})
                elif self.path.endswith("/api/chat"):
                    outer.chat_reqs.append(body)
                    if outer.always_400:
                        self._json(400, {"error": "invalid payload parameter"})
                        return
                    if outer.reject_think_400 and "think" in body:
                        self._json(400, {"error": "think option not supported by model"})
                        return
                    if outer.chat_status != 200:
                        self._json(outer.chat_status, {"error": "server error"})
                        return
                    self._json(200, {"message": {"role": "assistant", "content": outer.chat_reply}})
                elif self.path.endswith("/v1/embeddings"):
                    outer.embed_reqs.append(body)
                    inp = body.get("input", [])
                    if isinstance(inp, str):
                        inp = [inp]
                    data = [
                        {"index": i, "embedding": [3.0, 4.0, 0.0, 0.0]}
                        for i in range(len(inp))
                    ]
                    self._json(200, {"data": data})
                else:
                    self._json(404, {"error": "not found"})

            def _json(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self.ollama_host = f"http://127.0.0.1:{self.port}"
        self.openai_base = f"http://127.0.0.1:{self.port}/v1"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


def test_embed_providers(srv):
    print("\n[1] EmbedProvider 抽象与实现")
    stub1024 = _StubEmbedClient(1024)
    bge = BgeM3Provider(client=stub1024)
    check("BgeM3Provider is EmbedProvider", isinstance(bge, EmbedProvider))
    check("BgeM3Provider id/dim/max_tokens/mrl",
          bge.id() == "ollama:bge-m3:1024" and bge.dim() == 1024
          and bge.max_tokens() == 8192 and bge.supports_mrl() is False,
          str(bge.info()))
    check("BgeM3Provider empty passages returns []", bge.embed_passages([]) == [])
    p_vecs = bge.embed_passages(["文档一", "文档二"])
    check("BgeM3Provider embed_passages L2 normalized",
          len(p_vecs) == 2 and len(p_vecs[0]) == 1024 and _approx_norm1(p_vecs[0]))
    q_vec = bge.embed_query("合同违约")
    check("BgeM3Provider embed_query no Instruct prefix",
          len(q_vec) == 1024 and stub1024.calls[-1][1] == ["合同违约"],
          str(stub1024.calls[-1]))
    ok_empty, _ = _raises(ValueError, bge.embed_query, "   ")
    check("BgeM3Provider empty query raises ValueError", ok_empty)
    # 不支持 MRL 截断
    bge_wrong = BgeM3Provider(client=_StubEmbedClient(2048))
    ok_nomrl, _ = _raises(ValueError, bge_wrong.embed_passages, ["x"])
    check("BgeM3Provider rejects oversized vector (no MRL)", ok_nomrl)

    # Qwen3-Embedding 0.6b & 4b
    stub_q06 = _StubEmbedClient(1024)
    q06 = Qwen3EmbedProvider("0.6b", client=stub_q06)
    check("Qwen3EmbedProvider 0.6b metadata",
          q06.id() == "ollama:qwen3-embedding:0.6b:1024"
          and q06.dim() == 1024 and q06.max_tokens() == 32768
          and q06.supports_mrl() is True)
    q06.embed_passages(["原始内容"])
    check("Qwen3EmbedProvider embed_passages does NOT inject Instruct",
          stub_q06.calls[-1][0] == "qwen3-embedding:0.6b"
          and stub_q06.calls[-1][1] == ["原始内容"],
          str(stub_q06.calls[-1]))
    qv = q06.embed_query("报销流程")
    expected_q = f"Instruct: {DEFAULT_QWEN3_QUERY_INSTRUCT}\nQuery: 报销流程"
    check("Qwen3EmbedProvider embed_query auto-injects Instruct/Query prefix",
          stub_q06.calls[-1][1] == [expected_q] and _approx_norm1(qv),
          str(stub_q06.calls[-1][1]))
    # 已带前缀不重复包裹
    q06.embed_query(expected_q)
    check("Qwen3EmbedProvider does not double-wrap Instruct prefix",
          stub_q06.calls[-1][1] == [expected_q], str(stub_q06.calls[-1][1]))
    # 自定义指令
    q06.embed_query("发票", instruction="查找财务票据")
    check("Qwen3EmbedProvider custom instruction works",
          stub_q06.calls[-1][1] == ["Instruct: 查找财务票据\nQuery: 发票"])

    # Qwen3-Embedding 4b + MRL 截断归一化
    stub_q4 = _StubEmbedClient(2560)
    q4 = Qwen3EmbedProvider("qwen3-embedding:4b", client=stub_q4)
    check("Qwen3EmbedProvider 4b metadata",
          q4.id() == "ollama:qwen3-embedding:4b:2560" and q4.dim() == 2560
          and q4.supports_mrl() is True)
    q4_mrl = Qwen3EmbedProvider("4b", output_dim=512, client=stub_q4)
    mv = q4_mrl.embed_passages(["长文档"])[0]
    check("Qwen3EmbedProvider 4b MRL truncation & re-norm",
          q4_mrl.id() == "ollama:qwen3-embedding:4b:512"
          and len(mv) == 512 and _approx_norm1(mv))
    ok_bad_dim, _ = _raises(ValueError, Qwen3EmbedProvider, "0.6b", output_dim=2048)
    check("Qwen3EmbedProvider rejects output_dim > native_dim", ok_bad_dim)
    ok_bad_var, _ = _raises(ValueError, Qwen3EmbedProvider, "qwen3-embedding:99b")
    check("Qwen3EmbedProvider rejects unknown variant", ok_bad_var)

    # 通过真实 OllamaClient 指向本地假服务，验证即使全局 embed_model=bge-m3 也发正确 model
    db.set_setting("embed_model", "bge-m3")
    srv.embed_reqs.clear()
    oc = ollama_client.OllamaClient(host=srv.ollama_host)
    q06_http = Qwen3EmbedProvider("qwen3-embedding:0.6b", client=oc)
    hv = q06_http.embed_query("语义检索")
    check("Qwen3EmbedProvider sends explicit model name via OllamaClient",
          len(srv.embed_reqs) == 1
          and srv.embed_reqs[0]["model"] == "qwen3-embedding:0.6b"
          and srv.embed_reqs[0]["input"][0].startswith("Instruct: ")
          and len(hv) == 1024 and _approx_norm1(hv),
          str(srv.embed_reqs[:1]))

    # OpenAICompatEmbedProvider（已知模型 + 未知模型自动探测 + 本地假服务）
    oa_known = OpenAICompatEmbedProvider("text-embedding-3-small", client=_StubEmbedClient(1536))
    check("OpenAICompatEmbedProvider known spec",
          oa_known.id() == "openai:text-embedding-3-small:1536" and oa_known.supports_mrl() is True)
    oa_mrl = OpenAICompatEmbedProvider(
        "text-embedding-3-small", dim=256, client=_StubEmbedClient(1536),
        query_instruct="Retrieve relevant file snippets",
    )
    oav = oa_mrl.embed_query("合同")
    check("OpenAICompatEmbedProvider MRL + optional instruct",
          len(oav) == 256 and _approx_norm1(oav)
          and oa_mrl._client.calls[-1][1][0].startswith("Instruct: Retrieve relevant file snippets\nQuery: 合同"))

    oa_auto = OpenAICompatEmbedProvider(
        "custom-embed-v1", base=srv.openai_base, key="sk-mock",
    )
    ok_unknown_id, _ = _raises(ValueError, oa_auto.id)
    check("OpenAICompatEmbedProvider unknown dim raises before first embed", ok_unknown_id)
    auto_vec = oa_auto.embed_query("hello")
    check("OpenAICompatEmbedProvider auto-detects dim from response",
          oa_auto.dim() == 4 and oa_auto.id() == "openai:custom-embed-v1:4"
          and abs(auto_vec[0] - 0.6) < 1e-5 and abs(auto_vec[1] - 0.8) < 1e-5,
          f"dim={oa_auto.dim()}, vec={auto_vec}")

    # EmbeddingGemma 2 预留骨架
    gemma = EmbeddingGemma2Provider()
    check("EmbeddingGemma2Provider reserved skeleton metadata",
          gemma.id() == "onnx:embeddinggemma-2-text:768"
          and gemma.dim() == 768 and gemma.supports_mrl() is True
          and gemma.is_available() is False
          and gemma.info()["status"] == "reserved"
          and gemma.info()["license"] == "Apache-2.0"
          and gemma.info()["modality"] == "unified")
    ok_gp, _ = _raises(NotImplementedError, gemma.embed_passages, ["hi"])
    ok_gq, _ = _raises(NotImplementedError, gemma.embed_query, "hi")
    check("EmbeddingGemma2Provider raises NotImplementedError on embed", ok_gp and ok_gq)

    # 工厂函数与清单
    check("create_embed_provider dispatches correctly",
          isinstance(create_embed_provider("bge-m3"), BgeM3Provider)
          and isinstance(create_embed_provider("qwen3-embedding:0.6b"), Qwen3EmbedProvider)
          and isinstance(create_embed_provider("qwen3-embedding:4b"), Qwen3EmbedProvider)
          and isinstance(create_embed_provider("text-embedding-3-small", provider="openai"),
                         OpenAICompatEmbedProvider)
          and isinstance(create_embed_provider("embeddinggemma-2-text"), EmbeddingGemma2Provider))
    check("list_embed_providers contains 4 entries", len(list_embed_providers()) == 4)


def test_vision_providers(tmp_dir):
    print("\n[2] VisionEmbedProvider 抽象与实现 + clip_img.delete_model 清空 _anchor_vec")
    img1 = os.path.join(tmp_dir, "cat.png")
    img2 = os.path.join(tmp_dir, "sky.jpg")
    bad_img = os.path.join(tmp_dir, "missing.png")
    Image.new("RGB", (320, 240), (240, 150, 50)).save(img1)
    Image.new("RGB", (600, 400), (40, 120, 220)).save(img2)

    # ChineseClipProvider（保留 10/10 校准参数 + 复用 clip_img + delete_model 清空 _anchor_vec）
    cc = ChineseClipProvider()
    check("ChineseClipProvider is VisionEmbedProvider", isinstance(cc, VisionEmbedProvider))
    check("ChineseClipProvider id & calibrated thresholds",
          cc.id() == DEFAULT_CLIP_SPACE_ID and cc.dim() == 512
          and cc.default_min_score == 0.405 and cc.default_min_adj == 0.165
          and cc.default_hub_alpha == 0.65 and cc.default_top1_drop == 0.048)

    # 三元组去偏 + Top1 断崖过滤
    triples = [
        (1, 0.46, 0.230),  # top1 保留
        (2, 0.44, 0.195),  # 距 top1 0.035 <= 0.048 保留
        (3, 0.43, 0.170),  # 距 top1 0.060 > 0.048 断崖剔除
        (4, 0.45, 0.150),  # adj < 0.165 剔除（Hubness 万金油壁纸）
        (5, 0.39, 0.210),  # raw < 0.405 剔除
    ]
    kept = cc.score_postprocess(triples)
    check("ChineseClipProvider debias + top1_drop filtering (tuples)",
          kept == [(1, 0.46), (2, 0.44)], str(kept))

    # dict 形式通过 anchor_score 自动扣除 alpha * anchor
    dict_scores = [
        {"path": "a.jpg", "score": 0.46, "anchor_score": 0.35},  # adj = 0.2325
        {"path": "b.jpg", "score": 0.45, "anchor_score": 0.48},  # adj = 0.138 < 0.165 剔除
    ]
    dkept = cc.score_postprocess(dict_scores)
    check("ChineseClipProvider debias with anchor_score (dicts)",
          len(dkept) == 1 and dkept[0]["path"] == "a.jpg"
          and abs(dkept[0]["adj_score"] - (0.46 - 0.65 * 0.35)) < 1e-6,
          str(dkept))

    # encode_images 坏图隔离（mock clip_img.encode_images_batch）
    orig_batch = clip_img.encode_images_batch
    orig_q = clip_img.encode_text_query
    try:
        clip_img.encode_images_batch = lambda ts: [[1.0] + [0.0] * 511 for _ in ts]
        clip_img.encode_text_query = lambda q: [0.0, 1.0] + [0.0] * 510
        vecs = cc.encode_images([img1, bad_img, img2], batch=2)
        check("ChineseClipProvider encode_images skips broken path cleanly",
              vecs[0] is not None and len(vecs[0]) == 512
              and vecs[1] is None
              and vecs[2] is not None and len(vecs[2]) == 512)
        check("ChineseClipProvider encode_query delegates to clip_img",
              cc.encode_query("橘猫")[1] == 1.0)
    finally:
        clip_img.encode_images_batch = orig_batch
        clip_img.encode_text_query = orig_q

    # clip_img.delete_model() 必须清空 _anchor_vec = None
    os.makedirs(clip_img.model_dir(), exist_ok=True)
    for k in clip_img._FILES:
        with open(clip_img._model_path(k), "wb") as f:
            f.write(b"x" * 200)
    clip_img._sess = object()
    clip_img._tok = object()
    clip_img._input_names = ["pixel_values"]
    clip_img._output_names = ["image_embeds"]
    clip_img._anchor_vec = [0.1] * 512
    del_res = cc.delete_model()
    check("clip_img.delete_model clears _anchor_vec, sessions and files",
          del_res.get("ok") is True
          and clip_img._anchor_vec is None
          and clip_img._sess is None
          and clip_img._tok is None
          and clip_img._input_names is None
          and clip_img._output_names is None
          and not clip_img.model_ready())

    # SigLip2Provider 双塔 ONNX 适配器
    sig_dir = os.path.join(tmp_dir, "siglip2")
    os.makedirs(sig_dir, exist_ok=True)
    for _, (_, fname) in SigLip2Provider.FILES.items():
        with open(os.path.join(sig_dir, fname), "wb") as f:
            f.write(b"s" * 256)
    vsess = _FakeOnnxSession(["pixel_values"], "image_embeds", 768, fail_batch_gt1=True)
    tsess = _FakeOnnxSession(["input_ids", "attention_mask"], "text_embeds", 768)
    tok = _FakeTokenizer(seq_len=64)
    sig = SigLip2Provider(model_dir=sig_dir, vision_session=vsess, text_session=tsess, tokenizer=tok)
    check("SigLip2Provider id/dim/ready",
          sig.id() == "onnx:siglip2-base-patch16-224:768" and sig.dim() == 768
          and sig.supports_mrl() is False and sig.model_ready() is True)
    px = sig.preprocess_image(img1)
    check("SigLip2Provider preprocess shape (1,3,224,224) in [-1,1]",
          px.shape == (1, 3, 224, 224) and px.dtype == np.float32
          and float(px.min()) >= -1.01 and float(px.max()) <= 1.01)
    s_vecs = sig.encode_images([img1, img2], batch=4)
    check("SigLip2Provider batch fallback to per-image succeeds",
          len(s_vecs) == 2 and len(s_vecs[0]) == 768 and _approx_norm1(s_vecs[0])
          and len(vsess.feeds) == 3)  # 1 batch(2) 失败 + 2 次单张降级
    sq = sig.encode_query("Orange CAT 橘猫")
    check("SigLip2Provider encode_query lowercases & normalizes",
          sq is not None and len(sq) == 768 and _approx_norm1(sq)
          and tok.encoded_texts[-1] == "orange cat 橘猫")
    sp_cos = sig.score_postprocess([(1, 0.25), (2, 0.05), (3, 0.30)])
    check("SigLip2Provider cosine postprocess", sp_cos == [(3, 0.30), (1, 0.25)], str(sp_cos))
    sp_sig = sig.score_postprocess([(1, 1.0), (2, 0.0)], min_score=0.4, apply_sigmoid=True,
                                   logit_scale=10.0, logit_bias=-10.0)
    check("SigLip2Provider sigmoid postprocess",
          len(sp_sig) == 1 and sp_sig[0][0] == 1 and abs(sp_sig[0][1] - 0.5) < 1e-6,
          str(sp_sig))
    urls = sig.download_urls()
    check("SigLip2Provider download_urls prioritizes hf-mirror",
          urls["vision"][0].startswith("https://hf-mirror.com/"))
    sig.delete_model()
    check("SigLip2Provider delete_model removes files & sessions",
          not sig.model_ready() and sig._vision_sess is None and sig._text_sess is None)

    # JinaClipV2Provider 双塔 1024d MRL 适配器
    jina_dir = os.path.join(tmp_dir, "jina_clip")
    os.makedirs(jina_dir, exist_ok=True)
    for _, (_, fname) in JinaClipV2Provider.FILES.items():
        with open(os.path.join(jina_dir, fname), "wb") as f:
            f.write(b"j" * 256)
    jvs = _FakeOnnxSession(["pixel_values"], "l2norm_image_embeddings", 1024)
    jts = _FakeOnnxSession(["input_ids", "attention_mask"], "l2norm_text_embeddings", 1024)
    jtok = _FakeTokenizer(seq_len=32)
    jina = JinaClipV2Provider(
        output_dim=256, model_dir=jina_dir,
        vision_session=jvs, text_session=jts, tokenizer=jtok,
    )
    check("JinaClipV2Provider MRL id/dim",
          jina.id() == "onnx:jina-clip-v2:256" and jina.dim() == 256
          and jina.native_dim() == 1024 and jina.supports_mrl() is True)
    jpx = jina.preprocess_image(img2)
    check("JinaClipV2Provider preprocess 512x512", jpx.shape == (1, 3, 512, 512))
    jv = jina.encode_images([img1, img2], batch=2)
    # 原始第 1023 维为 10.0，截断到 256 后只有 [3, 4, 0...]，重归一化后应为 [0.6, 0.8, 0...]
    check("JinaClipV2Provider MRL truncates & re-normalizes",
          len(jv[0]) == 256 and abs(jv[0][0] - 0.6) < 1e-5 and abs(jv[0][1] - 0.8) < 1e-5)
    jq = jina.encode_query("夕阳下的海滩")
    check("JinaClipV2Provider query prefix injected once & normalized",
          len(jq) == 256 and _approx_norm1(jq)
          and jtok.encoded_texts[-1].startswith(JinaClipV2Provider.DEFAULT_QUERY_PREFIX))
    jp_res = jina.score_postprocess([(1, 0.50), (2, 0.45), (3, 0.30), (4, 0.15)],
                                    min_score=0.22, top1_drop=0.08)
    check("JinaClipV2Provider score_postprocess min_score + top1_drop",
          jp_res == [(1, 0.50), (2, 0.45)], str(jp_res))
    ok_jdim, _ = _raises(ValueError, JinaClipV2Provider, output_dim=32)
    check("JinaClipV2Provider rejects output_dim < 64", ok_jdim)
    jina.delete_model()
    check("JinaClipV2Provider delete_model cleans up", not jina.model_ready())

    # EmbeddingGemma2VisionProvider 预留骨架
    gv = EmbeddingGemma2VisionProvider()
    check("EmbeddingGemma2VisionProvider reserved metadata",
          gv.id() == "onnx:embeddinggemma-2-vision:768" and gv.dim() == 768
          and gv.supports_mrl() is True and gv.model_ready() is False
          and gv.info()["status"] == "reserved")
    ok_gi, _ = _raises(NotImplementedError, gv.encode_images, [img1])
    ok_gq, _ = _raises(NotImplementedError, gv.encode_query, "cat")
    ok_gs, _ = _raises(NotImplementedError, gv.score_postprocess, [(1, 0.5)])
    check("EmbeddingGemma2VisionProvider raises NotImplementedError", ok_gi and ok_gq and ok_gs)
    check("EmbeddingGemma2VisionProvider delete_model safe noop",
          gv.delete_model() == {"ok": True, "reserved": True})

    check("create_vision_provider dispatches",
          isinstance(create_vision_provider("chinese-clip-vit-b16"), ChineseClipProvider)
          and isinstance(create_vision_provider("siglip2"), SigLip2Provider)
          and isinstance(create_vision_provider("jina-clip-v2"), JinaClipV2Provider)
          and isinstance(create_vision_provider("embeddinggemma-2-vision"),
                         EmbeddingGemma2VisionProvider))
    check("list_vision_providers contains 4 entries", len(list_vision_providers()) == 4)


def test_vector_space_registry(tmp_dir):
    print("\n[3] VectorSpaceRegistry 向量空间隔离与零空窗期切换")
    # space_id 生成与解析（含模型名带冒号）
    sid = make_space_id("ollama", "qwen3-embedding:0.6b", 1024)
    check("make_space_id handles colon in model name",
          sid == "ollama:qwen3-embedding:0.6b:1024", sid)
    parsed = parse_space_id(sid)
    check("parse_space_id roundtrip with colon",
          parsed == {
              "provider": "ollama",
              "model": "qwen3-embedding:0.6b",
              "dim": 1024,
              "modality_suffix": None,
          }, str(parsed))
    parsed_sfx = parse_space_id("ollama:bge-m3:1024:kb_fact")
    check("parse_space_id handles legacy modality suffix",
          parsed_sfx["model"] == "bge-m3" and parsed_sfx["dim"] == 1024
          and parsed_sfx["modality_suffix"] == "kb_fact", str(parsed_sfx))
    ok_bad_sid, _ = _raises(VectorSpaceError, parse_space_id, "invalid_no_colons")
    check("parse_space_id rejects malformed id", ok_bad_sid)

    data_dir = os.path.join(tmp_dir, "v2_dbs")
    init_all(data_dir)
    worker_store = MultiDbStore(data_dir, role="worker")
    host_store = MultiDbStore(data_dir, role="host")
    try:
        reg = VectorSpaceRegistry(worker_store)
        bge = BgeM3Provider()
        q06 = Qwen3EmbedProvider("qwen3-embedding:0.6b")
        q4 = Qwen3EmbedProvider("qwen3-embedding:4b")
        cc = ChineseClipProvider()

        sp_bge = reg.register_provider(bge, "text_chunk", index_file="text.v1.usearch", activate=True)
        check("register_provider activates bge-m3",
              sp_bge.active is True and sp_bge.space_id == "ollama:bge-m3:1024")
        # 幂等注册不报错
        sp_bge2 = reg.register_provider(bge, "text_chunk", index_file="text.v1.usearch")
        check("register_provider idempotent", sp_bge2.space_id == sp_bge.space_id and sp_bge2.active)
        # 同 space_id 但模态/维度冲突必须抛 VectorSpaceMismatchError
        ok_conf, _ = _raises(
            VectorSpaceMismatchError,
            reg.register, "kb_fact", "ollama", "bge-m3", 1024, space_id="ollama:bge-m3:1024",
        )
        check("conflicting modality on same space_id raises mismatch", ok_conf)

        # 不同模态用 modality_suffix 隔离
        sp_fact = reg.register_provider(bge, "kb_fact", activate=True, include_modality_suffix=True)
        check("kb_fact space isolated with suffix",
              sp_fact.space_id == "ollama:bge-m3:1024:kb_fact" and sp_fact.active)

        # 注册视觉空间不影响文本空间
        reg.register_provider(cc, "img_clip", activate=True)
        check("img_clip and text_chunk active spaces independent",
              reg.get_active("text_chunk").space_id == "ollama:bge-m3:1024"
              and reg.get_active("img_clip").space_id == DEFAULT_CLIP_SPACE_ID)

        # 零空窗期切换：prepare_switch 保持旧空间 active=1，新空间 active=0
        old_sp, staging = reg.prepare_switch(
            "text_chunk", "ollama", "qwen3-embedding:0.6b", 1024, index_file="text.v2.usearch"
        )
        check("prepare_switch keeps old active and stages new inactive",
              old_sp.space_id == "ollama:bge-m3:1024"
              and staging.active is False
              and reg.get_active("text_chunk").space_id == "ollama:bge-m3:1024")

        # 切换前查询守卫：bge-m3 放行，qwen3 拦下防混检，维度不对拦下
        reg.ensure_compatible_query("text_chunk", bge, vector_dim=1024)
        ok_mix1, _ = _raises(VectorSpaceMismatchError, reg.ensure_compatible_query, "text_chunk", q06)
        ok_mix2, _ = _raises(
            VectorSpaceMismatchError, reg.ensure_compatible_query, "text_chunk", bge, vector_dim=512
        )
        check("ensure_compatible_query blocks cross-model & wrong-dim queries", ok_mix1 and ok_mix2)

        # commit_switch 原子切指针
        committed = reg.commit_switch(staging.space_id)
        check("commit_switch atomically swaps active pointer",
              committed.active is True
              and reg.get_active("text_chunk").space_id == "ollama:qwen3-embedding:0.6b:1024"
              and reg.get("ollama:bge-m3:1024").active is False)
        # 切换后仅 q06 放行，老 bge-m3 被拦截
        reg.ensure_compatible_query("text_chunk", q06, vector_dim=1024)
        ok_old_blocked, _ = _raises(
            VectorSpaceMismatchError, reg.ensure_compatible_query, "text_chunk", bge
        )
        check("old model blocked after commit_switch", ok_old_blocked)

        # 激活空间受删除保护；purge_inactive 仅清理未激活旧空间
        ok_del_act, _ = _raises(VectorSpaceError, reg.remove, staging.space_id)
        check("remove protects active space by default", ok_del_act)
        reg.register_provider(q4, "text_chunk", activate=False)
        purged = reg.purge_inactive("text_chunk", keep_ids=["ollama:qwen3-embedding:4b:2560"])
        check("purge_inactive deletes old space & respects keep_ids",
              purged == ["ollama:bge-m3:1024"]
              and reg.get("ollama:qwen3-embedding:4b:2560") is not None
              and reg.get_active("text_chunk").space_id == staging.space_id,
              str(purged))

        # Single-Writer 边界：host 角色禁止写入 knowledge.db vector_spaces
        host_reg = VectorSpaceRegistry(host_store)
        check("host can read active vector space",
              host_reg.get_active("img_clip").space_id == DEFAULT_CLIP_SPACE_ID)
        ok_ro, _ = _raises(
            ReadOnlyViolationError,
            host_reg.register, "img_clip", "onnx", "siglip2-base-patch16-224", 768,
        )
        check("host write to knowledge.db blocked by Single-Writer", ok_ro)
    finally:
        worker_store.close()
        host_store.close()


def test_remote_catalog_and_cache(srv):
    print("\n[4] remote_catalog 能力分组 + 24h TTL 缓存 + 可选远程 models.json")
    grouped = group_models([
        "deepseek-flash",
        "deepseek-flash",  # 重复应去重
        "qwen3-embedding:0.6b",
        "text-embedding-3-small",
        "BAAI/bge-m3",
        "BAAI/bge-reranker-v2-m3",
        "whisper-1",
        "dall-e-3",
        "gpt-5.4-mini",
        {"id": "custom-vec-model", "type": "embedding"},
    ])
    check("group_models deduplicates & classifies chat/embed/other",
          grouped["chat"] == ["deepseek-flash", "gpt-5.4-mini"]
          and grouped["embed"] == [
              "qwen3-embedding:0.6b", "text-embedding-3-small", "BAAI/bge-m3", "custom-vec-model"
          ]
          and grouped["other"] == ["BAAI/bge-reranker-v2-m3", "whisper-1", "dall-e-3"]
          and len(grouped["models"]) == 9,
          str(grouped))
    check("classify_model_capability respects capabilities metadata",
          classify_model_capability("opaque-id", {"capabilities": ["embeddings"]}) == "embed")

    # 内存 settings + 假时钟验证 24h TTL 缓存
    kv = {}
    clock = _FakeClock(1000.0)
    calls = {"n": 0}

    def fake_fetch(b):
        calls["n"] += 1
        if calls["n"] == 3:
            return {"ok": False, "error": "timeout"}
        return {"ok": True, "models": [f"chat-v{calls['n']}", "text-embedding-3-small"]}

    r1 = fetch_and_cache_models(
        "https://API.Example.com/v1/",
        fetcher=fake_fetch,
        get_setting=lambda k, d="": kv.get(k, d),
        set_setting=lambda k, v: kv.__setitem__(k, v),
        now_fn=clock.now,
    )
    check("first fetch populates cache (cached=False)",
          r1["ok"] and r1["cached"] is False and r1["base"] == "https://api.example.com/v1"
          and r1["chat"] == ["chat-v1"] and r1["embed"] == ["text-embedding-3-small"])

    clock.advance(DEFAULT_TTL_SECS - 10)
    r2 = fetch_and_cache_models(
        "https://api.example.com/v1",
        fetcher=fake_fetch,
        get_setting=lambda k, d="": kv.get(k, d),
        set_setting=lambda k, v: kv.__setitem__(k, v),
        now_fn=clock.now,
    )
    check("within 24h returns cache without calling fetcher",
          r2["ok"] and r2["cached"] is True and calls["n"] == 1 and r2["chat"] == ["chat-v1"])

    clock.advance(20)  # 超过 24h
    r3 = fetch_and_cache_models(
        "https://api.example.com/v1",
        fetcher=fake_fetch,
        get_setting=lambda k, d="": kv.get(k, d),
        set_setting=lambda k, v: kv.__setitem__(k, v),
        now_fn=clock.now,
    )
    check("after 24h TTL refreshes from fetcher",
          r3["ok"] and r3["cached"] is False and calls["n"] == 2 and r3["chat"] == ["chat-v2"])

    # force=True 强制刷新失败时，返回 ok=False 但保留旧缓存 stale=True
    r4 = fetch_and_cache_models(
        "https://api.example.com/v1",
        fetcher=fake_fetch,
        get_setting=lambda k, d="": kv.get(k, d),
        set_setting=lambda k, v: kv.__setitem__(k, v),
        force=True,
        now_fn=clock.now,
    )
    check("failed forced refresh keeps stale fallback without throwing",
          r4["ok"] is False and r4["stale"] is True and r4["chat"] == ["chat-v2"]
          and "timeout" in r4["error"])

    clear_models_cache(
        "https://api.example.com/v1",
        get_setting=lambda k, d="": kv.get(k, d),
        set_setting=lambda k, v: kv.__setitem__(k, v),
    )
    check("clear_models_cache removes bucket", json.loads(kv["remote_models_cache"]) == {})

    # 端到端 llm.list_remote_models_cached（写入 SQLite settings，不存 key）
    srv.models_reqs = 0
    srv.fail_models = False
    db.set_setting("remote_models_cache", "")
    secret = "sk-super-secret-never-cache-9999"
    lr1 = llm.list_remote_models_cached(base=srv.openai_base, key=secret)
    lr2 = llm.list_remote_models_cached(base=srv.openai_base, key=secret)
    lr3 = llm.list_remote_models_cached(base=srv.openai_base, key=secret, force=True)
    raw_cache_str = db.get_setting("remote_models_cache", "")
    check("llm.list_remote_models_cached caches in settings & groups models",
          lr1["ok"] and not lr1["cached"]
          and lr2["ok"] and lr2["cached"]
          and lr3["ok"] and not lr3["cached"]
          and srv.models_reqs == 2
          and "deepseek-flash" in lr1["chat"]
          and "qwen3-embedding:0.6b" in lr1["embed"]
          and "bge-reranker-v2-m3" in lr1["other"],
          f"reqs={srv.models_reqs}, lr1={lr1}")
    check("remote_models_cache NEVER stores api_key", secret not in raw_cache_str)
    check("llm.list_remote_models_cached rejects non-http scheme",
          llm.list_remote_models_cached("ftp://example.com/v1")["ok"] is False)

    # 可选远程 models.json 拉取
    net_hits = []
    orig_ds = copy.deepcopy(model_rec.CLOUD_RECOMMEND["https://api.deepseek.com/v1"])

    def _mock_get_offline(url, timeout=None):
        net_hits.append(url)
        raise AssertionError("offline mode must never call http_get")

    off1 = fetch_remote_catalog(
        urls=["https://mirror.example/models.json"],
        offline=True,
        http_get=_mock_get_offline,
    )
    off2 = fetch_remote_catalog(
        urls=["https://mirror.example/models.json"],
        http_get=_mock_get_offline,
        get_setting=lambda k, d="": "1" if k == "offline_mode" else d,
    )
    check("offline mode silently skips network & returns builtin catalog",
          off1["source"] == "builtin" and off1["offline"] is True and off1["skipped"] is True
          and off2["source"] == "builtin" and off2["offline"] is True
          and net_hits == [])

    # 主站失败 → 镜像成功 → 写缓存并合并，不污染 model_rec.CLOUD_RECOMMEND
    m_kv = {}
    m_clock = _FakeClock(5000.0)
    remote_calls = []

    class _Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    def _mock_get_mirror(url, timeout=None):
        remote_calls.append(url)
        if "primary" in url:
            raise TimeoutError("primary timeout")
        return _Resp({
            "version": "2027-01",
            "cloud": {
                "https://api.deepseek.com/v1": {
                    "recommend": "deepseek-v5-flash",
                    "models": [{"name": "deepseek-v5-flash", "note": "remote test"}],
                }
            },
        })

    mc1 = fetch_remote_catalog(
        urls=["https://primary.example/models.json", "https://mirror.example/models.json"],
        http_get=_mock_get_mirror,
        get_setting=lambda k, d="": m_kv.get(k, d),
        set_setting=lambda k, v: m_kv.__setitem__(k, v),
        now_fn=m_clock.now,
    )
    check("remote models.json falls back to mirror & merges with builtin",
          mc1["source"] == "remote"
          and mc1["catalog"]["version"] == "2027-01"
          and mc1["catalog"]["cloud"]["https://api.deepseek.com/v1"]["recommend"] == "deepseek-v5-flash"
          and "https://api.openai.com/v1" in mc1["catalog"]["cloud"]
          and model_rec.CLOUD_RECOMMEND["https://api.deepseek.com/v1"] == orig_ds)
    mc2 = fetch_remote_catalog(
        urls=["https://primary.example/models.json"],
        http_get=_mock_get_mirror,
        get_setting=lambda k, d="": m_kv.get(k, d),
        set_setting=lambda k, v: m_kv.__setitem__(k, v),
        now_fn=m_clock.now,
    )
    check("remote models.json hits 24h cache",
          mc2["source"] == "cache" and mc2["cached"] is True and len(remote_calls) == 2)

    # 畸形 JSON / 全失败静默回落内置表
    fb = fetch_remote_catalog(
        urls=["https://bad.example/models.json"],
        http_get=lambda u, timeout=None: _Resp({"cloud": "not-a-dict"}),
    )
    check("malformed remote models.json falls back silently to builtin",
          fb["ok"] is True and fb["source"] == "builtin" and fb["fallback"] is True
          and fb["catalog"]["cloud"]["https://api.deepseek.com/v1"]["recommend"] == "deepseek-flash")
    check("validate_catalog_payload rejects empty/invalid payloads",
          validate_catalog_payload({}) is None
          and validate_catalog_payload(["bad"]) is None
          and validate_catalog_payload({"cloud": {"ftp://x": {"recommend": "", "models": []}}}) is None)
    check("builtin_catalog returns deep copy", builtin_catalog()["version"] == "2026-12")


def test_model_rec_and_presets():
    print("\n[5] 2026-12 优雅留白模型推荐表 + Strata 预设（不盲扫 8080）")
    cases = [
        ((32, 24), ("gpu32", "qwen3.5:9b", 7, True)),
        ((32, 20), ("gpu32", "qwen3.5:9b", 7, True)),
        ((16, 16), ("gpu14", "qwen3.5:9b", 7, True)),
        ((16, 15), ("gpu14", "qwen3.5:9b", 7, True)),
        ((16, 12), ("gpu8", "qwen3.5:4b", 4, True)),
        ((16, 8), ("gpu8", "qwen3.5:4b", 4, True)),
        ((8, 12), ("gpu4", "qwen3.5:2b", 3, True)),
        ((8, 4), ("gpu4", "qwen3.5:2b", 3, True)),
        ((16, 0), ("cpu8", "qwen3.5:4b", 4, False)),
        ((8, 0), ("cpu4", "qwen3.5:2b", 3, False)),
        ((4, 0), ("cpu4", "qwen3.5:2b", 3, False)),
    ]
    for (ram, vram), (tier, mdl, sz, is_gpu) in cases:
        r = model_rec.recommend_local(ram_gb=ram, vram_gb=vram)
        check(
            f"recommend_local(ram={ram}, vram={vram}) -> {tier}/{mdl}",
            r["tier"] == tier and r["model"] == mdl and r["size_gb"] == sz and r["gpu"] is is_gpu,
            str(r),
        )

    adv_names = [m["model"] for m in model_rec.ADVANCED_LOCAL_MODELS]
    check("ADVANCED_LOCAL_MODELS contains all 4 models",
          adv_names == [
              "qwen3.8:27b", "qwen3.6:35b", "qwen3-embedding:4b", "qwen3-vl:8b-instruct"
          ], str(adv_names))

    check("dedicated model constants match spec",
          model_rec.EMBED_MODEL == "bge-m3"
          and model_rec.EMBED_MODEL_NEW == "qwen3-embedding:0.6b"
          and model_rec.EMBED_MODELS_OPTIONAL == ("qwen3-embedding:0.6b", "qwen3-embedding:4b", "bge-m3")
          and model_rec.VL_MODEL == "qwen3-vl:4b-instruct"
          and model_rec.VL_MODEL_LEGACY == "qwen2.5vl:7b"
          and model_rec.VL_MODEL_ADVANCED == "qwen3-vl:8b-instruct"
          and model_rec.OCR_MODEL == "longwayxu/xiaomi-ocr-0:bf16"
          and model_rec.OCR_MODEL_FALLBACK == "glm-ocr:q8_0")

    expected_cloud = {
        "https://api.deepseek.com/v1": ("deepseek-flash", ["deepseek-flash", "deepseek-v4-pro"]),
        "https://open.bigmodel.cn/api/paas/v4": ("glm-5.3-flash", ["glm-5.3-flash", "glm-5.4", "glm-4.7-flash"]),
        "https://api.moonshot.cn/v1": ("kimi-k3.1-pro", ["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"]),
        "https://dashscope.aliyuncs.com/compatible-mode/v1": ("qwen-plus-latest", ["qwen-plus-latest", "qwen4-max", "qwen-flash"]),
        "https://api.siliconflow.cn/v1": ("", []),
        "https://openrouter.ai/api/v1": ("openrouter/auto", ["openrouter/auto"]),
        "https://api.openai.com/v1": ("gpt-5.4-mini", ["gpt-5.4-mini", "gpt-5.4", "gpt-5.5", "gpt-5-mini"]),
    }
    all_cloud_names = set()
    for url, (rec_name, names) in expected_cloud.items():
        cfg = model_rec.CLOUD_RECOMMEND[url]
        got_names = [m["name"] for m in cfg["models"]]
        all_cloud_names.update(got_names)
        check(f"CLOUD_RECOMMEND {url}",
              cfg["recommend"] == rec_name and got_names == names
              and model_rec.cloud_recommend_for(url) == rec_name,
              str(cfg))
    for retired in ("deepseek-chat", "deepseek-reasoner", "moonshot-v1-128k"):
        check(f"retired model id removed: {retired}", retired not in all_cloud_names)

    # API_PRESETS 校验
    check("STRATA_BASE constant", llm.STRATA_BASE == "http://127.0.0.1:8080/v1")
    labels = [p["label"] for p in llm.API_PRESETS]
    lm_idx = labels.index("LM Studio（本机）")
    strata = llm.API_PRESETS[lm_idx + 1]
    check("Strata immediately follows LM Studio with no_embeddings=True",
          strata["label"] == "Strata（本机）"
          and strata["value"] == llm.STRATA_BASE
          and strata.get("local") is True
          and strata.get("no_embeddings") is True
          and strata["models"] == [],
          str(strata))
    check("Xiaomi MiMo preset retained", "小米 MiMo" in labels)
    preset_by_url = {p["value"]: p for p in llm.API_PRESETS}
    for url, (_, names) in expected_cloud.items():
        got = [m["name"] for m in preset_by_url[url]["models"]]
        check(f"API_PRESETS synced with CLOUD_RECOMMEND: {url}", got == names, str(got))

    # detect_local() 严禁盲扫 8080 端口
    probed = []
    orig_oc = llm.OllamaClient
    orig_list = llm.list_remote_models

    class _StubOllama:
        def status(self):
            return {"running": False, "models": [], "chat_model": ""}

    def _spy_list(base=None, key=""):
        probed.append(base)
        return {"ok": False, "error": "down"}

    try:
        llm.OllamaClient = _StubOllama
        llm.list_remote_models = _spy_list
        det = llm.detect_local()
        check("detect_local only probes LM Studio (never blind-scans 8080)",
              probed == [llm.LMSTUDIO_BASE]
              and all("8080" not in str(u) for u in probed)
              and "strata" not in det,
              f"probed={probed}, det={det}")
    finally:
        llm.OllamaClient = orig_oc
        llm.list_remote_models = orig_list


def test_describe_image_think_fallback(srv, tmp_dir):
    print("\n[6] OllamaClient.describe_image() think:False HTTP 400 降级重试")
    img = os.path.join(tmp_dir, "vl_sample.png")
    Image.new("RGB", (64, 64), (100, 180, 90)).save(img)
    oc = ollama_client.OllamaClient(host=srv.ollama_host)

    # 6a. 首次带 think:False 返回 400 → 去掉 think 重试一次成功
    srv.chat_reqs.clear()
    srv.reject_think_400 = True
    srv.always_400 = False
    srv.chat_status = 200
    desc, ocr = oc.describe_image(img, "qwen3-vl:4b-instruct")
    check("describe_image retries without think on HTTP 400",
          len(srv.chat_reqs) == 2
          and srv.chat_reqs[0].get("think") is False
          and "think" not in srv.chat_reqs[1]
          and "橘猫" in desc and ocr == "无",
          f"reqs={len(srv.chat_reqs)}, desc={desc!r}, ocr={ocr!r}")

    # 6b. 服务端支持 think:False → 仅 1 次请求
    srv.chat_reqs.clear()
    srv.reject_think_400 = False
    desc2, _ = oc.describe_image(img, "qwen3-vl:4b-instruct")
    check("describe_image succeeds in 1 request when think supported",
          len(srv.chat_reqs) == 1 and srv.chat_reqs[0].get("think") is False
          and "橘猫" in desc2)

    # 6c. 去掉 think 后仍 400 → 抛含服务端详情的 HTTPError（只重试 1 次，共 2 次）
    srv.chat_reqs.clear()
    srv.always_400 = True
    ok_400, err_400 = _raises(Exception, oc.describe_image, img, "qwen3-vl:4b-instruct")
    check("describe_image propagates detail if retry also returns 400",
          ok_400 and len(srv.chat_reqs) == 2 and "invalid payload parameter" in str(err_400),
          f"reqs={len(srv.chat_reqs)}, err={err_400}")

    # 6d. 非 400（如 500）不触发 think 降级重试
    srv.chat_reqs.clear()
    srv.always_400 = False
    srv.chat_status = 500
    ok_500, _ = _raises(Exception, oc.describe_image, img, "qwen3-vl:4b-instruct")
    check("describe_image does not strip-think retry on HTTP 500",
          ok_500 and len(srv.chat_reqs) == 1, f"reqs={len(srv.chat_reqs)}")


def main():
    print(f"APPDATA = {os.environ.get('APPDATA')}")
    if "fb_captest" not in (os.environ.get("APPDATA") or ""):
        print("拒绝执行：APPDATA 未指向临时沙盒目录。")
        return 2
    db.init_db()
    tmp_dir = tempfile.mkdtemp(prefix="fb_v200_models_work_", dir=_SANDBOX)
    srv = _FakeLocalServer()
    try:
        test_embed_providers(srv)
        test_vision_providers(tmp_dir)
        test_vector_space_registry(tmp_dir)
        test_remote_catalog_and_cache(srv)
        test_model_rec_and_presets()
        test_describe_image_think_fallback(srv, tmp_dir)
    finally:
        srv.close()
        db.close_all_conns()
        shutil.rmtree(_SANDBOX, ignore_errors=True)

    print(
        f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} "
        f"({PASS} passed, {FAIL} failed)"
    )
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
