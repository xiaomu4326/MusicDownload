"""QMC / NCM 解密全链路（造样本 → 解密 → 逐字节比对）。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from qmcstudio import ncm as ncm_mod
from qmcstudio import qmc
from qmcstudio.keysdb import KeyStore
from qmcstudio.samples import build_ekey_v1, build_fixtures, sine_wav

FIXTURES: list = []


def setUpModule() -> None:
    global FIXTURES, _WORK
    _WORK = Path(tempfile.mkdtemp(prefix="qmc_test_"))
    FIXTURES = build_fixtures(_WORK, with_ffmpeg=shutil.which("ffmpeg") is not None)


def tearDownModule() -> None:
    shutil.rmtree(_WORK, ignore_errors=True)


class TestQmc(unittest.TestCase):
    def _fixture(self, name: str):
        for fixture in FIXTURES:
            if fixture.name == name:
                return fixture
        self.fail(f"样本缺失: {name}")

    def test_v1_static_key(self):
        fixture = self._fixture("plain_v1.tkm")
        data, ext, plan = qmc.decrypt_bytes(fixture.data, ext_hint="tkm")
        self.assertEqual(data, fixture.expected)
        self.assertEqual(ext, fixture.expected_ext)
        self.assertEqual(plan.mode, "v1")

    def test_pc_classic_map(self):
        fixture = self._fixture("pc_map.mflac")
        data, ext, plan = qmc.decrypt_bytes(fixture.data, ext_hint="mflac")
        self.assertEqual(data, fixture.expected)
        self.assertEqual(plan.mode, "v2")
        self.assertEqual(plan.ekey_source, "文件内嵌")
        self.assertEqual(plan.footer.kind, "PcV1Legacy")

    def test_android_qtag_rc4(self):
        fixture = self._fixture("android_rc4.mgg")
        data, ext, plan = qmc.decrypt_bytes(fixture.data, ext_hint="mgg")
        self.assertEqual(data, fixture.expected)
        self.assertEqual(plan.footer.kind, "QTag")
        self.assertGreater(len(plan.master_key), 300)

    def test_pc_classic_rc4(self):
        fixture = self._fixture("pc_rc4.qmcflac")
        data, ext, plan = qmc.decrypt_bytes(fixture.data, ext_hint="qmcflac")
        self.assertEqual(data, fixture.expected)
        self.assertEqual(ext, "flac")

    def test_missing_key_raises_with_hint(self):
        fixture = self._fixture("nokey_stag.qmc0")
        with self.assertRaises(qmc.NeedKeyError) as ctx:
            qmc.decrypt_bytes(fixture.data, ext_hint="qmc0")
        self.assertIn("EKey", ctx.exception.hint)

    def test_garbage_is_not_recognized(self):
        fixture = self._fixture("garbage.qmc3")
        with self.assertRaises(qmc.DecryptError):
            qmc.decrypt_bytes(fixture.data, ext_hint="qmc3")

    def test_manual_ekey_overrides(self):
        # 用自己造的密钥重新加密一份，再靠 --ekey 解密
        plain = sine_wav(0.05)
        key = bytes(range(0x40, 0x60))
        ekey = build_ekey_v1(key)
        blob = qmc.encrypt_v2(plain, key, footer=qmc.build_footer_stag(1, "MID"))
        data, ext, plan = qmc.decrypt_bytes(blob, ext_hint="qmc0", ekey=ekey)
        self.assertEqual(data, plain)
        self.assertEqual(plan.ekey_source, "手动指定")

    def test_store_lookup_by_name(self):
        plain = sine_wav(0.05)
        key = bytes(range(0x30, 0x50))
        ekey = build_ekey_v1(key)
        store = KeyStore([("song.mflac", ekey)], "内存")
        blob = qmc.encrypt_v2(plain, key, footer=qmc.build_footer_stag(1, "MID"))
        data, _, plan = qmc.decrypt_bytes(blob, ext_hint="mflac", store=store, name="song.mflac")
        self.assertEqual(data, plain)
        self.assertIn("密钥库", plan.ekey_source)

    def test_store_try_all(self):
        plain = sine_wav(0.05)
        key = bytes(range(0x22, 0x42))
        ekey = build_ekey_v1(key)
        other = build_ekey_v1(bytes(range(1, 40)))
        store = KeyStore([("a.mflac", other), ("b.mflac", ekey)], "内存")
        blob = qmc.encrypt_v2(plain, key, footer=qmc.build_footer_stag(1, "MID"))
        data, _, plan = qmc.decrypt_bytes(blob, ext_hint="mflac", store=store, name="unknown-name")
        self.assertEqual(data, plain)
        self.assertIn("试解", plan.ekey_source)

    def test_streaming_matches_in_memory(self):
        fixture = self._fixture("pc_rc4.qmcflac")
        src = _WORK / "stream_in.qmcflac"
        src.write_bytes(fixture.data)
        out, ext, plan = qmc.decrypt_file(src, _WORK / "stream_out.flac", chunk_size=1024)
        self.assertEqual(Path(out).read_bytes(), fixture.expected)
        self.assertEqual(ext, "flac")

    def test_cancel_removes_partial_output(self):
        fixture = self._fixture("pc_rc4.qmcflac")
        src = _WORK / "cancel_in.qmcflac"
        src.write_bytes(fixture.data)
        target = _WORK / "cancel_out.flac"
        with self.assertRaises(qmc.DecryptError):
            qmc.decrypt_file(src, target, chunk_size=64,
                             cancelled=lambda: target.exists())
        self.assertFalse(target.exists(), "取消后不该留下半个文件")

    def test_footer_builders_roundtrip(self):
        ekey = build_ekey_v1(bytes(range(32)))
        self.assertEqual(qmc.build_footer_pc_v1(ekey)[-4:],
                         len(ekey).to_bytes(4, "little"))
        qtag = qmc.build_footer_qtag(ekey, 42)
        self.assertTrue(qtag.endswith(b"QTag"))


class TestNcm(unittest.TestCase):
    def test_full_decrypt(self):
        fixture = [f for f in FIXTURES if f.name.endswith(".ncm")][0]
        result = ncm_mod.decrypt_ncm(fixture.data)
        self.assertEqual(result.audio, fixture.expected)
        self.assertEqual(result.title, "测试曲目")
        self.assertEqual(result.artist, "测试歌手")
        self.assertEqual(result.album, "测试专辑")
        self.assertIsNotNone(result.cover)
        self.assertTrue(result.cover.startswith(b"\xff\xd8"))

    def test_stream_chunk_sizes(self):
        fixture = [f for f in FIXTURES if f.name.endswith(".ncm")][0]
        src = _WORK / "stream.ncm"
        src.write_bytes(fixture.data)
        for chunk in (128, 1024, 4096):
            dst = _WORK / f"stream_{chunk}.bin"
            ncm_mod.decrypt_ncm_stream(src, dst, chunk_size=chunk)
            self.assertEqual(dst.read_bytes(), fixture.expected, f"chunk={chunk}")

    def test_meta_optional(self):
        plain = sine_wav(0.02)
        blob, _ = ncm_mod.encrypt_ncm(plain, meta=None)
        result = ncm_mod.decrypt_ncm(blob)
        self.assertEqual(result.audio, plain)
        self.assertEqual(result.meta, {})

    def test_rejects_non_ncm(self):
        with self.assertRaises(ncm_mod.NcmError):
            ncm_mod.decrypt_ncm(b"NOTANCM" + bytes(100))

    def test_rejects_truncated(self):
        fixture = [f for f in FIXTURES if f.name.endswith(".ncm")][0]
        with self.assertRaises(ncm_mod.NcmError):
            ncm_mod.decrypt_ncm(fixture.data[:40])

    def test_is_ncm(self):
        self.assertTrue(ncm_mod.is_ncm(ncm_mod.MAGIC + bytes(10)))
        self.assertFalse(ncm_mod.is_ncm(b"fLaC"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
