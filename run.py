#!/usr/bin/env python3
"""一键启动：``python run.py``。

不带参数时直接起网页界面（并自动打开浏览器）；带参数时把参数转给命令行，例如::

    python run.py convert .\\下载 -o .\\out --verify
    python run.py selftest
    python run.py doctor
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许从任意目录用绝对路径调用
sys.path.insert(0, str(Path(__file__).resolve().parent))

from qmcstudio.cli import main  # noqa: E402


def run() -> int:
    argv = sys.argv[1:]
    if not argv:
        argv = ["serve", "--app-window"]
    elif argv[0] in ("-h", "--help", "-V", "--version"):
        pass
    return main(argv)


if __name__ == "__main__":
    sys.exit(run())
