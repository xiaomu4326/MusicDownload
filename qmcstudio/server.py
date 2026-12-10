"""本地网页界面：一个零依赖的 HTTP 服务 + 单页前端。

只监听 127.0.0.1，所有 ``/api`` 请求都要带启动时生成的 token，避免别的网页
偷偷驱动本机的文件操作。

接口一览：
``GET  /``                    前端页面（内联 token）
``GET  /api/state``           环境信息 + 默认目录
``GET  /api/browse?path=``    列目录（给"选择文件夹"用）
``POST /api/scan``            扫描目录，返回会被处理的文件
``POST /api/convert``         建一个转换任务，返回 job id
``GET  /api/job/<id>``        任务状态（前端轮询）
``POST /api/job/<id>/cancel`` 取消任务
``POST /api/lyrics/search``   搜索歌词
``POST /api/lyrics/fetch``    取某首歌的歌词
``POST /api/lyrics/save``     把歌词存成 .lrc
``POST /api/lyrics/auto``     批量：扫目录 → 自动匹配歌词
``POST /api/reveal``          资源管理器里定位文件
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from . import frida_bridge, i18n, lyrics, probe
from .keysdb import KeyStore, guess_default_stores
from .kgm import ALL_EXTENSIONS as KUGOU_EXTENSIONS
from .qmc import QMC_EXTENSIONS
from .pipeline import (Options, classify, collect_audio_files, convert_file,
                       fetch_lyrics_for, lrc_path_for, scan)
from .tags import read_tags

#: 当前请求的语言（每个 HTTP 线程独立）
_request_lang = threading.local()


def current_lang() -> str:
    """本次请求使用的语言；没设置过就用环境变量/默认值。"""
    return getattr(_request_lang, "value", None) or i18n.detect()


def set_current_lang(value: str | None) -> str:
    code = i18n.normalize(value or i18n.detect())
    _request_lang.value = code
    return code


def msg(key: str, **variables) -> str:
    """按当前请求语言取一条接口提示。"""
    return i18n.t(key, current_lang(), **variables)


#: Handler 里用得顺手一点的别名
t_srv = msg


WEB_DIR = Path(__file__).with_name("web")
ASSET_DIR = WEB_DIR / "assets"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 关于页展示的项目信息（改仓库地址等只需要改这里）
PROJECT_INFO = {
    "name": "QMC Studio",
    "package": "qmcstudio",
    "repo": "https://github.com/xiaomu4326/MusicDownload",
    "developer": "近江汐莉",
    "model": {"name": "DeepSeek", "variant": "deepseek-flash",
              "harness": "DeepSeek Harness"},
    "license": {"name": "MIT + Additional Terms (non-commercial)",
                "spdx": "LicenseRef-MIT-NonCommercial",
                "url": "https://github.com/xiaomu4326/MusicDownload/blob/main/LICENSE"},
    "acknowledgements": [
        ("luyikk/qqmusic_decrypt", "https://github.com/luyikk/qqmusic_decrypt"),
        ("jitwxs/163MusicLyrics", "https://github.com/jitwxs/163MusicLyrics"),
        ("mzj3920/qqmusic-decrypt", "https://github.com/mzj3920/qqmusic-decrypt"),
        ("HowenXu/qmc-decrypt", "https://github.com/HowenXu/qmc-decrypt"),
        ("HRuiCcc/music-geshizhuanhuan", "https://github.com/HRuiCcc/music-geshizhuanhuan"),
        ("0x77fe/AudioDecrypt", "https://github.com/0x77fe/AudioDecrypt"),
        ("onavcn/kugou-audio-unlock", "https://github.com/onavcn/kugou-audio-unlock"),
        ("yllhwa/decrypt-mflac-frida", "https://github.com/yllhwa/decrypt-mflac-frida"),
    ],
}
MAX_BODY = 4 * 1024 * 1024


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------

class Job:
    """一个后台任务：转换一批文件，或者给一批文件找歌词。"""

    def __init__(self, kind: str, title: str = ""):
        self.id = secrets.token_hex(8)
        self.kind = kind
        self.title = title
        self.status = "queued"          # queued | running | done | failed | cancelled
        self.created = time.time()
        self.started = 0.0
        self.finished = 0.0
        self.total = 0
        self.done = 0
        self.current = ""
        self.current_progress = 0.0     # 0~1，当前文件
        self.items: list[dict] = []
        self.log: list[str] = []
        self.error = ""
        self.cancel_event = threading.Event()

    def add_log(self, text: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')}  {text}")
        if len(self.log) > 400:
            del self.log[:-400]

    def snapshot(self) -> dict:
        elapsed = (self.finished or time.time()) - (self.started or self.created)
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "current": self.current,
            "currentProgress": round(self.current_progress, 4),
            "items": self.items[-400:],
            "log": self.log[-200:],
            "error": self.error,
            "elapsed": round(elapsed, 1),
        }


class Jobs:
    """任务表（多线程访问，全部加锁）。"""

    def __init__(self, limit: int = 40):
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._limit = limit

    def create(self, job: Job) -> Job:
        with self._lock:
            self._jobs[job.id] = job
            if len(self._jobs) > self._limit:
                finished = [j for j in self._jobs.values() if j.status in ("done", "failed", "cancelled")]
                for old in sorted(finished, key=lambda j: j.created)[: len(self._jobs) - self._limit]:
                    self._jobs.pop(old.id, None)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)


# ---------------------------------------------------------------------------
# 应用状态
# ---------------------------------------------------------------------------

class AppState:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(18)
        self.jobs = Jobs()
        self._store: KeyStore | None = None
        self._store_loaded = False
        self._store_lock = threading.Lock()

    def store(self) -> KeyStore | None:
        with self._store_lock:
            if not self._store_loaded:
                self._store_loaded = True
                found = guess_default_stores()
                if found:
                    try:
                        self._store = KeyStore.from_path(found[0])
                    except Exception:  # noqa: BLE001 - 库坏了就当没有
                        self._store = None
            return self._store

    def state(self) -> dict:
        home = Path.home()
        defaults = [p for p in (home / "Music" / "VipSongsDownload", home / "Music",
                                home / "Downloads", home / "Desktop") if p.is_dir()]
        return {
            "version": __version__,
            "platform": sys.platform,
            "ffprobe": probe.available(),
            "frida": frida_bridge.status(),
            "keysdb": [str(p) for p in guess_default_stores()],
            "keyCount": len(self.store()) if self.store() else 0,
            "home": str(home),
            "suggestDirs": [str(p) for p in defaults],
            "lyricSources": [{"id": "qq", "label": "QQ 音乐"},
                             {"id": "netease", "label": "网易云音乐"}],
            "lang": i18n.detect(),
            "languages": i18n.LANGUAGES,
            "formats": {"qmc": sorted(QMC_EXTENSIONS),
                        "ncm": ["ncm"],
                        "kugou": sorted(KUGOU_EXTENSIONS)},
        }


STATE = AppState()


# ---------------------------------------------------------------------------
# 处理函数
# ---------------------------------------------------------------------------

def _opts_from(payload: dict) -> Options:
    store = STATE.store()
    if payload.get("keydb"):
        try:
            store = KeyStore.from_path(payload["keydb"])
        except Exception:  # noqa: BLE001
            store = STATE.store()
    conflict = payload.get("conflict") or "suffix"
    if conflict not in ("suffix", "skip", "overwrite"):
        conflict = "suffix"
    out_dir = (payload.get("outDir") or "").strip()
    return Options(
        out_dir=Path(out_dir).expanduser() if out_dir else None,
        recursive=bool(payload.get("recursive", True)),
        conflict=conflict,
        name_template=(payload.get("template") or "{artist} - {title}").strip()
                      or "{artist} - {title}",
        write_tags=bool(payload.get("writeTags", True)),
        transcode=(payload.get("transcode") or "").strip(),
        verify=bool(payload.get("verify", False)),
        ekey=(payload.get("ekey") or "").strip() or None,
        store=store,
        try_all_keys=bool(payload.get("tryAllKeys", True)),
        frida=bool(payload.get("frida", False)),
        kgg_keys=(payload.get("kggKeys") or "").strip() or None,
        delete_source=bool(payload.get("deleteSource", False)),
        keep_original_stem=bool(payload.get("keepName", False)),
    )


def api_browse(query: dict) -> dict:
    raw = (query.get("path") or [""])[0].strip()
    base = Path(raw).expanduser() if raw else Path.home()
    try:
        base = base.resolve()
    except OSError:
        base = Path.home()
    if not base.is_dir():
        base = Path.home()

    dirs, files = [], []
    try:
        with os.scandir(base) as entries:
            for entry in sorted(entries, key=lambda e: e.name.lower()):
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        dirs.append({"name": entry.name, "path": entry.path})
                    elif entry.is_file():
                        files.append({
                            "name": entry.name, "path": entry.path,
                            "size": entry.stat().st_size,
                        })
                except OSError:
                    continue
    except OSError as exc:
        return {"error": msg("srv.readFailed", err=exc), "path": str(base), "dirs": [], "files": []}

    parent = str(base.parent) if base.parent != base else ""
    return {"path": str(base), "parent": parent,
            "dirs": dirs[:400], "files": files[:400],
            "drives": _drives()}


def _drives() -> list[str]:
    if sys.platform != "win32":
        return ["/"]
    return [f"{letter}:\\" for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{letter}:\\").exists()]


def api_scan(payload: dict) -> dict:
    inputs = payload.get("paths") or []
    if isinstance(inputs, str):
        inputs = [inputs]
    paths = [p for p in (str(x).strip() for x in inputs) if p]
    if not paths:
        return {"files": [], "error": "请填写要扫描的目录"}
    files = scan(paths, recursive=bool(payload.get("recursive", True)))
    out = []
    for path in files:
        kind = classify(path)
        out.append({
            "path": str(path), "name": path.name,
            "size": path.stat().st_size if path.exists() else 0,
            "kind": kind, "note": _note_for(path, kind),
        })
    return {"files": out}


def _note_for(path: Path, kind: str) -> str:
    if kind == "ncm":
        return "网易云 NCM"
    if kind in ("kgm", "vpr", "kgg"):
        try:
            from . import kgm as kgm_mod

            with path.open("rb") as fh:
                header = kgm_mod.read_header(fh.read(0x200), kind,
                                             total_size=path.stat().st_size)
            return header.describe()
        except Exception as exc:  # noqa: BLE001
            return f"头部无法解析：{exc}"
    if kind == "plain":
        return "已经是可播放格式"
    if kind == "unsupported":
        return "暂不支持"
    try:
        from .container import parse_footer

        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - 1024))
            footer = parse_footer(fh.read(1024))
        return footer.describe() if footer else "无尾部元数据"
    except Exception:  # noqa: BLE001
        return "尾部无法解析"


def api_convert(payload: dict) -> dict:
    files = payload.get("files") or []
    if not files:
        return {"error": msg("srv.needFiles")}
    opts = _opts_from(payload)
    if opts.out_dir:
        try:
            opts.out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"error": msg("srv.outDirFailed", err=exc)}

    job = STATE.jobs.create(Job("convert", f"转换 {len(files)} 个文件"))
    job.items = [{"path": f, "name": Path(f).name, "status": "pending",
                  "message": "", "out": "", "notes": []} for f in files]
    job.total = len(files)

    def run() -> None:
        job.status = "running"
        job.started = time.time()
        job.add_log(f"输出目录：{opts.out_dir or '（与原文件同目录）'}")
        for index, item in enumerate(job.items):
            if job.cancel_event.is_set():
                item["status"] = "cancelled"
                continue
            path = item["path"]
            job.current = item["name"]
            job.current_progress = 0.0
            item["status"] = "running"

            def on_progress(done: int, total: int, _item=item) -> None:
                if total > 0:
                    _item["percent"] = round(done * 100 / max(total, 1), 1)
                    job.current_progress = min(1.0, done / max(total, 1))

            result = convert_file(path, opts, progress=on_progress,
                                  cancelled=job.cancel_event.is_set)
            item.update({
                "status": result.status,
                "message": result.message,
                "out": str(result.out) if result.out else "",
                "notes": result.notes[-8:],
                "percent": 100 if result.status == "converted" else item.get("percent", 0),
            })
            job.done = index + 1
            job.add_log(f"[{result.status}] {item['name']} → "
                        f"{Path(result.out).name if result.out else '-'} {result.message}")
        job.status = "cancelled" if job.cancel_event.is_set() else "done"
        job.finished = time.time()
        job.current = ""
        job.current_progress = 1.0
        job.add_log("任务结束")

    threading.Thread(target=_guarded(job, run), daemon=True).start()
    return {"jobId": job.id, "count": len(files)}


def _guarded(job: Job, func):
    """给任务线程套一层异常兜底，避免线程静默死掉而界面一直转圈。"""
    def wrapper() -> None:
        try:
            func()
        except Exception as exc:  # noqa: BLE001
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            job.finished = time.time()
            job.add_log("任务异常终止：" + job.error)
            traceback.print_exc()
    return wrapper


def api_lyrics_search(payload: dict) -> dict:
    keyword = (payload.get("keyword") or "").strip()
    source = payload.get("source") or "qq"
    limit = int(payload.get("limit") or 15)
    if not keyword:
        return {"hits": [], "error": "请输入关键词"}
    try:
        hits = lyrics.search(keyword, source=source, limit=limit)
    except lyrics.LyricError as exc:
        return {"hits": [], "error": str(exc)}
    return {"hits": [{"source": h.source, "id": h.song_id, "title": h.title,
                      "artists": h.artists, "album": h.album, "label": h.label()}
                     for h in hits]}


def api_lyrics_fetch(payload: dict) -> dict:
    song_id = str(payload.get("id") or "").strip()
    source = payload.get("source") or "qq"
    if not song_id:
        return {"error": msg("srv.needSongId")}
    try:
        doc = lyrics.fetch(song_id, source=source)
    except lyrics.LyricError as exc:
        return {"error": str(exc)}
    text = lyrics.normalize_lrc(doc.lrc)
    translation = lyrics.normalize_lrc(doc.translation)
    return {"lrc": text, "translation": translation,
            "title": doc.title, "artists": doc.artists,
            "hasTranslation": bool(translation),
            "hasContent": doc.has_content(), "extra": doc.extra}


def api_lyrics_save(payload: dict) -> dict:
    lrc = payload.get("lrc") or ""
    target = (payload.get("target") or "").strip()
    audio = (payload.get("audio") or "").strip()
    merge = bool(payload.get("mergeTranslation"))
    if not lrc.strip():
        return {"error": msg("srv.needLyrics")}
    if merge and payload.get("translation"):
        lrc = lyrics.merge_translation(lrc, payload["translation"])
    if not target:
        if not audio:
            return {"error": msg("srv.needSaveTarget")}
        target = str(lrc_path_for(Path(audio)))
    path = Path(target).expanduser()
    try:
        written = lyrics.write_lrc(path, lrc, payload.get("encoding") or "utf-8")
    except OSError as exc:
        return {"error": msg("srv.writeFailed", err=exc)}
    result = {"path": str(written)}
    if payload.get("embed") and audio:
        try:
            from .pipeline import apply_lyrics_to_tags

            apply_lyrics_to_tags(audio, written)
            result["embedded"] = True
        except Exception as exc:  # noqa: BLE001 - 嵌入失败不该推翻已写好的 lrc
            result["embedError"] = f"{type(exc).__name__}: {exc}"
    return result


def api_about() -> dict:
    """关于页需要的全部信息（版本、仓库、开发者、模型、许可、致谢）。"""
    return {
        "version": __version__,
        "name": PROJECT_INFO["name"],
        "package": PROJECT_INFO["package"],
        "repo": PROJECT_INFO["repo"],
        "developer": PROJECT_INFO["developer"],
        "model": PROJECT_INFO["model"],
        "license": PROJECT_INFO["license"],
        "stack": "python-stdlib",
        "formats": {
            "qmc": sorted(QMC_EXTENSIONS),
            "ncm": ["ncm"],
            "kugou": sorted(KUGOU_EXTENSIONS),
        },
        "acknowledgements": [{"name": name, "url": url}
                             for name, url in PROJECT_INFO["acknowledgements"]],
        "languages": i18n.LANGUAGES,
        "python": sys.version.split()[0],
    }


def api_license() -> dict:
    """返回 LICENSE 全文（关于页里展开显示）。"""
    for candidate in (PROJECT_ROOT / "LICENSE", PROJECT_ROOT / "LICENSE.md"):
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8")
            except OSError as exc:
                return {"error": msg("srv.readFailed", err=exc)}
            return {"text": text, "path": candidate.name,
                    "lines": len(text.splitlines())}
    return {"error": msg("srv.fileMissing")}


def api_i18n(query: dict) -> dict:
    """返回某种语言的全部界面文案（前端一次性取走）。"""
    requested = i18n.normalize((query.get("lang") or [i18n.DEFAULT_LANGUAGE])[0])
    return {
        "lang": requested,
        "languages": i18n.LANGUAGES,
        "texts": i18n.table(requested),
    }


def api_lyrics_import(payload: dict) -> dict:
    """从本地 LRC/TXT 文件读取歌词（界面的「导入」按钮）。"""
    raw = (payload.get("path") or "").strip()
    if not raw:
        return {"error": msg("srv.needPath")}
    path = Path(raw).expanduser()
    if not path.is_file():
        return {"error": msg("srv.fileMissing")}
    try:
        text = lyrics.read_lrc_file(path)
    except OSError as exc:
        return {"error": msg("srv.readFailed", err=exc)}
    lines = sum(1 for line in text.splitlines() if line.strip())
    return {"lrc": text, "lines": lines, "timed": lyrics.has_timestamps(text)}


def api_lyrics_wrap(payload: dict) -> dict:
    """纯文本歌词按固定间隔打时间戳。"""
    text = payload.get("text") or ""
    if not text.strip():
        return {"error": msg("srv.needLyrics")}
    try:
        interval = float(payload.get("interval") or 2.0)
        start = float(payload.get("start") or 0.0)
    except (TypeError, ValueError):
        return {"error": msg("srv.badNumber")}
    wrapped = lyrics.auto_timestamp(text, interval=interval, start=start)
    lines = sum(1 for line in wrapped.splitlines() if lyrics.has_timestamps(line))
    return {"lrc": wrapped, "lines": lines, "interval": interval, "start": start}


def api_lyrics_shift(payload: dict) -> dict:
    """整体平移时间轴。"""
    lrc = payload.get("lrc") or ""
    if not lrc.strip():
        return {"error": msg("srv.needLyrics")}
    try:
        seconds = float(payload.get("by") or 0.0)
    except (TypeError, ValueError):
        return {"error": msg("srv.badShift")}
    shifted = lyrics.shift_lrc(lrc, seconds)
    return {"lrc": shifted, "by": seconds}


def api_lyrics_auto(payload: dict) -> dict:
    paths = payload.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    paths = [p for p in (str(x).strip() for x in paths) if p]
    if not paths:
        return {"error": msg("srv.needPaths")}
    files = collect_audio_files(paths, recursive=bool(payload.get("recursive", True)))
    if not files:
        return {"error": msg("srv.noAudio")}

    opts = Options(
        with_lyrics=True,
        lyric_source=payload.get("source") or "qq",
        lyric_encoding=payload.get("encoding") or "utf-8",
        lyric_translation=bool(payload.get("translate", False)),
        lyric_overwrite=bool(payload.get("overwrite", False)),
        lyric_embed=bool(payload.get("embed", False)),
        lyric_min_score=float(payload.get("minScore") or 0.55),
    )
    job = STATE.jobs.create(Job("lyrics", f"匹配歌词 {len(files)} 首"))
    job.items = [{"path": str(f), "name": f.name, "status": "pending",
                  "message": "", "out": "", "notes": []} for f in files]
    job.total = len(files)

    def run() -> None:
        job.status = "running"
        job.started = time.time()
        for index, (file, item) in enumerate(zip(files, job.items)):
            if job.cancel_event.is_set():
                item["status"] = "cancelled"
                continue
            job.current = item["name"]
            item["status"] = "running"
            lrc, message, logs = fetch_lyrics_for(file, opts)
            if lrc:
                item.update({"status": "converted", "message": message,
                             "out": str(lrc), "notes": logs[-5:], "percent": 100})
                if opts.lyric_embed:
                    try:
                        from .pipeline import apply_lyrics_to_tags

                        apply_lyrics_to_tags(file, lrc)
                        item["notes"].append("已写入音频标签")
                    except Exception as exc:  # noqa: BLE001
                        item["notes"].append(f"写入标签失败：{exc}")
            else:
                item.update({"status": "failed", "message": message, "notes": logs[-5:]})
            job.done = index + 1
            job.add_log(f"{'✓' if lrc else '✗'} {item['name']}  {message}")
        job.status = "cancelled" if job.cancel_event.is_set() else "done"
        job.finished = time.time()
        job.current = ""
        job.add_log("任务结束")

    threading.Thread(target=_guarded(job, run), daemon=True).start()
    return {"jobId": job.id, "count": len(files)}


def api_preview(payload: dict) -> dict:
    """读一个音频文件的标签/时长，给界面显示"这首是谁的"。"""
    raw = (payload.get("path") or "").strip()
    if not raw:
        return {"error": msg("srv.needPath")}
    path = Path(raw).expanduser()
    if not path.exists():
        return {"error": msg("srv.fileMissing")}
    tags = read_tags(path)
    details = probe.probe(path)
    return {
        "name": path.name,
        "title": tags.title, "artist": tags.artist, "album": tags.album,
        "lrc": str(lrc_path_for(path)) if lrc_path_for(path).exists() else "",
        "duration": details.duration, "format": details.format_name, "codec": details.codec,
    }


def api_reveal(payload: dict) -> dict:
    raw = (payload.get("path") or "").strip()
    if not raw:
        return {"error": msg("srv.needPath")}
    path = Path(raw).expanduser()
    if not path.exists():
        return {"error": msg("srv.pathMissing")}
    try:
        if sys.platform == "win32":
            if path.is_dir():
                os.startfile(str(path))  # noqa: S606
            else:
                subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError as exc:
        return {"error": msg("srv.openFailed", err=exc)}
    return {"ok": True}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = f"QMCStudio/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- 基础工具 ---------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str,
              extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj: dict, status: int = 200) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, payload, "application/json; charset=utf-8")

    def _auth(self) -> bool:
        token = self.headers.get("X-QMC-Token", "")
        query = urllib.parse.urlparse(self.path).query
        if not token and query:
            token = (urllib.parse.parse_qs(query).get("token") or [""])[0]
        if secrets.compare_digest(token, STATE.token):
            return True
        self._json({"error": t_srv("srv.tokenInvalid")}, 403)
        return False

    def _request_lang(self, query: dict) -> str | None:
        """语言优先级：X-QMC-Lang 头 > ?lang= > 环境变量/默认。"""
        header = self.headers.get("X-QMC-Lang")
        if header:
            return header
        values = query.get("lang") or []
        return values[0] if values else None

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return  # 静音，避免刷屏

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        set_current_lang(self._request_lang(query))
        try:
            if route in ("/", "/index.html"):
                return self._serve_index()
            if route == "/api/i18n":
                return self._json(api_i18n(query))
            if route == "/api/state":
                if not self._auth():
                    return None
                return self._json(STATE.state())
            if route == "/api/browse":
                if not self._auth():
                    return None
                return self._json(api_browse(query))
            if route.startswith("/api/job/"):
                if not self._auth():
                    return None
                job_id = route.rsplit("/", 1)[-1]
                job = STATE.jobs.get(job_id)
                if not job:
                    return self._json({"error": t_srv("srv.jobMissing")}, 404)
                return self._json(job.snapshot())
            if route.startswith("/assets/"):
                return self._serve_asset(route[len("/assets/"):])
            if route in ("/favicon.ico", "/favicon.png"):
                return self._serve_asset("favicon.png")
            if route == "/api/about":
                if not self._auth():
                    return None
                return self._json(api_about())
            if route == "/api/license":
                if not self._auth():
                    return None
                return self._json(api_license())
            return self._json({"error": t_srv("srv.notFound")}, 404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        set_current_lang(self._request_lang(urllib.parse.parse_qs(parsed.query)))
        if not self._auth():
            return None
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._json({"error": t_srv("srv.tooLarge")}, 413)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self._json({"error": t_srv("srv.badJson")}, 400)

        handlers = {
            "/api/scan": api_scan,
            "/api/convert": api_convert,
            "/api/lyrics/search": api_lyrics_search,
            "/api/lyrics/fetch": api_lyrics_fetch,
            "/api/lyrics/save": api_lyrics_save,
            "/api/lyrics/import": api_lyrics_import,
            "/api/lyrics/wrap": api_lyrics_wrap,
            "/api/lyrics/shift": api_lyrics_shift,
            "/api/lyrics/auto": api_lyrics_auto,
            "/api/preview": api_preview,
            "/api/reveal": api_reveal,
        }
        if route.startswith("/api/job/") and route.endswith("/cancel"):
            job = STATE.jobs.get(route.split("/")[3])
            if not job:
                return self._json({"error": t_srv("srv.jobMissing")}, 404)
            job.cancel_event.set()
            job.add_log("收到取消请求")
            return self._json({"ok": True})

        handler = handlers.get(route)
        if handler is None:
            return self._json({"error": t_srv("srv.notFound")}, 404)
        try:
            return self._json(handler(payload))
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _serve_asset(self, relative: str) -> None:
        """只服务 ``web/assets`` 下的文件，绕路/隐藏文件一律 404。"""
        name = urllib.parse.unquote(relative or "")
        if not name or name.startswith(".") or any(sep in name for sep in ("/", "\\", "..")):
            return self._json({"error": t_srv("srv.notFound")}, 404)
        path = (ASSET_DIR / name).resolve()
        try:
            path.relative_to(ASSET_DIR.resolve())
        except ValueError:
            return self._json({"error": t_srv("srv.notFound")}, 404)
        if not path.is_file():
            return self._json({"error": t_srv("srv.notFound")}, 404)
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self._send(200, path.read_bytes(), content_type,
                   {"Cache-Control": "public, max-age=3600"})

    def _serve_index(self) -> None:
        page = WEB_DIR / "index.html"
        try:
            html = page.read_text(encoding="utf-8")
        except OSError as exc:
            return self._json({"error": f"前端文件丢了：{exc}"}, 500)
        html = html.replace("__QMC_TOKEN__", STATE.token)
        html = html.replace("__QMC_VERSION__", __version__)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def _open_browser(url: str, app_window: bool = False) -> None:
    if app_window and sys.platform == "win32":
        for exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"):
            if Path(exe).exists():
                try:
                    subprocess.Popen([exe, f"--app={url}", "--window-size=1280,900",
                                      "--user-data-dir=" + str(Path.home() / ".qmcstudio_browser")])
                    return
                except OSError:
                    continue
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True,
          app_window: bool = False) -> int:
    """启动服务并阻塞。返回进程退出码。"""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("[!] 注意：服务绑定在非本机地址，局域网内其他人也能访问")
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    url = f"http://{host}:{port}/"
    print("QMC Studio", __version__)
    print(f"  界面地址 : {url}")
    print(f"  访问令牌 : {STATE.token[:8]}…（已内联在页面里，正常打开即可）")
    print("  按 Ctrl+C 停止")
    if open_browser:
        threading.Timer(0.4, _open_browser, args=(url, app_window)).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - 便捷入口
    import argparse

    parser = argparse.ArgumentParser(prog="qmcstudio.server", description="启动 QMC Studio 网页界面")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--app-window", action="store_true")
    args = parser.parse_args(argv)
    return serve(args.host, args.port, not args.no_open, args.app_window)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
