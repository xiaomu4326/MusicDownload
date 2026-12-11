"""命令行入口：``python -m qmcstudio <命令>``。

设计取向是"给脚本和终端用"：默认零依赖、输出可读、退出码明确。
网页界面走 ``serve`` 子命令，两者共用同一套 pipeline。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .keysdb import KeyStore, KeyStoreError, guess_default_stores
from .lyrics import (LyricError, attach_lrc, auto_timestamp, fetch, get_provider,
                     merge_translation, normalize_lrc, read_lrc_file, search, shift_lrc,
                     has_timestamps, write_lrc)
from .pipeline import (ENCRYPTED_EXTS, Options, classify, collect_audio_files, convert_file,
                       fetch_lyrics_for, scan)
from .qmc import DecryptError, NeedKeyError
from .sniff import sniff


# ---------------------------------------------------------------------------
# 输出小工具
# ---------------------------------------------------------------------------

def _setup_console() -> None:
    """Windows 控制台默认 GBK，直接 print 日文/emoji 会炸，这里统一成 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


_MARK = {"converted": "✓", "skipped": "·", "failed": "✗", "cancelled": "-"}


def say(message: str = "") -> None:
    print(message, flush=True)


def _size(num_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num_bytes < 1024 or unit == "GB":
            return f"{num_bytes:.0f}{unit}" if unit == "B" else f"{num_bytes:.1f}{unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f}GB"


class Progress:
    """单行百分比进度（只在 tty 上刷新，重定向到文件时不刷屏）。"""

    def __init__(self, enabled: bool):
        self.enabled = enabled and sys.stdout.isatty()
        self.last = -1

    def __call__(self, done: int, total: int) -> None:
        if not self.enabled or total <= 0:
            return
        percent = int(done * 100 / total)
        if percent == self.last:
            return
        self.last = percent
        sys.stdout.write(f"\r    解密中 {percent:3d}%  ")
        sys.stdout.flush()
        if percent >= 100:
            sys.stdout.write("\r" + " " * 24 + "\r")
            sys.stdout.flush()


# ---------------------------------------------------------------------------
# 密钥库
# ---------------------------------------------------------------------------

def _load_store(path: str | None) -> KeyStore | None:
    if not path:
        found = guess_default_stores()
        if found:
            say(f"[i] 自动发现密钥库：{found[0]}")
            path = str(found[0])
        else:
            return None
    try:
        store = KeyStore.from_path(path)
    except KeyStoreError as exc:
        say(f"[!] 密钥库加载失败：{exc}")
        return None
    say(f"[i] 密钥库：{path}（{len(store)} 条）")
    return store


# ---------------------------------------------------------------------------
# convert
# ---------------------------------------------------------------------------

def _build_options(args) -> Options:
    return Options(
        out_dir=Path(args.out).expanduser() if args.out else None,
        recursive=not args.no_recursive,
        conflict=args.conflict,
        name_template=args.template,
        write_tags=not args.no_tags,
        transcode=args.transcode or "",
        verify=args.verify,
        ekey=args.ekey,
        store=_load_store(args.keydb),
        try_all_keys=not args.no_try_all,
        kgg_keys=args.kgg_keys,
        delete_source=args.delete_source,
        keep_original_stem=args.keep_name,
        with_lyrics=args.lrc,
        lyric_source=args.lrc_source,
        lyric_encoding=args.lrc_encoding,
        lyric_translation=args.lrc_translate,
        lyric_embed=args.embed_lyric,
        lyric_overwrite=args.lrc_overwrite,
        frida=args.frida,
    )


def cmd_convert(args) -> int:
    inputs = args.inputs or ["."]
    files = scan(inputs, recursive=not args.no_recursive)
    if not files:
        say("没有找到需要转换的文件。")
        say(f"支持的后缀：{', '.join(sorted(ENCRYPTED_EXTS))}")
        return 0

    opts = _build_options(args)
    if args.out:
        say(f"[i] 输出目录：{Path(args.out).expanduser()}")
    else:
        say("[i] 输出目录：与原文件相同")
    say(f"[i] 共 {len(files)} 个文件")
    say("")

    counts = {"converted": 0, "skipped": 0, "failed": 0}
    started = time.perf_counter()
    for index, path in enumerate(files, 1):
        progress = Progress(not args.quiet)
        result = convert_file(path, opts, progress=progress)
        counts[result.status] = counts.get(result.status, 0) + 1
        mark = _MARK.get(result.status, "?")
        out = result.out.name if result.out else "-"
        say(f"[{mark}] ({index}/{len(files)}) {path.name}")
        say(f"      → {out}  {result.message}")
        if args.verbose and result.notes:
            for note in result.notes:
                say(f"      · {note}")

        if opts.with_lyrics and result.status == "converted" and result.out:
            lrc, message, logs = fetch_lyrics_for(result.out, opts)
            if lrc:
                say(f"      ♪ 歌词：{message}")
                if opts.lyric_embed:
                    from .pipeline import apply_lyrics_to_tags

                    try:
                        apply_lyrics_to_tags(result.out, lrc)
                        say("      ♪ 已写入音频标签")
                    except Exception as exc:  # noqa: BLE001 - 单文件失败不该中断
                        say(f"      ! 歌词写入标签失败：{exc}")
            else:
                say(f"      · 歌词：{message}")
            for log in logs:
                if args.verbose:
                    say(f"        {log}")

    elapsed = time.perf_counter() - started
    say("")
    say(f"完成：成功 {counts['converted']}，跳过 {counts['skipped']}，"
        f"失败 {counts['failed']}，用时 {elapsed:.1f}s")
    return 0 if counts["failed"] == 0 else 1


def cmd_scan(args) -> int:
    files = scan(args.inputs or ["."], recursive=not args.no_recursive)
    if not files:
        say("没找到可处理的文件。")
        return 0
    say(f"{'文件':<44}{'类型':<12}{'大小':>10}  说明")
    say("-" * 96)
    for path in files:
        kind = classify(path)
        try:
            with path.open("rb") as fh:
                head = fh.read(65536)
        except OSError as exc:
            say(f"{path.name:<44}{'读失败':<12}{'':>10}  {exc}")
            continue
        note = ""
        if kind in ("kgm", "vpr", "kgg"):
            from . import kgm as kgm_mod

            try:
                kg = kgm_mod.read_header(head, kind, total_size=path.stat().st_size)
                note = kg.describe()
            except Exception as exc:  # noqa: BLE001 - 扩展名像酷狗但头部不是，如实说
                note = f"头部无法解析：{exc}"
        elif kind == "qmc":
            from .container import parse_footer

            tail = b""
            try:
                with path.open("rb") as fh:
                    fh.seek(max(0, path.stat().st_size - 1024))
                    tail = fh.read(1024)
                footer = parse_footer(tail)
                note = footer.describe() if footer else "无尾部元数据（可能走 v1 静态密钥）"
            except Exception as exc:  # noqa: BLE001
                note = f"尾部解析失败：{exc}"
        elif kind == "ncm":
            note = "网易云 NCM"
        elif kind == "plain":
            note = f"可直接播放（{sniff(head) or '?'}）"
        else:
            note = "暂不支持"
        say(f"{path.name:<44}{kind:<12}{_size(path.stat().st_size):>10}  {note}")
    return 0


# ---------------------------------------------------------------------------
# lyrics
# ---------------------------------------------------------------------------

def cmd_lyrics(args) -> int:
    if args.action == "search":
        hits = search(args.keyword, source=args.source, limit=args.limit)
        if not hits:
            say("没有搜索结果。")
            return 1
        for index, hit in enumerate(hits, 1):
            say(f"{index:2d}. {hit.label()}"
                + (f"  《{hit.album}》" if hit.album else "")
                + f"   [{hit.song_id}]")
        return 0

    if args.action == "show":
        doc = fetch(args.id, source=args.source)
        if not doc.has_content():
            say("没取到歌词（可能这首歌没有歌词）。")
            return 1
        text = normalize_lrc(doc.lrc)
        if args.translate and doc.translation:
            text = merge_translation(text, doc.translation)
        say(text)
        return 0

    if args.action == "fetch":
        doc = fetch(args.id, source=args.source)
        if not doc.has_content():
            say("没取到歌词。")
            return 1
        text = normalize_lrc(doc.lrc)
        if args.translate and doc.translation:
            text = merge_translation(text, doc.translation)
        target = Path(args.out) if args.out else Path(f"{args.id}.lrc")
        write_lrc(target, text, args.encoding)
        say(f"已保存：{target}")
        return 0

    if args.action == "wrap":
        source = args.keyword or (args.inputs[0] if args.inputs else "")
        if not source:
            say("请给它一个纯文本歌词文件，例如：qmcstudio lyrics wrap 歌词.txt -o 歌名.lrc")
            return 2
        path = Path(source).expanduser()
        if not path.is_file():
            say(f"文件不存在：{path}")
            return 2
        text = read_lrc_file(path)
        lrc = auto_timestamp(text, interval=args.interval, start=args.start)
        if not lrc:
            say("这个文件里没有可用的歌词文本。")
            return 1
        target = Path(args.out).expanduser() if args.out else path.with_suffix(".lrc")
        write_lrc(target, lrc, args.encoding)
        lines = sum(1 for line in lrc.splitlines() if has_timestamps(line))
        say(f"已生成：{target}（{lines} 行，间隔 {args.interval:g}s，起点 {args.start:g}s）")
        say("提示：时间轴是均分的，播放后用 `lyrics shift` 整体校准，或到界面里微调。")
        return 0

    if args.action == "shift":
        source = args.keyword or (args.inputs[0] if args.inputs else "")
        if not source:
            say("请给它一个 LRC 文件，例如：qmcstudio lyrics shift 歌名.lrc --by -0.4")
            return 2
        path = Path(source).expanduser()
        if not path.is_file():
            say(f"文件不存在：{path}")
            return 2
        lrc = shift_lrc(read_lrc_file(path), args.by)
        target = Path(args.out).expanduser() if args.out else path
        write_lrc(target, lrc, args.encoding)
        say(f"已{('原地' if target == path else '')}写入：{target}（平移 {args.by:+g}s）")
        return 0

    if args.action == "attach":
        args_list = ([args.keyword] if args.keyword else []) + list(args.inputs)
        if len(args_list) < 2:
            say("用法：qmcstudio lyrics attach 歌曲.flac 歌词.lrc [--embed]")
            return 2
        audio, lrc_path = Path(args_list[0]).expanduser(), Path(args_list[1]).expanduser()
        if not audio.is_file():
            say(f"音频文件不存在：{audio}")
            return 2
        if not lrc_path.is_file():
            say(f"歌词文件不存在：{lrc_path}")
            return 2
        try:
            target = attach_lrc(audio, read_lrc_file(lrc_path),
                                overwrite=args.overwrite, encoding=args.encoding,
                                embed=args.embed)
        except FileExistsError:
            say(f"{audio.with_suffix('.lrc')} 已存在；要覆盖请加 --overwrite")
            return 1
        except Exception as exc:  # noqa: BLE001 - 单文件失败不该中断
            say(f"写入失败：{exc}")
            return 1
        say(f"已写入：{target}")
        if args.embed:
            say("已同时写进音频标签")
        return 0

    if args.action == "apply":
        # 位置参数在这里指的是"音频文件/目录"，第一个可能被 keyword 吃掉
        targets = []
        if args.keyword:
            targets.append(args.keyword)
        targets.extend(args.inputs)
        if not targets:
            say("请指定音频文件或目录，例如：qmcstudio lyrics apply D:\\Music\\out --translate")
            return 2
        files = collect_audio_files(targets, recursive=not args.no_recursive)
        if not files:
            say("没找到音频文件。")
            return 0
        opts = Options(with_lyrics=True, lyric_source=args.source,
                       lyric_encoding=args.encoding, lyric_translation=args.translate,
                       lyric_overwrite=args.overwrite, lyric_embed=args.embed)
        done = failed = 0
        for index, path in enumerate(files, 1):
            lrc, message, logs = fetch_lyrics_for(path, opts)
            if lrc:
                done += 1
                say(f"[✓] ({index}/{len(files)}) {path.name} → {lrc.name}  {message}")
                if args.embed:
                    from .pipeline import apply_lyrics_to_tags

                    try:
                        apply_lyrics_to_tags(path, lrc)
                        say("      · 已写入音频标签")
                    except Exception as exc:  # noqa: BLE001
                        say(f"      ! 写入标签失败：{exc}")
            else:
                failed += 1
                say(f"[✗] ({index}/{len(files)}) {path.name}  {message}")
            if args.verbose:
                for log in logs:
                    say(f"      · {log}")
        say("")
        say(f"完成：成功 {done}，未取到 {failed}")
        return 0 if failed == 0 else 1

    say(f"未知动作：{args.action}")
    return 2


# ---------------------------------------------------------------------------
# keys / doctor / selftest
# ---------------------------------------------------------------------------

def cmd_keys(args) -> int:
    if args.path:
        store = _load_store(args.path)
        if not store:
            return 1
        for ident, _ekey in list(store.iter_keys())[: args.limit]:
            say(f"  {ident}")
        return 0
    say("自动查找密钥库：")
    found = guess_default_stores()
    if not found:
        say("  没有找到。QQ 音乐安卓端的 player_process_db 可以手动用 -K 指定。")
    for path in found:
        say(f"  {path}")
    return 0


def cmd_doctor(args) -> int:
    from . import frida_bridge, probe

    say(f"QMC Studio {__version__}")
    say(f"Python      : {sys.version.split()[0]} ({sys.executable})")
    say(f"平台        : {sys.platform}")
    say(f"ffprobe     : {'有（可做播放校验）' if probe.available() else '没有（--verify 会跳过）'}")
    status = frida_bridge.status()
    say(f"Frida       : {'已安装' if status['frida_installed'] else '未安装'}"
        f"；客户端：{'运行中' if status['client_running'] else '未运行'}")
    stores = guess_default_stores()
    say(f"密钥库      : {stores[0] if stores else '未发现（多数文件内嵌密钥，不影响）'}")
    from .kgm import ALL_EXTENSIONS as _kg_ext

    say(f"酷狗格式    : 支持 {', '.join(sorted(_kg_ext))}"
        f"（.kgm/.kgma/.vpr 免密钥；.kgg 需要 --kgg-keys）")

    say("")
    say("网络连通性：")
    from . import lyrics

    for source in ("qq", "netease"):
        try:
            hits = lyrics.search("夜に駆ける", source=source, limit=1)
            say(f"  {get_provider(source).label:<8} : {'正常' if hits else '无结果'}")
        except LyricError as exc:
            say(f"  {get_provider(source).label:<8} : 失败（{exc}）")

    say("")
    say("默认下载目录：")
    home = Path.home()
    for candidate in (home / "Music" / "VipSongsDownload", home / "Music",
                      home / "Downloads", home / "桌面", home / "Desktop"):
        if candidate.is_dir():
            count = len(scan([candidate], recursive=False))
            say(f"  {candidate}  →  {count} 个可转换文件")
    say("")
    say("仅供学习与技术交流使用，禁止商业用途；请确认待处理文件来源合法。")
    return 0


def cmd_selftest(args) -> int:
    """端到端自检：造样本 → 解密 → 逐字节比对 → 校验可播放。"""
    import tempfile

    from .samples import build_fixtures
    from . import ncm as ncm_mod
    from . import qmc as qmc_mod
    from .probe import describe, probe

    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="qmc_selftest_"))
    workdir.mkdir(parents=True, exist_ok=True)
    say(f"[i] 工作目录：{workdir}")
    fixtures = build_fixtures(workdir, with_ffmpeg=not args.no_ffmpeg)
    say(f"[i] 生成 {len(fixtures)} 个样本\n")

    passed = failed = 0
    for fixture in fixtures:
        src = workdir / fixture.name
        src.write_bytes(fixture.data)
        produced = workdir / ("out_" + fixture.name)
        try:
            if fixture.name.endswith(".ncm"):
                res = ncm_mod.decrypt_ncm(src.read_bytes())
                data, ext = res.audio, res.ext
                produced.write_bytes(data)
            elif fixture.kgg_ekey:
                from . import kgm as kgm_mod

                db = kgm_mod.make_key_db(workdir / "selftest_kgg.key",
                                         {kgm_mod.KGG_SAMPLE_HASH_ID: fixture.kgg_ekey})
                res = kgm_mod.decrypt_file(src, produced,
                                           keymap=kgm_mod.KgKeyMap.from_file(db))
                data, ext = produced.read_bytes(), res.ext
            elif Path(fixture.name).suffix.lower() in (".kgm", ".vpr"):
                from . import kgm as kgm_mod

                res = kgm_mod.decrypt_file(src, produced)
                data, ext = produced.read_bytes(), res.ext
            else:
                out, ext, plan = qmc_mod.decrypt_file(src, produced)
                data = Path(out).read_bytes()
            if fixture.expected is None:
                say(f"[✗] {fixture.name}: 预期失败却成功了")
                failed += 1
                continue
            if data != fixture.expected:
                say(f"[✗] {fixture.name}: 解密结果与原始音频不一致")
                failed += 1
                continue
            if ext != fixture.expected_ext:
                say(f"[✗] {fixture.name}: 判定格式 {ext}，预期 {fixture.expected_ext}")
                failed += 1
                continue
            details = probe(produced, decode=True)
            if details.checked and not details.ok:
                say(f"[✗] {fixture.name}: 输出无法解码 —— {details.error}")
                failed += 1
                continue
            say(f"[✓] {fixture.name:<20} → {ext:<5} 字节一致；{describe(details)}")
            passed += 1
        except (DecryptError, NeedKeyError, ValueError, OSError) as exc:
            if fixture.expected is None:
                say(f"[✓] {fixture.name:<20} → 按预期失败：{type(exc).__name__}")
                passed += 1
            else:
                say(f"[✗] {fixture.name:<20} → {type(exc).__name__}: {exc}")
                failed += 1

    say("")
    say(f"自检结果：{passed} 通过 / {failed} 失败")
    return 0 if failed == 0 else 1


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------

def cmd_serve(args) -> int:
    import os

    from . import i18n
    from .server import serve

    lang = getattr(args, "lang", None)
    if lang:
        os.environ[i18n.ENV_VAR] = lang
    return serve(host=args.host, port=args.port, open_browser=not args.no_open,
                 app_window=args.app_window)


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qmcstudio",
        description="QQ 音乐 / 网易云 / 酷狗加密歌曲解密 + 歌词搜索",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例子：\n"
            "  python -m qmcstudio convert ~/Music/VipSongsDownload -o ./out --verify\n"
            "  python -m qmcstudio convert ./下载 --lrc --lrc-translate\n"
            "  python -m qmcstudio convert ./酷狗 --kgg-keys D:\\kgg.key\n"
            "  python -m qmcstudio lyrics search \"夜に駆ける\"\n"
            "  python -m qmcstudio serve\n"
        ),
    )
    parser.add_argument("-V", "--version", action="version", version=f"qmcstudio {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # convert
    p = sub.add_parser("convert", help="解密/转换加密歌曲")
    p.add_argument("inputs", nargs="*", help="文件或目录（默认当前目录）")
    p.add_argument("-o", "--out", help="输出目录（默认与原文件同目录）")
    p.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    p.add_argument("--conflict", choices=("suffix", "skip", "overwrite"), default="suffix",
                   help="重名处理：加序号 / 跳过 / 覆盖（默认 suffix）")
    p.add_argument("--template", default="{artist} - {title}",
                   help="命名模板，可用 {title} {artist} {album} {year} {track} {source}")
    p.add_argument("--keep-name", action="store_true", help="保留原文件名，只改扩展名")
    p.add_argument("--no-tags", action="store_true", help="不写元数据标签")
    p.add_argument("--transcode", metavar="FMT", help="用 ffmpeg 转码，如 mp3 / flac / m4a")
    p.add_argument("--verify", action="store_true", help="用 ffprobe/ffmpeg 校验输出可播放")
    p.add_argument("-k", "--ekey", help="手动指定 EKey")
    p.add_argument("-K", "--keydb", help="QQ 音乐密钥库（player_process_db）或 EKey 文本")
    p.add_argument("--no-try-all", action="store_true", help="不逐个试密钥库里的密钥")
    p.add_argument("--frida", action="store_true", help="无密钥时借运行中的 QQ 音乐客户端解密")
    p.add_argument("--kgg-keys", metavar="PATH",
                   help="酷狗 .kgg 的密钥库（kgg.key / 含 ShareFileItems 表的 SQLite）")
    p.add_argument("--delete-source", action="store_true", help="转换成功后删除加密源文件")
    p.add_argument("--lrc", action="store_true", help="顺便抓取歌词（.lrc）")
    p.add_argument("--lrc-source", default="qq", choices=("qq", "netease"), help="歌词源")
    p.add_argument("--lrc-encoding", default="utf-8",
                   help="LRC 编码：utf-8 / utf-8-sig / gbk")
    p.add_argument("--lrc-translate", action="store_true", help="歌词合并翻译（双语）")
    p.add_argument("--lrc-overwrite", action="store_true", help="覆盖已存在的 LRC")
    p.add_argument("--embed-lyric", action="store_true", help="歌词同时写进音频标签")
    p.add_argument("-q", "--quiet", action="store_true", help="不显示进度条")
    p.add_argument("-v", "--verbose", action="store_true", help="显示详细日志")
    p.set_defaults(func=cmd_convert)

    # scan
    p = sub.add_parser("scan", help="只扫描，看文件被识别成什么")
    p.add_argument("inputs", nargs="*", help="文件或目录")
    p.add_argument("--no-recursive", action="store_true")
    p.set_defaults(func=cmd_scan)

    # lyrics
    p = sub.add_parser("lyrics",
                       help="搜索/下载/批量匹配/补写歌词（搜不到时可自己补）")
    p.add_argument("action",
                   choices=("search", "show", "fetch", "apply", "wrap", "shift", "attach"))
    p.add_argument("keyword", nargs="?", default="", help="搜索关键词（search 用）")
    p.add_argument("inputs", nargs="*", help="音频文件或目录（apply 用）")
    p.add_argument("--id", help="歌曲 ID / songmid（show / fetch 用）")
    p.add_argument("-s", "--source", default="qq", choices=("qq", "netease"))
    p.add_argument("-n", "--limit", type=int, default=15)
    p.add_argument("-o", "--out", help="LRC 输出路径（fetch 用）")
    p.add_argument("--encoding", default="utf-8", help="LRC 编码")
    p.add_argument("--translate", action="store_true", help="合并翻译")
    p.add_argument("--embed", action="store_true", help="写入音频标签")
    p.add_argument("--overwrite", action="store_true", help="覆盖已有 LRC")
    p.add_argument("--no-recursive", action="store_true")
    p.add_argument("--interval", type=float, default=2.0,
                   help="wrap 用：每行间隔秒数（默认 2.0）")
    p.add_argument("--start", type=float, default=0.0,
                   help="wrap 用：第一行的起始时间（默认 0）")
    p.add_argument("--by", type=float, default=0.0,
                   help="shift 用：平移秒数，可负（如 -0.4）")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_lyrics)

    # keys
    p = sub.add_parser("keys", help="查看密钥库")
    p.add_argument("path", nargs="?", help="密钥库路径（留空则自动查找）")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_keys)

    # doctor
    p = sub.add_parser("doctor", help="环境自检")
    p.set_defaults(func=cmd_doctor)

    # selftest
    p = sub.add_parser("selftest", help="用合成样本做端到端自检")
    p.add_argument("--workdir", help="样本目录（默认临时目录）")
    p.add_argument("--no-ffmpeg", action="store_true", help="不用 ffmpeg，只造 WAV 样本")
    p.set_defaults(func=cmd_selftest)

    # serve
    p = sub.add_parser("serve", help="启动网页界面")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.add_argument("--app-window", action="store_true", help="用浏览器应用窗口打开（Edge/Chrome）")
    p.add_argument("--lang", choices=("zh", "en", "ja"), help="网页界面默认语言（zh/en/ja）")
    p.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        say("\n已中断。")
        return 130
    except BrokenPipeError:  # pragma: no cover
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
