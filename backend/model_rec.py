"""模型推荐：自动探测本机配置（内存/显存），推荐本地 Ollama 模型与云端 API 模型。

本地推荐遵循 2026-12「优雅留白原则」（安全水位占总显存/内存约 30%–55%，绝不榨干资源）：
  qwen3.5:2b  ~3GB  低显存 / 低配纯 CPU 兜底
  qwen3.5:4b  ~4GB  8–12GB 显存日常首选 / 16GB+ 纯 CPU 均衡上限
  qwen3.5:9b  ~7GB  16GB / 24GB+ 显存从容常驻（预留 7–14+ GB 显存）
重型离线模型（qwen3.8:27b / qwen3.6:35b / qwen3-embedding:4b / qwen3-vl:8b-instruct）
收纳在 ADVANCED_LOCAL_MODELS 折叠进阶清单中，高配用户亦可直接接入已订阅 API。

云端兜底模型表按 2026-12 在售口径核实整理（仅作离线或无 /v1/models 端点兜底）。
"""
import shutil
import subprocess

CATALOG_VERSION = "2026-12"

# Windows 下隐藏子进程窗口（避免弹 cmd 黑窗）
_NO_WINDOW = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


# ---------- 本地模型分级（按显存，保留原 tier id 兼容 i18n 与回归测试） ----------

LOCAL_GPU_TIERS = [
    {"id": "gpu32", "model": "qwen3.5:9b", "size_gb": 7,
     "min_vram": 20, "min_ram": 32,
     "note": "极速零打扰常驻：仅占 ≤ 30%–35% 显存（预留 14+ GB），高配建议直接填已订阅 API 或展开进阶离线"},
    {"id": "gpu14", "model": "qwen3.5:9b", "size_gb": 7,
     "min_vram": 15, "min_ram": 16,
     "note": "16GB 显存从容档（约占 45%–55%），预留 7+ GB 显存给系统、浏览器与向量模型"},
    {"id": "gpu8", "model": "qwen3.5:4b", "size_gb": 4,
     "min_vram": 8, "min_ram": 16,
     "note": "日常丝滑首选：8–12GB 显存不爆不溢（约占 33%–50%）"},
    {"id": "gpu4", "model": "qwen3.5:2b", "size_gb": 3,
     "min_vram": 4, "min_ram": 8,
     "note": "超轻入门：4–6GB 显存也能流畅响应"},
]

# 无独显时按内存给 CPU 档（纯 CPU 均衡上限 4B，预留充足内存不卡系统）
LOCAL_CPU_TIERS = [
    {"id": "cpu8", "model": "qwen3.5:4b", "size_gb": 4, "min_ram": 16,
     "note": "纯 CPU 均衡上限（约占 25%），预留 11+ GB 内存，比 9B 快 2×+"},
    {"id": "cpu4", "model": "qwen3.5:2b", "size_gb": 3, "min_ram": 8,
     "note": "低配兜底：极轻流畅、不频繁 swap"},
]

# 折叠区「进阶离线模型」（仅手动展开按需拉取，不作自动首推）
ADVANCED_LOCAL_MODELS = [
    {"model": "qwen3.8:27b", "kind": "chat", "size_gb": 18, "min_vram": 24,
     "note": "256K 强推理大模型，建议 24GB+ 独显且无其他重载时使用"},
    {"model": "qwen3.6:35b", "kind": "chat", "size_gb": 22, "min_vram": 24,
     "note": "MoE（35b-a3b 仅激活 3B），生成更快，建议 24GB+ 显存或大内存"},
    {"model": "qwen3-embedding:4b", "kind": "embed", "size_gb": 2.5, "min_vram": 4,
     "note": "2560 维 MRL 高精度向量模型（32K–40K 上下文）"},
    {"model": "qwen3-vl:8b-instruct", "kind": "vl", "size_gb": 6.2, "min_vram": 12,
     "note": "高精度视觉理解模型，建议 12GB+ 显存可选"},
]

# 知识库向量模型（保留 EMBED_MODEL="bge-m3" 兼容老用户库，不强迫重建）
EMBED_MODEL = "bge-m3"
EMBED_MODEL_NEW = "qwen3-embedding:0.6b"
EMBED_MODELS_OPTIONAL = ("qwen3-embedding:0.6b", "qwen3-embedding:4b", "bge-m3")

# 视觉模型（图片语义搜索 / 进阶视觉理解）
VL_MODEL = "qwen3-vl:4b-instruct"
VL_MODEL_LEGACY = "qwen2.5vl:7b"
VL_MODEL_ADVANCED = "qwen3-vl:8b-instruct"

# 扫描件 OCR 专用视觉模型（主推 ~1.8GB，OmniDocBench v1.6 96.83；官方库备选与拉取失败回退）
OCR_MODEL = "longwayxu/xiaomi-ocr-0:bf16"
OCR_MODEL_FALLBACK = "glm-ocr:q8_0"


# ---------- 云端 API 模型推荐兜底表（2026-12，按服务商 base url） ----------

CLOUD_RECOMMEND = {
    "https://api.deepseek.com/v1": {
        "recommend": "deepseek-flash",
        "models": [
            {"name": "deepseek-flash", "note": "默认通用主力（1M 上下文，峰谷计价闲时半价 $0.15/$0.60）"},
            {"name": "deepseek-v4-pro", "note": "旗舰推理（1M 上下文，闲时 $0.66/$1.98）"},
        ],
    },
    "https://open.bigmodel.cn/api/paas/v4": {
        "recommend": "glm-5.3-flash",
        "models": [
            {"name": "glm-5.3-flash", "note": "新一代高性价比（1M 多模态，¥0.8/¥2.8 每百万 token）"},
            {"name": "glm-5.4", "note": "旗舰：1M 上下文（¥8/¥28 每百万 token）"},
            {"name": "glm-4.7-flash", "note": "免费备选（200K 上下文）"},
        ],
    },
    "https://api.moonshot.cn/v1": {
        "recommend": "kimi-k3.1-pro",
        "models": [
            {"name": "kimi-k3.1-pro", "note": "最新旗舰（1M + 原生视觉，¥13/¥68 每百万 token）"},
            {"name": "kimi-k3.1-pro-highspeed", "note": "高速版 K3.1 Pro，低延迟输出"},
            {"name": "kimi-k3", "note": "标准款 K3"},
        ],
    },
    "https://dashscope.aliyuncs.com/compatible-mode/v1": {
        "recommend": "qwen-plus-latest",
        "models": [
            {"name": "qwen-plus-latest", "note": "滚动别名，均衡高性价比"},
            {"name": "qwen4-max", "note": "旗舰：复杂推理与 Agent 任务"},
            {"name": "qwen-flash", "note": "轻量低价，高频简单任务"},
        ],
    },
    "https://api.siliconflow.cn/v1": {
        "recommend": "",
        "models": [],
    },
    "https://openrouter.ai/api/v1": {
        "recommend": "openrouter/auto",
        "models": [
            {"name": "openrouter/auto", "note": "自动路由到当前最佳模型"},
        ],
    },
    "https://api.openai.com/v1": {
        "recommend": "gpt-5.4-mini",
        "models": [
            {"name": "gpt-5.4-mini", "note": "默认高性价比（$0.75/$4.50 每百万 token）"},
            {"name": "gpt-5.4", "note": "旗舰（$2.50/$15 每百万 token）"},
            {"name": "gpt-5.5", "note": "顶配旗舰（$5/$30 每百万 token）"},
            {"name": "gpt-5-mini", "note": "超低价经济款（$0.25/$2 每百万 token）"},
        ],
    },
}


# ---------- 硬件探测 ----------

def detect_ram_gb():
    """物理内存（GB）。"""
    try:
        import ctypes
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
        return mem.ullTotalPhys / (1 << 30)
    except Exception:
        return 8.0


def detect_vram_gb():
    """NVIDIA 显存（GB）；无 nvidia-smi 返回 0（视为无独显）。"""
    try:
        if not shutil.which("nvidia-smi"):
            return 0.0
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            timeout=8, text=True, stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW)
        line = out.strip().splitlines()[0] if out.strip() else "0"
        return float(line) / 1024.0
    except Exception:
        return 0.0


def detect_config():
    ram = detect_ram_gb()
    vram = detect_vram_gb()
    return {"ram_gb": round(ram, 1), "vram_gb": round(vram, 1),
            "gpu": vram >= 2.0,
            "gpu_name": _gpu_name()}


def _gpu_name():
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            timeout=8, text=True, stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW)
        return out.strip().splitlines()[0].strip() if out.strip() else ""
    except Exception:
        return ""


def recommend_local(ram_gb=None, vram_gb=None):
    """按显存优先、内存兜底给出本地对话模型推荐。

    tier / reason_code 供界面取本地化文案；note / reason 是中文兜底。
    """
    if ram_gb is None or vram_gb is None:
        cfg = detect_config()
        ram_gb, vram_gb = cfg["ram_gb"], cfg["vram_gb"]
    if vram_gb >= 4.0:
        for tier in LOCAL_GPU_TIERS:
            if vram_gb >= tier["min_vram"] and ram_gb >= tier["min_ram"]:
                return {"model": tier["model"], "size_gb": tier["size_gb"],
                        "note": tier["note"], "tier": tier["id"], "gpu": True,
                        "reason_code": "rec_gpu",
                        "reason_args": {"vram": f"{vram_gb:.0f}"},
                        "reason": f"检测到显存约 {vram_gb:.0f}GB，可在 GPU 上流畅运行"}
    for tier in LOCAL_CPU_TIERS:
        if ram_gb >= tier["min_ram"]:
            return {"model": tier["model"], "size_gb": tier["size_gb"],
                    "note": tier["note"], "tier": tier["id"], "gpu": False,
                    "reason_code": "rec_cpu", "reason_args": {"ram": f"{ram_gb:.0f}"},
                    "reason": f"未检测到独立显卡，按 {ram_gb:.0f}GB 内存推荐（CPU 推理）"}
    tier = LOCAL_CPU_TIERS[-1]
    return {"model": tier["model"], "size_gb": tier["size_gb"],
            "note": tier["note"], "tier": tier["id"], "gpu": False,
            "reason_code": "rec_low", "reason_args": {"ram": f"{ram_gb:.0f}"},
            "reason": f"配置较低（{ram_gb:.0f}GB 内存），推荐最小可用模型"}


def cloud_recommend_for(base_url):
    """按服务商地址取推荐模型名。"""
    if not base_url:
        return ""
    for url, cfg in CLOUD_RECOMMEND.items():
        if base_url.rstrip("/").startswith(url.rstrip("/")):
            return cfg["recommend"]
    return ""
