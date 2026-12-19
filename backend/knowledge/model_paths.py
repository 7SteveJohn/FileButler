"""统一本地 ONNX 模型存放目录解析与无损搬迁。

默认优先跟随本机有效 Ollama 模型目录（`<ollama_models_dir>/filebutler_onnx`），
避免把大模型留在机械硬盘的数据目录中；同时向下兼容已下载在旧 `<data_dir>/models/`
中的模型，并支持用户在设置页自定义目录或一键无损搬迁。
"""
import gc
import os
import shutil

from backend import db

_SUBDIR_NAMES = ("chinese_clip", "reranker")
_UNSAFE_ROOT_PARTS = {"windows", "program files", "program files (x86)", "programdata"}


def resolve_ollama_models_dir():
    """探测本机当前有效的 Ollama 模型目录；未安装或不可用时返回空字符串。"""
    configured = (db.get_setting("ollama_models_dir", "") or "").strip()
    if configured:
        return os.path.abspath(configured)
    env_dir = (os.environ.get("OLLAMA_MODELS") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    try:
        from backend import ollama_client
        installed = ollama_client.installed_model_dirs()
        if installed:
            return os.path.abspath(installed[0]["path"])
        default_dir = ollama_client.default_models_dir()
        if os.path.isdir(default_dir):
            return os.path.abspath(default_dir)
    except Exception:
        pass
    return ""


def legacy_models_root():
    """历史默认目录：`<APP_DIR>/models`（严格跟随当前生效数据目录，兼容 --data-dir 沙盒隔离）。"""
    return os.path.abspath(os.path.join(db.APP_DIR, "models"))


def recommended_unified_dir():
    """未自定义时的默认统一目录：优先跟随 Ollama 模型目录下的 filebutler_onnx。"""
    ollama_dir = resolve_ollama_models_dir()
    if ollama_dir:
        return os.path.abspath(os.path.join(ollama_dir, "filebutler_onnx"))
    return legacy_models_root()


def get_onnx_models_root():
    """返回当前生效的 ONNX 模型根目录（用户自定义 > 跟随 Ollama > 数据目录回退）。"""
    custom = (db.get_setting("onnx_models_dir", "") or "").strip()
    if custom:
        return os.path.abspath(custom)
    return recommended_unified_dir()


def _dir_has_files(path, required_files):
    if not os.path.isdir(path):
        return False
    return all(
        os.path.isfile(os.path.join(path, fn)) and os.path.getsize(os.path.join(path, fn)) > 100
        for fn in required_files
    )


def _dir_size_bytes(path):
    if not os.path.isdir(path):
        return 0
    total = 0
    for dp, _, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return total


def resolve_model_subdir(subname, required_files=()):
    """解析单个 ONNX 模型（如 chinese_clip / reranker）的实际目录。

    优先级：
    1. 统一目录 `<onnx_models_root>/<subname>` 已有完整模型 → 返回统一目录；
    2. 旧数据目录 `<data_dir>/models/<subname>` 已有完整模型 → 兼容返回旧目录（防升级失联）；
    3. 全新下载场景 → 返回统一目录（不再往数据目录落盘）。
    """
    primary = os.path.join(get_onnx_models_root(), subname)
    if required_files and _dir_has_files(primary, required_files):
        return primary
    legacy = os.path.join(legacy_models_root(), subname)
    if (
        required_files
        and os.path.normcase(os.path.abspath(legacy)) != os.path.normcase(os.path.abspath(primary))
        and _dir_has_files(legacy, required_files)
    ):
        return legacy
    return primary


def _validate_target_dir(raw_path):
    raw = (raw_path or "").strip()
    if not raw:
        return "", None
    if ".." in raw.replace("/", "\\").split("\\"):
        return None, "目录路径不能包含 .."
    abs_p = os.path.abspath(os.path.normpath(raw))
    _drive, tail = os.path.splitdrive(abs_p)
    parts = [x for x in tail.replace("/", "\\").split("\\") if x]
    if not parts:
        return None, "不能直接使用盘根作为模型目录"
    if parts[0].lower() in _UNSAFE_ROOT_PARTS:
        return None, "不能使用系统目录作为模型目录"
    try:
        os.makedirs(abs_p, exist_ok=True)
        probe = os.path.join(abs_p, ".fb_model_write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        return None, f"目录不可写：{e}"
    return abs_p, None


def _scan_legacy_models(primary_root):
    """检查旧数据目录 `<data_dir>/models/` 是否仍有遗留 ONNX 模型可迁移。"""
    legacy_root = legacy_models_root()
    if os.path.normcase(legacy_root) == os.path.normcase(primary_root):
        return [], 0
    found = []
    total_bytes = 0
    for sub in _SUBDIR_NAMES:
        src = os.path.join(legacy_root, sub)
        sz = _dir_size_bytes(src)
        if sz > 0:
            found.append({"name": sub, "path": src, "size_bytes": sz})
            total_bytes += sz
    return found, total_bytes


def onnx_models_dir_status():
    """供设置页展示统一模型目录、Ollama 目录以及旧目录遗留模型状态。"""
    custom = (db.get_setting("onnx_models_dir", "") or "").strip()
    primary = get_onnx_models_root()
    ollama_dir = resolve_ollama_models_dir()
    ollama_unified = (
        os.path.abspath(os.path.join(ollama_dir, "filebutler_onnx")) if ollama_dir else ""
    )
    legacy_models, legacy_bytes = _scan_legacy_models(primary)
    same_as_ollama = bool(
        ollama_unified and os.path.normcase(primary) == os.path.normcase(ollama_unified)
    )
    return {
        "dir": primary,
        "custom": bool(custom),
        "ollama_models_dir": ollama_dir,
        "ollama_unified_dir": ollama_unified,
        "same_as_ollama": same_as_ollama,
        "legacy_dir": legacy_models_root(),
        "has_legacy_models": bool(legacy_models),
        "legacy_models": legacy_models,
        "legacy_bytes": legacy_bytes,
    }


def _copy_and_verify_dir(src_dir, dst_dir):
    """跨盘安全无损搬迁子目录：逐文件复制 + 字节大小校验通过后再清理源文件。"""
    os.makedirs(dst_dir, exist_ok=True)
    copied_files = []
    for entry in os.scandir(src_dir):
        if not entry.is_file():
            continue
        src_f = entry.path
        dst_f = os.path.join(dst_dir, entry.name)
        src_sz = entry.stat().st_size
        shutil.copy2(src_f, dst_f)
        if not os.path.isfile(dst_f) or os.path.getsize(dst_f) != src_sz:
            raise OSError(f"迁移校验失败：{entry.name}")
        copied_files.append(src_f)
    for src_f in copied_files:
        try:
            os.remove(src_f)
        except OSError:
            pass
    try:
        if not os.listdir(src_dir):
            os.rmdir(src_dir)
    except OSError:
        pass
    return len(copied_files)


def _unload_onnx_sessions():
    """搬迁模型文件前释放 ONNX Runtime 内存会话与文件句柄。"""
    try:
        from backend.knowledge import clip_img
        if hasattr(clip_img, "unload_model"):
            clip_img.unload_model()
    except Exception:
        pass
    try:
        from backend.knowledge import reranker
        if hasattr(reranker, "unload_model"):
            reranker.unload_model()
    except Exception:
        pass
    gc.collect()


def set_onnx_models_dir(path="", migrate=True):
    """设置统一 ONNX 模型目录（空串 = 自动跟随 Ollama 模型目录），可选无损搬迁已有模型。"""
    validated, err = _validate_target_dir(path)
    if err:
        return {"ok": False, "error": err}

    old_root = get_onnx_models_root()
    target_root = validated if validated else recommended_unified_dir()

    try:
        os.makedirs(target_root, exist_ok=True)
    except OSError as e:
        return {"ok": False, "error": f"无法创建目标目录：{e}"}

    migrated = []
    if migrate:
        _unload_onnx_sessions()
        # 同时检查原有效目录与历史 legacy 目录，确保全部已有模型统一归位
        candidate_roots = []
        for r in (old_root, legacy_models_root()):
            nr = os.path.normcase(os.path.abspath(r))
            if nr != os.path.normcase(os.path.abspath(target_root)) and nr not in candidate_roots:
                candidate_roots.append(os.path.abspath(r))
        for src_root in candidate_roots:
            for sub in _SUBDIR_NAMES:
                src_sub = os.path.join(src_root, sub)
                dst_sub = os.path.join(target_root, sub)
                if _dir_size_bytes(src_sub) > 0:
                    try:
                        n_files = _copy_and_verify_dir(src_sub, dst_sub)
                        if n_files > 0:
                            migrated.append({"name": sub, "from": src_sub, "to": dst_sub, "files": n_files})
                    except OSError as e:
                        return {"ok": False, "error": f"迁移 {sub} 失败：{e}"}
            # 若旧 models 根目录已清空，顺手移除空目录
            try:
                if os.path.isdir(src_root) and not os.listdir(src_root):
                    os.rmdir(src_root)
            except OSError:
                pass

    db.set_setting("onnx_models_dir", validated)
    st = onnx_models_dir_status()
    st["ok"] = True
    st["migrated"] = migrated
    return st
