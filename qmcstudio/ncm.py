"""网易云音乐 ``.ncm`` 解密。

文件结构（全部小端）::

    [8]  魔数 "CTENFDAM"
    [2]  空
    [4]  key_len          → key 区，逐字节 ^0x64，AES-128-ECB(core_key) 解密、
                           去 PKCS#7、去掉开头 17 字节 "neteasecloudmusic" 得到 RC4 密钥
    [4]  meta_len         → meta 区，逐字节 ^0x63；去掉 "163 key(Don't modify):" 前缀后
                           base64 → AES-128-ECB(meta_key) → 去填充 → 去掉 "music:" → JSON
    [5]  空（4 字节 crc + 1 字节空位）
    [4]  image_space      → 封面区的总长度（含尾部对齐填充）
    [4]  image_size       → 真实封面字节数
    [n]  封面图（jpeg/png）
    [..] 对齐填充到 image_space
    [..] 音频数据，用上面派生出的 256 字节盒表循环异或

``encrypt_ncm()`` 是同一套结构的反方向实现，只用于造测试样本和自检。
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

from .aes import aes_ecb_decrypt, aes_ecb_encrypt, pkcs7_pad, pkcs7_unpad
from .cipher import ncm_box, ncm_process
from .sniff import sniff

MAGIC = b"CTENFDAM"
CORE_KEY = b"hzHRAmso5kInbaxW"        # 解密 key 区
META_KEY = b"#14ljk_!\\]&0U<'("       # 解密 meta 区
META_PREFIX = b"163 key(Don't modify):"
KEY_PREFIX = b"neteasecloudmusic"


class NcmError(ValueError):
    """NCM 结构异常或数据损坏。"""


@dataclass
class NcmResult:
    """解密结果。"""

    audio: bytes
    ext: str
    meta: dict = field(default_factory=dict)
    cover: bytes | None = None

    @property
    def title(self) -> str:
        return str(self.meta.get("musicName") or "")

    @property
    def artist(self) -> str:
        artists = self.meta.get("artist") or []
        names = []
        for item in artists:
            if isinstance(item, (list, tuple)) and item:
                names.append(str(item[0]))
            elif isinstance(item, str):
                names.append(item)
        return "/".join(n for n in names if n)

    @property
    def album(self) -> str:
        return str(self.meta.get("album") or "")


def is_ncm(head: bytes) -> bool:
    return head[:8] == MAGIC


def _u32le(data: bytes, pos: int) -> int:
    if pos + 4 > len(data):
        raise NcmError("NCM 结构被截断（读长度字段时越界）")
    return int.from_bytes(data[pos:pos + 4], "little")


def _decode_key(data: bytes, pos: int) -> tuple[bytes, int]:
    length = _u32le(data, pos)
    pos += 4
    if length <= 0 or pos + length > len(data) or length > 0x10000:
        raise NcmError(f"key 区长度异常: {length}")
    blob = bytes(b ^ 0x64 for b in data[pos:pos + length])
    pos += length
    try:
        plain = pkcs7_unpad(aes_ecb_decrypt(CORE_KEY, blob))
    except ValueError as exc:
        raise NcmError(f"key 区 AES 解密失败: {exc}") from exc
    if not plain.startswith(KEY_PREFIX):
        raise NcmError("key 区缺少 neteasecloudmusic 前缀（密钥不匹配）")
    return plain[len(KEY_PREFIX):], pos


def _decode_meta(data: bytes, pos: int) -> tuple[dict, int]:
    length = _u32le(data, pos)
    pos += 4
    if length <= 0:
        return {}, pos
    if pos + length > len(data):
        raise NcmError("meta 区越界")
    blob = bytes(b ^ 0x63 for b in data[pos:pos + length])
    pos += length
    if not blob.startswith(META_PREFIX):
        return {}, pos
    body = blob[len(META_PREFIX):]
    try:
        raw = pkcs7_unpad(aes_ecb_decrypt(META_KEY, base64.b64decode(body)))
        text = raw[6:] if raw.startswith(b"music:") else raw
        meta = json.loads(text.decode("utf-8", "replace"))
    except (ValueError, json.JSONDecodeError):
        return {}, pos
    return meta if isinstance(meta, dict) else {}, pos


def _skip_cover(data: bytes, pos: int) -> tuple[bytes | None, int]:
    image_space = _u32le(data, pos)
    image_size = _u32le(data, pos + 4)
    pos += 8
    if image_size < 0 or image_space < image_size:
        raise NcmError(f"封面长度异常: space={image_space} size={image_size}")
    if pos + image_size > len(data):
        raise NcmError("封面数据被截断")
    cover = data[pos:pos + image_size] or None
    pos += image_size
    pad = image_space - image_size
    if pos + pad > len(data):
        raise NcmError("封面填充区被截断")
    return cover, pos + pad


def decrypt_ncm(data: bytes) -> NcmResult:
    """解密整份 NCM 数据。"""
    if not is_ncm(data):
        raise NcmError("不是 NCM 文件（魔数不对）")
    if len(data) < 32:
        raise NcmError("NCM 文件过短")

    rc4_key, pos = _decode_key(data, 10)
    meta, pos = _decode_meta(data, pos)
    pos += 5  # crc32 + 1 字节空位
    cover, pos = _skip_cover(data, pos)

    audio = ncm_process(data[pos:], ncm_box(rc4_key))
    if not audio:
        raise NcmError("NCM 里没有音频数据")
    ext = sniff(audio[:65536]) or str(meta.get("format") or "mp3").lower()
    if ext == "bin":
        ext = "mp3"
    return NcmResult(audio, ext, meta, cover)


def read_ncm_header(fh) -> tuple[bytes, dict, bytes | None, int]:
    """只读头部（密钥/元数据/封面），返回 ``(rc4_key, meta, cover, 音频起始偏移)``。

    这样几 GB 的 NCM 也能流式解密，不用整份读进内存。
    """
    magic = fh.read(8)
    if magic != MAGIC:
        raise NcmError("不是 NCM 文件（魔数不对）")
    fh.seek(10)

    key_len = _u32le(fh.read(4), 0)
    if key_len <= 0 or key_len > 0x10000:
        raise NcmError(f"key 区长度异常: {key_len}")
    blob = bytes(b ^ 0x64 for b in fh.read(key_len))
    try:
        plain = pkcs7_unpad(aes_ecb_decrypt(CORE_KEY, blob))
    except ValueError as exc:
        raise NcmError(f"key 区 AES 解密失败: {exc}") from exc
    if not plain.startswith(KEY_PREFIX):
        raise NcmError("key 区缺少 neteasecloudmusic 前缀")
    rc4_key = plain[len(KEY_PREFIX):]

    meta_len = _u32le(fh.read(4), 0)
    meta: dict = {}
    if meta_len > 0:
        if meta_len > 0x40000:
            raise NcmError(f"meta 区长度异常: {meta_len}")
        blob = bytes(b ^ 0x63 for b in fh.read(meta_len))
        if blob.startswith(META_PREFIX):
            try:
                raw = pkcs7_unpad(aes_ecb_decrypt(META_KEY,
                                                 base64.b64decode(blob[len(META_PREFIX):])))
                payload = raw[6:] if raw.startswith(b"music:") else raw
                loaded = json.loads(payload.decode("utf-8", "replace"))
                meta = loaded if isinstance(loaded, dict) else {}
            except (ValueError, json.JSONDecodeError):
                meta = {}

    fh.seek(5, 1)
    raw = fh.read(8)
    if len(raw) < 8:
        raise NcmError("封面区被截断")
    image_space = int.from_bytes(raw[0:4], "little")
    image_size = int.from_bytes(raw[4:8], "little")
    if image_space < image_size:
        raise NcmError(f"封面长度异常: space={image_space} size={image_size}")
    cover = fh.read(image_size) or None
    pad = image_space - image_size
    if pad:
        fh.read(pad)
    return rc4_key, meta, cover, fh.tell()


def decrypt_ncm_stream(src_path, dst_path, *, progress=None, cancelled=None,
                       chunk_size: int = 4 << 20) -> NcmResult:
    """流式解密 NCM 到 ``dst_path``（返回的 ``audio`` 为空 bytes，元数据照常）。"""
    from pathlib import Path

    src = Path(src_path)
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fh:
        rc4_key, meta, cover, audio_start = read_ncm_header(fh)
        box = ncm_box(rc4_key)
        total = src.stat().st_size - audio_start
        done = 0
        with dst.open("wb") as out:
            while True:
                if cancelled and cancelled():
                    out.close()
                    dst.unlink(missing_ok=True)
                    raise NcmError("已取消")
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                out.write(ncm_process(chunk, box, done))
                done += len(chunk)
                if progress:
                    progress(done, total)
        if progress:
            progress(total, total)

    with dst.open("rb") as fh:
        head = fh.read(65536)
    ext = sniff(head) or str(meta.get("format") or "mp3").lower()
    if ext == "bin":
        ext = "mp3"
    return NcmResult(b"", ext, meta, cover)


def encrypt_ncm(audio: bytes, *, rc4_key: bytes | None = None, meta: dict | None = None,
                cover: bytes | None = None) -> tuple[bytes, bytes]:
    """造一个符合上述结构的 NCM（测试/自检用），返回 ``(文件字节, rc4_key)``。"""
    if rc4_key is None:
        rc4_key = bytes(range(1, 33))

    key_blob = aes_ecb_encrypt(CORE_KEY, pkcs7_pad(KEY_PREFIX + rc4_key))
    key_blob = bytes(b ^ 0x64 for b in key_blob)

    out = bytearray(MAGIC)
    out += b"\x00\x00"
    out += len(key_blob).to_bytes(4, "little")
    out += key_blob

    if meta is not None:
        payload = b"music:" + json.dumps(meta, ensure_ascii=False).encode("utf-8")
        enc = aes_ecb_encrypt(META_KEY, pkcs7_pad(payload))
        blob = META_PREFIX + base64.b64encode(enc)
        blob = bytes(b ^ 0x63 for b in blob)
        out += len(blob).to_bytes(4, "little")
        out += blob
    else:
        out += (0).to_bytes(4, "little")

    out += b"\x00" * 5
    cover = cover or b""
    out += len(cover).to_bytes(4, "little")   # image_space
    out += len(cover).to_bytes(4, "little")   # image_size
    out += cover
    out += ncm_process(audio, ncm_box(rc4_key))  # 异或是对称的
    return bytes(out), rc4_key
