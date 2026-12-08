"""与参考实现（unlock-music 的 Rust 逻辑的 Python 移植）做差分校验。

项目里不强依赖参考代码：仓库里没有 ``ref/qmc_py`` 时自动跳过。
它的作用是"第二个实现"——同一个输入两份独立实现给出同样答案，才敢说算法没跑偏。
"""

from __future__ import annotations

import importlib
import random
import sys
import tempfile
import unittest
from pathlib import Path

from qmcstudio import cipher
from qmcstudio.ekey import derive_master_key
from qmcstudio.samples import build_ekey_v1, build_ekey_v2
from qmcstudio.tea import tea_cbc_encrypt

REF_DIR = Path(__file__).resolve().parent.parent / "ref" / "qmc_py"

_reference = None
if (REF_DIR / "qmc_decrypt.py").is_file():
    sys.path.insert(0, str(REF_DIR))
    try:
        _reference = importlib.import_module("qmc_decrypt")
    except Exception:  # pragma: no cover - 参考代码不兼容时跳过
        _reference = None
    finally:
        sys.path.remove(str(REF_DIR))


@unittest.skipIf(_reference is None, "仓库里没有 ref/qmc_py，跳过差分校验")
class TestDifferential(unittest.TestCase):
    def setUp(self):
        self.ref = _reference
        self.rand = random.Random(2024)

    def rand_bytes(self, size: int) -> bytes:
        return bytes(self.rand.randrange(256) for _ in range(size))

    def test_v1_transform(self):
        for _ in range(6):
            key = self.rand_bytes(128)
            for offset in (0, 1, 0x7F00, 0x7FFF, 0x8000, 0x9000, 0x1FFFF):
                for length in (0, 1, 300, 4096):
                    data = self.rand_bytes(length)
                    self.assertEqual(cipher.v1_transform(key, data, offset),
                                     self.ref._transform(data, offset, key),
                                     f"offset={offset} len={length}")

    def test_compress_key(self):
        for size in (1, 7, 128, 300):
            key = self.rand_bytes(size)
            self.assertEqual(cipher.compress_key(key), self.ref.key_compress(key))

    def test_map_stream(self):
        for size in (1, 33, 128, 300):
            key = self.rand_bytes(size)
            mine, theirs = cipher.MapStream(key), self.ref.QMC2Map(key)
            for offset in (0, 17, 0x7FFF, 0x8000):
                data = self.rand_bytes(2000)
                self.assertEqual(mine.decrypt(data, offset), theirs.decrypt(data, offset))

    def test_rc4_stream(self):
        for size in (301, 512, 2048):
            key = self.rand_bytes(size)
            mine, theirs = cipher.Rc4Stream(key), self.ref.QMC2RC4(key)
            self.assertEqual(mine._stream, theirs.key_stream, "密钥流不一致")
            self.assertEqual(cipher.key_hash(key), self.ref.qmc2_hash(key))
            for offset in (0, 0x40, 0x80, 0x1400, 0x1401, 0x5000):
                data = self.rand_bytes(6000)
                self.assertEqual(mine.decrypt(data, offset), theirs.decrypt(data, offset),
                                 f"size={size} offset={offset}")

    def test_tea(self):
        for _ in range(5):
            key = self.rand_bytes(16)
            for length in (0, 5, 16, 30, 111):
                plain = self.rand_bytes(length)
                ciphertext = tea_cbc_encrypt(plain, key, bytes(10))
                self.assertEqual(self.ref.tea_cbc_decrypt(ciphertext, key), plain)

    def test_ekey_derive(self):
        for size in (16, 64, 320):
            key = bytes((i * 7 + 1) & 0xFF for i in range(size))
            for builder in (build_ekey_v1, build_ekey_v2):
                ekey = builder(key)
                self.assertEqual(derive_master_key(ekey),
                                 self.ref.ekey_decrypt(ekey))
                self.assertEqual(derive_master_key(ekey), key)

    def test_footer_parse(self):
        from qmcstudio.container import parse_footer

        ekey = build_ekey_v1(bytes(range(64)))
        tail = b"\x00" * 30 + ekey.encode("ascii") + len(ekey).to_bytes(4, "little")
        mine = parse_footer(tail)
        theirs = self.ref.parse_footer(tail)
        self.assertEqual(mine.kind, theirs.ftype)
        self.assertEqual(mine.size, theirs.size)
        self.assertEqual(mine.ekey, theirs.ekey)

    def test_full_file_decrypt(self):
        from qmcstudio.qmc import decrypt_bytes
        from qmcstudio.samples import build_fixtures

        workdir = Path(tempfile.mkdtemp(prefix="qmc_diff_"))
        skip_suffix = {".ncm", ".kgm", ".kgma", ".vpr", ".kgg"}
        for fixture in build_fixtures(workdir, with_ffmpeg=False):
            if fixture.expected is None:
                continue
            if Path(fixture.name).suffix.lower() in skip_suffix:
                continue  # 这些不是 QMC 容器，参考实现也不管
            mine, _, _ = decrypt_bytes(fixture.data, ext_hint=Path(fixture.name).suffix[1:])
            theirs, _, _ = self.ref.decrypt_qmc_file(
                fixture.data, ext_hint=Path(fixture.name).suffix[1:])
            self.assertEqual(mine, theirs, fixture.name)
            self.assertEqual(mine, fixture.expected, fixture.name)

    def test_sniff_agrees(self):
        from qmcstudio.sniff import sniff

        samples = [
            b"fLaC" + bytes(100),
            b"OggS" + bytes(100),
            b"RIFF\x00\x00\x00\x00WAVE" + bytes(100),
            b"\x00" * 5000,
        ]
        for data in samples:
            mine = sniff(data)
            theirs = self.ref.detect_audio_extension(data)
            expected = {"bin" if mine is None else mine}
            self.assertIn(theirs, expected | {"bin"})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
