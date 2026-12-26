"""QQ 音乐加密文件（QMC 全家桶）解密。

三层结构：

``QmcPlan``
    先只看"文件尾巴 + 头部样本"，决定用哪条路：v2（有 EKey）、v1（静态密钥）、
    还是暂时拿不到密钥。这一步很便宜，所以可以先给用户看结果再动手。
``QmcDecryptor``
    拿 Plan 去真正解密，支持分块流式写盘、进度回调、中途取消。
``decrypt_bytes`` / ``decrypt_file``
    给测试和小文件用的便捷封装。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from . import cipher
from .container import Footer, FooterError, TAIL_SIZE, parse_footer
from .ekey import EKeyError, derive_master_key
from .keysdb import KeyStore
from .sniff import sniff

#: 扩展名 → 解码后的一般格式（嗅探失败时的兜底）
EXT_FORMAT_HINT: dict[str, str] = {
    "mflac": "flac", "mflac0": "flac", "mflac1": "flac",
    "mgg": "ogg", "mgg0": "ogg", "mgg1": "ogg", "mggl": "ogg",
    "mmp4": "mp4",
    "qmcflac": "flac", "qmcogg": "ogg", "qmc0": "mp3", "qmc2": "ogg",
    "qmc3": "mp3", "qmc4": "ogg", "qmc6": "ogg", "qmc8": "ogg",
    "bkcmp3": "mp3", "bkcm4a": "m4a", "bkcflac": "flac", "bkcwav": "wav",
    "bkcape": "ape", "bkcogg": "ogg", "bkcwma": "wma",
    "tkm": "m4a",
    "666c6163": "flac", "6d7033": "mp3", "6f6767": "ogg",
    "6d3461": "m4a", "776176": "wav",
}

#: 走 QMC 解密的扩展名
QMC_EXTENSIONS: frozenset[str] = frozenset(EXT_FORMAT_HINT)

#: 头部样本大小（嗅探 + 试密钥都够用）
HEAD_SAMPLE = 0x10000


class DecryptError(RuntimeError):
    """解密失败；``hint`` 里放给人看的下一步建议。"""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


class NeedKeyError(DecryptError):
    """文件没有内嵌密钥，且当前没有可用的密钥来源。"""


@dataclass
class QmcPlan:
    """解密方案。"""

    mode: str                      # 'v2' | 'v1'
    footer: Footer | None
    data_size: int                 # 去掉尾巴后的音频数据长度
    ext: str                       # 预期输出扩展名
    master_key: bytes | None = None
    ekey: str | None = None
    ekey_source: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def cipher(self) -> cipher.StreamCipher | None:
        if self.mode == "v2" and self.master_key:
            return cipher.make_stream(self.master_key)
        return None

    @property
    def recognized(self) -> bool:
        """是否认得出这是 QQ 音乐的加密文件（认不出就说明根本不是这种格式）。"""
        return self.mode == "v1" or self.footer is not None


def _fmt_hint(ext: str) -> str:
    return EXT_FORMAT_HINT.get(ext.lower(), "bin")


def _probe_extension(cipher_obj: cipher.StreamCipher | None, sample: bytes,
                     ext_hint: str) -> str:
    """用样本判断输出格式；v1 时 cipher_obj 为 None。"""
    plain = cipher.v1_decrypt(sample) if cipher_obj is None else cipher_obj.decrypt(sample, 0)
    ext = sniff(plain)
    if ext and ext != "bin":
        return ext
    return _fmt_hint(ext_hint)


def _key_candidates(footer: Footer | None, *, ekey: str | None, store: KeyStore | None,
                    names: Iterable[str | None], try_all_keys: bool
                    ) -> list[tuple[str, str]]:
    """按优先级列出所有候选 EKey（去重，保持顺序）。"""
    out: list[tuple[str, str]] = []
    if ekey:
        out.append((ekey, "手动指定"))
    if footer is not None and footer.ekey:
        out.append((footer.ekey, "文件内嵌"))

    if store and len(store):
        extra = []
        if footer is not None:
            extra = [footer.extra.get("media_filename"), footer.extra.get("media_mid"),
                     footer.extra.get("mid")]
        hit = store.lookup(*names, *extra)
        if hit:
            out.append((hit, "密钥库按文件名/MID 命中"))
        if try_all_keys:
            out.extend((ekey_val, f"密钥库试解（{ident}）")
                       for ident, ekey_val in store.iter_keys())

    seen = set()
    unique = []
    for value, source in out:
        if value in seen:
            continue
        seen.add(value)
        unique.append((value, source))
    return unique


def make_plan(data_head: bytes, tail: bytes, total_size: int, *, ext_hint: str = "",
              ekey: str | None = None, store: KeyStore | None = None,
              name: str | None = None, try_all_keys: bool = True) -> QmcPlan:
    """根据头部/尾部样本决定怎么解。不会抛异常，失败信息写进 Plan 的 notes。"""
    notes: list[str] = []
    footer: Footer | None = None
    try:
        footer = parse_footer(tail)
    except FooterError as exc:
        notes.append(f"尾部解析失败：{exc}")
    if footer is not None:
        notes.append(f"尾部结构：{footer.describe()}")

    data_size = total_size - (footer.size if footer else 0)
    if data_size < 0:
        data_size = 0

    sample = data_head[:min(len(data_head), data_size or len(data_head))]
    candidates = _key_candidates(footer, ekey=ekey, store=store, names=[name],
                                 try_all_keys=try_all_keys)

    first_failure = ""
    for value, source in candidates:
        try:
            master = derive_master_key(value)
            obj = cipher.make_stream(master)
        except (EKeyError, ValueError) as exc:
            first_failure = first_failure or f"{source} 的 EKey 解不开：{exc}"
            continue
        probe = sniff(obj.decrypt(sample, 0))
        if probe and probe != "bin":
            notes.append(f"密钥来源：{source}；主密钥 {len(master)} 字节，"
                         f"密码 {obj.name}，输出 {probe}")
            return QmcPlan("v2", footer, data_size, probe, master, value, source, notes)
        # 解出来不是音频：可能是错的密钥，继续试下一个
        first_failure = first_failure or f"{source} 的密钥解出来不是音频"

    if candidates:
        notes.append(f"试过 {len(candidates)} 个 EKey 都没成功：{first_failure}")

    # 没有可用 EKey：退回 v1 静态密钥（老格式 / 普通音质文件走这条）
    v1_ext = sniff(cipher.v1_decrypt(sample)) if sample else None
    if v1_ext and v1_ext != "bin":
        notes.append("未使用 EKey，按 v1 静态密钥解出了可识别的音频")
        return QmcPlan("v1", footer, data_size, v1_ext, None, None, "v1 静态密钥", notes)

    if footer is None:
        notes.append("文件尾部没有可识别的元数据（不是已知的 QMC 结构）")
    elif footer.kind in ("STag", "PcV2MusicEx"):
        notes.append(f"{footer.kind} 只带元数据，本身不含 EKey")
    else:
        notes.append("尾部有元数据但没有可用的 EKey")
    notes.append("v1 静态密钥也没解出音频")
    return QmcPlan("v2", footer, max(data_size, len(sample)), _fmt_hint(ext_hint),
                   None, None, "", notes)


class QmcDecryptor:
    """一次性读入内存的小文件解密。"""

    def __init__(self, data: bytes, *, ext_hint: str = "", ekey: str | None = None,
                 store: KeyStore | None = None, name: str | None = None,
                 try_all_keys: bool = True):
        self.data = data
        self.plan = make_plan(
            data[:HEAD_SAMPLE], data[-TAIL_SIZE:], len(data),
            ext_hint=ext_hint, ekey=ekey, store=store, name=name,
            try_all_keys=try_all_keys,
        )

    def decrypt(self) -> tuple[bytes, str, QmcPlan]:
        plan = self.plan
        body = self.data[:plan.data_size]
        if plan.mode == "v1":
            return cipher.v1_decrypt(body), plan.ext, plan
        if not plan.master_key:
            if not plan.recognized:
                raise DecryptError("认不出这个文件：既不是已知的 QMC 结构，也不是 v1 静态密钥格式")
            raise NeedKeyError("这个文件没有可直接用的密钥", hint=_key_hint(plan))
        return plan.cipher.decrypt(body, 0), plan.ext, plan


def _key_hint(plan: QmcPlan) -> str:
    bits = ["用 -k/--ekey 指定 EKey", "或 -K/--keydb 指定 QQ 音乐密钥库（player_process_db）"]
    if plan.footer is not None and plan.footer.kind == "STag":
        bits.append("STag 文件可配合 --try-all-keys 用库里全部密钥试解")
    bits.append("Windows 上还可以用 --frida 借运行中的 QQ 音乐客户端解密")
    return "；".join(bits)


def decrypt_bytes(data: bytes, *, ext_hint: str = "", ekey: str | None = None,
                  store: KeyStore | None = None, name: str | None = None,
                  try_all_keys: bool = True) -> tuple[bytes, str, QmcPlan]:
    return QmcDecryptor(data, ext_hint=ext_hint, ekey=ekey, store=store, name=name,
                        try_all_keys=try_all_keys).decrypt()


ProgressFn = Callable[[int, int], None]
CancelFn = Callable[[], bool]


def decrypt_file(path: str | Path, out_path: str | Path, *, ekey: str | None = None,
                 store: KeyStore | None = None, try_all_keys: bool = True,
                 chunk_size: int = 4 << 20, progress: ProgressFn | None = None,
                 cancelled: CancelFn | None = None,
                 frida: bool = False) -> tuple[Path, str, QmcPlan]:
    """流式解密一个文件，返回 ``(输出路径, 扩展名, Plan)``。

    ``frida=True`` 时，如果内嵌/密钥库都拿不到密钥，会尝试借运行中的 QQ 音乐
    客户端解密（需要 Windows + 客户端在跑 + 已装 frida）。
    """
    src = Path(path)
    total = src.stat().st_size
    ext_hint = src.suffix.lstrip(".").lower()

    with src.open("rb") as fh:
        head = fh.read(HEAD_SAMPLE)
        tail_size = min(TAIL_SIZE, total)
        fh.seek(total - tail_size)
        tail = fh.read(tail_size)

    plan = make_plan(head, tail, total, ext_hint=ext_hint, ekey=ekey, store=store,
                     name=src.name, try_all_keys=try_all_keys)
    if plan.mode == "v1":
        cipher_obj = None
    else:
        if not plan.master_key:
            if frida:
                frida_ext = _try_frida(src, out_path, plan)
                if frida_ext:
                    return Path(out_path), frida_ext, plan
            if not plan.recognized:
                raise DecryptError(
                    "认不出这个文件：既不是已知的 QQ 音乐加密结构，"
                    "按 v1 静态密钥也解不出音频",
                    hint="请确认文件完整；如果是别的平台（如酷狗 KGM、酷我 KWM）的加密格式，"
                         "当前版本暂不支持",
                )
            if frida and plan.notes:
                # 把 Frida 兜底为什么没成功带出来，否则用户只看到一句"没有密钥"
                raise NeedKeyError(f"这个文件没有可直接用的密钥；Frida 兜底也没成功：{plan.notes[-1]}",
                                   hint=_key_hint(plan))
            raise NeedKeyError("这个文件没有可直接用的密钥", hint=_key_hint(plan))
        cipher_obj = plan.cipher

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with src.open("rb") as fh, out.open("wb") as dst:
        remaining = plan.data_size
        while remaining > 0:
            if cancelled and cancelled():
                dst.close()
                out.unlink(missing_ok=True)
                raise DecryptError("已取消")
            chunk = fh.read(min(chunk_size, remaining))
            if not chunk:
                break
            plain = cipher.v1_decrypt(chunk, written) if cipher_obj is None \
                else cipher_obj.decrypt(chunk, written)
            dst.write(plain)
            written += len(chunk)
            remaining -= len(chunk)
            if progress:
                progress(written, plan.data_size)
    if progress:
        progress(plan.data_size, plan.data_size)
    return out, plan.ext, plan


def _try_frida(src: Path, out_path: str | Path, plan: QmcPlan) -> str:
    """借客户端解密；成功返回扩展名，失败返回空串（原因写进 plan.notes）。"""
    from . import frida_bridge

    info = frida_bridge.status()
    if not info["frida_installed"] or not info["client_running"]:
        plan.notes.append(f"Frida 兜底不可用：{info['hint']}")
        return ""
    try:
        size = frida_bridge.decrypt_file(src, out_path)
    except Exception as exc:  # pragma: no cover - 依赖外部客户端
        plan.notes.append(f"Frida 借壳解密失败：{exc}")
        return ""
    try:
        with Path(out_path).open("rb") as fh:
            ext = sniff(fh.read(65536))
    except OSError as exc:
        plan.notes.append(f"Frida 输出读不出来：{exc}")
        return ""
    plan.notes.append(f"Frida 借壳解密成功（{size} 字节）")
    return ext or _fmt_hint(src.suffix.lstrip(".").lower())


# ---------------------------------------------------------------------------
# 生成样本 / 自检用的加密方向
# ---------------------------------------------------------------------------

def encrypt_v2(plain: bytes, master_key: bytes, *, footer: bytes = b"") -> bytes:
    """把普通音频包成 QMC v2（XOR 可逆，走同一个密码）。"""
    return cipher.make_stream(master_key).encrypt(plain, 0) + footer


def encrypt_v1(plain: bytes) -> bytes:
    """用 v1 静态密钥把普通音频"加密"回去（构造测试样本用）。"""
    return cipher.v1_decrypt(plain)


def build_footer_pc_v1(ekey: str) -> bytes:
    """构造 PC 经典尾巴：``ekey + 4 字节小端长度``。"""
    raw = ekey.encode("latin-1")
    return raw + len(raw).to_bytes(4, "little")


def build_footer_qtag(ekey: str, resource_id: int = 123456) -> bytes:
    """构造安卓 QTag 尾巴。"""
    csv = f"{ekey},{resource_id},2".encode("utf-8")
    return csv + len(csv).to_bytes(4, "big") + b"QTag"


def build_footer_stag(resource_id: int, media_mid: str) -> bytes:
    csv = f"{resource_id},2,{media_mid}".encode("utf-8")
    return csv + len(csv).to_bytes(4, "big") + b"STag"
