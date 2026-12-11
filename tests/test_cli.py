"""命令行入口的冒烟测试。

重点是「扩展名像、内容不像」的文件不能让 ``scan`` 整条命令崩掉——
真实场景里改过后缀、拷贝中断、下载损坏都会造出这种文件。
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from qmcstudio import cli
from qmcstudio.pipeline import classify
from qmcstudio.samples import build_fixtures


def run(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(list(argv))
    return code, buf.getvalue()


class ScanCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        for fixture in build_fixtures(cls.dir, with_ffmpeg=False):
            (cls.dir / fixture.name).write_bytes(fixture.data)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_scan_reports_every_fixture(self) -> None:
        code, out = run("scan", str(self.dir))
        self.assertEqual(code, 0)
        for name in ("kugou_kgm.kgm", "kugou_vip.vpr", "netease.ncm", "pc_map.mflac"):
            self.assertIn(name, out, out)
        self.assertIn("kgm", out)
        self.assertIn("网易云 NCM", out)

    def test_scan_survives_kugou_lookalike(self) -> None:
        """`.kgg` 后缀 + WAV 内容：按后缀会认成 kgg，头部解析必须失败得干净。"""
        fake = self.dir / "lookalike.kgg"
        fake.write_bytes(b"RIFF" + b"\x00" * 96)
        try:
            self.assertEqual(classify(fake), "kgg")
            code, out = run("scan", str(self.dir))
            self.assertEqual(code, 0, out)
            self.assertIn("lookalike.kgg", out)
            self.assertIn("头部无法解析", out)
        finally:
            fake.unlink()

    def test_scan_on_empty_dir(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            code, out = run("scan", empty)
        self.assertEqual(code, 0)
        self.assertIn("没找到可处理的文件", out)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
