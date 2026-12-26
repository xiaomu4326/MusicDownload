"""Frida 借壳解密（可选兜底）。

适用于"文件里没有内嵌 EKey、也没有密钥库"的情况：直接让正在运行的
QQ 音乐客户端替我们解密——它本来就能播这些文件。

前提：
* Windows（``QQMusicCommon.dll`` 是这个平台的产物）；
* 已 ``pip install frida``；
* QQ 音乐客户端正在运行并已登录。

没有这些条件时本模块安静地不可用，主流程会给出提示而不是崩掉。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_HOOK_JS = Path(__file__).with_name("frida_hook.js")
PROCESS_NAMES = ("QQMusic.exe", "QQMusic")


def needs_staging(dst: str | Path) -> bool:
    """目标路径是否含非 ASCII 字符（Frida 的 File API 在 Windows 上按 ANSI 窄字符
    解释路径，中文/日文目录会报 "No such file or directory"）。"""
    return not str(dst).isascii()


def _ascii_temp_dir() -> str:
    """找一个纯 ASCII、可写的目录给客户端进程写临时文件。"""
    candidates = [
        tempfile.gettempdir(),
        os.environ.get("PUBLIC"),
        os.environ.get("ProgramData"),
        os.environ.get("SystemRoot"),
    ]
    for cand in candidates:
        if cand and str(cand).isascii() and os.path.isdir(cand):
            return str(cand)
    raise RuntimeError("找不到纯 ASCII 的临时目录，客户端无法写出解密结果")


def _import_frida():
    try:
        import frida  # noqa: PLC0415
    except Exception:  # pragma: no cover - 环境相关
        return None
    return frida


def available() -> bool:
    """frida 装好没有。"""
    return _import_frida() is not None


def client_running() -> bool:
    """QQ 音乐客户端在不在跑。"""
    if sys.platform != "win32":
        try:
            out = subprocess.run(["pgrep", "-if", "qqmusic"], capture_output=True, timeout=5)
            return out.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq QQMusic.exe"],
                             capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    text = (out.stdout or b"").decode("mbcs", "replace").lower()
    return "qqmusic.exe" in text


def status() -> dict:
    """给界面显示的可用性状态。"""
    frida_ok = available()
    return {
        "supported": sys.platform == "win32",
        "frida_installed": frida_ok,
        "client_running": client_running() if frida_ok else False,
        "hint": (
            "未安装 frida（pip install frida）" if not frida_ok
            else ("未检测到 QQMusic.exe，请先启动客户端并登录" if not client_running()
                  else "可用")
        ),
    }


def decrypt_file(src: str | Path, dst: str | Path, *, timeout: float = 180.0) -> int:
    """调用客户端解密一个文件，返回写出的字节数。"""
    frida = _import_frida()
    if frida is None:
        raise RuntimeError("未安装 frida：pip install frida")
    if not client_running():
        raise RuntimeError("没有检测到 QQMusic.exe，请先启动并登录 QQ 音乐客户端")
    if not _HOOK_JS.exists():
        raise RuntimeError(f"缺少注入脚本：{_HOOK_JS}")

    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_str = str(Path(src).resolve())
    dst_str = str(dst.resolve())

    # Frida 的 File(path) 在 Windows 上走 ANSI 窄路径：中文/日文输出目录会 ENOENT。
    # 源文件路径是用 allocUtf16String 传给客户端的（UTF-16），没问题；
    # 只有"客户端落盘的目标路径"需要先落到纯 ASCII 临时文件，再由 Python 搬到最终位置。
    staging: Path | None = None
    script_dst = dst_str
    if needs_staging(dst):
        handle, staging_name = tempfile.mkstemp(prefix="qmc_frida_", suffix=".bin",
                                                dir=_ascii_temp_dir())
        os.close(handle)
        staging = Path(staging_name)
        script_dst = str(staging)

    device = frida.get_local_device()
    session = None
    try:
        pid = _find_pid(device)
        session = device.attach(pid)
        script = session.create_script(_HOOK_JS.read_text(encoding="utf-8"))
        errors: list[str] = []

        def on_message(message, data):  # pragma: no cover - 异步回调
            if message.get("type") == "error":
                errors.append(str(message.get("description") or message))

        script.on("message", on_message)
        script.load()
        size = script.exports_sync.decrypt(src_str, script_dst)
        if errors:
            raise RuntimeError("；".join(errors))
        if staging is not None:
            shutil.move(str(staging), str(dst))
            staging = None
        return int(size or 0)
    finally:
        if staging is not None:
            try:
                staging.unlink()
            except OSError:
                pass
        if session is not None:
            try:
                session.detach()
            except Exception:  # pragma: no cover
                pass


def _find_pid(device) -> int:
    for proc in device.enumerate_processes():
        if proc.name.lower() in ("qqmusic.exe", "qqmusic"):
            return proc.pid
    raise RuntimeError("进程列表里没找到 QQMusic")


def temp_output(directory: str | Path) -> Path:
    handle, name = tempfile.mkstemp(prefix="_frida_", dir=str(directory))
    os.close(handle)
    return Path(name)
