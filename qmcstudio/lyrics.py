"""歌词搜索与保存。

两个数据源，都是"公开只读接口"，不需要登录：

``qq``
    QQ 音乐。搜索走 ``smartbox_new.fcg``（联想搜索，不需要签名），
    歌词走 ``fcg_query_lyric_new.fcg``，返回 base64 编码的 LRC（可能带翻译）。
``netease``
    网易云音乐。搜索走 ``cloudsearch/pc``，歌词走 ``api/song/lyric``；
    直连失败时自动退回 ``weapi``（用 :mod:`qmcstudio.aes` 做 AES-CBC 加密）。

除此之外还有两件很实用的活：

* :func:`guess_from_name` —— 从 ``歌手 - 歌名.flac`` 这种文件名里猜歌名歌手；
* :func:`match_best` —— 把候选结果按标题+歌手相似度排序，批量场景下自动选。

歌词统一整理成 LRC 文本，可选把翻译合并成 ``原文 // 译文`` 的双语行。
"""

from __future__ import annotations

import base64
import difflib
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .aes import aes_cbc_encrypt, pkcs7_pad

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 12.0


class LyricError(RuntimeError):
    """网络或解析失败。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class SongHit:
    """一条搜索结果。"""

    source: str
    song_id: str
    title: str
    artists: str
    album: str = ""
    duration: int = 0
    score: float = 0.0

    def label(self) -> str:
        bits = [self.title]
        if self.artists:
            bits.append(f"- {self.artists}")
        if self.album:
            bits.append(f"《{self.album}》")
        return " ".join(bits)


@dataclass
class LyricDoc:
    """一份取到的歌词。"""

    source: str
    song_id: str
    lrc: str = ""
    translation: str = ""
    title: str = ""
    artists: str = ""
    extra: dict = field(default_factory=dict)

    def has_content(self) -> bool:
        return bool(self.lrc.strip())


# ---------------------------------------------------------------------------
# HTTP 小工具
# ---------------------------------------------------------------------------

def _request(url: str, *, data: dict | None = None, json_body: dict | None = None,
             headers: dict | None = None, timeout: float = DEFAULT_TIMEOUT,
             retries: int = 2) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdrs.update(headers or {})
    body: bytes | None = None
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")

    last_error: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=hdrs,
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    raise LyricError(f"请求失败：{url}（{last_error}）")


def _text(url: str, **kwargs) -> str:
    return _request(url, **kwargs).decode("utf-8", "replace")


def _unwrap_jsonp(text: str) -> str:
    """去掉 ``callback({...})`` 外壳。"""
    stripped = text.strip()
    start = stripped.find("(")
    end = stripped.rfind(")")
    if start > 0 and end > start:
        return stripped[start + 1:end]
    return stripped


# ---------------------------------------------------------------------------
# LRC 处理
# ---------------------------------------------------------------------------

_TIME_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_ID_TAG = re.compile(r"^\[(ti|ar|al|by|offset|re|ve|length):", re.IGNORECASE)


def normalize_lrc(text: str) -> str:
    """整理 LRC：去 BOM/CRLF、把时间戳补齐成 ``[mm:ss.xx]``。"""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")

    def fix(match: re.Match) -> str:
        minutes, seconds, frac = match.group(1), match.group(2), match.group(3) or "0"
        centi = frac[:2].ljust(2, "0")
        return f"[{int(minutes):02d}:{int(seconds):02d}.{centi}]"

    lines = []
    for raw in text.split("\n"):
        line = _TIME_TAG.sub(fix, raw).rstrip()
        if line.strip():
            lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


def has_timestamps(text: str) -> bool:
    return bool(_TIME_TAG.search(text or ""))


def _leading_tags(line: str) -> tuple[str, str]:
    """把行首连续的时间戳标签切出来，返回 ``(标签串, 剩余正文)``。"""
    pos = 0
    while True:
        match = _TIME_TAG.match(line, pos)
        if not match:
            break
        pos = match.end()
    return line[:pos], line[pos:]


def _split_lines(text: str) -> list[tuple[str, str]]:
    """拆成 ``[(时间戳, 文本)]``；无时间戳的行时间戳为空。"""
    out: list[tuple[str, str]] = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        tags = _TIME_TAG.findall(line)
        content = _TIME_TAG.sub("", line).strip()
        if tags:
            for minutes, seconds, frac in tags:
                centi = (frac or "0")[:2].ljust(2, "0")
                out.append((f"{int(minutes):02d}:{int(seconds):02d}.{centi}", content))
        else:
            out.append(("", content))
    return out


def merge_translation(lrc: str, translation: str, sep: str = " // ") -> str:
    """把翻译按时间戳合并进原文，生成双语 LRC。"""
    if not translation.strip():
        return lrc
    trans_map: dict[str, str] = {}
    for stamp, content in _split_lines(translation):
        if stamp and content:
            trans_map.setdefault(stamp, content)
    if not trans_map:
        return lrc

    lines: list[str] = []
    for line in lrc.replace("\r\n", "\n").rstrip("\n").split("\n"):
        prefix, content = _leading_tags(line)
        if prefix and content.strip():
            stamps = [f"{int(m):02d}:{int(s):02d}.{(f or '0')[:2].ljust(2, '0')}"
                      for m, s, f in _TIME_TAG.findall(prefix)]
            translated = next((trans_map[s] for s in stamps if trans_map.get(s)), "")
            if translated and translated != content.strip():
                lines.append(f"{prefix}{content.strip()}{sep}{translated}")
                continue
        lines.append(line)
    return "\n".join(lines) + "\n"


def from_qrc_like(text: str) -> str:
    """把 QQ 音乐的 "增强" 歌词（``[起始,时长]文本`` 或 JSON 数组）转成 LRC。"""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            entries = data.get("lyric") or data.get("lines") or []
            out = []
            for item in entries:
                if isinstance(item, (list, tuple)) and len(item) >= 4:
                    start, _duration, _flag, words = item[0], item[1], item[2], item[3]
                    out.append(f"{_ms_to_stamp(int(start))}{words}")
                elif isinstance(item, dict) and "text" in item:
                    out.append(f"{_ms_to_stamp(int(item.get('time', 0)))}{item['text']}")
            if out:
                return "\n".join(out) + "\n"
        except (ValueError, TypeError):
            pass

    if re.search(r"^\[\d+,\d+\]", stripped, re.MULTILINE):
        out = []
        for line in stripped.split("\n"):
            match = re.match(r"^\[(\d+),(\d+)\](.*)$", line)
            if match:
                out.append(f"{_ms_to_stamp(int(match.group(1)))}{match.group(3)}")
        if out:
            return "\n".join(out) + "\n"
    return ""


def _ms_to_stamp(ms: int) -> str:
    minutes, rest = divmod(max(ms, 0), 60000)
    seconds, millis = divmod(rest, 1000)
    return f"[{minutes:02d}:{seconds:02d}.{millis // 10:02d}]"


def _stamp_to_ms(minutes: str, seconds: str, frac: str | None) -> int:
    """``[mm:ss.xx]`` 的各段 → 毫秒。"""
    centi = (frac or "0").ljust(3, "0")[:3]
    return int(minutes) * 60000 + int(seconds) * 1000 + int(centi)


def auto_timestamp(text: str, *, interval: float = 2.0, start: float = 0.0) -> str:
    """把**没有时间戳**的纯文本歌词按固定间隔打上时间戳。

    用途：某些歌在平台上就是没有歌词，只能从别处复制一段纯文本过来。LRC 播放器
    大多需要时间戳才会滚动，所以这里按 ``interval`` 秒均分——不精确，但至少能动，
    之后可以用 :func:`shift_lrc` 整体校准。

    已经有时间戳的输入会原样规范化返回（不会重复打轴）。``[ti:]/[ar:]`` 这类
    元数据行会被保留在开头。
    """
    if not text or not text.strip():
        return ""
    if has_timestamps(text):
        return normalize_lrc(text)

    meta: list[str] = []
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        (meta if _ID_TAG.match(line) else lines).append(line)

    step = max(0.1, float(interval or 2.0))
    position = max(0.0, float(start or 0.0))
    out = list(meta)
    for line in lines:
        out.append(f"{_ms_to_stamp(int(round(position * 1000)))}{line}")
        position += step
    return "\n".join(out) + ("\n" if out else "")


def shift_lrc(lrc: str, seconds: float) -> str:
    """整体平移时间轴（秒，可正可负），小于 0 的时间夹到 0。

    用于"歌词整体快了/慢了"的校准；元数据行不受影响。
    """
    if not lrc or not lrc.strip():
        return ""
    offset = int(round(float(seconds or 0.0) * 1000))
    out: list[str] = []
    for line in lrc.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            out.append(line)
            continue

        def repl(match: re.Match) -> str:
            ms = _stamp_to_ms(match.group(1), match.group(2), match.group(3))
            return _ms_to_stamp(max(0, ms + offset))

        out.append(_TIME_TAG.sub(repl, line))
    text = "\n".join(out).rstrip("\n")
    return text + "\n" if text else ""


def read_lrc_file(path: str | Path) -> str:
    """读一个 LRC/TXT 文件，自动识别 UTF-8（含 BOM）、UTF-16、GB18030。"""
    data = Path(path).read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def attach_lrc(audio: str | Path, lrc_text: str, *, overwrite: bool = True,
               encoding: str = "utf-8", embed: bool = False) -> Path:
    """把歌词写成音频同目录同名的 ``.lrc``（QQ 音乐等客户端会优先读它）。

    ``embed=True`` 时同时写进音频标签（需要 :mod:`qmcstudio.tags` 支持该格式）。
    """
    path = Path(audio)
    target = path.with_suffix(".lrc")
    if target.exists() and not overwrite:
        raise FileExistsError(f"{target} 已存在")
    write_lrc(target, lrc_text, encoding)
    if embed:
        from .tags import read_tags, write_tags

        tags = read_tags(path)
        tags.lyrics = read_lrc_file(target)
        write_tags(path, tags)
    return target


def write_lrc(path: str | Path, text: str, encoding: str = "utf-8") -> Path:
    """写 LRC 文件（``utf-8`` / ``utf-8-sig`` / ``gbk``）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = normalize_lrc(text)
    if encoding.lower() in ("gbk", "gb2312", "gb18030"):
        p.write_bytes(payload.encode("gb18030", "replace"))
    else:
        p.write_bytes(payload.encode(encoding, "replace"))
    return p


# ---------------------------------------------------------------------------
# 文件名 / 标签 → 歌名歌手
# ---------------------------------------------------------------------------

_NOISE = re.compile(
    r"[\(\[]\s*(?:"
    r"高音质|无损|hi-?res|flac|mp3|320k|128k|vip|独家|试听|完整版|重制版|remaster(?:ed)?"
    r"|mqms\d*|official(?:\s*(?:video|audio|mv))?|mv|lyric\s*video"
    r")\s*[\)\]]",
    re.IGNORECASE,
)
_TRACK_PREFIX = re.compile(r"^\s*(?:cd\s*\d+\s*[-._]?\s*)?\d{1,3}\s*[-._、]\s*", re.IGNORECASE)
_TRACK_NOISE = re.compile(r"^(?:cd\s*\d+\s*[-._]?\s*)?\d{1,3}\s*[-._、]?\s+", re.IGNORECASE)
_FILE_JUNK = re.compile(r"[_]+")


def _strip_track_noise(text: str) -> str:
    """去掉"CD1-03"、"03 " 这类序号噪声，并压掉多余空格。"""
    cleaned = _TRACK_NOISE.sub("", text.strip())
    return re.sub(r"\s{2,}", " ", cleaned).strip(" .-_")


def guess_from_name(name: str) -> tuple[str, str]:
    """从文件名猜 ``(歌名, 歌手)``；猜不出歌手时返回空串。"""
    stem = Path(name).stem
    stem = _FILE_JUNK.sub(" ", stem)
    stem = _NOISE.sub("", stem)
    stem = _TRACK_PREFIX.sub("", stem).strip(" .-_")

    # 《歌名》形式
    match = re.match(r"^(?P<singer>.+?)\s*[《<](?P<title>.+?)[》>]\s*$", stem)
    if match:
        return match.group("title").strip(), match.group("singer").strip()

    for sep in (" - ", " – ", " — ", "-", "–"):
        if sep in stem:
            left, right = stem.split(sep, 1)
            left = _strip_track_noise(left.strip(" .-_"))
            right = _strip_track_noise(right.strip(" .-_"))
            if not left or not right:
                continue
            # "歌手 - 歌名" 是中文资源的主流约定
            return right, left
    return stem.strip(), ""


def _fold(text: str) -> str:
    """统一大小写/全半角/标点，便于比较。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[\s\u3000]+", "", text)
    text = re.sub(r"[’'`´ʹ\"“”‘’!！?？,，.。:：;；·・\-—_/\\()（）\[\]【】<>《》「」~～+&+]", "", text)
    return text


def similarity(a: str, b: str) -> float:
    """0~1 的相似度（先做归一化，再用 SequenceMatcher）。"""
    left, right = _fold(a), _fold(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    ratio = difflib.SequenceMatcher(None, left, right).ratio()
    if left in right or right in left:
        ratio = max(ratio, 0.82)
    return ratio


def match_best(hits: list[SongHit], title: str, artist: str = "") -> SongHit | None:
    """按标题+歌手相似度给候选打分并返回最佳项。"""
    if not hits:
        return None
    for hit in hits:
        title_sim = similarity(title, hit.title)
        artist_sim = similarity(artist, hit.artists) if artist else 0.0
        if artist and _fold(artist) and _fold(artist) in _fold(hit.artists):
            artist_sim = max(artist_sim, 0.9)
        hit.score = title_sim * (0.78 if artist else 1.0) + artist_sim * (0.22 if artist else 0.0)
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[0]


# ---------------------------------------------------------------------------
# QQ 音乐
# ---------------------------------------------------------------------------

class QQMusicLyrics:
    name = "qq"
    label = "QQ 音乐"

    SEARCH_URL = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg"
    LYRIC_URL = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
    REFERER = "https://y.qq.com/"

    def search(self, keyword: str, limit: int = 20) -> list[SongHit]:
        payload = _text(self.SEARCH_URL, data={
            "key": keyword, "format": "json", "g_tk": "5381",
            "inCharset": "utf-8", "outCharset": "utf-8",
            "platform": "yqq", "needNewCode": "0",
        }, headers={"Referer": self.REFERER})
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise LyricError(f"QQ 音乐搜索返回的不是 JSON：{payload[:120]}") from exc
        section = (data.get("data") or {}).get("song") or {}
        hits: list[SongHit] = []
        for item in section.get("itemlist") or []:
            mid = item.get("mid") or ""
            if not mid:
                continue
            hits.append(SongHit(
                source=self.name, song_id=mid,
                title=(item.get("name") or "").strip(),
                artists=(item.get("singer") or "").strip(),
            ))
            if len(hits) >= limit:
                break
        return hits

    def fetch(self, hit: SongHit | str) -> LyricDoc:
        song_id = hit.song_id if isinstance(hit, SongHit) else str(hit)
        payload = _text(self.LYRIC_URL, data={
            "callback": "MusicJsonCallback_lrc",
            "pcachetime": str(int(time.time() * 1000)),
            "songmid": song_id, "g_tk": "5381",
            "jsonpCallback": "MusicJsonCallback_lrc",
            "loginUin": "0", "hostUin": "0", "format": "jsonp",
            "inCharset": "utf8", "outCharset": "utf8", "notice": "0",
            "platform": "yqq", "needNewCode": "0",
        }, headers={"Referer": self.REFERER})

        try:
            data = json.loads(_unwrap_jsonp(payload))
        except json.JSONDecodeError as exc:
            raise LyricError("QQ 音乐歌词接口返回格式异常") from exc

        doc = LyricDoc(source=self.name, song_id=song_id)
        if isinstance(hit, SongHit):
            doc.title, doc.artists = hit.title, hit.artists
        doc.extra["retcode"] = data.get("retcode", data.get("code"))

        doc.lrc = _decode_qq_field(data.get("lyric"))
        doc.translation = _decode_qq_field(data.get("trans"))
        if doc.lrc and not has_timestamps(doc.lrc):
            converted = from_qrc_like(doc.lrc)
            if converted:
                doc.lrc = converted
        return doc


def _decode_qq_field(value) -> str:
    """QQ 音乐的歌词字段是 base64；偶发会直接给明文。"""
    if not value:
        return ""
    text = value.strip()
    try:
        raw = base64.b64decode(text, validate=True)
        decoded = raw.decode("utf-8", "replace")
        if "\ufffd" not in decoded or has_timestamps(decoded):
            return decoded
    except Exception:
        pass
    return text


# ---------------------------------------------------------------------------
# 网易云音乐
# ---------------------------------------------------------------------------

_NETEASE_MODULUS = (
    "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa7"
    "6d2e417629ec4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46b"
    "ee255932575cce10b424d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7"
)
_NETEASE_NONCE = "0CoJUm6Qyw8W8jud"
_NETEASE_IV = "0102030405060708"


class NeteaseLyrics:
    name = "netease"
    label = "网易云音乐"

    SEARCH_URL = "https://music.163.com/api/cloudsearch/pc"
    SEARCH_FALLBACK = "https://music.163.com/api/search/get"
    LYRIC_URL = "https://music.163.com/api/song/lyric"
    LYRIC_WEAPI = "https://music.163.com/weapi/song/lyric"
    REFERER = "https://music.163.com/"

    def search(self, keyword: str, limit: int = 20) -> list[SongHit]:
        hits: list[SongHit] = []
        try:
            payload = _text(self.SEARCH_URL, data={
                "s": keyword, "type": "1", "limit": str(limit),
                "offset": "0", "total": "true",
            }, headers={"Referer": self.REFERER})
            data = json.loads(payload)
            songs = ((data.get("result") or {}).get("songs")) or []
            hits = [self._hit(song) for song in songs]
        except (LyricError, json.JSONDecodeError):
            hits = []

        if not hits:
            payload = _text(self.SEARCH_FALLBACK, data={
                "s": keyword, "type": "1", "limit": str(limit), "offset": "0",
            }, headers={"Referer": self.REFERER})
            try:
                data = json.loads(payload)
            except json.JSONDecodeError as exc:
                raise LyricError("网易云搜索返回格式异常") from exc
            hits = [self._hit(song) for song in ((data.get("result") or {}).get("songs") or [])]
        return [h for h in hits if h.song_id][:limit]

    @staticmethod
    def _hit(song: dict) -> SongHit:
        artists = song.get("artists") or song.get("ar") or []
        names = []
        for artist in artists:
            if isinstance(artist, dict):
                names.append(str(artist.get("name") or ""))
            else:
                names.append(str(artist))
        album = song.get("album") or song.get("al") or {}
        return SongHit(
            source="netease",
            song_id=str(song.get("id") or ""),
            title=str(song.get("name") or "").strip(),
            artists="/".join(n for n in names if n),
            album=str((album or {}).get("name") or "") if isinstance(album, dict) else "",
            duration=int(song.get("duration") or song.get("dt") or 0),
        )

    def fetch(self, hit: SongHit | str) -> LyricDoc:
        song_id = hit.song_id if isinstance(hit, SongHit) else str(hit)
        doc = LyricDoc(source=self.name, song_id=song_id)
        if isinstance(hit, SongHit):
            doc.title, doc.artists = hit.title, hit.artists

        data: dict = {}
        errors = []
        for fetcher in (self._fetch_plain, self._fetch_weapi):
            try:
                data = fetcher(song_id)
                break
            except (LyricError, json.JSONDecodeError) as exc:
                errors.append(str(exc))
        if not data:
            raise LyricError("；".join(errors) or "网易云歌词接口无响应")

        doc.extra["nolyric"] = bool(data.get("nolyric"))
        doc.extra["uncollected"] = bool(data.get("uncollected"))
        doc.lrc = ((data.get("lrc") or {}).get("lyric") or "").strip()
        doc.translation = ((data.get("tlyric") or {}).get("lyric") or "").strip()
        if not doc.lrc:
            doc.lrc = ((data.get("klyric") or {}).get("lyric") or "").strip()
        return doc

    def _fetch_plain(self, song_id: str) -> dict:
        payload = _text(self.LYRIC_URL, data={
            "id": song_id, "lv": "-1", "kv": "-1", "tv": "-1",
        }, headers={"Referer": self.REFERER})
        return json.loads(payload)

    def _fetch_weapi(self, song_id: str) -> dict:
        body = {"id": song_id, "lv": -1, "kv": -1, "tv": -1, "csrf_token": ""}
        secret = "0123456789abcdef"
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        once = aes_cbc_encrypt(_NETEASE_NONCE.encode(), _NETEASE_IV.encode(), pkcs7_pad(raw))
        twice = aes_cbc_encrypt(secret.encode(), _NETEASE_IV.encode(), pkcs7_pad(once))
        enc_sec_key = _rsa_encrypt(secret)
        url = f"{self.LYRIC_WEAPI}?csrf_token="
        payload = _text(url, data={
            "params": base64.b64encode(twice).decode(),
            "encSecKey": enc_sec_key,
        }, headers={"Referer": self.REFERER})
        return json.loads(payload)


def _rsa_encrypt(text: str) -> str:
    """网易云 weapi 的 "加密" 环节：反转字符串后做 RSA 公钥运算，输出 256 位十六进制。"""
    reversed_text = text[::-1].encode("utf-8")
    message = int.from_bytes(reversed_text, "big")
    modulus = int(_NETEASE_MODULUS, 16)
    exponent = int("010001", 16)
    return format(pow(message, exponent, modulus), "x").rjust(256, "0")[-256:]


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

PROVIDERS = {
    QQMusicLyrics.name: QQMusicLyrics,
    NeteaseLyrics.name: NeteaseLyrics,
}

SOURCE_ALIASES = {
    "qq": "qq", "qqmusic": "qq", "qq音乐": "qq", "qq 音乐": "qq", "tencent": "qq",
    "netease": "netease", "ne": "netease", "163": "netease", "网易": "netease",
    "网易云": "netease", "网易云音乐": "netease", "wyy": "netease",
}


def get_provider(source: str):
    key = SOURCE_ALIASES.get((source or "").strip().lower())
    if not key:
        raise LyricError(f"未知歌词源：{source}（可选 qq / netease）")
    return PROVIDERS[key]()


def search(keyword: str, source: str = "qq", limit: int = 20) -> list[SongHit]:
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    return get_provider(source).search(keyword, limit=limit)


def fetch(song_id: str, source: str = "qq", hit: SongHit | None = None) -> LyricDoc:
    provider = get_provider(source)
    return provider.fetch(hit if hit is not None else song_id)


def fetch_with_translation(song_id: str, source: str = "qq",
                           hit: SongHit | None = None) -> LyricDoc:
    return fetch(song_id, source, hit)


def auto_find(title: str, artist: str = "", source: str = "qq",
              limit: int = 15, min_score: float = 0.55) -> tuple[SongHit, LyricDoc] | None:
    """按"歌名 + 歌手"自动搜一首并取歌词；相似度太低就放弃（宁缺毋滥）。"""
    keyword = f"{title} {artist}".strip() if artist else title
    hits = search(keyword, source=source, limit=limit)
    if not hits and artist:
        hits = search(title, source=source, limit=limit)
    best = match_best(hits, title, artist)
    if best is None or best.score < min_score:
        return None
    doc = fetch(best.song_id, source=source, hit=best)
    if not doc.has_content():
        return None
    return best, doc


def describe_hits(hits: list[SongHit]) -> str:
    """给命令行用的一行一条结果。"""
    return "\n".join(
        f"{i + 1:2d}. [{hit.score:.2f}] {hit.label()}" + (f"  ({hit.album})" if hit.album else "")
        for i, hit in enumerate(hits)
    )
