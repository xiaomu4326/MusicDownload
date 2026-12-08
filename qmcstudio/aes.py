"""纯标准库实现的 AES（128/192/256，ECB / CBC）+ PKCS#7 填充。

为什么自己写：网易云的 ``weapi`` 接口和 ``.ncm`` 文件的密钥区都用到 AES，
但项目定位是「零第三方依赖、随便拷到哪台机器都能跑」。纯 Python 版本处理
几百字节的请求体完全够用（一次解密 ≈ 0.2ms）。

正确性由 ``tests/test_aes.py`` 用 FIPS-197 / NIST SP800-38A 官方向量、
以及可选地与 ``pycryptodomex`` 做随机差分校验来保证。
"""

from __future__ import annotations

BLOCK_SIZE = 16

# ---------------------------------------------------------------------------
# 常量表
# ---------------------------------------------------------------------------

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_INV_SBOX = tuple(_INV_SBOX)
del _i, _v

_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8, 0xAB, 0x4D)


def _build_mul_table() -> tuple[tuple[int, ...], ...]:
    """构造 GF(2^8) 上的乘法表 [0..7]（3 = 2 ^ 1 等常用系数在这里直接给出）。"""

    def mul(a: int, b: int) -> int:
        p = 0
        for _ in range(8):
            if b & 1:
                p ^= a
            carry = a & 0x80
            a = (a << 1) & 0xFF
            if carry:
                a ^= 0x1B
            b >>= 1
        return p

    return tuple(tuple(mul(x, n) for x in range(256)) for n in range(16))


_MUL = _build_mul_table()
_MUL2, _MUL3, _MUL9 = _MUL[2], _MUL[3], _MUL[9]
_MUL11, _MUL13, _MUL14 = _MUL[11], _MUL[13], _MUL[14]


# ---------------------------------------------------------------------------
# 密钥扩展
# ---------------------------------------------------------------------------

def _expand_key(key: bytes) -> tuple[list[list[int]], int]:
    nk = len(key) // 4
    if len(key) not in (16, 24, 32):
        raise ValueError(f"AES 密钥长度非法: {len(key)}")
    nr = nk + 6
    words: list[list[int]] = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    return words, nr


def _round_keys(words: list[list[int]], nr: int) -> list[list[int]]:
    """把密钥字序列切成 16 字节的轮密钥。"""
    out = []
    for r in range(nr + 1):
        block = []
        for c in range(4):
            block.extend(words[r * 4 + c])
        out.append(block)
    return out


# ---------------------------------------------------------------------------
# 单个分组
# ---------------------------------------------------------------------------

def _add_round_key(state: list[int], rk: list[int]) -> None:
    for i in range(16):
        state[i] ^= rk[i]


def _shift_rows(state: list[int]) -> None:
    # state 按列主序存放：state[4*c + r]
    state[1], state[5], state[9], state[13] = state[5], state[9], state[13], state[1]
    state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
    state[3], state[7], state[11], state[15] = state[15], state[3], state[7], state[11]


def _inv_shift_rows(state: list[int]) -> None:
    state[1], state[5], state[9], state[13] = state[13], state[1], state[5], state[9]
    state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
    state[3], state[7], state[11], state[15] = state[7], state[11], state[15], state[3]


def _mix_columns(state: list[int]) -> None:
    m2, m3 = _MUL2, _MUL3
    for c in range(4):
        i = 4 * c
        a0, a1, a2, a3 = state[i], state[i + 1], state[i + 2], state[i + 3]
        state[i] = m2[a0] ^ m3[a1] ^ a2 ^ a3
        state[i + 1] = a0 ^ m2[a1] ^ m3[a2] ^ a3
        state[i + 2] = a0 ^ a1 ^ m2[a2] ^ m3[a3]
        state[i + 3] = m3[a0] ^ a1 ^ a2 ^ m2[a3]


def _inv_mix_columns(state: list[int]) -> None:
    m9, m11, m13, m14 = _MUL9, _MUL11, _MUL13, _MUL14
    for c in range(4):
        i = 4 * c
        a0, a1, a2, a3 = state[i], state[i + 1], state[i + 2], state[i + 3]
        state[i] = m14[a0] ^ m11[a1] ^ m13[a2] ^ m9[a3]
        state[i + 1] = m9[a0] ^ m14[a1] ^ m11[a2] ^ m13[a3]
        state[i + 2] = m13[a0] ^ m9[a1] ^ m14[a2] ^ m11[a3]
        state[i + 3] = m11[a0] ^ m13[a1] ^ m9[a2] ^ m14[a3]


class AES:
    """一个可复用的 AES 实例。``encrypt_block`` / ``decrypt_block`` 接受 16 字节。"""

    __slots__ = ("_ek", "_dk", "rounds")

    def __init__(self, key: bytes):
        words, nr = _expand_key(bytes(key))
        self.rounds = nr
        self._ek = _round_keys(words, nr)
        # 解密用等价逆密码：轮密钥逆序 + InvMixColumns 变换中间轮密钥
        dk = [list(self._ek[nr])]
        for r in range(nr - 1, 0, -1):
            rk = list(self._ek[r])
            _inv_mix_columns(rk)
            dk.append(rk)
        dk.append(list(self._ek[0]))
        self._dk = dk

    def encrypt_block(self, block: bytes) -> bytes:
        state = list(block)
        _add_round_key(state, self._ek[0])
        for r in range(1, self.rounds):
            state = [_SBOX[b] for b in state]
            _shift_rows(state)
            _mix_columns(state)
            _add_round_key(state, self._ek[r])
        state = [_SBOX[b] for b in state]
        _shift_rows(state)
        _add_round_key(state, self._ek[self.rounds])
        return bytes(state)

    def decrypt_block(self, block: bytes) -> bytes:
        state = list(block)
        _add_round_key(state, self._dk[0])
        for r in range(1, self.rounds):
            state = [_INV_SBOX[b] for b in state]
            _inv_shift_rows(state)
            _inv_mix_columns(state)
            _add_round_key(state, self._dk[r])
        state = [_INV_SBOX[b] for b in state]
        _inv_shift_rows(state)
        _add_round_key(state, self._dk[self.rounds])
        return bytes(state)


# ---------------------------------------------------------------------------
# 模式
# ---------------------------------------------------------------------------

def pkcs7_pad(data: bytes, block: int = BLOCK_SIZE) -> bytes:
    n = block - (len(data) % block)
    return data + bytes([n]) * n


def pkcs7_unpad(data: bytes, block: int = BLOCK_SIZE) -> bytes:
    if not data or len(data) % block:
        raise ValueError("PKCS#7: 数据长度不是块大小的整数倍")
    n = data[-1]
    if not 1 <= n <= block or data[-n:] != bytes([n]) * n:
        raise ValueError("PKCS#7: 填充非法")
    return data[:-n]


def aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """ECB 加密，数据长度必须是 16 的倍数（不做自动填充）。"""
    _check_blocks(data)
    aes = AES(key)
    return b"".join(aes.encrypt_block(data[i:i + 16]) for i in range(0, len(data), 16))


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    _check_blocks(data)
    aes = AES(key)
    return b"".join(aes.decrypt_block(data[i:i + 16]) for i in range(0, len(data), 16))


def aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    _check_blocks(data, iv, 16)
    aes = AES(key)
    out = []
    prev = bytes(iv)
    for i in range(0, len(data), 16):
        block = bytes(a ^ b for a, b in zip(data[i:i + 16], prev))
        prev = aes.encrypt_block(block)
        out.append(prev)
    return b"".join(out)


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    _check_blocks(data, iv, 16)
    aes = AES(key)
    out = []
    prev = bytes(iv)
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        plain = aes.decrypt_block(block)
        out.append(bytes(a ^ b for a, b in zip(plain, prev)))
        prev = block
    return b"".join(out)


def _check_blocks(data: bytes, iv: bytes | None = None, iv_len: int = 16) -> None:
    if len(data) % 16:
        raise ValueError(f"AES: 数据长度 {len(data)} 不是 16 的整数倍")
    if iv is not None and len(iv) != iv_len:
        raise ValueError(f"AES: IV 长度应为 {iv_len}")


def ecb_encrypt_padded(key: bytes, data: bytes) -> bytes:
    return aes_ecb_encrypt(key, pkcs7_pad(data))


def ecb_decrypt_unpadded(key: bytes, data: bytes) -> bytes:
    return pkcs7_unpad(aes_ecb_decrypt(key, data))
