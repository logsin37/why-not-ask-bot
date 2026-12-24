"""AES-256-GCM 加解密：状态库里的 Bot Secret 与模型 API Key 只以密文保存。

启动密钥是标准 Base64 编码的恰好 32 字节，来自 settings.yaml 的 encryption_key；不支持轮换：
换钥匙后旧密文无法解读，只能重新填写各条密钥。这里的错误说明一律不带密钥、明文或密文。
"""

import base64
import os
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
NONCE_BYTES = 12
KEY_ERROR = "encryption_key 必须是标准 Base64 编码的恰好 32 字节（256 位）密钥"


class CryptoError(ValueError):
    """密文或密钥不可用。说明文字不带密钥、明文或密文。"""


def parse_key(value: str) -> bytes:
    """严格解析启动密钥：标准字母表、带填充、解码后恰好 32 字节，重新编码须与输入逐字相同。"""
    if not isinstance(value, str):
        raise CryptoError(KEY_ERROR)
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        raise CryptoError(KEY_ERROR) from None
    if len(raw) != KEY_BYTES or base64.b64encode(raw).decode("ascii") != value:
        raise CryptoError(KEY_ERROR)
    return raw


def generate_key() -> str:
    """生成一把新的启动密钥（仅打印给使用者保存，不写日志）。"""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode("ascii")


class Vault:
    """同一把启动密钥的加解密入口；每次加密使用随机 12 字节 nonce。"""

    __slots__ = ("_aead",)

    def __init__(self, key: str):
        self._aead = AESGCM(parse_key(key))

    def __repr__(self) -> str:
        return "<Vault>"

    def encrypt(self, plaintext: str) -> str:
        if not isinstance(plaintext, str) or not plaintext:
            raise CryptoError("待加密的内容为空")
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, token: str) -> str:
        if not isinstance(token, str):
            raise CryptoError("保存的密文格式无效")
        try:
            raw = base64.b64decode(token, validate=True)
        except (ValueError, TypeError):
            raise CryptoError("保存的密文格式无效") from None
        if len(raw) <= NONCE_BYTES:
            raise CryptoError("保存的密文格式无效")
        try:
            plain = self._aead.decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], None)
        except InvalidTag:
            raise CryptoError("无法解密：加密密钥与保存时不一致，或密文已被改动") from None
        return plain.decode("utf-8")
