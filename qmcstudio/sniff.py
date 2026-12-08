"""音频容器嗅探。

目标很单纯：给定解密后的头部字节，说出它到底是什么格式。**不相信扩展名**——
``.mflac`` 里可能是 mp3，``.qmc0`` 里可能是 flac，用户改过名的文件更是乱七八糟。

接口是"渐进式"的： :func:`sniff_audio` 返回 ``(ext, need)``，
``need > 0`` 表示还需要更多字节才能判断，调用方补读再来一次。
"""

from __future__ import annotations

MAGIC_TABLE: tuple[tuple[bytes, str], ...] = (
    (b"fLaC", "flac"),
    (b"OggS", "ogg"),
    (b"FRM8", "dff"),
    (b"RIFF", "wav"),
    (b"MAC ", "ape"),
    (b"\x1a\x45\xdf\xa3", "mka"),
    (b"FORM", "aiff"),
    (b"\x30\x26\xb2\x75", "wma"),
    (b"wvpk", "wv"),
    (b"TTA1", "tta"),
)

#: 判断为 mp3 需要的连续合法帧数
_MP3_MIN_FRAMES = 3
#: 帧扫描的最大搜索深度
_MP3_SCAN_LIMIT = 0x4000
#: 结论不明时要求的样本量
_SAMPLE_NEEDED = 4096


def _syncsafe(b4: bytes) -> int:
    if any(c & 0x80 for c in b4):
        return 0
    return (b4[0] << 21) | (b4[1] << 14) | (b4[2] << 7) | b4[3]


def tag_prefix_size(data: bytes, offset: int = 0) -> tuple[int, int]:
    """跳过 ID3v2 / APETAGEX / 末尾 TAG 标记，返回 ``(前缀长度, 需要的字节数)``。"""
    for _ in range(4):
        if len(data) < offset + 10:
            return offset, offset + 10
        head = data[offset:offset + 10]
        if head[:3] == b"ID3":
            size = _syncsafe(head[6:10])
            offset += 10 + size
            continue
        if data[offset:offset + 8] == b"APETAGEX":
            if len(data) < offset + 32:
                return offset, offset + 32
            extra = int.from_bytes(data[offset + 12:offset + 16], "little")
            offset += 32 + extra
            continue
        if head[:3] == b"TAG":
            offset += 128
            continue
        break
    return offset, 0


def _is_aac_adts(first4: int) -> bool:
    return (first4 & 0xFFF60000) == 0xFFF00000


_BITRATE_V1_L1 = (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448)
_BITRATE_V1_L2 = (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384)
_BITRATE_V1_L3 = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_BITRATE_V2_L1 = (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256)
_BITRATE_V2_L23 = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_SAMPLE_RATES = {
    3: (44100, 48000, 32000),   # MPEG-1
    2: (22050, 24000, 16000),   # MPEG-2
    0: (11025, 12000, 8000),    # MPEG-2.5
}


def mp3_frame_length(header: int) -> int:
    """由 4 字节帧头算出帧长；不是合法帧头返回 0。"""
    if (header >> 21) & 0x7FF != 0x7FF:
        return 0
    version = (header >> 19) & 0b11
    if version == 0b01:
        return 0
    layer = (header >> 17) & 0b11
    if layer == 0:
        return 0
    br_idx = (header >> 12) & 0xF
    if br_idx in (0, 15):
        return 0
    sr_idx = (header >> 10) & 0b11
    if sr_idx == 0b11:
        return 0
    padding = (header >> 9) & 1

    if version == 0b11:
        table = {0b11: _BITRATE_V1_L1, 0b10: _BITRATE_V1_L2, 0b01: _BITRATE_V1_L3}[layer]
    elif layer == 0b11:
        table = _BITRATE_V2_L1
    else:
        table = _BITRATE_V2_L23
    bitrate = table[br_idx - 1] * 1000
    sample_rate = _SAMPLE_RATES[version][sr_idx]

    if layer == 0b11:  # Layer I
        return ((12 * bitrate // sample_rate) + padding) * 4
    if version == 0b11:  # MPEG-1 Layer II/III
        return (144 * bitrate // sample_rate) + padding
    return (72 * bitrate // sample_rate) + padding


def _count_mp3_frames(buf: bytes) -> int:
    """从 buf[0] 开始数最长的一串连续合法帧。"""
    limit = min(len(buf) - 4, _MP3_SCAN_LIMIT)
    if limit <= 0:
        return 0
    next_frame = [0] * len(buf)
    for i in range(limit):
        length = mp3_frame_length(int.from_bytes(buf[i:i + 4], "big"))
        if length:
            next_frame[i] = i + length
    best = 0
    for start in range(limit):
        count = 0
        pos = start
        while pos < len(buf) and next_frame[pos]:
            count += 1
            pos = next_frame[pos]
        if count > best:
            best = count
            if best >= _MP3_MIN_FRAMES and start < 8:
                break  # 已经在开头对上好几个帧，不必再找
    return best


def sniff_audio(data: bytes) -> tuple[str | None, int]:
    """嗅探容器格式，返回 ``(扩展名或 None, 还需多少字节)``。"""
    offset, need = tag_prefix_size(data, 0)
    if need:
        return None, need
    buf = data[offset:]
    if len(buf) < 4:
        return None, offset + 4

    for magic, ext in MAGIC_TABLE:
        if buf.startswith(magic):
            if ext == "wav" and len(buf) >= 12:
                # RIFF 里区分真正的 WAV（'WAVE'）和其它 RIFF 容器
                if buf[8:12] != b"WAVE":
                    break
            return ext, 0

    if _is_aac_adts(int.from_bytes(buf[:4], "big")):
        return "aac", 0

    if len(buf) >= 12 and buf[4:8] == b"ftyp":
        major = buf[8:12]
        if major in (b"M4A ", b"M4A\x00", b"M4B ", b"NDAS"):
            return "m4a", 0
        if major in (b"isom", b"iso2", b"iso5", b"iso6", b"mp41", b"mp42", b"MSNV", b"dash"):
            return "m4a", 0
        if major.startswith(b"M4A"):
            return "m4a", 0
        return "mp4", 0

    if _count_mp3_frames(buf) >= _MP3_MIN_FRAMES:
        return "mp3", 0
    if len(buf) < _SAMPLE_NEEDED:
        return None, min(offset + _SAMPLE_NEEDED, len(data) + 1)
    return "bin", 0


def sniff(data: bytes) -> str | None:
    """一次性嗅探；样本不足或无法识别时返回 None。"""
    ext, need = sniff_audio(data)
    if ext or not need:
        return ext
    if need <= len(data):
        ext, need = sniff_audio(data[:need])
        return ext
    return None


def is_audio(data: bytes) -> bool:
    """头部像不像音频（比 :func:`sniff` 宽松：样本不足也先当成是）。"""
    if len(data) < 32:
        return False
    ext, need = sniff_audio(data)
    return ext is not None or need > 0
