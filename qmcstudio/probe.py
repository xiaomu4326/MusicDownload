"""可选的音频校验：用 ffprobe / ffmpeg 确认输出"真的能播"。

仅当机器上有 ffmpeg 时才生效，不是依赖——没有就跳过，转换逻辑不受影响。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ProbeResult:
    ok: bool
    format_name: str = ""
    duration: float = 0.0
    codec: str = ""
    error: str = ""
    checked: bool = True


def _exe(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name + ".exe")


def available() -> bool:
    return bool(_exe("ffprobe"))


_IMAGE_NOISE = re.compile(r"(mjpeg|png|attached pic|video:\d|vist#|vf#)", re.IGNORECASE)


def _audio_only_noise(stderr: str) -> str:
    """过滤掉"封面图解码失败"这类与音频无关的噪声。

    MP3/FLAC 内嵌的封面在 ffmpeg 眼里是一条附加视频流；有些封面是坏的或者
    格式奇怪，ffmpeg 会抱怨甚至返回非 0——但音频本身是好的。这种噪声不能
    算校验失败，否则用户会被误导。
    """
    lines = []
    for line in (stderr or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if _IMAGE_NOISE.search(text):
            continue
        lines.append(text)
    return "\n".join(lines)


def probe(path: str | Path, *, decode: bool = False, timeout: float = 60.0) -> ProbeResult:
    """读取容器/编码信息；``decode=True`` 时再跑一遍完整解码，确认没有坏帧。"""
    exe = _exe("ffprobe")
    if not exe:
        return ProbeResult(ok=True, checked=False)

    args = [exe, "-hide_banner", "-loglevel", "error", "-show_format", "-show_streams",
            "-of", "json", str(path)]
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return ProbeResult(False, error=f"ffprobe 调用失败：{exc}")

    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        noise = _audio_only_noise(stderr) or stderr.strip()
        return ProbeResult(False, error=noise[:400])

    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return ProbeResult(False, error="ffprobe 输出无法解析")

    fmt = (data.get("format") or {})
    streams = data.get("streams") or []
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    result = ProbeResult(
        ok=bool(audio),
        format_name=str(fmt.get("format_name") or ""),
        duration=float(fmt.get("duration") or 0.0),
        codec=str(audio.get("codec_name") or ""),
        error="" if audio else "没有音频流",
    )
    if not result.ok or not decode:
        return result

    ffmpeg = _exe("ffmpeg")
    if not ffmpeg:
        return result
    try:
        check = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "null", "-"],
            capture_output=True, timeout=max(timeout, 120),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result.ok = False
        result.error = f"解码校验失败：{exc}"
        return result
    noise = _audio_only_noise((check.stderr or b"").decode("utf-8", "replace"))
    if check.returncode != 0 and noise:
        result.ok = False
        result.error = noise[:400] or "解码时报告了错误"
    return result


def describe(result: ProbeResult) -> str:
    if not result.checked:
        return "未校验（本机没有 ffprobe）"
    if not result.ok:
        return f"校验失败：{result.error}"
    return f"{result.format_name or '?'} / {result.codec or '?'} / {result.duration:.1f}s"
