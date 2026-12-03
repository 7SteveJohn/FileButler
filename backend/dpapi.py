"""Windows DPAPI 凭据保护（纯 ctypes，零第三方依赖）。

用于保护云端 API Key 等本机敏感配置，避免明文写入 SQLite 后随备份或数据目录拷贝泄漏。
设计约束：
- 密文统一带 `dpapi:` 前缀；
- 兼容历史无前缀明文（旧库无感升级）；
- 跨机/换 Windows 用户导致解密失败时不抛未捕获异常，返回 ("", False) 供界面提示重填。
"""
import base64
import ctypes
import sys
from ctypes import wintypes

PREFIX = "dpapi:"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _make_blob(raw_bytes):
    if not raw_bytes:
        return _DATA_BLOB(0, None), None
    buf = (ctypes.c_ubyte * len(raw_bytes)).from_buffer_copy(raw_bytes)
    return _DATA_BLOB(len(raw_bytes), buf), buf


def available():
    """当前平台是否可用 Windows DPAPI（仅 Windows）。"""
    return sys.platform == "win32"


def protect(plaintext):
    """明文 → `dpapi:<base64>`；空串原样返回空串。不可用时退回原串。"""
    s = (plaintext or "").strip()
    if not s:
        return ""
    if s.startswith(PREFIX):
        return s
    if not available():
        return s
    try:
        crypt32 = ctypes.windll.crypt32
        k32 = ctypes.windll.kernel32
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p

        raw = s.encode("utf-8")
        in_blob, _buf_ref = _make_blob(raw)
        out_blob = _DATA_BLOB()
        # CRYPTPROTECT_UI_FORBIDDEN = 0x01（静默加密，不弹窗）
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), "FileButler", None, None, None, 0x01, ctypes.byref(out_blob)
        )
        if not ok:
            return s
        try:
            enc = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return PREFIX + base64.b64encode(enc).decode("ascii")
        finally:
            if out_blob.pbData:
                k32.LocalFree(out_blob.pbData)
    except Exception:
        return s


def unprotect(stored):
    """读取已存储的密钥 → (plaintext, ok)。

    - 无 `dpapi:` 前缀：视为历史明文或测试直写，返回 (stored, True)
    - 有 `dpapi:` 前缀：调 CryptUnprotectData 解密；损坏或跨机不可解返回 ("", False)
    """
    s = (stored or "").strip()
    if not s:
        return "", True
    if not s.startswith(PREFIX):
        return s, True
    if not available():
        return "", False
    try:
        raw_enc = base64.b64decode(s[len(PREFIX):], validate=True)
        if not raw_enc:
            return "", False
        crypt32 = ctypes.windll.crypt32
        k32 = ctypes.windll.kernel32
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p

        in_blob, _buf_ref = _make_blob(raw_enc)
        out_blob = _DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)
        )
        if not ok:
            return "", False
        try:
            dec = ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
            return dec, True
        finally:
            if out_blob.pbData:
                k32.LocalFree(out_blob.pbData)
    except Exception:
        return "", False
