"""EKey 来源管理：内嵌 → 手动指定 → 本地密钥库。

QQ 音乐不同下载渠道留的尾巴不一样：

* PC 经典下载（``.mflac`` / ``.mgg``）把 EKey 写在文件尾部，**离线就能解**；
* 安卓端有一部分只写 ``STag``（元数据），EKey 存在
  ``/data/data/com.tencent.qqmusic/databases/player_process_db``；
* PC 新客户端（``PcV2MusicEx``）只留 ``mid`` 和媒体文件名，密钥得另找。

所以这里除了读内嵌 EKey，还要能从密钥库里按文件名 / MID 反查，
并支持"拿库里所有密钥挨个试"这种救火手段。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: 已知的几种密钥表结构：(表名, 路径列, 密钥列)
_KEY_TABLES = (
    ("audio_file_ekey_table", "file_path", "ekey"),
    ("EKeyFileInfo", "filePath", "eKey"),
    ("p2p_cache_info_table", "file_id", "ekey"),
    ("download_ekey_table", "file_path", "ekey"),
)


class KeyStoreError(RuntimeError):
    pass


def _connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise KeyStoreError(f"密钥库不存在: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise KeyStoreError(f"打不开密钥库 {path}: {exc}") from exc
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def load_key_store(db_path: str | Path) -> list[tuple[str, str]]:
    """读出密钥库里全部 ``(标识, ekey)``；识别不了表结构就报错。"""
    conn = _connect(db_path)
    try:
        tables = _tables(conn)
        rows: list[tuple[str, str]] = []
        found = False
        for table, path_col, key_col in _KEY_TABLES:
            if table not in tables:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if path_col not in cols or key_col not in cols:
                continue
            found = True
            for ident, ekey in conn.execute(f"SELECT {path_col}, {key_col} FROM {table}"):
                if not ident or not ekey:
                    continue
                rows.append((Path(str(ident)).name, str(ekey).strip()))
        if not found:
            raise KeyStoreError(
                "密钥库里没有认识的密钥表（期望 audio_file_ekey_table / EKeyFileInfo / "
                "p2p_cache_info_table），可能不是 QQ 音乐的 player_process_db"
            )
        return rows
    finally:
        conn.close()


def load_key_file(path: str | Path) -> list[tuple[str, str]]:
    """读一个纯文本 EKey 列表：每行一个，``标识<TAB或空格>ekey`` 也支持。"""
    out: list[tuple[str, str]] = []
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            out.append((parts[0], parts[1].strip()))
        else:
            out.append((f"line{lineno}", line))
    return out


class KeyStore:
    """按文件名 / MID 查 EKey，也能把全部密钥交出来挨个试。"""

    def __init__(self, entries: list[tuple[str, str]] | None = None, source: str = ""):
        self.entries = entries or []
        self.source = source
        self._index: dict[str, str] = {}
        for ident, ekey in self.entries:
            self._index.setdefault(ident.lower(), ekey)

    @classmethod
    def from_path(cls, path: str | Path) -> "KeyStore":
        """按**内容**判断是 SQLite 还是文本，不靠扩展名。

        QQ 音乐安卓端的密钥库文件名是 ``player_process_db``，根本没有扩展名。
        """
        p = Path(path)
        if not p.exists():
            raise KeyStoreError(f"密钥文件不存在: {p}")
        try:
            with p.open("rb") as fh:
                head = fh.read(16)
        except OSError as exc:
            raise KeyStoreError(f"读不了密钥文件 {p}: {exc}") from exc
        if head.startswith(b"SQLite format 3\x00"):
            return cls(load_key_store(p), str(p))
        return cls(load_key_file(p), str(p))

    def __len__(self) -> int:
        return len(self.entries)

    def __bool__(self) -> bool:
        return bool(self.entries)

    def lookup(self, *names: str | None) -> str | None:
        """按候选名精确、再按子串反查 EKey。"""
        candidates = []
        for name in names:
            if not name:
                continue
            text = str(name).strip()
            if text and text not in candidates:
                candidates.append(text)
            base = Path(text).name
            if base and base not in candidates:
                candidates.append(base)

        for cand in candidates:
            hit = self._index.get(cand.lower())
            if hit:
                return hit

        # 子串匹配：media_mid / 歌曲 ID 常常出现在 file_id 里（如 AIM0000<mid>.mflac）
        lowered = [c.lower() for c in candidates if len(c) >= 8]
        if lowered:
            for ident, ekey in self.entries:
                low = ident.lower()
                if any(c in low for c in lowered):
                    return ekey
        return None

    def iter_keys(self):
        seen = set()
        for ident, ekey in self.entries:
            if ekey in seen:
                continue
            seen.add(ekey)
            yield ident, ekey


def guess_default_stores() -> list[Path]:
    """列出本机可能存在的密钥库候选路径（找不到就是空列表）。"""
    import os

    candidates: list[Path] = []
    home = Path.home()
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "Tencent" / "QQMusic"
        for name in ("player_process_db", "app_db", "ekey.db"):
            candidates.append(base / name)
    candidates.extend([
        home / "Music" / "VipSongsDownload" / "player_process_db",
        home / ".config" / "qmcstudio" / "ekeys.db",
    ])
    return [p for p in candidates if p.exists()]
