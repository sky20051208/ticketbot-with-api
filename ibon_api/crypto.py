"""Rush（Angular 搶票模式）的訂單加密。

前端 bundle 硬寫在 `environment` 物件裡：
    AesKey: "Q32R68GZIY32WN222W984F9YP625N53Z"     # 32 bytes → AES-**256**-CBC
兩個地方用到同一把 key，差在 IV：
  - **送單**：IV 由 `GET /api/Event/GetIV` 當場給（16 碼數字字串），
    `EncryptData = base64(AES-CBC-Pkcs7(JSON.stringify(訂單)))`，再當 query 參數丟給
    `UTK0206_0.aspx?User_id=…&Buy_DateTime=…&EncryptData=…`
  - **`/Vaildate` 寫的那顆 cookie**（`On.SS` / `On.ID`）：IV 固定 `"2999120110219992"`。
    那顆 cookie 的名字是 `{PRODUCT_ID}/{PERFORMANCE_ID}`，只有 Angular 前端自己在讀
    （進 `/Event` 前檢查有沒有過期），**伺服器不看** —— 我們直送購物車所以用不到，
    留 `seal` / `unseal` 是為了將來要模擬完整前端流程時不用重查。

`cryptography` 走 lazy import（跟 ticketplus_api.crypto 同一個理由：主線用不到就別在
啟動時付 import 成本，而且沒裝套件也不該讓一般模式起不來）。
"""
import base64
import json

AES_KEY = b"Q32R68GZIY32WN222W984F9YP625N53Z"
COOKIE_IV = b"2999120110219992"


def _cipher(iv: bytes):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return Cipher(algorithms.AES(AES_KEY), modes.CBC(iv))


def _pkcs7(data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


def encrypt(plain: str, iv: str | bytes) -> str:
    """AES-256-CBC + PKCS7 → base64（跟 CryptoJS `AES.encrypt(...).toString()` 同一個輸出）。"""
    iv = iv.encode("utf-8") if isinstance(iv, str) else iv
    if len(iv) != 16:
        raise ValueError(f"IV 必須 16 bytes，拿到 {len(iv)}: {iv!r}")
    enc = _cipher(iv).encryptor()
    return base64.b64encode(enc.update(_pkcs7(plain.encode("utf-8"))) + enc.finalize()).decode()


def decrypt(token: str, iv: str | bytes) -> str:
    iv = iv.encode("utf-8") if isinstance(iv, str) else iv
    dec = _cipher(iv).decryptor()
    raw = dec.update(base64.b64decode(token)) + dec.finalize()
    return raw[:-raw[-1]].decode("utf-8")


def seal(plain: str) -> str:
    """= 前端的 `On.SS`（驗證 cookie 用的固定 IV）。"""
    return encrypt(plain, COOKIE_IV)


def unseal(token: str) -> str:
    """= 前端的 `On.ID`。"""
    return decrypt(token, COOKIE_IV)


def encrypt_order(order: dict, iv: str) -> str:
    """訂單物件 → `EncryptData`。

    **序列化要跟 `JSON.stringify` 一樣沒有空白**，中文不能 escape（`ensure_ascii=False`）：
    伺服器解完是拿去 `JSON.parse`，多的空白不會壞，但沒必要跟瀏覽器送的不一樣。
    """
    return encrypt(json.dumps(order, separators=(",", ":"), ensure_ascii=False), iv)
