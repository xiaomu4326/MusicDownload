"""QQ 音乐加密文件的"尾部元数据"（footer）解析。

不同客户端/版本在音频数据后面追加的尾巴不一样，解密前要先识别并把它们
从数据区切掉。按匹配优先级：

``STag``
    安卓客户端。只有元数据（资源 ID + media_mid），**没有 EKey**。
``QTag``
    安卓客户端。CSV ``ekey,resource_id,2`` + 4 字节大端长度 + ``QTag``。
``PcV2MusicEx``
    PC 新客户端。``... + 0xC0 字节载荷 + 4 字节长度 + 4 字节版本 + "musicex\\0"``，
    载荷里有 ``mid`` 和 ``media_filename``，但**没有 EKey**。
``PcV1Legacy``
    PC 经典 ``.mflac``/``.mgg``。``ekey 字符串 + 4 字节小端长度``。
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: 解析时默认读取的尾部长度
TAIL_SIZE = 1024

#: PcV2MusicEx 载荷长度（固定 0xC0）
_MUSICEX_PAYLOAD = 0xC0


class FooterError(ValueError):
    """尾部结构存在但不符合规范。"""


@dataclass
class Footer:
    """一个成功解析的尾部。

    ``size`` 表示应从文件末尾裁掉的字节数；``ekey`` 为 None 时说明这个
    尾部不携带密钥，必须另找途径（密钥库 / 客户端）。
    """

    kind: str
    size: int
    ekey: str | None = None
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def has_key(self) -> bool:
        return bool(self.ekey)

    def describe(self) -> str:
        bits = [f"{self.kind}，裁剪 {self.size} 字节"]
        if self.ekey:
            bits.append("内嵌 EKey")
        if self.extra.get("media_mid"):
            bits.append(f"media_mid={self.extra['media_mid']}")
        if self.extra.get("resource_id"):
            bits.append(f"resource_id={self.extra['resource_id']}")
        if self.extra.get("media_filename"):
            bits.append(f"media_filename={self.extra['media_filename']}")
        return "，".join(bits)


def _csv_payload(tail: bytes, marker: bytes) -> tuple[list[str], int]:
    """解析 ``payload + 4 字节大端长度 + marker`` 结构，返回 (字段, 总长度)。"""
    body = tail[: -len(marker)]
    if len(body) < 4:
        raise FooterError("尾部过短")
    payload, size_bytes = body[:-4], body[-4:]
    length = int.from_bytes(size_bytes, "big")
    if length <= 0 or length > len(payload):
        raise FooterError(f"载荷长度非法: {length}")
    text = payload[len(payload) - length:].decode("utf-8", "replace")
    return text.split(","), length + len(marker) + 4


def _read_utf16le(data: bytes) -> str:
    """读取一段 UTF-16LE 且上半字节为 0 的 ASCII 字符串。"""
    out = []
    for i in range(0, len(data) - 1, 2):
        lo, hi = data[i], data[i + 1]
        if lo == 0 and hi == 0:
            break
        if hi == 0 and 0 < lo < 128:
            out.append(chr(lo))
        else:
            break
    return "".join(out)


def _parse_stag(tail: bytes) -> Footer:
    if not tail.endswith(b"STag"):
        raise FooterError("不是 STag")
    parts, size = _csv_payload(tail, b"STag")
    if len(parts) != 3:
        raise FooterError("STag 字段数不对")
    rid, version, media_mid = parts
    if version != "2":
        raise FooterError(f"STag 版本不支持: {version}")
    if not rid.isdigit():
        raise FooterError(f"STag 资源 ID 非法: {rid}")
    return Footer("STag", size, None, {"resource_id": int(rid), "media_mid": media_mid})


def _parse_qtag(tail: bytes) -> Footer:
    if not tail.endswith(b"QTag"):
        raise FooterError("不是 QTag")
    parts, size = _csv_payload(tail, b"QTag")
    if len(parts) != 3:
        raise FooterError("QTag 字段数不对")
    ekey, rid, version = parts
    if version != "2":
        raise FooterError(f"QTag 版本不支持: {version}")
    if not rid.isdigit():
        raise FooterError(f"QTag 资源 ID 非法: {rid}")
    if not ekey:
        raise FooterError("QTag 没有 EKey")
    return Footer("QTag", size, ekey, {"resource_id": int(rid)})


def _parse_musicex(tail: bytes) -> Footer:
    if not tail.endswith(b"musicex\x00"):
        raise FooterError("不是 musicex")
    body = tail[:-8]
    if len(body) < 8:
        raise FooterError("musicex 过短")
    data, version_bytes = body[:-4], body[-4:]
    version = int.from_bytes(version_bytes, "little")
    if version != 1:
        raise FooterError(f"musicex 版本不支持: {version}")
    payload, length_bytes = data[:-4], data[-4:]
    length = int.from_bytes(length_bytes, "little")
    if length != _MUSICEX_PAYLOAD:
        raise FooterError(f"musicex 载荷长度非法: 0x{length:X}")
    inner = payload[len(payload) - (length - 0x10):]
    if len(inner) < 12 + 60 + 100:
        raise FooterError("musicex 载荷过短")
    mid = _read_utf16le(inner[12:12 + 60])
    media_filename = _read_utf16le(inner[12 + 60:12 + 60 + 100])
    return Footer("PcV2MusicEx", length, None,
                  {"mid": mid, "media_filename": media_filename})


def _parse_pc_v1(tail: bytes) -> Footer:
    if len(tail) < 5:
        raise FooterError("尾部过短")
    payload, size_bytes = tail[:-4], tail[-4:]
    length = int.from_bytes(size_bytes, "little")
    if length <= 0 or length > 0x500 or length > len(payload):
        raise FooterError("不像 PcV1Legacy（长度字段不合理）")
    raw = payload[len(payload) - length:]
    cut = raw.find(b"\x00")
    if cut >= 0:
        raw = raw[:cut]
    from .ekey import looks_like_ekey

    if not looks_like_ekey(raw):
        raise FooterError("PcV1Legacy 的 EKey 不是合法 base64")
    return Footer("PcV1Legacy", length + 4, raw.decode("latin-1"))


_PARSERS = (_parse_stag, _parse_qtag, _parse_musicex, _parse_pc_v1)


def parse_footer(tail: bytes) -> Footer | None:
    """尝试解析文件尾部的元数据；不认识的结构返回 None。

    长度字段自相矛盾等"确实像但这块坏了"的情况抛 :class:`FooterError`，
    让上层能把原因写进日志。
    """
    if len(tail) < 8:
        return None
    errors = []
    for parser in _PARSERS:
        try:
            return parser(tail)
        except FooterError as exc:
            errors.append(f"{parser.__name__}: {exc}")
        except Exception as exc:  # pragma: no cover - 防御性
            errors.append(f"{parser.__name__}: {exc!r}")
    # 只有"看起来像某个已知尾巴但解析失败"才值得报错
    if tail.endswith((b"STag", b"QTag", b"musicex\x00")):
        raise FooterError("；".join(errors))
    return None
