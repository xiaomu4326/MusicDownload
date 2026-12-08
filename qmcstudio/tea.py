"""腾讯 TEA（tc_tea）变种 CBC —— QQ 音乐 EKey 的解密算法。

与标准 TEA 的差别（都以公开规范为准）：

* 16 轮、delta = 0x9E3779B9、密钥按 4 个大端 u32 使用；
* CBC 链式不是标准写法：每个块的输入先与 ``iv_cur`` 异或，解密后再与
  ``iv_prev`` 异或，两个 IV 分别记录"上一个密文块"和"上上个解密结果"；
* 明文结构固定为 ``[1 字节(低 3 位是 pad 长度)][salt 2 字节][正文][7 字节 0]``。

``tea_cbc_encrypt`` 只在生成测试样本 / 自检时用到，实现与解密严格互逆。
"""

from __future__ import annotations

import struct

TEA_DELTA = 0x9E3779B9
TEA_ROUNDS = 16
TEA_SALT_LEN = 2
TEA_TAIL_ZEROS = 7

_MASK32 = 0xFFFFFFFF
_MASK64 = 0xFFFFFFFFFFFFFFFF


def _tea_f(v: int, s: int, k1: int, k2: int) -> int:
    left = ((v << 4) & _MASK32) + k1
    right = (v >> 5) + k2
    return (left ^ ((s + v) & _MASK32) ^ right) & _MASK32


def tea_encrypt_block(block: int, words: tuple[int, int, int, int]) -> int:
    hi = (block >> 32) & _MASK32
    lo = block & _MASK32
    s = 0
    for _ in range(TEA_ROUNDS):
        s = (s + TEA_DELTA) & _MASK32
        hi = (hi + _tea_f(lo, s, words[0], words[1])) & _MASK32
        lo = (lo + _tea_f(hi, s, words[2], words[3])) & _MASK32
    return (hi << 32) | lo


def tea_decrypt_block(block: int, words: tuple[int, int, int, int]) -> int:
    hi = (block >> 32) & _MASK32
    lo = block & _MASK32
    s = (TEA_DELTA * TEA_ROUNDS) & _MASK32
    for _ in range(TEA_ROUNDS):
        lo = (lo - _tea_f(hi, s, words[2], words[3])) & _MASK32
        hi = (hi - _tea_f(lo, s, words[0], words[1])) & _MASK32
        s = (s - TEA_DELTA) & _MASK32
    return (hi << 32) | lo


def tea_cbc_decrypt(ciphertext: bytes, key16: bytes) -> bytes:
    """解密 tc_tea 变种 CBC 的密文，返回已剥掉头尾填充的正文。"""
    if len(key16) != 16:
        raise ValueError(f"TEA: 密钥长度应为 16，实际 {len(key16)}")
    if len(ciphertext) < 10 or len(ciphertext) % 8:
        raise ValueError(f"TEA: 密文长度非法 {len(ciphertext)}")
    words = struct.unpack(">IIII", key16)

    iv_prev = 0
    iv_cur = 0
    plain = bytearray()
    for off in range(0, len(ciphertext), 8):
        block = int.from_bytes(ciphertext[off:off + 8], "big")
        mixed = (block ^ iv_cur) & _MASK64
        next_iv = tea_decrypt_block(mixed, words)
        plain += ((next_iv ^ iv_prev) & _MASK64).to_bytes(8, "big")
        iv_prev = block
        iv_cur = next_iv

    pad_len = plain[0] & 0b111
    start = 1 + pad_len + TEA_SALT_LEN
    end = len(ciphertext) - TEA_TAIL_ZEROS
    if end < start:
        raise ValueError("TEA: 明文过短")
    if any(plain[end:]):
        raise ValueError("TEA: 尾部 7 字节校验失败（密钥或数据不对）")
    return bytes(plain[start:end])


def tea_cbc_encrypt(plaintext: bytes, key16: bytes, salt: bytes) -> bytes:
    """生成与 :func:`tea_cbc_decrypt` 互逆的密文（仅用于构造测试向量）。"""
    if len(key16) != 16:
        raise ValueError(f"TEA: 密钥长度应为 16，实际 {len(key16)}")
    words = struct.unpack(">IIII", key16)

    total = 10 + len(plaintext)
    pad_len = (8 - (total & 7)) & 7
    header_len = 1 + pad_len + TEA_SALT_LEN
    out_len = total + pad_len

    body_space = 16 - header_len
    header = bytearray(16)
    header[:header_len] = salt[:header_len]
    header[0] = (header[0] & ~0b111) | pad_len
    lead = min(body_space, len(plaintext))
    header[header_len:header_len + lead] = plaintext[:lead]
    rest = plaintext[lead:]

    iv_prev = 0
    iv_cur = 0
    out = bytearray()

    def emit(block: bytes) -> None:
        nonlocal iv_prev, iv_cur
        value = int.from_bytes(block, "big")
        mixed = (value ^ iv_prev) & _MASK64
        cipher = (tea_encrypt_block(mixed, words) ^ iv_cur) & _MASK64
        iv_prev = cipher
        iv_cur = mixed
        out.extend(cipher.to_bytes(8, "big"))

    emit(header[0:8])
    emit(header[8:16])

    while rest:
        chunk = rest[:8].ljust(8, b"\x00")
        rest = rest[8:]
        emit(chunk)

    if len(out) != out_len:  # 理论上不会发生，出问题就早点炸
        raise AssertionError(f"TEA: 加密长度异常 {len(out)} != {out_len}")
    return bytes(out)
