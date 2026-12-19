# -*- coding: utf-8 -*-
"""组装 FileButler v2.0.0 便携测试包（dist/FileButler-v2/）。

流程（不改动版本号、不打 Inno Setup 安装包）：
1. 可选构建前端（frontend/dist/index.html）；
2. 构建 Rust Release 二进制（FileButler.exe + FileButlerUsnSvc.exe）；
3. 构建瘦身 Python Sidecar（fb-ai-worker.spec -> dist/fb-ai-worker/）；
4. 组装到 dist/FileButler-v2/（FileButler.exe + FileButlerUsnSvc.exe + fb-ai-worker.exe + _internal/ + contracts/）并输出分项体积统计。

用法：
  .\\.venv\\Scripts\\python.exe scripts\\build_v2_portable.py
  .\\.venv\\Scripts\\python.exe scripts\\build_v2_portable.py --skip-rust --skip-frontend
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(cmd, cwd=ROOT):
    print(f">>> ({cwd}) {' '.join(str(c) for c in cmd)}", flush=True)
    t0 = time.perf_counter()
    r = subprocess.run(cmd, cwd=str(cwd))
    if r.returncode != 0:
        raise SystemExit(f"命令失败 (exit={r.returncode}): {cmd}")
    print(f"    OK in {time.perf_counter() - t0:.1f}s", flush=True)


def _dir_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-frontend", action="store_true")
    ap.add_argument("--skip-rust", action="store_true")
    ap.add_argument("--skip-worker", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "dist" / "FileButler-v2"))
    args = ap.parse_args()

    if not args.skip_frontend:
        npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        _run([npm, "run", "build"], cwd=ROOT / "frontend")

    if not args.skip_rust:
        _run(
            [
                "cargo",
                "build",
                "--release",
                "--workspace",
                "--bins",
                "--features",
                "filebutler-app/custom-protocol",
            ],
            cwd=ROOT / "src-tauri",
        )

    if not args.skip_worker:
        pyinstaller = ROOT / ".venv" / "Scripts" / "pyinstaller.exe"
        if not pyinstaller.is_file():
            pyinstaller = Path(shutil.which("pyinstaller") or "pyinstaller")
        _run([str(pyinstaller), "--noconfirm", "fb-ai-worker.spec"], cwd=ROOT)

    rel_dir = ROOT / "src-tauri" / "target" / "release"
    main_exe = rel_dir / "FileButler.exe"
    usn_exe = rel_dir / "FileButlerUsnSvc.exe"
    worker_dir = ROOT / "dist" / "fb-ai-worker"

    for req in (main_exe, usn_exe, worker_dir / "fb-ai-worker.exe"):
        if not req.is_file():
            raise SystemExit(f"缺少构建产物: {req}")

    out_dir = Path(args.out)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 拷贝瘦身 Sidecar（fb-ai-worker.exe + _internal/）与 Rust 原生主程序 + USN 服务到同级目录
    # 这样 AppDelegate::build_default_sidecar() 可零配置直接发现同目录 fb-ai-worker.exe
    shutil.copytree(worker_dir, out_dir, dirs_exist_ok=True)
    shutil.copy2(main_exe, out_dir / "FileButler.exe")
    shutil.copy2(usn_exe, out_dir / "FileButlerUsnSvc.exe")

    contracts_out = out_dir / "contracts"
    contracts_out.mkdir(exist_ok=True)
    for fname in ("schema-v2.sql", "rpc-protocol-v2.json"):
        src = ROOT / "contracts" / fname
        if src.is_file():
            shutil.copy2(src, contracts_out / fname)

    total_mb = _dir_size(out_dir) / (1024 * 1024)
    main_mb = (out_dir / "FileButler.exe").stat().st_size / (1024 * 1024)
    usn_mb = (out_dir / "FileButlerUsnSvc.exe").stat().st_size / (1024 * 1024)
    worker_mb = _dir_size(worker_dir) / (1024 * 1024)

    print("\n=== FileButler v2.0.0 便携测试包组装完成 ===")
    print(f"  输出目录          : {out_dir}")
    print(f"  FileButler.exe    : {main_mb:.2f} MB (Rust + Tauri v2 原生主进程)")
    print(f"  FileButlerUsnSvc  : {usn_mb:.2f} MB (NTFS MFT/USN 只读极速服务)")
    print(f"  fb-ai-worker 套件 : {worker_mb:.2f} MB (瘦身 Python Sidecar)")
    print(f"  总计体积          : {total_mb:.2f} MB")


if __name__ == "__main__":
    main()
