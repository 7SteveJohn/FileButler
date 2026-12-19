# -*- mode: python ; coding: utf-8 -*-
"""FileButler v2.0.0 瘦身 Python AI/文档 Sidecar（fb-ai-worker）打包脚本。

与 v1.x 单体 FileButler.spec 相比：
- 彻底剔除 pywebview / pythonnet / .NET CLR / pystray / pynput / watchdog / pypinyin
  及全部 7 个 winrt-* 包（上述能力已全部迁入 Rust 主进程），顺带根治历史
  winrt/MSVCP140.dll 与 onnxruntime 冲突导致的 0xc0000005 闪退。
- 关闭 UPX 压缩（upx=False），大幅降低 Windows Defender / 杀软误报。
"""
from PyInstaller.utils.hooks import collect_all

datas = [
    ('contracts/schema-v2.sql', 'contracts'),
    ('contracts/rpc-protocol-v2.json', 'contracts'),
]
binaries = []
hiddenimports = [
    'worker',
    'worker.pipe_server',
    'worker.rpc',
    'worker.storage',
    'worker.storage.schema',
    'worker.storage.multi_db',
    'worker.storage.migrate_v1',
    'worker.models',
    'worker.models.embed',
    'worker.models.vision',
    'worker.models.spaces',
    'worker.models.remote_catalog',
    'backend.dpapi',
    'backend.memindex',
    'backend.nlquery',
    'backend.ai_scope',
    'backend.knowledge.clip_img',
    'backend.knowledge.model_paths',
    'backend.knowledge.kb_mind',
    'backend.knowledge.kb_mind._shared',
    'backend.knowledge.kb_mind.collections',
    'backend.knowledge.kb_mind.facts',
    'backend.knowledge.kb_mind.graph',
    'backend.knowledge.kb_mind.links',
    'backend.knowledge.kb_mind.notes',
    'backend.knowledge.kb_mind.shadow',
    'backend.knowledge.kb_mind.vault',
    'backend.knowledge.user_memory',
    'backend.shihai',
    'backend.shihai.adapters',
    'backend.shihai.cli',
    'backend.shihai.compat',
    'backend.shihai.core',
    'backend.shihai.hub',
    'backend.shihai.mcp_server',
    'backend.shihai.memview_page',
    'backend.shihai.orchestrator',
    'backend.shihai.server',
]

# 仅收集 AI/推理/HEIF 解码所需二进制与数据（不含 webview / winrt / pypinyin）
for _pkg in ('onnxruntime', 'tokenizers', 'pillow_heif'):
    try:
        tmp_ret = collect_all(_pkg)
        datas += tmp_ret[0]
        binaries += tmp_ret[1]
        hiddenimports += tmp_ret[2]
    except Exception:
        pass

excludes = [
    'webview',
    'clr',
    'pythonnet',
    'pystray',
    'pynput',
    'watchdog',
    'winrt',
    'winrt.runtime',
    'winrt.windows.media.ocr',
    'winrt.windows.graphics.imaging',
    'winrt.windows.globalization',
    'winrt.windows.storage.streams',
    'winrt.windows.security.cryptography',
    'winrt.windows.foundation',
    'winrt.windows.foundation.collections',
    'tkinter',
    'pytest',
]

a = Analysis(
    ['worker/__main__.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='fb-ai-worker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='fb-ai-worker',
)
