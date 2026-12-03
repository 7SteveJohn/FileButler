# -*- coding: utf-8 -*-
"""开发期上游镜像同步脚本：将上游识海（shihai）源码完整无修改同步至 backend/shihai/。

说明：
- 本脚本仅用于开发期同步，不打进 FileButler.spec 安装包。
- 严禁在 backend/shihai/ 内直接做项目定制魔改；所有业务适配收拢在
  backend/knowledge/user_memory.py。

用法：
  python scripts/sync_shihai.py --src <上游shihai目录>           # 同步并校验 SHA-256 一致性
  python scripts/sync_shihai.py --src <上游shihai目录> --check   # 只校验不写入，有差异退出码为 1
  也可通过环境变量 SHIHAI_SRC_DIR 指定默认源目录。
"""
import argparse
import hashlib
import os
import shutil
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_SRC = os.environ.get("SHIHAI_SRC_DIR", "").strip()
_DEFAULT_DST = os.path.join(_ROOT, "backend", "shihai")

_IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".git"}
_IGNORE_EXTS = {".pyc", ".pyo"}


def _iter_files(base_dir):
    """返回 {rel_posix_path: abs_path}，排除缓存与字节码文件。"""
    result = {}
    if not os.path.isdir(base_dir):
        return result
    for root, dirs, files in os.walk(base_dir):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS)
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() in _IGNORE_EXTS:
                continue
            abs_p = os.path.join(root, name)
            rel_p = os.path.relpath(abs_p, base_dir).replace("\\", "/")
            result[rel_p] = abs_p
    return result


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def diff_trees(src_dir, dst_dir):
    """对比两个目录，返回 (only_src, only_dst, changed)。"""
    src_map = _iter_files(src_dir)
    dst_map = _iter_files(dst_dir)
    only_src = sorted(set(src_map) - set(dst_map))
    only_dst = sorted(set(dst_map) - set(src_map))
    changed = sorted(
        k for k in (set(src_map) & set(dst_map))
        if _sha256(src_map[k]) != _sha256(dst_map[k])
    )
    return only_src, only_dst, changed


def sync(src_dir, dst_dir):
    """完整同步 src_dir -> dst_dir（只读镜像语义），返回同步文件数。"""
    if not os.path.isdir(src_dir):
        raise FileNotFoundError(f"上游目录不存在：{src_dir}")
    src_map = _iter_files(src_dir)
    if not src_map:
        raise RuntimeError(f"上游目录为空：{src_dir}")

    os.makedirs(dst_dir, exist_ok=True)
    # 删除目标目录里已不存在于上游的残留文件
    dst_map = _iter_files(dst_dir)
    for rel in sorted(set(dst_map) - set(src_map)):
        try:
            os.remove(dst_map[rel])
        except OSError:
            pass

    for rel, abs_src in src_map.items():
        abs_dst = os.path.join(dst_dir, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(abs_dst), exist_ok=True)
        shutil.copy2(abs_src, abs_dst)

    only_src, only_dst, changed = diff_trees(src_dir, dst_dir)
    if only_src or only_dst or changed:
        raise RuntimeError(
            f"同步后校验不一致：only_src={only_src}, only_dst={only_dst}, changed={changed}"
        )
    return len(src_map)


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="同步识海（shihai）上游源码至 backend/shihai/")
    ap.add_argument("--src", default=_DEFAULT_SRC, help="上游 shihai 源码目录（或设置环境变量 SHIHAI_SRC_DIR）")
    ap.add_argument("--dst", default=_DEFAULT_DST, help="目标镜像目录（默认 backend/shihai）")
    ap.add_argument("--check", action="store_true", help="仅校验一致性，不写入文件")
    args = ap.parse_args()

    if not args.src:
        print("[ERROR] 请通过 --src <上游shihai目录> 或环境变量 SHIHAI_SRC_DIR 指定源目录")
        return 1

    if args.check:
        if not os.path.isdir(args.src):
            print(f"[ERROR] 上游目录不存在：{args.src}")
            return 1
        only_src, only_dst, changed = diff_trees(args.src, args.dst)
        if only_src or only_dst or changed:
            print(f"[DIFF] only_src={only_src} only_dst={only_dst} changed={changed}")
            return 1
        print(f"[OK] backend/shihai 与上游完全一致（{len(_iter_files(args.dst))} 个文件）")
        return 0

    count = sync(args.src, args.dst)
    print(f"[OK] 已从上游镜像同步 {count} 个文件到 {args.dst}，SHA-256 校验 100% 一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
