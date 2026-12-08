"""QMC Studio —— QQ 音乐 / 网易云加密歌曲解密 + 歌词搜索。

主要入口：

* :mod:`qmcstudio.cli` —— 命令行（``python -m qmcstudio --help``）
* :mod:`qmcstudio.server` —— 本地网页界面（``python -m qmcstudio serve``）
* :mod:`qmcstudio.pipeline` —— 转换流水线，两个入口共用
* :mod:`qmcstudio.lyrics` —— 歌词搜索

全部只用标准库实现；``ffmpeg`` / ``frida`` 都是可选增强。
"""

from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["__version__"]
