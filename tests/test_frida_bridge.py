"""frida_bridge 的本地辅助逻辑（不需要真的挂上客户端进程）。

背景：Frida 的 File(path) 在 Windows 上按 ANSI 窄路径解释，中文/日文输出目录会报
"No such file or directory"。所以非 ASCII 的目标路径要先落到 ASCII 临时文件，
再由 Python 搬到最终位置；ASCII 路径保持直写。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from qmcstudio import frida_bridge


class StagingRuleTest(unittest.TestCase):
    def test_non_ascii_destination_needs_staging(self) -> None:
        self.assertTrue(frida_bridge.needs_staging("F:\\文档\\audio\\out.ogg"))
        self.assertTrue(frida_bridge.needs_staging("C:\\Users\\测试\\a.bin"))

    def test_ascii_destination_is_written_directly(self) -> None:
        self.assertFalse(frida_bridge.needs_staging("F:\\out\\a.ogg"))
        self.assertFalse(frida_bridge.needs_staging(Path("C:/Temp/x.bin")))

    def test_ascii_temp_dir_is_ascii_and_writable(self) -> None:
        d = frida_bridge._ascii_temp_dir()  # noqa: SLF001
        self.assertTrue(str(d).isascii(), d)
        self.assertTrue(os.path.isdir(d))
        with tempfile.NamedTemporaryFile(dir=d, prefix="qmc_frida_test_", delete=True) as fh:
            self.assertTrue(str(Path(fh.name)).isascii())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
