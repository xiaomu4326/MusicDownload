"""QQ 音乐 EKey → QMC v2 主密钥。

文件尾部（见 :mod:`qmcstudio.container`）里存的是 **EKey 字符串**，不是主密钥。
EKey 有两种形态：

``v1``
    纯 base64。解出来是 ``8 字节头部 + TEA 密文``，TEA 密钥由一张 8 字节
    固定表和这 8 字节头部交错拼成。

``v2``（新的 PC 客户端 / 部分安卓端）
    前缀 ``base64("QQMusic EncV2,Key:")`` 之后接双层 TEA 密文；解完截断到
    第一个 ``0x00``，剩下的部分才是 v1 形态的 EKey。
"""

from __future__ import annotations

import base64
import math
import struct

from .tea import tea_cbc_decrypt

#: base64("QQMusic EncV2,Key:")
V2_PREFIX = b"UVFNdXNpYyBFbmNWMixLZXk6"
_V2_KEY1 = bytes((0x33, 0x38, 0x36, 0x5A, 0x4A, 0x59, 0x21, 0x40,
                  0x23, 0x2A, 0x24, 0x25, 0x5E, 0x26, 0x29, 0x28))
_V2_KEY2 = bytes((0x2A, 0x2A, 0x23, 0x21, 0x28, 0x23, 0x24, 0x25,
                  0x26, 0x5E, 0x61, 0x31, 0x63, 0x5A, 0x2C, 0x54))

_B64_CHARS = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


class EKeyError(ValueError):
    """EKey 解析/解密失败。"""


def _f32(value: float) -> float:
    """做一次 float32 舍入，模拟客户端的单精度浮点语义。"""
    return struct.unpack("f", struct.pack("f", value))[0]


def _simple_key() -> bytes:
    """EKey v1 的 8 字节固定表：``abs(tan(106 + i * 0.1)) * 100`` 取整。"""
    out = bytearray()
    step = _f32(0.1)
    for i in range(8):
        angle = _f32(106.0 + _f32(i * step))
        scaled = _f32(_f32(abs(math.tan(angle))) * 100.0)
        out.append(max(0, min(int(scaled), 255)))
    return bytes(out)


SIMPLE_KEY = _simple_key()


def looks_like_ekey(value: bytes) -> bool:
    """粗略判断一段字节是不是 EKey（纯 base64 字符、长度合理）。"""
    if not value or len(value) < 12 or len(value) > 0x500:
        return False
    return all(c in _B64_CHARS for c in value)


def _b64decode(text: bytes) -> bytes:
    try:
        return base64.b64decode(text, validate=False)
    except Exception as exc:  # pragma: no cover - 仅非法输入
        raise EKeyError(f"EKey base64 解码失败: {exc}") from exc


def _from_v1(ekey: bytes) -> bytes:
    decoded = _b64decode(ekey)
    if len(decoded) < 16 or (len(decoded) - 8) % 8:
        raise EKeyError(f"EKey v1 长度异常: {len(decoded)} 字节")
    header, body = decoded[:8], decoded[8:]
    tea_key = bytearray()
    for sk, hk in zip(SIMPLE_KEY, header):
        tea_key.append(sk)
        tea_key.append(hk)
    return header + tea_cbc_decrypt(body, bytes(tea_key))


def derive_master_key(ekey: str | bytes) -> bytes:
    """把文件里读到的 EKey 字符串解成 QMC v2 主密钥。"""
    raw = ekey.encode("latin-1") if isinstance(ekey, str) else bytes(ekey)
    raw = raw.strip(b"\x00")
    if not raw:
        raise EKeyError("EKey 为空")

    if raw.startswith(V2_PREFIX):
        payload = _b64decode(raw[len(V2_PREFIX):])
        try:
            payload = tea_cbc_decrypt(payload, _V2_KEY1)
            payload = tea_cbc_decrypt(payload, _V2_KEY2)
        except ValueError as exc:
            raise EKeyError(f"EKey v2 双层 TEA 解密失败: {exc}") from exc
        cut = payload.find(b"\x00")
        if cut >= 0:
            payload = payload[:cut]
        if not payload:
            raise EKeyError("EKey v2 内层为空")
        return _from_v1(payload)

    try:
        return _from_v1(raw)
    except ValueError as exc:
        raise EKeyError(f"EKey v1 解密失败: {exc}") from exc
