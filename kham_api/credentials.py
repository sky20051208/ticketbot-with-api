"""寬宏帳密存在本機 profile 資料夾，用 Windows DPAPI 加密（只有同一個 Windows 使用者解得開）。

寬宏的登入態是 session cookie、profile 存不住，所以存帳密讓 bot 每次啟動自己登入。
檔案在 chrome_profiles/ 底下（gitignore、不進朋友版），刪 profile 就一起刪掉。
"""
import os
import sys
import json
import ctypes
from ctypes import wintypes

FILENAME = "kham_login.bin"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(func_name: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("寬宏帳密加密只支援 Windows（DPAPI），這台請手動登入")
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    func = getattr(ctypes.windll.crypt32, func_name)
    if not func(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save(profile_dir: str, account: str, password: str) -> None:
    os.makedirs(profile_dir, exist_ok=True)
    raw = json.dumps({"account": account, "password": password}).encode("utf-8")
    with open(os.path.join(profile_dir, FILENAME), "wb") as f:
        f.write(_dpapi("CryptProtectData", raw))


def exists(profile_dir: str) -> bool:
    return os.path.isfile(os.path.join(profile_dir, FILENAME))


def load(profile_dir: str) -> tuple[str, str] | None:
    """回 (帳號, 密碼)；沒存過回 None。解不開（換了電腦 / 使用者）讓錯誤浮出來。"""
    if not profile_dir or not exists(profile_dir):
        return None
    with open(os.path.join(profile_dir, FILENAME), "rb") as f:
        data = json.loads(_dpapi("CryptUnprotectData", f.read()))
    return data["account"], data["password"]
