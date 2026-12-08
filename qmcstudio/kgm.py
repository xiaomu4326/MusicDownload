"""酷狗音乐加密格式：``.kgm`` / ``.kgma`` / ``.vpr``（KGM v2）与 ``.kgg``（v5）。

KGM v2 的结构（全部小端）::

    [0:16]   魔数（.kgm/.kgma 与 .vpr 各一套）
    [16:20]  header_len —— 音频数据从这一偏移开始
    [28:44]  16 字节文件密钥
    [header_len:] 加密音频

逐字节变换（``pos`` 从音频起点算起）::

    med8 = T(audio[pos] ^ key[pos % 17])
    msk8 = T(tableV2[pos % 272] ^ maskV1(pos >> 4))
    out  = med8 ^ msk8                      # .vpr 再加 ^ VprMaskDiff[pos % 17]
    T(x) = x ^ ((x & 0x0F) << 4)
    maskV1(o): while o >= 0x11: v ^= table1[o % 272]; o >>= 4
                                v ^= table2[o % 272]; o >>= 4

因为 ``T`` 是 GF(2) 上的线性映射，``T(a ^ b) = T(a) ^ T(b)``，所以整条密钥流可以
拆成三段分别批量生成（周期 17、周期 272、每 16 字节常量），用 ``bytes.translate``
和跨步赋值在 C 层完成，比逐字节 Python 循环快两个数量级。

``.kgg`` 是另一套：文件里只有"音频哈希"，真正的密钥要从酷狗客户端的密钥库
（``ShareFileItems`` 表）里按哈希查出来；查到之后音频本身用的是 QMC2 密码，
所以直接复用 :mod:`qmcstudio.cipher` 里的实现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import cipher
from .ekey import EKeyError, derive_master_key
from .sniff import sniff

#: .kgm / .kgma 的魔数（16 字节）
KGM_MAGIC = bytes((0x7C, 0xD5, 0x32, 0xEB, 0x86, 0x02, 0x7F, 0x4B,
                   0xA8, 0xAF, 0xA6, 0x8E, 0x0F, 0xFF, 0x99, 0x14))
#: .vpr 的魔数
VPR_MAGIC = bytes((0x05, 0x28, 0xBC, 0x96, 0xE9, 0xE4, 0x5A, 0x43,
                   0x91, 0xAA, 0xBD, 0xD0, 0x7A, 0xF5, 0x36, 0x31))

TABLE_SIZE = 272          # 17 行 × 16 列
MASK_V1_MIN = 0x11        # maskV1 的循环下界
KEY_LEN = 17              # 16 字节密钥 + 1 字节补零
KGG_MODE = 5              # 只支持 v5
KGG_HASH_OFFSET = 68      # 音频哈希长度字段的位置

#: 造样本时使用的假哈希（与 ``build_kgg`` 配套）
KGG_SAMPLE_HASH_ID = "0123456789ABCDEF0123456789ABCDEF"

#: 这些扩展名走酷狗流程（.kgg 没有固定魔数，只能靠扩展名判断）
KGM_EXTENSIONS = frozenset({"kgm", "kgma"})
VPR_EXTENSIONS = frozenset({"vpr"})
KGG_EXTENSIONS = frozenset({"kgg"})
ALL_EXTENSIONS = KGM_EXTENSIONS | VPR_EXTENSIONS | KGG_EXTENSIONS


class KgmError(ValueError):
    """酷狗格式解析或解密失败。"""


class KggKeyError(KgmError):
    """``.kgg`` 找不到对应密钥。"""


# 以下四张表由 C++ 源码 KGM.h 程序化导出，并与一份独立 Python 实现逐字节核对过
TABLE1 = bytes((
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x01, 0x21, 0x01, 0x61, 0x01, 0x21, 0x01, 0xE1, 0x01, 0x21, 0x01, 0x61, 0x01, 0x21, 0x01,
    0xD2, 0x23, 0x02, 0x02, 0x42, 0x42, 0x02, 0x02, 0xC2, 0xC2, 0x02, 0x02, 0x42, 0x42, 0x02, 0x02,
    0xD3, 0xD3, 0x02, 0x03, 0x63, 0x43, 0x63, 0x03, 0xE3, 0xC3, 0xE3, 0x03, 0x63, 0x43, 0x63, 0x03,
    0x94, 0xB4, 0x94, 0x65, 0x04, 0x04, 0x04, 0x04, 0x84, 0x84, 0x84, 0x84, 0x04, 0x04, 0x04, 0x04,
    0x95, 0x95, 0x95, 0x95, 0x04, 0x05, 0x25, 0x05, 0xE5, 0x85, 0xA5, 0x85, 0xE5, 0x05, 0x25, 0x05,
    0xD6, 0xB6, 0x96, 0xB6, 0xD6, 0x27, 0x06, 0x06, 0xC6, 0xC6, 0x86, 0x86, 0xC6, 0xC6, 0x06, 0x06,
    0xD7, 0xD7, 0x97, 0x97, 0xD7, 0xD7, 0x06, 0x07, 0xE7, 0xC7, 0xE7, 0x87, 0xE7, 0xC7, 0xE7, 0x07,
    0x18, 0x38, 0x18, 0x78, 0x18, 0x38, 0x18, 0xE9, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,
    0x19, 0x19, 0x19, 0x19, 0x19, 0x19, 0x19, 0x19, 0x08, 0x09, 0x29, 0x09, 0x69, 0x09, 0x29, 0x09,
    0xDA, 0x3A, 0x1A, 0x3A, 0x5A, 0x3A, 0x1A, 0x3A, 0xDA, 0x2B, 0x0A, 0x0A, 0x4A, 0x4A, 0x0A, 0x0A,
    0xDB, 0xDB, 0x1B, 0x1B, 0x5B, 0x5B, 0x1B, 0x1B, 0xDB, 0xDB, 0x0A, 0x0B, 0x6B, 0x4B, 0x6B, 0x0B,
    0x9C, 0xBC, 0x9C, 0x7C, 0x1C, 0x3C, 0x1C, 0x7C, 0x9C, 0xBC, 0x9C, 0x6D, 0x0C, 0x0C, 0x0C, 0x0C,
    0x9D, 0x9D, 0x9D, 0x9D, 0x1D, 0x1D, 0x1D, 0x1D, 0x9D, 0x9D, 0x9D, 0x9D, 0x0C, 0x0D, 0x2D, 0x0D,
    0xDE, 0xBE, 0x9E, 0xBE, 0xDE, 0x3E, 0x1E, 0x3E, 0xDE, 0xBE, 0x9E, 0xBE, 0xDE, 0x2F, 0x0E, 0x0E,
    0xDF, 0xDF, 0x9F, 0x9F, 0xDF, 0xDF, 0x1F, 0x1F, 0xDF, 0xDF, 0x9F, 0x9F, 0xDF, 0xDF, 0x0E, 0x0F,
    0x00, 0x20, 0x00, 0x60, 0x00, 0x20, 0x00, 0xE0, 0x00, 0x20, 0x00, 0x60, 0x00, 0x20, 0x00, 0xF1,
))

TABLE2 = bytes((
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x01, 0x23, 0x01, 0x67, 0x01, 0x23, 0x01, 0xEF, 0x01, 0x23, 0x01, 0x67, 0x01, 0x23, 0x01,
    0xDF, 0x21, 0x02, 0x02, 0x46, 0x46, 0x02, 0x02, 0xCE, 0xCE, 0x02, 0x02, 0x46, 0x46, 0x02, 0x02,
    0xDE, 0xDE, 0x02, 0x03, 0x65, 0x47, 0x65, 0x03, 0xED, 0xCF, 0xED, 0x03, 0x65, 0x47, 0x65, 0x03,
    0x9D, 0xBF, 0x9D, 0x63, 0x04, 0x04, 0x04, 0x04, 0x8C, 0x8C, 0x8C, 0x8C, 0x04, 0x04, 0x04, 0x04,
    0x9C, 0x9C, 0x9C, 0x9C, 0x04, 0x05, 0x27, 0x05, 0xEB, 0x8D, 0xAF, 0x8D, 0xEB, 0x05, 0x27, 0x05,
    0xDB, 0xBD, 0x9F, 0xBD, 0xDB, 0x25, 0x06, 0x06, 0xCA, 0xCA, 0x8E, 0x8E, 0xCA, 0xCA, 0x06, 0x06,
    0xDA, 0xDA, 0x9E, 0x9E, 0xDA, 0xDA, 0x06, 0x07, 0xE9, 0xCB, 0xE9, 0x8F, 0xE9, 0xCB, 0xE9, 0x07,
    0x19, 0x3B, 0x19, 0x7F, 0x19, 0x3B, 0x19, 0xE7, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,
    0x18, 0x18, 0x18, 0x18, 0x18, 0x18, 0x18, 0x18, 0x08, 0x09, 0x2B, 0x09, 0x6F, 0x09, 0x2B, 0x09,
    0xD7, 0x39, 0x1B, 0x39, 0x5F, 0x39, 0x1B, 0x39, 0xD7, 0x29, 0x0A, 0x0A, 0x4E, 0x4E, 0x0A, 0x0A,
    0xD6, 0xD6, 0x1A, 0x1A, 0x5E, 0x5E, 0x1A, 0x1A, 0xD6, 0xD6, 0x0A, 0x0B, 0x6D, 0x4F, 0x6D, 0x0B,
    0x95, 0xB7, 0x95, 0x7B, 0x1D, 0x3F, 0x1D, 0x7B, 0x95, 0xB7, 0x95, 0x6B, 0x0C, 0x0C, 0x0C, 0x0C,
    0x94, 0x94, 0x94, 0x94, 0x1C, 0x1C, 0x1C, 0x1C, 0x94, 0x94, 0x94, 0x94, 0x0C, 0x0D, 0x2F, 0x0D,
    0xD3, 0xB5, 0x97, 0xB5, 0xD3, 0x3D, 0x1F, 0x3D, 0xD3, 0xB5, 0x97, 0xB5, 0xD3, 0x2D, 0x0E, 0x0E,
    0xD2, 0xD2, 0x96, 0x96, 0xD2, 0xD2, 0x1E, 0x1E, 0xD2, 0xD2, 0x96, 0x96, 0xD2, 0xD2, 0x0E, 0x0F,
    0x00, 0x22, 0x00, 0x66, 0x00, 0x22, 0x00, 0xEE, 0x00, 0x22, 0x00, 0x66, 0x00, 0x22, 0x00, 0xFE,
))

MASK_V2_PREDEF = bytes((
    0xB8, 0xD5, 0x3D, 0xB2, 0xE9, 0xAF, 0x78, 0x8C, 0x83, 0x33, 0x71, 0x51, 0x76, 0xA0, 0xCD, 0x37,
    0x2F, 0x3E, 0x35, 0x8D, 0xA9, 0xBE, 0x98, 0xB7, 0xE7, 0x8C, 0x22, 0xCE, 0x5A, 0x61, 0xDF, 0x68,
    0x69, 0x89, 0xFE, 0xA5, 0xB6, 0xDE, 0xA9, 0x77, 0xFC, 0xC8, 0xBD, 0xBD, 0xE5, 0x6D, 0x3E, 0x5A,
    0x36, 0xEF, 0x69, 0x4E, 0xBE, 0xE1, 0xE9, 0x66, 0x1C, 0xF3, 0xD9, 0x02, 0xB6, 0xF2, 0x12, 0x9B,
    0x44, 0xD0, 0x6F, 0xB9, 0x35, 0x89, 0xB6, 0x46, 0x6D, 0x73, 0x82, 0x06, 0x69, 0xC1, 0xED, 0xD7,
    0x85, 0xC2, 0x30, 0xDF, 0xA2, 0x62, 0xBE, 0x79, 0x2D, 0x62, 0x62, 0x3D, 0x0D, 0x7E, 0xBE, 0x48,
    0x89, 0x23, 0x02, 0xA0, 0xE4, 0xD5, 0x75, 0x51, 0x32, 0x02, 0x53, 0xFD, 0x16, 0x3A, 0x21, 0x3B,
    0x16, 0x0F, 0xC3, 0xB2, 0xBB, 0xB3, 0xE2, 0xBA, 0x3A, 0x3D, 0x13, 0xEC, 0xF6, 0x01, 0x45, 0x84,
    0xA5, 0x70, 0x0F, 0x93, 0x49, 0x0C, 0x64, 0xCD, 0x31, 0xD5, 0xCC, 0x4C, 0x07, 0x01, 0x9E, 0x00,
    0x1A, 0x23, 0x90, 0xBF, 0x88, 0x1E, 0x3B, 0xAB, 0xA6, 0x3E, 0xC4, 0x73, 0x47, 0x10, 0x7E, 0x3B,
    0x5E, 0xBC, 0xE3, 0x00, 0x84, 0xFF, 0x09, 0xD4, 0xE0, 0x89, 0x0F, 0x5B, 0x58, 0x70, 0x4F, 0xFB,
    0x65, 0xD8, 0x5C, 0x53, 0x1B, 0xD3, 0xC8, 0xC6, 0xBF, 0xEF, 0x98, 0xB0, 0x50, 0x4F, 0x0F, 0xEA,
    0xE5, 0x83, 0x58, 0x8C, 0x28, 0x2C, 0x84, 0x67, 0xCD, 0xD0, 0x9E, 0x47, 0xDB, 0x27, 0x50, 0xCA,
    0xF4, 0x63, 0x63, 0xE8, 0x97, 0x7F, 0x1B, 0x4B, 0x0C, 0xC2, 0xC1, 0x21, 0x4C, 0xCC, 0x58, 0xF5,
    0x94, 0x52, 0xA3, 0xF3, 0xD3, 0xE0, 0x68, 0xF4, 0x00, 0x23, 0xF3, 0x5E, 0x0A, 0x7B, 0x93, 0xDD,
    0xAB, 0x12, 0xB2, 0x13, 0xE8, 0x84, 0xD7, 0xA7, 0x9F, 0x0F, 0x32, 0x4C, 0x55, 0x1D, 0x04, 0x36,
    0x52, 0xDC, 0x03, 0xF3, 0xF9, 0x4E, 0x42, 0xE9, 0x3D, 0x61, 0xEF, 0x7C, 0xB6, 0xB3, 0x93, 0x50,
))

VPR_MASK_DIFF = bytes((
    0x25, 0xDF, 0xE8, 0xA6, 0x75, 0x1E, 0x75, 0x0E, 0x2F, 0x80, 0xF3, 0x2D, 0xB8, 0xB6, 0xE3, 0x11, 0x00,
))


# ---------------------------------------------------------------------------
# 变换核心
# ---------------------------------------------------------------------------

def _t(value: int) -> int:
    """``T(x) = x ^ ((x & 0x0F) << 4)``（GF(2) 上的线性映射）。"""
    return value ^ ((value & 0x0F) << 4)


#: 解密时对密文做的第一层映射，用 bytes.translate 在 C 层跑
T_TABLE = bytes(_t(x) for x in range(256))
_TABLE1_T = bytes(_t(v) for v in TABLE1)
_TABLE2_T = bytes(_t(v) for v in TABLE2)
_MASKV2_T = bytes(_t(v) for v in MASK_V2_PREDEF)
_VPR_T = bytes(VPR_MASK_DIFF)


def mask_v1(offset: int) -> int:
    """``maskV1``：把偏移按 4 位一段折上去查两张表。"""
    value = 0
    while offset >= MASK_V1_MIN:
        value ^= TABLE1[offset % TABLE_SIZE]
        offset >>= 4
        value ^= TABLE2[offset % TABLE_SIZE]
        offset >>= 4
    return value


def mask_v2(offset: int) -> int:
    """``maskV2``：预置表叠一层 ``maskV1(offset >> 4)``。"""
    return MASK_V2_PREDEF[offset % TABLE_SIZE] ^ mask_v1(offset >> 4)


def file_key(key16: bytes) -> bytes:
    """把文件头里的 16 字节密钥补成 17 字节（末尾补 0）。"""
    if len(key16) != 16:
        raise KgmError(f"文件密钥长度应为 16，实际 {len(key16)}")
    return bytes(key16) + b"\x00"


def _xor_into(buf: bytearray, stream: bytes) -> None:
    """``buf ^= stream``（等长，用大整数一次算完）。"""
    length = len(buf)
    value = (int.from_bytes(bytes(buf), "little")
             ^ int.from_bytes(stream, "little")).to_bytes(length, "little")
    buf[:] = value


def _repeat(key: bytes, length: int, phase: int) -> bytes:
    """把 ``key`` 从 ``phase`` 处旋转后循环铺满 ``length`` 字节。"""
    size = len(key)
    if phase:
        key = key[phase:] + key[:phase]
    return (key * ((length + size - 1) // size))[:length]


def _maskv1_t(o: int) -> int:
    """``T(maskV1(o))``，表已经预先过了 ``T``，省一步。"""
    value = 0
    while o >= MASK_V1_MIN:
        value ^= _TABLE1_T[o % TABLE_SIZE]
        o >>= 4
        value ^= _TABLE2_T[o % TABLE_SIZE]
        o >>= 4
    return value


# maskV1 的递推式：maskV1(o) = T1[o % 272] ^ T2[(o >> 4) % 272] ^ maskV1(o >> 8)
# 前两项对 o 的周期是 16 × 272 = 4352，第三项在以 256 为长度的一段里是常量，
# 于是可以"每 4096 字节只算一次常量 + 从预生成表里切片"，避免逐元素跑 Python。
_BASE_PERIOD = 4352
_TBASE = bytes(_TABLE1_T[j % TABLE_SIZE] ^ _TABLE2_T[(j >> 4) % TABLE_SIZE]
               for j in range(_BASE_PERIOD))


def _maskv1_t_run(o_start: int, count: int) -> bytes:
    """批量生成 ``T(maskV1(o))``：``o`` 从 ``o_start`` 起连续 ``count`` 个。"""
    if count <= 0:
        return b""
    out = bytearray(count)
    o = o_start
    index = 0
    while index < count:
        run = min(256 - (o & 0xFF), count - index)
        start = o % _BASE_PERIOD
        seg = _TBASE[start:start + run]
        if len(seg) < run:                      # 绕回表头
            seg = seg + _TBASE[:run - len(seg)]
        const = _maskv1_t(o >> 8)
        if const:
            seg = cipher.xor_bytes(seg, bytes((const,)) * run)
        out[index:index + run] = seg
        index += run
        o += run
    return bytes(out)


def keystream(pos: int, length: int, key17: bytes, *, vpr: bool = False) -> bytes:
    """生成从绝对偏移 ``pos`` 起、长度 ``length`` 的完整密钥流。

    三段叠加：``T(key[pos % 17])``、``T(tableV2[pos % 272])``、
    ``T(maskV1(pos >> 4))``（每 16 字节才变一次）。
    """
    if length <= 0:
        return b""
    if len(key17) != KEY_LEN:
        raise KgmError(f"密钥流需要 {KEY_LEN} 字节密钥")

    key_t = bytes(_t(b) for b in key17)
    stream = bytearray(_repeat(key_t, length, pos % KEY_LEN))
    _xor_into(stream, _repeat(_MASKV2_T, length, pos % TABLE_SIZE))

    # T(maskV1(pos >> 4))：每 16 个字节一个常量
    inside = pos & 15                       # 当前落在组内的第几个字节
    groups = (inside + length + 15) // 16
    deep = _maskv1_t_run(pos >> 4, groups)
    block = bytearray(groups * 16)
    for offset in range(16):
        block[offset::16] = deep            # 跨步赋值，C 层完成
    _xor_into(stream, bytes(block[inside:inside + length]))

    if vpr:
        _xor_into(stream, _repeat(_VPR_T, length, pos % KEY_LEN))
    return bytes(stream)


def _stream(pos: int, length: int, key17: bytes, *, vpr: bool) -> bytes:
    """密钥流本身（不含 ``T`` 那一层）。"""
    return keystream(pos, length, key17, vpr=vpr)


def decrypt(data: bytes, key17: bytes, offset: int = 0, *, vpr: bool = False) -> bytes:
    """解密：``明文 = T(密文) ^ 密钥流``。"""
    if not data:
        return b""
    return cipher.xor_bytes(data.translate(T_TABLE),
                            _stream(offset, len(data), key17, vpr=vpr))


def encrypt(data: bytes, key17: bytes, offset: int = 0, *, vpr: bool = False) -> bytes:
    """加密（造样本/自检用）：``密文 = T(明文 ^ 密钥流)``。

    注意 ``T`` 只作用在**一侧**，所以这不是"XOR 自反"的写法——
    ``decrypt(encrypt(x)) == x`` 成立，但 ``decrypt(decrypt(x)) != x``。
    """
    if not data:
        return b""
    return cipher.xor_bytes(data, _stream(offset, len(data), key17, vpr=vpr)) \
        .translate(T_TABLE)


#: 主流程用的就是解密方向；保留 ``transform`` 这个名字做别名
transform = decrypt


# ---------------------------------------------------------------------------
# 容器头
# ---------------------------------------------------------------------------

@dataclass
class KgHeader:
    """解析出来的酷狗文件头。"""

    kind: str                     # 'kgm' | 'vpr' | 'kgg'
    header_len: int
    key: bytes = b""              # KGM/VPR：17 字节密钥流种子
    audio_hash: str = ""          # KGG：用来查密钥的哈希
    mode: int = 0                 # KGG：版本号（必须为 5）
    extra: dict = field(default_factory=dict)

    def describe(self) -> str:
        bits = [f"{self.kind}，头部 {self.header_len} 字节"]
        if self.kind == "kgg":
            bits.append(f"版本 {self.mode}，密钥哈希 {self.audio_hash[:16] or '(无)'}")
        else:
            bits.append("密钥来自文件头")
        return "，".join(bits)


def detect_kind(head: bytes, suffix: str = "") -> str:
    """判断是哪种酷狗容器；认不出返回空串。"""
    suffix = suffix.lstrip(".").lower()
    if head[:16] == KGM_MAGIC:
        return "kgm"
    if head[:16] == VPR_MAGIC:
        return "vpr"
    if suffix == "kgg":
        return "kgg"
    return ""


def _u32le(data: bytes, pos: int) -> int:
    if pos + 4 > len(data):
        raise KgmError("头部被截断")
    return int.from_bytes(data[pos:pos + 4], "little")


def read_header(data: bytes, kind: str, *, total_size: int | None = None) -> KgHeader:
    """从文件头部字节解析出 :class:`KgHeader`。"""
    size = total_size if total_size is not None else len(data)
    if len(data) < 0x30:
        raise KgmError("文件太小，不像酷狗加密文件")

    if kind in ("kgm", "vpr"):
        header_len = _u32le(data, 16)
        if header_len < 0x30 or header_len > size:
            raise KgmError(f"头部长度不合理：{header_len}")
        return KgHeader(kind, header_len, key=file_key(data[28:44]))

    if kind == "kgg":
        header_len = _u32le(data, 16)
        mode = _u32le(data, 20)
        if mode != KGG_MODE:
            raise KgmError(f"不支持的 kgg 版本：{mode}（只支持 {KGG_MODE}）")
        if header_len < 0x50 or header_len > size:
            raise KgmError(f"头部长度不合理：{header_len}")
        if len(data) < KGG_HASH_OFFSET + 4:
            raise KgmError("kgg 头部被截断（读不到哈希长度）")
        hash_len = _u32le(data, KGG_HASH_OFFSET)
        if hash_len <= 0 or hash_len > 512 or KGG_HASH_OFFSET + 4 + hash_len > len(data):
            raise KgmError(f"kgg 密钥哈希长度不合理：{hash_len}")
        raw = data[KGG_HASH_OFFSET + 4:KGG_HASH_OFFSET + 4 + hash_len]
        return KgHeader(kind, header_len, audio_hash=raw.decode("utf-8", "replace"), mode=mode)

    raise KgmError(f"未知的酷狗容器类型：{kind}")


# ---------------------------------------------------------------------------
# KGG 密钥库
# ---------------------------------------------------------------------------

class KgKeyMap:
    """``ShareFileItems(EncryptionKeyId, EncryptionKey)`` 的封装。

    支持两种来源：**明文** SQLite 密钥库（就是酷狗客户端的 ``kgg.key``），
    或者一个 ``哈希<TAB>EKey`` 的纯文本映射表。
    """

    def __init__(self, mapping: dict[str, str] | None = None, source: str = ""):
        self._map = mapping or {}
        self.source = source

    def __len__(self) -> int:
        return len(self._map)

    def __bool__(self) -> bool:
        return bool(self._map)

    @classmethod
    def from_file(cls, path: str | Path) -> "KgKeyMap":
        p = Path(path)
        if not p.exists():
            raise KggKeyError(f"密钥库不存在：{p}")
        with p.open("rb") as fh:
            head = fh.read(16)
        if head.startswith(b"SQLite format 3\x00"):
            return cls(cls._load_sqlite(p), str(p))
        return cls(cls._load_text(p), str(p))

    @staticmethod
    def _load_sqlite(path: Path) -> dict[str, str]:
        import sqlite3

        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise KggKeyError(f"打不开密钥库 {path}：{exc}") from exc
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "ShareFileItems" not in tables:
                raise KggKeyError(
                    "密钥库里没有 ShareFileItems 表，不像酷狗的 kgg.key"
                )
            rows = conn.execute(
                "SELECT EncryptionKeyId, EncryptionKey FROM ShareFileItems "
                "WHERE EncryptionKeyId IS NOT NULL AND EncryptionKeyId != '' "
                "AND EncryptionKey IS NOT NULL AND EncryptionKey != ''"
            ).fetchall()
            return {str(k): str(v) for k, v in rows}
        finally:
            conn.close()

    @staticmethod
    def _load_text(path: Path) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                mapping[parts[0]] = parts[1].strip()
        return mapping

    def lookup(self, key_id: str) -> str | None:
        if not key_id:
            return None
        hit = self._map.get(key_id)
        if hit:
            return hit
        # 有的库里哈希带引号 / 大小写不一致
        lowered = key_id.lower()
        for key, value in self._map.items():
            if key.lower() == lowered:
                return value
        return None


# ---------------------------------------------------------------------------
# 流式解密
# ---------------------------------------------------------------------------

@dataclass
class KgResult:
    ext: str
    kind: str
    notes: list[str] = field(default_factory=list)


def decrypt_file(src: str | Path, dst: str | Path, *, keymap: KgKeyMap | None = None,
                 chunk_size: int = 1 << 20, progress=None, cancelled=None) -> KgResult:
    """解密一个酷狗文件到 ``dst``，返回真实音频格式与过程说明。"""
    source = Path(src)
    target = Path(dst)
    target.parent.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []

    with source.open("rb") as fh:
        head = fh.read(0x200)
    kind = detect_kind(head, source.suffix)
    if not kind:
        raise KgmError("不是已知的酷狗加密文件（魔数不匹配）")
    header = read_header(head, kind, total_size=source.stat().st_size)
    notes.append(header.describe())

    if kind == "kgg":
        if keymap is None or not len(keymap):
            raise KggKeyError(
                "`.kgg` 的密钥不在文件里：需要用酷狗客户端的密钥库"
                "（kgg.key / ShareFileItems 表）配合解密"
            )
        ekey = keymap.lookup(header.audio_hash)
        if not ekey:
            raise KggKeyError(
                f"密钥库里找不到哈希 {header.audio_hash[:16]}… 对应的密钥"
                "（可能密钥已过期，或文件不是这台设备下载的）"
            )
        try:
            master = derive_master_key(ekey)
        except EKeyError as exc:
            raise KggKeyError(f"密钥解不开：{exc}") from exc
        stream_cipher = cipher.make_stream(master)
        notes.append(f"密钥库命中（{len(keymap)} 条），主密钥 {len(master)} 字节，"
                     f"使用 {stream_cipher.name} 密码")

    total_audio = source.stat().st_size - header.header_len
    done = 0
    with source.open("rb") as fin, target.open("wb") as fout:
        fin.seek(header.header_len)
        while True:
            if cancelled and cancelled():
                fout.close()
                target.unlink(missing_ok=True)
                raise KgmError("已取消")
            chunk = fin.read(chunk_size)
            if not chunk:
                break
            if kind == "vpr":
                plain = transform(chunk, header.key, done, vpr=True)
            elif kind == "kgm":
                plain = transform(chunk, header.key, done)
            else:
                plain = stream_cipher.decrypt(chunk, done)
            fout.write(plain)
            done += len(chunk)
            if progress:
                progress(done, total_audio)
    if progress:
        progress(total_audio, total_audio)

    with target.open("rb") as fh:
        ext = sniff(fh.read(1 << 16))
    if not ext or ext == "bin":
        ext = "mp3"
        notes.append("解出来没能识别出音频格式，按 mp3 处理（请试听确认）")
    return KgResult(ext, kind, notes)


# ---------------------------------------------------------------------------
# 造样本（自检用）
# ---------------------------------------------------------------------------

def build_container(plain: bytes, key16: bytes, *, kind: str = "kgm",
                    header_len: int = 0x400) -> bytes:
    """把普通音频包成酷狗容器（仅供测试/自检）。"""
    head = bytearray(header_len)
    if kind == "vpr":
        head[0:16] = VPR_MAGIC
    else:
        head[0:16] = KGM_MAGIC
    head[16:20] = header_len.to_bytes(4, "little")
    head[28:44] = key16
    if kind == "kgm":
        body = encrypt(plain, file_key(key16), 0)
    elif kind == "vpr":
        body = encrypt(plain, file_key(key16), 0, vpr=True)
    else:
        raise KgmError("build_container 只支持 kgm / vpr")
    return bytes(head) + body


def build_kgg(plain: bytes, ekey: str, *, header_len: int = 0x200) -> bytes:
    """造一个 ``.kgg`` 样本：头部带哈希，音频用 QMC2 加密（需配合密钥库）。"""
    master = derive_master_key(ekey)
    body = cipher.make_stream(master).encrypt(plain, 0)
    hash_id = KGG_SAMPLE_HASH_ID
    head = bytearray(header_len)
    head[0:16] = bytes(range(16))
    head[16:20] = header_len.to_bytes(4, "little")
    head[20:24] = KGG_MODE.to_bytes(4, "little")
    raw = hash_id.encode("utf-8")
    head[KGG_HASH_OFFSET:KGG_HASH_OFFSET + 4] = len(raw).to_bytes(4, "little")
    head[KGG_HASH_OFFSET + 4:KGG_HASH_OFFSET + 4 + len(raw)] = raw
    return bytes(head) + body


def make_key_db(path: str | Path, entries: dict[str, str]) -> Path:
    """生成一个明文 ``ShareFileItems`` 密钥库（测试/自检用）。"""
    import sqlite3

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    conn = sqlite3.connect(target)
    try:
        conn.execute(
            "CREATE TABLE ShareFileItems (EncryptionKeyId TEXT, EncryptionKey TEXT)"
        )
        conn.executemany("INSERT INTO ShareFileItems VALUES (?, ?)",
                         list(entries.items()))
        conn.commit()
    finally:
        conn.close()
    return target
