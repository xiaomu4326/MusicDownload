"""QMC 流密码内核：v1 静态变换、v2 Map / RC4、以及网易云 NCM 的密钥流。

设计要点
--------
* **按绝对偏移解密**。所有密码都接受 ``offset`` 参数，因此可以分块流式处理
  一个几 GB 的文件而不用整份读进内存。
* **变换是可逆的 XOR**。同一套代码既能解密也能加密，测试里直接用它造样本。
* **v1 的偏移语义是这套格式最坑的地方**（见 :func:`v1_key_index`）：
  ``offset > 0x7FFF`` 时先把偏移对 0x7FFF 取模，再对 128 取模。所以 0x8000
  号字节用的密钥下标是 1，而不是 0。
"""

from __future__ import annotations

from typing import Protocol

KEY_LEN = 128
BOUNDARY = 0x7FFF  # 32767

#: QMC v1 的固定 128 字节密钥（.tkm / .bkc* / 十六进制扩展名等老格式）
V1_STATIC_KEY = bytes((
    0xC3, 0x4A, 0xD6, 0xCA, 0x90, 0x67, 0xF7, 0x52, 0xD8, 0xA1, 0x66, 0x62, 0x9F, 0x5B, 0x09, 0x00,
    0xC3, 0x5E, 0x95, 0x23, 0x9F, 0x13, 0x11, 0x7E, 0xD8, 0x92, 0x3F, 0xBC, 0x90, 0xBB, 0x74, 0x0E,
    0xC3, 0x47, 0x74, 0x3D, 0x90, 0xAA, 0x3F, 0x51, 0xD8, 0xF4, 0x11, 0x84, 0x9F, 0xDE, 0x95, 0x1D,
    0xC3, 0xC6, 0x09, 0xD5, 0x9F, 0xFA, 0x66, 0xF9, 0xD8, 0xF0, 0xF7, 0xA0, 0x90, 0xA1, 0xD6, 0xF3,
    0xC3, 0xF3, 0xD6, 0xA1, 0x90, 0xA0, 0xF7, 0xF0, 0xD8, 0xF9, 0x66, 0xFA, 0x9F, 0xD5, 0x09, 0xC6,
    0xC3, 0x1D, 0x95, 0xDE, 0x9F, 0x84, 0x11, 0xF4, 0xD8, 0x51, 0x3F, 0xAA, 0x90, 0x3D, 0x74, 0x47,
    0xC3, 0x0E, 0x74, 0xBB, 0x90, 0xBC, 0x3F, 0x92, 0xD8, 0x7E, 0x11, 0x13, 0x9F, 0x23, 0x95, 0x5E,
    0xC3, 0x00, 0x09, 0x5B, 0x9F, 0x62, 0x66, 0xA1, 0xD8, 0x52, 0xF7, 0x67, 0x90, 0xCA, 0xD6, 0x4A,
))

#: v2 主密钥超过这个长度就用分段 RC4，否则用 Map
MAP_MAX_KEY_LEN = 300

_RC4_FIRST_SEGMENT = 0x80
_RC4_SEGMENT = 0x1400
_RC4_STREAM_CACHE = _RC4_SEGMENT + 512

#: 单次内部处理的最大块（避免为一个超大文件构建巨长的密钥流）
_MAX_CHUNK = 1 << 20


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def xor_bytes(a: bytes, b: bytes) -> bytes:
    """等长字节串整体异或（用大整数一次算完，比逐字节快一个量级）。"""
    n = len(a)
    if n != len(b):
        raise ValueError("xor_bytes: 两段长度必须相同")
    return (int.from_bytes(a, "little") ^ int.from_bytes(b, "little")).to_bytes(n, "little")


def _repeat_to(key: bytes, length: int, phase: int = 0) -> bytes:
    """把 ``key`` 从 ``phase`` 处旋转后循环铺满 ``length`` 字节。"""
    klen = len(key)
    if klen == 0:
        raise ValueError("空密钥")
    if phase:
        key = key[phase:] + key[:phase]
    reps = (length + klen - 1) // klen
    return (key * reps)[:length]


# ---------------------------------------------------------------------------
# QMC v1
# ---------------------------------------------------------------------------

def v1_key_index(pos: int) -> int:
    """第 ``pos`` 个字节使用的密钥下标（v1 的偏移语义）。"""
    if pos > BOUNDARY:
        pos %= BOUNDARY
    return pos % KEY_LEN


def _v1_segments(offset: int, length: int):
    """把 [offset, offset+length) 切成若干段，每段落在同一个"相位区间"内。"""
    pos = offset
    done = 0
    while done < length:
        take = min(_MAX_CHUNK, length - done)
        if pos <= BOUNDARY:
            take = min(take, BOUNDARY + 1 - pos)
        else:
            take = min(take, BOUNDARY - (pos % BOUNDARY))
        yield done, pos, take
        done += take
        pos += take


def v1_transform(key: bytes, data: bytes, offset: int = 0) -> bytes:
    """用任意 128 字节 ``key`` 对 ``data`` 做 v1 变换；``offset`` 是 data[0] 的绝对位置。"""
    if len(key) != KEY_LEN:
        raise ValueError(f"v1 密钥长度应为 {KEY_LEN}，实际 {len(key)}")
    out = bytearray(data)
    total = len(out)
    for done, pos, take in _v1_segments(offset, total):
        phase = v1_key_index(pos)
        stream = _repeat_to(key, take, phase)
        out[done:done + take] = xor_bytes(bytes(out[done:done + take]), stream)
    return bytes(out)


def v1_decrypt(data: bytes, offset: int = 0) -> bytes:
    """用固定静态密钥做 v1 解密。"""
    return v1_transform(V1_STATIC_KEY, data, offset)


# ---------------------------------------------------------------------------
# QMC v2：Map（短密钥）
# ---------------------------------------------------------------------------

def compress_key(long_key: bytes) -> bytes:
    """把主密钥压缩成 v1 用的 128 字节 Map 密钥。"""
    n = len(long_key)
    if n == 0:
        raise ValueError("Map 密钥为空")
    out = bytearray(KEY_LEN)
    for i in range(KEY_LEN):
        idx = (i * i + 71214) % n
        shift = (idx + 4) % 8
        value = long_key[idx]
        out[i] = ((value << shift) | (value >> shift)) & 0xFF
    return bytes(out)


class MapStream:
    """主密钥较短（≤300 字节）时的 Map 流密码。"""

    name = "Map"

    def __init__(self, master_key: bytes):
        self.map_key = compress_key(bytes(master_key))

    def process(self, data: bytes, offset: int = 0) -> bytes:
        return v1_transform(self.map_key, data, offset)

    # 解密与加密是同一个操作
    decrypt = process
    encrypt = process


# ---------------------------------------------------------------------------
# QMC v2：分段 RC4（长密钥）
# ---------------------------------------------------------------------------

def key_hash(key: bytes) -> float:
    """长密钥的 uint32 连乘散列（按 32 位回绕，溢出即停）。"""
    h = 1
    for value in key:
        if value == 0:
            continue
        nxt = (h * value) & 0xFFFFFFFF
        if nxt == 0 or nxt <= h:
            break
        h = nxt
    return float(h)


def segment_key(seg_id: int, seed: int, h: float) -> int:
    """某个分段使用的密钥偏移量。"""
    if seed == 0:
        return 0
    denom = ((seg_id + 1) * seed) & 0xFFFFFFFFFFFFFFFF
    return int(h / float(denom) * 100.0)


def _rc4_stream(key: bytes, size: int) -> bytes:
    """状态长度等于密钥长度的变体 RC4，产出 ``size`` 字节密钥流。"""
    n = len(key)
    state = [i & 0xFF for i in range(n)]
    j = 0
    for i in range(n):
        j = (j + state[i] + key[i % n]) % n
        state[i], state[j] = state[j], state[i]

    out = bytearray(size)
    i = 0
    j = 0
    for k in range(size):
        i = (i + 1) % n
        j = (j + state[i]) % n
        state[i], state[j] = state[j], state[i]
        out[k] = state[(state[i] + state[j]) % n]
    return bytes(out)


class Rc4Stream:
    """主密钥较长（>300 字节）时的分段 RC4 流密码。"""

    name = "RC4"

    def __init__(self, master_key: bytes):
        self.key = bytes(master_key)
        self.hash = key_hash(self.key)
        self._stream = _rc4_stream(self.key, _RC4_STREAM_CACHE)

    def _first_segment(self, buf: bytearray, start: int, length: int, offset: int) -> None:
        n = len(self.key)
        key = self.key
        for j in range(length):
            pos = offset + j
            idx = segment_key(pos, key[pos % n], self.hash) % n
            buf[start + j] ^= key[idx]

    def _segment(self, buf: bytearray, start: int, length: int, offset: int) -> None:
        n = len(self.key)
        seg_id = offset // _RC4_SEGMENT
        block_off = offset % _RC4_SEGMENT
        skip = segment_key(seg_id, self.key[seg_id % n], self.hash) & 0x1FF
        stream = self._stream[skip + block_off:skip + block_off + length]
        buf[start:start + length] = xor_bytes(bytes(buf[start:start + length]), stream)

    def process(self, data: bytes, offset: int = 0) -> bytes:
        buf = bytearray(data)
        total = len(buf)
        pos = offset
        start = 0

        if pos < _RC4_FIRST_SEGMENT:
            take = min(_RC4_FIRST_SEGMENT - pos, total)
            if take > 0:
                self._first_segment(buf, start, take, pos)
                start += take
                pos += take

        while start < total:
            block_off = pos % _RC4_SEGMENT
            take = min(_RC4_SEGMENT - block_off, total - start)
            self._segment(buf, start, take, pos)
            start += take
            pos += take
        return bytes(buf)

    decrypt = process
    encrypt = process


class StreamCipher(Protocol):
    name: str

    def decrypt(self, data: bytes, offset: int = 0) -> bytes: ...

    def encrypt(self, data: bytes, offset: int = 0) -> bytes: ...


def make_stream(master_key: bytes) -> MapStream | Rc4Stream:
    """按主密钥长度选择 Map 或 RC4（对应客户端的判定规则）。"""
    if not master_key:
        raise ValueError("主密钥为空")
    if len(master_key) <= MAP_MAX_KEY_LEN:
        return MapStream(master_key)
    return Rc4Stream(master_key)


# ---------------------------------------------------------------------------
# 网易云 NCM 的音频密钥流
# ---------------------------------------------------------------------------

def ncm_box(rc4_key: bytes) -> bytes:
    """由 RC4 密钥派生 256 字节盒表。

    等价于"标准 RC4 KSA + 一轮 PRGA 取样"，公开实现里写成
    ``box[i] = s[(s[i] + s[(i + s[i]) & 0xFF]) & 0xFF]``。
    """
    sbox = bytearray(range(256))
    j = 0
    klen = len(rc4_key)
    for i in range(256):
        j = (j + sbox[i] + rc4_key[i % klen]) & 0xFF
        sbox[i], sbox[j] = sbox[j], sbox[i]
    box = bytearray(256)
    for i in range(256):
        box[i] = sbox[(sbox[i] + sbox[(i + sbox[i]) & 0xFF]) & 0xFF]
    return bytes(box)


def ncm_process(data: bytes, box: bytes, offset: int = 0) -> bytes:
    """NCM 音频流异或：第 i 个字节用 ``box[(i + 1) & 0xFF]``（跳过 box[0]）。

    ``offset`` 是 data[0] 在整条音频流里的绝对位置，便于分块处理大文件。
    """
    if len(box) != 256:
        raise ValueError("NCM 盒表必须是 256 字节")
    total = len(data)
    if total == 0:
        return b""
    start = (offset + 1) % 256
    rotated = box[start:] + box[:start]
    reps = (total + 255) // 256
    return xor_bytes(data, (rotated * reps)[:total])
