"""合成样本：把普通音频包成各种加密格式，用来验证解密是否**逐字节**还原。

有 ffmpeg 时用它生成真正的 flac / mp3 / ogg；没有就用纯 Python 合成的 WAV，
所以这个模块永远可用，``--selftest`` 在别人的机器上也能跑。
"""

from __future__ import annotations

import base64
import math
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import qmc
from .ekey import SIMPLE_KEY
from .tea import tea_cbc_encrypt

#: 一张合法的 8x8 JPEG（1KB 以内），给样本当封面用。
#: 用真图而不是随便几个字节，这样 ffmpeg/播放器做解码校验时不会报错。
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+"
    "MzZGNywtQFdBRkxOUlNSMj5aYVpQYEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09P"
    "T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEB"
    "AQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKB"
    "kaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1"
    "dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl"
    "5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQA"
    "AQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNE"
    "RUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3"
    "uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDJooor2TxT/9k="
)


# ---------------------------------------------------------------------------
# 造 EKey
# ---------------------------------------------------------------------------

def build_ekey_v1(master_key: bytes, header: bytes | None = None) -> str:
    """把主密钥包装成 EKey v1 字符串（base64）。

    注意格式本身决定了"解出来的主密钥 = 8 字节头部 + TEA 明文"，所以头部
    必须就是主密钥的前 8 字节，否则解出来的密钥会变味。
    """
    if header is None:
        header = master_key[:8]
    if len(header) != 8:
        raise ValueError("EKey 头部必须是 8 字节")
    body = master_key[8:]
    tea_key = bytearray()
    for sk, hk in zip(SIMPLE_KEY, header):
        tea_key.append(sk)
        tea_key.append(hk)
    salt = bytes(range(0xA0, 0xAA))
    cipher = tea_cbc_encrypt(body, bytes(tea_key), salt)
    return base64.b64encode(header + cipher).decode("ascii")


def build_ekey_v2(master_key: bytes) -> str:
    """把主密钥包装成 EKey v2 字符串（双层 TEA + prefix）。"""
    from .ekey import _V2_KEY1, _V2_KEY2, V2_PREFIX

    inner = build_ekey_v1(master_key).encode("ascii")
    if b"\x00" in inner:  # 内层会被 0 截断，正常 EKey 不会含 0
        raise ValueError("EKey 内层含 0 字节")
    salt = bytes(range(0xB0, 0xBA))
    step1 = tea_cbc_encrypt(inner, _V2_KEY2, salt)
    step2 = tea_cbc_encrypt(step1, _V2_KEY1, salt)
    return (V2_PREFIX + base64.b64encode(step2)).decode("ascii")


# ---------------------------------------------------------------------------
# 造音频
# ---------------------------------------------------------------------------

def sine_wav(seconds: float = 1.0, freq: float = 440.0, rate: int = 44100) -> bytes:
    """纯 Python 合成一段 16bit 单声道正弦波 WAV。"""
    count = int(seconds * rate)
    frames = bytearray()
    for i in range(count):
        value = int(12000 * math.sin(2 * math.pi * freq * i / rate))
        frames += struct.pack("<h", value)
    data = bytes(frames)
    return (
        b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data" + struct.pack("<I", len(data)) + data
    )


def _ffmpeg_exe() -> str | None:
    for name in ("ffmpeg", "ffmpeg.exe"):
        found = shutil.which(name)
        if found:
            return found
    return None


def encode_with_ffmpeg(wav: bytes, target: str, workdir: Path) -> bytes | None:
    """把 WAV 转成目标格式；没有 ffmpeg 或失败时返回 None。"""
    exe = _ffmpeg_exe()
    if not exe:
        return None
    src = workdir / "_src.wav"
    dst = workdir / f"_out.{target}"
    try:
        src.write_bytes(wav)
        args = [exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
        if target == "flac":
            args += ["-c:a", "flac"]
        elif target == "mp3":
            args += ["-c:a", "libmp3lame", "-b:a", "128k"]
        elif target == "ogg":
            args += ["-c:a", "libvorbis", "-q:a", "4"]
        elif target == "m4a":
            args += ["-c:a", "aac", "-b:a", "128k"]
        args.append(str(dst))
        subprocess.run(args, check=True, capture_output=True, timeout=120)
        return dst.read_bytes() if dst.exists() else None
    except (subprocess.SubprocessError, OSError):
        return None
    finally:
        for path in (src, dst):
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 样本集合
# ---------------------------------------------------------------------------

@dataclass
class Fixture:
    """一个样本：加密后的文件字节 + 期望解密结果。"""

    name: str
    data: bytes
    expected_ext: str
    expected: bytes | None          # 期望解出来的音频；None 表示"应该失败"
    description: str
    kgg_ekey: str = ""              # `.kgg` 样本需要配套的 EKey（会生成密钥库）


def build_fixtures(workdir: Path | None = None, *, with_ffmpeg: bool = True) -> list[Fixture]:
    """生成一整套样本，覆盖 v1 / v2 / 各尾部结构 / NCM / 缺密钥场景。"""
    tmp = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="qmc_fx_"))
    tmp.mkdir(parents=True, exist_ok=True)

    wav = sine_wav(0.5, 440)
    flac = encode_with_ffmpeg(wav, "flac", tmp) if with_ffmpeg else None
    mp3 = encode_with_ffmpeg(wav, "mp3", tmp) if with_ffmpeg else None
    ogg = encode_with_ffmpeg(wav, "ogg", tmp) if with_ffmpeg else None

    flac = flac or wav
    mp3 = mp3 or wav
    ogg = ogg or wav
    flac_ext = "flac" if flac is not wav else "wav"
    mp3_ext = "mp3" if mp3 is not wav else "wav"
    ogg_ext = "ogg" if ogg is not wav else "wav"

    short_key = bytes(range(1, 33))            # 32 字节 → Map 密码
    long_key = bytes((i * 7 + 3) & 0xFF for i in range(320))  # 320 字节 → RC4 密码

    fixtures: list[Fixture] = []

    # 1) v1 静态密钥
    fixtures.append(Fixture(
        "plain_v1.tkm", qmc.encrypt_v1(mp3), mp3_ext, mp3,
        "v1 静态密钥（老 .tkm/.bkc* 格式）",
    ))

    # 2) v2 + PC 经典尾巴（内嵌 EKey）+ 短密钥(Map)
    ekey_short = build_ekey_v1(short_key)
    fixtures.append(Fixture(
        "pc_map.mflac",
        qmc.encrypt_v2(flac, short_key, footer=qmc.build_footer_pc_v1(ekey_short)),
        flac_ext, flac, "PC 经典尾巴 + Map 密码（.mflac）",
    ))

    # 3) v2 + 安卓 QTag 尾巴 + 长密钥(RC4)
    ekey_long = build_ekey_v2(long_key)
    fixtures.append(Fixture(
        "android_rc4.mgg",
        qmc.encrypt_v2(ogg, long_key, footer=qmc.build_footer_qtag(ekey_long)),
        ogg_ext, ogg, "安卓 QTag 尾巴 + RC4 密码（.mgg）",
    ))

    # 4) v2 + PC 经典尾巴 + RC4
    fixtures.append(Fixture(
        "pc_rc4.qmcflac",
        qmc.encrypt_v2(flac, long_key, footer=qmc.build_footer_pc_v1(ekey_long)),
        flac_ext, flac, "PC 经典尾巴 + RC4 密码（.qmcflac）",
    ))

    # 5) 无密钥的 STag：必须报"缺密钥"，且能指出 STag
    fixtures.append(Fixture(
        "nokey_stag.qmc0",
        qmc.encrypt_v2(mp3, short_key, footer=qmc.build_footer_stag(123456, "001abcDEF")),
        "", None, "STag 只带元数据 → 应当提示缺密钥",
    ))

    # 6) NCM
    from .ncm import encrypt_ncm

    ncm_bytes, _ = encrypt_ncm(
        mp3,
        rc4_key=bytes(range(0x30, 0x50)),
        meta={"musicName": "测试曲目", "album": "测试专辑",
              "artist": [["测试歌手", 1]], "format": "mp3"},
        cover=TINY_JPEG,
    )
    fixtures.append(Fixture("netease.ncm", ncm_bytes, mp3_ext, mp3, "网易云 NCM（含元数据与封面）"))

    # 7) 酷狗 KGM v2 / VPR（密钥就在文件头，离线可解）
    from . import kgm as kgm_mod

    kgm_key = bytes(range(0x10, 0x20))
    fixtures.append(Fixture(
        "kugou_kgm.kgm", kgm_mod.build_container(mp3, kgm_key), mp3_ext, mp3,
        "酷狗 KGM v2（.kgm，密钥在文件头）",
    ))
    fixtures.append(Fixture(
        "kugou_vip.vpr", kgm_mod.build_container(flac, kgm_key, kind="vpr"), flac_ext, flac,
        "酷狗 VIP 加密（.vpr，多一层 VprMaskDiff）",
    ))

    # 8) 酷狗 .kgg：密钥在客户端的密钥库里，样本附带一个可用的 EKey
    kgg_ekey = build_ekey_v1(bytes(range(0x60, 0x80)))
    fixtures.append(Fixture(
        "kugou_new.kgg", kgm_mod.build_kgg(ogg, kgg_ekey), ogg_ext, ogg,
        "酷狗 .kgg（v5，音频是 QMC2 密码，需要密钥库）",
        kgg_ekey=kgg_ekey,
    ))

    # 9) 不认识的垃圾文件：应当失败而不是产出坏文件
    fixtures.append(Fixture("garbage.qmc3", b"\x00\x11\x22" * 500, "", None, "随机字节 → 应当失败"))

    return fixtures
