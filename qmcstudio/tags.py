"""音频元数据读写（MP3 的 ID3v2 / FLAC 的 VorbisComment）。

为什么需要：QQ 音乐下载下来的文件名经常是 ``F0M0000xxxxxxx.mflac`` 这种，
真正的歌手/歌名藏在文件**内部**的标签里（加密状态下读不到，解密后才有）。
所以转换流程是「先解密 → 读标签 → 按标签重命名 → 需要时补写歌词」。

实现范围刻意收窄，只做两件最有价值的事：

* 读：MP3(ID3v2.3/2.4)、FLAC(VorbisComment + PICTURE)
* 写：MP3(重建 ID3v2.3，带封面/歌词)、FLAC(重建元数据块，保持 STREAMINFO 不动)

写文件一律"临时文件 + 原子替换"，任何一步出错都不会毁掉原文件。
"""

from __future__ import annotations

import os
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .sniff import sniff

_ID3_FRAME_TO_FIELD = {
    "TIT2": "title",
    "TPE1": "artist",
    "TPE2": "album_artist",
    "TALB": "album",
    "TYER": "year",
    "TDRC": "year",
    "TRCK": "track",
    "TPOS": "disc",
    "TCON": "genre",
    "TCOM": "composer",
}

_FLAC_TO_FIELD = {
    "TITLE": "title",
    "ARTIST": "artist",
    "ALBUM": "album",
    "ALBUMARTIST": "album_artist",
    "ALBUM ARTIST": "album_artist",
    "DATE": "year",
    "YEAR": "year",
    "TRACKNUMBER": "track",
    "DISCNUMBER": "disc",
    "GENRE": "genre",
    "COMPOSER": "composer",
    "LYRICS": "lyrics",
    "UNSYNCEDLYRICS": "lyrics",
    "COMMENT": "comment",
    "DESCRIPTION": "comment",
}

_TEXT_FIELDS = ("title", "artist", "album", "album_artist", "year", "track",
                "disc", "genre", "composer", "comment", "lyrics")


class TagError(RuntimeError):
    """元数据读写失败。"""


@dataclass
class AudioTags:
    """一首歌的元数据（字段为空的不会写出去）。"""

    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    year: str = ""
    track: str = ""
    disc: str = ""
    genre: str = ""
    composer: str = ""
    comment: str = ""
    lyrics: str = ""
    cover: tuple[str, bytes] | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def merge(self, other: "AudioTags") -> "AudioTags":
        """用 other 里非空的值补上本对象缺的部分（就地修改并返回自己）。"""
        for name in _TEXT_FIELDS:
            if not getattr(self, name) and getattr(other, name):
                setattr(self, name, getattr(other, name))
        if self.cover is None and other.cover is not None:
            self.cover = other.cover
        for key, value in other.extra.items():
            self.extra.setdefault(key, value)
        return self

    def is_meaningful(self) -> bool:
        return bool(self.title or self.artist or self.album)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _decode_until_nul(encoding: int, payload: bytes) -> str:
    """解码到第一个字符串终止符为止（ID3v2 的文本帧语义）。"""
    if encoding == 0:
        chunk = payload.split(b"\x00", 1)[0]
        return chunk.decode("latin-1", "replace").strip()
    if encoding == 1:
        chunk = payload.split(b"\x00\x00", 1)[0]
        if len(chunk) % 2:
            chunk = chunk[:-1]
        return chunk.decode("utf-16", "replace").strip("\x00").strip()
    if encoding == 2:
        chunk = payload.split(b"\x00\x00", 1)[0]
        if len(chunk) % 2:
            chunk = chunk[:-1]
        return chunk.decode("utf-16-be", "replace").strip("\x00").strip()
    return payload.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()


def _decode_all(encoding: int, payload: bytes) -> str:
    """解码整段（保留内部 NUL，供带描述符的帧使用）。"""
    try:
        if encoding == 0:
            text = payload.decode("latin-1", "replace")
        elif encoding == 1:
            text = payload.decode("utf-16", "replace")
        elif encoding == 2:
            text = payload.decode("utf-16-be", "replace")
        else:
            text = payload.decode("utf-8", "replace")
    except Exception:  # pragma: no cover
        return ""
    # 帧正文自带 BOM 时会多出一个 U+FEFF，读回来会被当成字符
    return text.strip("\x00").lstrip("\ufeff")


def _syncsafe(value: int) -> bytes:
    return bytes(((value >> 21) & 0x7F, (value >> 14) & 0x7F,
                  (value >> 7) & 0x7F, value & 0x7F))


def _unsyncsafe(data: bytes) -> int:
    return (data[0] << 21) | (data[1] << 14) | (data[2] << 7) | data[3]


# ---------------------------------------------------------------------------
# 读写临时文件（原子替换）
# ---------------------------------------------------------------------------

class _AtomicWriter:
    """写临时文件，成功则原子替换目标；失败自动清理。"""

    def __init__(self, target: Path):
        self.target = target
        self.tmp: Path | None = None
        self._fh = None

    def __enter__(self):
        fd, name = tempfile.mkstemp(prefix=".qmcstudio_", suffix=self.target.suffix,
                                    dir=str(self.target.parent))
        os.close(fd)
        self.tmp = Path(name)
        self._fh = self.tmp.open("wb")
        return self._fh

    def __exit__(self, exc_type, exc, tb):
        assert self._fh is not None and self.tmp is not None
        self._fh.close()
        if exc_type is not None:
            self.tmp.unlink(missing_ok=True)
            return False
        os.replace(self.tmp, self.target)
        return False


def _copy_stream(src, dst, length: int | None = None, chunk: int = 1 << 20) -> None:
    remaining = length
    while remaining is None or remaining > 0:
        size = chunk if remaining is None else min(chunk, remaining)
        block = src.read(size)
        if not block:
            break
        dst.write(block)
        if remaining is not None:
            remaining -= len(block)


# ---------------------------------------------------------------------------
# MP3 / ID3v2
# ---------------------------------------------------------------------------

def _id3_total(head: bytes) -> tuple[int, int]:
    """返回 ``(标签总长, 主版本号)``；没有标签返回 ``(0, 0)``。"""
    if len(head) < 10 or head[:3] != b"ID3":
        return 0, 0
    version = head[3]
    size = _unsyncsafe(head[6:10])
    footer = 10 if (version >= 4 and head[5] & 0x10) else 0
    return 10 + size + footer, version


def read_id3(path: str | Path) -> AudioTags:
    p = Path(path)
    with p.open("rb") as fh:
        head = fh.read(10)
        total, version = _id3_total(head)
        if not total:
            return AudioTags()
        tag = fh.read(total)

    tags = AudioTags()
    pos = 0
    end = len(tag)
    while pos + 10 <= end:
        frame_id = tag[pos:pos + 4]
        if not frame_id.isalnum():
            break
        if version >= 4:
            size = _unsyncsafe(tag[pos + 4:pos + 8])
            flags_len = 2
        else:
            size = int.from_bytes(tag[pos + 4:pos + 8], "big")
            flags_len = 2
        if size <= 0 or pos + 10 + size > end:
            break
        body = tag[pos + 10:pos + 10 + size]
        pos += 10 + size
        name = frame_id.decode("latin-1")

        if name == "TXXX":
            if len(body) > 1:
                text = _decode_all(body[0], body[1:])
                desc, _, value = text.partition("\x00")
                if desc and value:
                    tags.extra[desc] = value.strip()
            continue
        if name.startswith("T"):
            if not body:
                continue
            value = _decode_until_nul(body[0], body[1:])
            target = _ID3_FRAME_TO_FIELD.get(name)
            if target:
                if value and not getattr(tags, target):
                    setattr(tags, target, value)
            elif value:
                tags.extra.setdefault(name, value)
            continue
        if name == "USLT" and len(body) > 4:
            text = _decode_all(body[0], body[4:])
            parts = [part for part in text.split("\x00")]
            tags.lyrics = (parts[-1] if parts[-1].strip() else parts[0]).strip()
            continue
        if name == "COMM" and len(body) > 4:
            text = _decode_all(body[0], body[4:])
            parts = [part for part in text.split("\x00")]
            if not tags.comment:
                tags.comment = (parts[-1] if parts[-1].strip() else parts[0]).strip()
            continue
        if name == "APIC" and len(body) > 4:
            cover = _parse_apic(body)
            if cover:
                tags.cover = cover
            continue
        del flags_len
    return tags


def _parse_apic(body: bytes) -> tuple[str, bytes] | None:
    encoding = body[0]
    rest = body[1:]
    mime_end = rest.find(b"\x00")
    if mime_end < 0:
        return None
    mime = rest[:mime_end].decode("latin-1") or "image/jpeg"
    rest = rest[mime_end + 1:]
    if not rest:
        return None
    rest = rest[1:]  # 图片类型字节
    if encoding in (1, 2):
        idx = rest.find(b"\x00\x00")
        rest = rest[idx + 2:] if idx >= 0 else rest[1:]
    else:
        idx = rest.find(b"\x00")
        rest = rest[idx + 1:] if idx >= 0 else rest
    return (mime, rest) if rest else None


def _frame(frame_id: str, payload: bytes) -> bytes:
    return frame_id.encode("latin-1") + struct.pack(">I", len(payload)) + b"\x00\x00" + payload


def _text_frame(frame_id: str, text: str) -> bytes:
    return _frame(frame_id, b"\x01" + b"\xff\xfe" + text.encode("utf-16-le"))


def build_id3(tags: AudioTags) -> bytes:
    """拼一个 ID3v2.3 标签（文本全 UTF-16 LE + BOM，中文最稳）。"""
    frames = bytearray()
    for frame_id, value in (
        ("TIT2", tags.title), ("TPE1", tags.artist), ("TPE2", tags.album_artist),
        ("TALB", tags.album), ("TYER", tags.year), ("TRCK", tags.track),
        ("TPOS", tags.disc), ("TCON", tags.genre), ("TCOM", tags.composer),
    ):
        if value:
            frames += _text_frame(frame_id, value)
    if tags.comment:
        frames += _frame("COMM", b"\x01" + b"chi" + b"\xff\xfe\x00\x00"
                         + b"\xff\xfe" + tags.comment.encode("utf-16-le"))
    if tags.lyrics:
        frames += _frame("USLT", b"\x01" + b"chi" + b"\xff\xfe\x00\x00"
                         + b"\xff\xfe" + tags.lyrics.encode("utf-16-le"))
    if tags.cover:
        mime, data = tags.cover
        frames += _frame("APIC", b"\x00" + (mime or "image/jpeg").encode("latin-1")
                         + b"\x00\x03\x00" + data)
    for key, value in tags.extra.items():
        if key.startswith("T") and len(key) == 4 and key.isalnum() and value:
            frames += _text_frame(key, value)
    if not frames:
        return b""
    return b"ID3\x03\x00\x00" + _syncsafe(len(frames)) + bytes(frames)


def write_id3(path: str | Path, tags: AudioTags) -> None:
    """重写整份文件的 ID3v2 标签（同时去掉旧的 ID3v1 尾巴）。"""
    p = Path(path)
    size = p.stat().st_size
    with p.open("rb") as fh:
        total, _ = _id3_total(fh.read(10))
    body_size = size - total
    tag = build_id3(tags)

    with _AtomicWriter(p) as dst:
        # Windows 上必须先把源文件句柄关掉才能替换目标文件，所以这里嵌套写
        with p.open("rb") as src:
            if total:
                src.seek(total)
            # 先判断末尾有没有 ID3v1（128 字节，以 "TAG" 开头）
            has_v1 = False
            if body_size >= 128:
                src.seek(total + body_size - 128)
                has_v1 = src.read(3) == b"TAG"
                src.seek(total)
            dst.write(tag)
            _copy_stream(src, dst, body_size - (128 if has_v1 else 0))


# ---------------------------------------------------------------------------
# FLAC / VorbisComment
# ---------------------------------------------------------------------------

def _flac_metadata(path: str | Path) -> tuple[list[tuple[int, bytes]], int]:
    """读出 FLAC 的全部元数据块与音频区起始偏移（按块读取，不整份进内存）。"""
    p = Path(path)
    with p.open("rb") as fh:
        if fh.read(4) != b"fLaC":
            raise TagError("不是 FLAC 文件")
        blocks: list[tuple[int, bytes]] = []
        while True:
            header = fh.read(4)
            if len(header) < 4:
                raise TagError("FLAC 元数据块被截断")
            is_last = header[0] & 0x80
            btype = header[0] & 0x7F
            length = int.from_bytes(header[1:4], "big")
            if length > 1 << 26:
                raise TagError(f"FLAC 元数据块异常巨大: {length}")
            blocks.append((btype, fh.read(length)))
            if is_last:
                break
        return blocks, fh.tell()


def _parse_vorbis(block: bytes) -> tuple[dict[str, list[str]], bytes]:
    items: dict[str, list[str]] = {}
    if len(block) < 8:
        return items, b"qmcstudio"
    vendor_len = int.from_bytes(block[0:4], "little")
    vendor = block[4:4 + vendor_len]
    pos = 4 + vendor_len
    if pos + 4 > len(block):
        return items, vendor
    count = int.from_bytes(block[pos:pos + 4], "little")
    pos += 4
    for _ in range(count):
        if pos + 4 > len(block):
            break
        length = int.from_bytes(block[pos:pos + 4], "little")
        pos += 4
        if pos + length > len(block):
            break
        text = block[pos:pos + length].decode("utf-8", "replace")
        pos += length
        if "=" in text:
            key, value = text.split("=", 1)
            items.setdefault(key.upper(), []).append(value)
    return items, vendor


def build_vorbis(items: dict[str, list[str]], vendor: bytes = b"qmcstudio") -> bytes:
    out = bytearray()
    out += len(vendor).to_bytes(4, "little") + vendor
    count_pos = len(out)
    out += b"\x00\x00\x00\x00"
    count = 0
    for key, values in items.items():
        for value in values:
            if not value:
                continue
            entry = f"{key}={value}".encode("utf-8")
            out += len(entry).to_bytes(4, "little") + entry
            count += 1
    out[count_pos:count_pos + 4] = count.to_bytes(4, "little")
    return bytes(out)


def build_flac_picture(mime: str, data: bytes) -> bytes:
    mime_bytes = (mime or "image/jpeg").encode("latin-1")
    return (
        (3).to_bytes(4, "big")
        + len(mime_bytes).to_bytes(4, "big") + mime_bytes
        + (0).to_bytes(4, "big")
        + b"\x00" * 16
        + len(data).to_bytes(4, "big") + data
    )


def _parse_flac_picture(block: bytes) -> tuple[str, bytes] | None:
    try:
        pos = 0
        pos += 4                                     # 图片类型
        mime_len = int.from_bytes(block[pos:pos + 4], "big")
        pos += 4
        mime = block[pos:pos + mime_len].decode("latin-1")
        pos += mime_len
        desc_len = int.from_bytes(block[pos:pos + 4], "big")
        pos += 4 + desc_len
        pos += 16                                    # 宽 高 位深 颜色数
        data_len = int.from_bytes(block[pos:pos + 4], "big")
        pos += 4
        data = block[pos:pos + data_len]
        return ((mime or "image/jpeg"), data) if data else None
    except Exception:  # pragma: no cover
        return None


def read_flac(path: str | Path) -> AudioTags:
    try:
        blocks, _ = _flac_metadata(path)
    except (TagError, OSError):
        return AudioTags()
    tags = AudioTags()
    for btype, block in blocks:
        if btype == 4:
            items, _ = _parse_vorbis(block)
            for key, values in items.items():
                if not values:
                    continue
                target = _FLAC_TO_FIELD.get(key)
                if target:
                    if not getattr(tags, target):
                        setattr(tags, target, values[0])
                else:
                    tags.extra[key] = values[0]
        elif btype == 6:
            cover = _parse_flac_picture(block)
            if cover:
                tags.cover = cover
    return tags


def write_flac(path: str | Path, tags: AudioTags) -> None:
    """重写 FLAC 元数据块；STREAMINFO 原样保留在第一位，音频区逐块拷贝。"""
    p = Path(path)
    blocks, audio_start = _flac_metadata(p)

    items: dict[str, list[str]] = {}
    for key, value in tags.extra.items():
        if value and key.upper() not in _FLAC_TO_FIELD:
            items.setdefault(key.upper(), []).append(value)
    for key, value in (
        ("TITLE", tags.title), ("ARTIST", tags.artist), ("ALBUM", tags.album),
        ("ALBUMARTIST", tags.album_artist), ("DATE", tags.year),
        ("TRACKNUMBER", tags.track), ("DISCNUMBER", tags.disc),
        ("GENRE", tags.genre), ("COMPOSER", tags.composer),
        ("COMMENT", tags.comment), ("LYRICS", tags.lyrics),
    ):
        if value:
            items[key] = [value]

    rebuilt: list[tuple[int, bytes]] = []
    comment_written = False
    for btype, block in blocks:
        if btype == 0:                       # STREAMINFO：必须第一个且不动
            rebuilt.insert(0, (btype, block))
        elif btype in (1, 6):                # PADDING / PICTURE：重建
            continue
        elif btype == 4:
            if not comment_written:
                rebuilt.append((4, build_vorbis(items)))
                comment_written = True
        else:
            rebuilt.append((btype, block))
    if not comment_written:
        rebuilt.append((4, build_vorbis(items)))
    if tags.cover:
        rebuilt.append((6, build_flac_picture(*tags.cover)))
    rebuilt.append((1, b"\x00" * 8192))

    head = bytearray(b"fLaC")
    for index, (btype, block) in enumerate(rebuilt):
        last = 0x80 if index == len(rebuilt) - 1 else 0
        head += bytes((last | btype,)) + len(block).to_bytes(3, "big") + block

    with _AtomicWriter(p) as dst:
        dst.write(bytes(head))
        with p.open("rb") as src:
            src.seek(audio_start)
            _copy_stream(src, dst)


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def detect_kind(path: str | Path) -> str:
    """判断是 mp3 / flac 还是别的（用头部嗅探，不看扩展名）。"""
    p = Path(path)
    try:
        with p.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return ""
    if head[:4] == b"fLaC":
        return "flac"
    if head[:3] == b"ID3":
        return "mp3"
    return sniff(head) or ""


def read_tags(path: str | Path) -> AudioTags:
    """读取音频标签；不支持的格式返回空 :class:`AudioTags`。"""
    kind = detect_kind(path)
    if kind == "flac":
        return read_flac(path)
    if kind == "mp3":
        try:
            return read_id3(path)
        except OSError:
            return AudioTags()
    return AudioTags()


def write_tags(path: str | Path, tags: AudioTags) -> str:
    """按格式写回标签，返回实际写入的格式名。"""
    kind = detect_kind(path)
    if kind == "flac":
        write_flac(path, tags)
        return "flac"
    if kind == "mp3":
        write_id3(path, tags)
        return "mp3"
    raise TagError(f"暂不支持给 {kind or '未知格式'} 写标签（只支持 mp3 / flac）")
