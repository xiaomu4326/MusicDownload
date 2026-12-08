"""转换流水线：扫描 → 解密 → 读标签 → 重命名 → 写标签/歌词 → 校验。

这一段是整个应用真正"干活"的地方，命令行和网页界面都只调它。
每个文件的结果是一个 :class:`FileResult`，带状态、耗时、日志，方便界面展示。
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .keysdb import KeyStore
from .kgm import (ALL_EXTENSIONS as KUGOU_EXTENSIONS, KgKeyMap, KggKeyError, KgmError,
                  decrypt_file as decrypt_kugou, detect_kind as detect_kugou)
from .lyrics import auto_find, guess_from_name, merge_translation, write_lrc
from .lyrics import LyricError
from .ncm import MAGIC as NCM_MAGIC
from .ncm import NcmError, decrypt_ncm_stream
from .probe import describe as describe_probe
from .probe import probe
from .qmc import (QMC_EXTENSIONS, DecryptError, NeedKeyError, QmcPlan, decrypt_file)
from .sniff import sniff
from .tags import AudioTags, TagError, read_tags, write_tags

#: 暂未支持的加密格式（酷我）。列出来是为了让扫描结果说清楚"为什么没转"
UNSUPPORTED_EXTS: frozenset[str] = frozenset({"kwm"})

#: 会被当作"加密音乐文件"处理的扩展名
ENCRYPTED_EXTS: frozenset[str] = (QMC_EXTENSIONS | KUGOU_EXTENSIONS
                                  | UNSUPPORTED_EXTS | {"ncm"})

#: 已知可以直接播放的格式（不加密）
PLAIN_EXTS: frozenset[str] = frozenset({
    "mp3", "flac", "ogg", "m4a", "aac", "wav", "ape", "wma", "mp4", "aiff", "opus", "dff",
})

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_BAD_NAME = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}

ProgressFn = "callable[[int, int], None] | None"


# ---------------------------------------------------------------------------
# 配置与结果
# ---------------------------------------------------------------------------

@dataclass
class Options:
    """一次转换任务的全部设置。"""

    out_dir: Path | None = None
    recursive: bool = True
    conflict: str = "suffix"            # suffix | skip | overwrite
    name_template: str = "{artist} - {title}"
    write_tags: bool = True             # 把解析出来的元数据写进输出文件
    embed_cover: bool = True
    transcode: str = ""                 # 例如 "mp3"，空表示不转码（需要 ffmpeg）
    verify: bool = False                # 用 ffprobe/ffmpeg 校验输出
    ekey: str | None = None
    store: KeyStore | None = None
    try_all_keys: bool = True
    frida: bool = False                 # 无密钥时借客户端解密（Windows）
    kgg_keys: str | None = None         # 酷狗 .kgg 的密钥库（kgg.key / ShareFileItems）
    kgg_cache: dict = field(default_factory=dict)
    delete_source: bool = False
    keep_original_stem: bool = False    # 保留原文件名（只换扩展名）

    # 歌词
    with_lyrics: bool = False
    lyric_source: str = "qq"
    lyric_encoding: str = "utf-8"
    lyric_translation: bool = False
    lyric_embed: bool = False           # 同时写进标签（ID3 USLT / FLAC LYRICS）
    lyric_min_score: float = 0.55
    lyric_overwrite: bool = False

    def clone(self, **changes) -> "Options":
        data = dict(self.__dict__)
        data.update(changes)
        return Options(**data)

    def kugou_keymap(self) -> KgKeyMap | None:
        """按需加载（并缓存）酷狗 ``.kgg`` 的密钥库。"""
        if not self.kgg_keys:
            return None
        cached = self.kgg_cache.get(self.kgg_keys)
        if cached is None:
            cached = KgKeyMap.from_file(self.kgg_keys)
            self.kgg_cache[self.kgg_keys] = cached
        return cached


@dataclass
class FileResult:
    """单个文件的处理结果。"""

    src: Path
    status: str = "pending"             # converted | skipped | failed | cancelled
    out: Path | None = None
    ext: str = ""
    message: str = ""
    notes: list[str] = field(default_factory=list)
    elapsed: float = 0.0
    lrc: Path | None = None
    probe: str = ""
    tags: AudioTags | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("converted", "skipped")


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------

def scan(inputs: list[str | Path], recursive: bool = True,
         exts: frozenset[str] | None = None) -> list[Path]:
    """把输入（文件或目录）展开成待处理文件列表，跳过隐藏文件与输出目录。"""
    wanted = exts if exts is not None else ENCRYPTED_EXTS
    found: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen or not path.is_file():
            return
        seen.add(key)
        found.append(path)

    for item in inputs:
        path = Path(item).expanduser()
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.glob("*")
            for child in iterator:
                if child.name.startswith("."):
                    continue
                if child.suffix.lstrip(".").lower() in wanted:
                    add(child)
        elif path.is_file():
            add(path)
    return found


def classify(path: Path) -> str:
    """返回 ``qmc`` / ``ncm`` / ``kgm`` / ``vpr`` / ``kgg`` / ``plain`` / ``unsupported``。"""
    ext = path.suffix.lstrip(".").lower()
    try:
        with path.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return "unsupported"
    if head[:8] == NCM_MAGIC:
        return "ncm"
    kugou = detect_kugou(head[:16], ext)
    if kugou:
        return kugou
    if ext in KUGOU_EXTENSIONS or ext in UNSUPPORTED_EXTS:
        # 扩展名像加密格式，但魔数对不上：别硬解，直接说清楚
        return "unsupported"
    if ext in QMC_EXTENSIONS or (sniff(head) is None and ext not in PLAIN_EXTS):
        return "qmc"
    if ext in PLAIN_EXTS:
        return "plain"
    return "unsupported" if sniff(head) is None else "plain"


# ---------------------------------------------------------------------------
# 命名
# ---------------------------------------------------------------------------

def sanitize(name: str, *, fallback: str = "track") -> str:
    """把字符串变成 Windows 上合法的文件名（不留非法字符、不做设备名）。"""
    cleaned = _ILLEGAL.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" .")
    if len(cleaned) > 140:
        cleaned = cleaned[:140].rstrip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.upper() in _BAD_NAME:
        cleaned = f"_{cleaned}"
    return cleaned


def render_name(template: str, tags: AudioTags, src: Path, index: int = 0) -> str:
    """按模板生成输出文件名主干（不含扩展名）。"""
    values = {
        "title": tags.title, "artist": tags.artist, "album": tags.album,
        "year": tags.year, "track": tags.track, "disc": tags.disc,
        "genre": tags.genre, "source": src.stem, "index": f"{index:02d}" if index else "",
    }
    try:
        text = template.format_map(_DefaultDict(values))
    except (KeyError, IndexError, ValueError):
        text = "{artist} - {title}".format_map(_DefaultDict(values))
    text = re.sub(r"\s*-\s*$", "", (text or "").strip())
    text = re.sub(r"^\s*-\s*", "", text)
    if not text.strip():
        text = src.stem
    return sanitize(text, fallback=sanitize(src.stem, fallback="track"))


class _DefaultDict(dict):
    """模板里出现未知字段时返回空串，而不是抛异常。"""

    def __missing__(self, key):  # noqa: D105
        return ""


def pick_output_path(out_dir: Path, stem: str, ext: str, *, conflict: str,
                     src: Path | None = None) -> Path:
    """处理重名：suffix 加序号 / skip 返回已存在的路径 / overwrite 直接覆盖。"""
    ext = ("." + ext) if ext else ""
    candidate = out_dir / f"{stem}{ext}"
    if not candidate.exists() or conflict == "overwrite":
        return candidate
    if conflict == "skip":
        return candidate
    index = 2
    while True:
        alt = out_dir / f"{stem} ({index}){ext}"
        if not alt.exists():
            return alt
        index += 1


# ---------------------------------------------------------------------------
# 单个文件
# ---------------------------------------------------------------------------

def _temp_path(final: Path) -> Path:
    final.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".qmc_tmp_", dir=str(final.parent))
    os.close(handle)
    return Path(name)


def human_size(num_bytes: int) -> str:
    """给人看的体积：123B / 45.6KB / 7.8MB。"""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024.0
    return f"{value:.1f}GB"


def convert_file(src: str | Path, opts: Options, *, progress=None, cancelled=None) -> FileResult:
    """转换一个文件。不抛异常，所有失败都折进 :class:`FileResult`。"""
    source = Path(src)
    started = time.perf_counter()
    result = FileResult(src=source)
    out_dir = Path(opts.out_dir) if opts.out_dir else source.parent

    def finish(status: str, message: str = "") -> FileResult:
        result.status = status
        result.message = message or result.message
        result.elapsed = time.perf_counter() - started
        return result

    kind = classify(source)
    if kind == "plain":
        return finish("skipped", "已经是可直接播放的格式，无需转换")
    if kind == "unsupported":
        ext = source.suffix.lstrip(".").upper() or "这种格式"
        return finish("failed", f"暂不支持 {ext}（当前支持 QQ 音乐 QMC、网易云 NCM、"
                                f"酷狗 KGM/KGMA/VPR/KGG）")

    tmp = _temp_path(out_dir / (sanitize(source.stem) + ".bin"))
    try:
        if kind in ("kgm", "vpr", "kgg"):
            try:
                keymap = opts.kugou_keymap()
            except KggKeyError as exc:
                return finish("failed", f"酷狗密钥库有问题：{exc}")
            kg = decrypt_kugou(source, tmp, keymap=keymap, progress=progress,
                               cancelled=cancelled)
            result.ext = kg.ext
            result.notes.extend(kg.notes)
        elif kind == "ncm":
            ncm_res = decrypt_ncm_stream(source, tmp, progress=progress, cancelled=cancelled)
            ext = ncm_res.ext
            result.ext = ext
            meta_tags = AudioTags(
                title=ncm_res.title, artist=ncm_res.artist, album=ncm_res.album,
                extra={},
            )
            if ncm_res.cover and opts.embed_cover:
                meta_tags.cover = _guess_mime(ncm_res.cover)
            result.notes.append(f"NCM：{ncm_res.title or '未知标题'} / {ncm_res.artist or '未知歌手'}")
            if meta_tags.is_meaningful() and opts.write_tags:
                try:
                    write_tags(tmp, meta_tags.merge(read_tags(tmp)))
                    result.notes.append("已写入元数据")
                except TagError as exc:
                    result.notes.append(f"元数据写入跳过：{exc}")
        else:
            out, ext, plan = decrypt_file(
                source, tmp, ekey=opts.ekey, store=opts.store,
                try_all_keys=opts.try_all_keys, progress=progress, cancelled=cancelled,
                frida=opts.frida,
            )
            tmp = Path(out)
            result.ext = ext
            result.notes.extend(plan.notes)
            _annotate_plan(result, plan)

        tags = read_tags(tmp)
        result.tags = tags

        # 临时文件本来没有扩展名；补上真实格式的后缀，转码/外部工具才不会认错
        if result.ext and tmp.suffix.lstrip(".").lower() != result.ext:
            renamed = tmp.with_name(tmp.name + "." + result.ext)
            os.replace(tmp, renamed)
            tmp = renamed

        if opts.transcode:
            tmp, transcode_ext, note = _transcode(tmp, opts.transcode)
            result.ext = transcode_ext
            result.notes.append(note)

        # ---- 决定输出文件名 ----
        if opts.keep_original_stem or not tags.is_meaningful():
            stem = sanitize(source.stem)
        else:
            stem = render_name(opts.name_template, tags, source)
        final = pick_output_path(out_dir, stem, result.ext, conflict=opts.conflict, src=source)

        if final.exists() and opts.conflict == "skip":
            result.out = final
            return finish("skipped", f"目标已存在，跳过：{final.name}")

        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, final)
        result.out = final

        if opts.verify:
            details = probe(final, decode=True)
            result.probe = describe_probe(details)
            result.notes.append(f"校验：{result.probe}")
            if not details.ok:
                result.status = "failed"
                result.message = f"输出无法正常解码：{details.error}"
                result.elapsed = time.perf_counter() - started
                return result

        if opts.delete_source:
            try:
                source.unlink()
                result.notes.append("已删除加密源文件")
            except OSError as exc:
                result.notes.append(f"删除源文件失败：{exc}")

        return finish("converted", human_size(final.stat().st_size))

    except NeedKeyError as exc:
        result.notes.append(str(exc))
        if exc.hint:
            result.notes.append(f"可用办法：{exc.hint}")
        return finish("failed", "缺少解密密钥")
    except KggKeyError as exc:
        result.notes.append(str(exc))
        result.notes.append("可用办法：用 --kgg-keys 指定酷狗客户端的密钥库"
                            "（kgg.key，需含 ShareFileItems 表）；"
                            "或者先让客户端导出，再转 .kgm/.kgma（这两种不需要密钥库）")
        return finish("failed", "`.kgg` 缺少对应密钥")
    except (KgmError, DecryptError, NcmError, TagError, OSError, ValueError) as exc:
        return finish("failed", f"{type(exc).__name__}: {exc}")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _annotate_plan(result: FileResult, plan: QmcPlan) -> None:
    """把 Plan 的关键信息转成一句人话，写进 notes。"""
    if plan.footer is not None:
        result.notes.append(f"容器：{plan.footer.kind}")
    if plan.ekey and plan.ekey_source:
        result.notes.append(f"密钥：{plan.ekey_source}")


def _guess_mime(data: bytes) -> tuple[str, bytes]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", data
    if data[:2] == b"\xff\xd8":
        return "image/jpeg", data
    return "image/jpeg", data


def _transcode(tmp: Path, target: str) -> tuple[Path, str, str]:
    """用 ffmpeg 转码（可选功能；没有 ffmpeg 就保留原样）。

    返回 ``(新文件路径, 扩展名, 说明)``；失败时原路径原样返回，绝不丢文件。
    """
    ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    target = target.lower().lstrip(".")
    src_ext = tmp.suffix.lstrip(".")
    if not ffmpeg:
        return tmp, src_ext, "未找到 ffmpeg，跳过转码"
    codec_args = {
        "mp3": ["-c:a", "libmp3lame", "-b:a", "320k"],
        "flac": ["-c:a", "flac"],
        "aac": ["-c:a", "aac", "-b:a", "256k"],
        "m4a": ["-c:a", "aac", "-b:a", "256k"],
        "wav": ["-c:a", "pcm_s16le"],
        "opus": ["-c:a", "libopus", "-b:a", "192k"],
    }.get(target)
    if not codec_args:
        return tmp, src_ext, f"不支持的转码目标：{target}"

    import subprocess

    dst = tmp.with_suffix("." + target)
    try:
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp),
                        *codec_args, str(dst)], check=True, capture_output=True, timeout=1200)
    except (subprocess.SubprocessError, OSError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        return tmp, src_ext, f"转码失败（保留原格式）：{detail.decode('utf-8', 'replace')[:120]}"
    if not dst.exists():
        return tmp, src_ext, "转码没有产出文件，保留原格式"
    tmp.unlink(missing_ok=True)
    return dst, target, f"已转码 {src_ext} → {target}"


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------

def convert_many(items: list[Path], opts: Options, *, progress=None,
                 on_result=None, cancelled=None):
    """逐个转换，边跑边把结果交给 ``on_result``（网页界面用它实时刷新）。"""
    total = len(items)
    for index, path in enumerate(items, 1):
        if cancelled and cancelled():
            break
        if progress:
            progress(index - 1, total, path)
        result = convert_file(path, opts, cancelled=cancelled)
        if on_result:
            on_result(index, total, result)


# ---------------------------------------------------------------------------
# 歌词
# ---------------------------------------------------------------------------

def lrc_path_for(audio: Path) -> Path:
    return audio.with_suffix(".lrc")


def fetch_lyrics_for(audio: str | Path, opts: Options) -> tuple[Path | None, str, list[str]]:
    """为一个音频文件找歌词并写 ``.lrc``；返回 ``(lrc 路径, 说明, 日志)``。"""
    path = Path(audio)
    logs: list[str] = []
    target = lrc_path_for(path)
    if target.exists() and not opts.lyric_overwrite:
        return target, "已存在同名 LRC，跳过（要覆盖请打开覆盖选项）", logs

    tags = read_tags(path)
    title, artist = tags.title, tags.artist
    if not title:
        guessed_title, guessed_artist = guess_from_name(path.name)
        title, artist = guessed_title, guessed_artist
        logs.append(f"文件名解析：{title!r} / {artist!r}")
    if not title:
        return None, "认不出歌名，无法搜索", logs

    try:
        found = auto_find(title, artist, source=opts.lyric_source,
                          min_score=opts.lyric_min_score)
    except LyricError as exc:
        logs.append(str(exc))
        return None, f"歌词接口出错：{exc}", logs

    if not found:
        return None, f"没搜到足够匹配的歌词（{title} / {artist}）", logs

    hit, doc = found
    text = doc.lrc
    if opts.lyric_translation and doc.translation:
        text = merge_translation(text, doc.translation)
        logs.append("已合并翻译成双语")
    written = write_lrc(target, text, opts.lyric_encoding)
    logs.append(f"来源：{hit.source} #{hit.song_id} 匹配度 {hit.score:.2f}")
    return written, f"{hit.label()}（{hit.score:.2f}）", logs


def apply_lyrics_to_tags(audio: str | Path, lrc: Path) -> None:
    """把 LRC 内容写进音频标签（ID3 USLT / FLAC LYRICS）。"""
    path = Path(audio)
    text = lrc.read_text(encoding="utf-8-sig", errors="replace")
    tags = read_tags(path)
    tags.lyrics = text
    write_tags(path, tags)


def collect_audio_files(inputs: list[str | Path], recursive: bool = True) -> list[Path]:
    """收集可以被写歌词的音频文件（含解密后的普通格式）。"""
    return scan(inputs, recursive=recursive, exts=PLAIN_EXTS)
