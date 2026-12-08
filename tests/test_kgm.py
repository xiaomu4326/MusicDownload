"""酷狗 KGM v2（.kgm / .kgma / .vpr）与 KGG（.kgg）解密。

验证策略跟 QMC 那边一样，分三层：

1. **和"逐字节教科书版"对拍** —— 测试里按公式一句句写一遍，覆盖 0/1/15/16/17/
   271/272/273 这些周期边界，确保批量生成密钥流的优化没有算错；
2. **和另一份独立实现（ref/kgm_py）对拍** —— 两个作者各自照规范写，结果一致；
3. **容器往返** —— 用真正的容器头包一份音频，再解回来逐字节比对。
"""

from __future__ import annotations

import hashlib
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from qmcstudio import kgm
from qmcstudio.pipeline import Options, classify, convert_file
from qmcstudio.samples import build_ekey_v1, build_fixtures, sine_wav

REF_DIR = Path(__file__).resolve().parent.parent / "ref" / "kgm_py"


def naive_decrypt(data: bytes, key17: bytes, offset: int = 0, *, vpr: bool = False) -> bytes:
    """照公式逐字节写一遍，不做任何批量优化。"""
    out = bytearray(len(data))
    for index, value in enumerate(data):
        pos = offset + index
        med = value ^ key17[pos % kgm.KEY_LEN]
        med ^= (med & 0x0F) << 4
        msk = kgm.mask_v2(pos)
        msk ^= (msk & 0x0F) << 4
        result = med ^ msk
        if vpr:
            result ^= kgm.VPR_MASK_DIFF[pos % kgm.KEY_LEN]
        out[index] = result
    return bytes(out)


class TestTables(unittest.TestCase):
    """四张表是从 C++ 源码程序化导出的，这里钉住摘要防止手改。"""

    def test_sizes(self):
        self.assertEqual(len(kgm.TABLE1), 272)
        self.assertEqual(len(kgm.TABLE2), 272)
        self.assertEqual(len(kgm.MASK_V2_PREDEF), 272)
        self.assertEqual(len(kgm.VPR_MASK_DIFF), 17)

    def test_checksums(self):
        self.assertEqual(hashlib.sha256(kgm.TABLE1).hexdigest()[:16], "7d81de689ca14218")
        self.assertEqual(hashlib.sha256(kgm.TABLE2).hexdigest()[:16], "fcd16660927378ee")
        self.assertEqual(hashlib.sha256(kgm.MASK_V2_PREDEF).hexdigest()[:16],
                         "be882964c82568b8")
        self.assertEqual(hashlib.sha256(kgm.VPR_MASK_DIFF).hexdigest()[:16],
                         "095e6404b5282496")

    def test_mask_helpers(self):
        # maskV1 在 0x11 以下是 0；maskV2 就是预置表那一位
        self.assertEqual(kgm.mask_v1(0), 0)
        self.assertEqual(kgm.mask_v1(16), 0)
        self.assertNotEqual(kgm.mask_v1(17) | kgm.mask_v1(0x1000), 0)
        for pos in (0, 1, 16, 17, 272, 4096):
            self.assertEqual(kgm.mask_v2(pos),
                             kgm.MASK_V2_PREDEF[pos % 272] ^ kgm.mask_v1(pos >> 4))

    def test_file_key(self):
        self.assertEqual(len(kgm.file_key(bytes(16))), 17)
        self.assertEqual(kgm.file_key(bytes(16))[-1], 0)
        with self.assertRaises(kgm.KgmError):
            kgm.file_key(bytes(15))


class TestKeystream(unittest.TestCase):
    def setUp(self):
        rand = random.Random(2024)
        self.key = bytes(rand.randrange(256) for _ in range(16)) + b"\x00"
        self.rand = rand

    def test_matches_naive_across_boundaries(self):
        # 271/272 是 table 周期，16 是分组周期，4352 是批量生成用的合成周期
        for length in (0, 1, 15, 16, 17, 18, 255, 256, 257, 271, 272, 273,
                       4096, 4097, 5000):
            for offset in (0, 1, 15, 16, 17, 271, 272, 1000, 70000,
                           255 * 16, 256 * 16, 272 * 16, 1 << 20):
                data = bytes(self.rand.randrange(256) for _ in range(length))
                self.assertEqual(kgm.decrypt(data, self.key, offset),
                                 naive_decrypt(data, self.key, offset),
                                 f"len={length} offset={offset}")
                self.assertEqual(kgm.decrypt(data, self.key, offset, vpr=True),
                                 naive_decrypt(data, self.key, offset, vpr=True),
                                 f"vpr len={length} offset={offset}")

    def test_mask_v1_recursion(self):
        """批量生成用的递推式：maskV1(o) = T1[o%272] ^ T2[(o>>4)%272] ^ maskV1(o>>8)。"""
        for o in (0, 16, 17, 300, 5000, 70000, 1 << 20):
            self.assertEqual(
                kgm._maskv1_t(o),
                kgm._TABLE1_T[o % 272] ^ kgm._TABLE2_T[(o >> 4) % 272] ^ kgm._maskv1_t(o >> 8),
                f"o={o}",
            )

    def test_encrypt_is_not_symmetric(self):
        """T 只作用在一侧，所以 decrypt(decrypt(x)) 一定还原不回来。"""
        data = bytes(range(64))
        once = kgm.decrypt(data, self.key)
        self.assertNotEqual(kgm.decrypt(once, self.key), data)
        self.assertEqual(kgm.decrypt(kgm.encrypt(data, self.key), self.key), data)

    def test_encrypt_decrypt_roundtrip_chunked(self):
        data = bytes(self.rand.randrange(256) for _ in range(9000))
        cipher = kgm.encrypt(data, self.key)
        pieces = b"".join(kgm.decrypt(cipher[i:i + 777], self.key, i)
                          for i in range(0, len(cipher), 777))
        self.assertEqual(pieces, data)

    def test_requires_17_byte_key(self):
        with self.assertRaises(kgm.KgmError):
            kgm.keystream(0, 10, bytes(16))

    def test_empty(self):
        self.assertEqual(kgm.decrypt(b"", self.key), b"")
        self.assertEqual(kgm.encrypt(b"", self.key), b"")


class TestAgainstIndependentImplementation(unittest.TestCase):
    @unittest.skipUnless((REF_DIR / "decrypt_kgm.py").is_file(),
                         "仓库里没有 ref/kgm_py，跳过对拍")
    def test_matches_reference(self):
        import importlib
        import sys

        sys.path.insert(0, str(REF_DIR))
        try:
            ref = importlib.import_module("decrypt_kgm")
        finally:
            sys.path.remove(str(REF_DIR))

        rand = random.Random(7)
        key = bytes(rand.randrange(256) for _ in range(16)) + b"\x00"
        data = bytes(rand.randrange(256) for _ in range(3000))
        expected = bytes(ref._decrypt_kgm_byte(b, key, i) for i, b in enumerate(data))
        self.assertEqual(kgm.decrypt(data, key), expected)
        expected_vpr = bytes(ref._decrypt_vpr_byte(b, key, i) for i, b in enumerate(data))
        self.assertEqual(kgm.decrypt(data, key, 0, vpr=True), expected_vpr)

    @unittest.skipUnless((REF_DIR / "decrypt_kgm.py").is_file(),
                         "仓库里没有 ref/kgm_py，跳过对拍")
    def test_tables_identical(self):
        import importlib
        import sys

        sys.path.insert(0, str(REF_DIR))
        try:
            ref = importlib.import_module("decrypt_kgm")
        finally:
            sys.path.remove(str(REF_DIR))
        self.assertEqual(list(kgm.TABLE1), list(ref.table1))
        self.assertEqual(list(kgm.TABLE2), list(ref.table2))
        self.assertEqual(list(kgm.MASK_V2_PREDEF), list(ref.tableV2))
        self.assertEqual(list(kgm.VPR_MASK_DIFF), list(ref.vprKey))


class TestHeader(unittest.TestCase):
    def setUp(self):
        self.key16 = bytes(range(0x20, 0x30))

    def test_detect(self):
        self.assertEqual(kgm.detect_kind(kgm.KGM_MAGIC, "bin"), "kgm")
        self.assertEqual(kgm.detect_kind(kgm.VPR_MAGIC, "bin"), "vpr")
        self.assertEqual(kgm.detect_kind(b"\x00" * 16, "kgg"), "kgg")
        self.assertEqual(kgm.detect_kind(b"\x00" * 16, "mp3"), "")

    def test_read_kgm(self):
        blob = kgm.build_container(b"data" * 100, self.key16)
        header = kgm.read_header(blob[:0x200], "kgm", total_size=len(blob))
        self.assertEqual(header.kind, "kgm")
        self.assertEqual(header.header_len, 0x400)
        self.assertEqual(header.key, self.key16 + b"\x00")
        self.assertIn("kgm", header.describe())

    def test_rejects_bad_length(self):
        blob = bytearray(kgm.build_container(b"x" * 100, self.key16))
        blob[16:20] = (0x10).to_bytes(4, "little")   # 头部长度小于最小要求
        with self.assertRaises(kgm.KgmError):
            kgm.read_header(bytes(blob[:0x200]), "kgm", total_size=len(blob))

    def test_rejects_truncated(self):
        with self.assertRaises(kgm.KgmError):
            kgm.read_header(b"\x00" * 16, "kgm")

    def test_kgg_version_check(self):
        blob = bytearray(kgm.build_kgg(b"x" * 100, build_ekey_v1(bytes(range(0x40, 0x60)))))
        blob[20:24] = (4).to_bytes(4, "little")
        with self.assertRaises(kgm.KgmError):
            kgm.read_header(bytes(blob[:0x200]), "kgg", total_size=len(blob))


class TestDecryptFiles(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="qmc_kgm_"))
        self.rand = random.Random(11)
        self.plain = sine_wav(0.2) + bytes(self.rand.randrange(256) for _ in range(1500))
        self.key16 = bytes(range(0x20, 0x30))

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def test_kgm_roundtrip(self):
        src = self.work / "a.kgm"
        src.write_bytes(kgm.build_container(self.plain, self.key16))
        result = kgm.decrypt_file(src, self.work / "a.out")
        self.assertEqual((self.work / "a.out").read_bytes(), self.plain)
        self.assertEqual(result.ext, "wav")
        self.assertIn("kgm", result.notes[0])

    def test_vpr_roundtrip(self):
        src = self.work / "a.vpr"
        src.write_bytes(kgm.build_container(self.plain, self.key16, kind="vpr"))
        result = kgm.decrypt_file(src, self.work / "a.out")
        self.assertEqual((self.work / "a.out").read_bytes(), self.plain)
        self.assertEqual(result.kind, "vpr")

    def test_progress_and_cancel(self):
        src = self.work / "b.kgm"
        src.write_bytes(kgm.build_container(self.plain, self.key16))
        seen = []
        kgm.decrypt_file(src, self.work / "b.out", chunk_size=256,
                         progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(seen[-1][0], seen[-1][1])
        self.assertTrue(all(total == len(self.plain) for _, total in seen))

        target = self.work / "c.out"
        with self.assertRaises(kgm.KgmError):
            kgm.decrypt_file(src, target, chunk_size=64,
                             cancelled=lambda: target.exists())
        self.assertFalse(target.exists())

    def test_truncated_file(self):
        src = self.work / "trunc.kgm"
        src.write_bytes(kgm.build_container(self.plain, self.key16)[:600])
        with self.assertRaises(kgm.KgmError):
            kgm.decrypt_file(src, self.work / "trunc.out")

    def test_not_kugou(self):
        src = self.work / "x.kgm"
        src.write_bytes(b"\x00" * 2000)
        with self.assertRaises(kgm.KgmError):
            kgm.decrypt_file(src, self.work / "x.out")


class TestKgg(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="qmc_kgg_"))
        self.rand = random.Random(12)
        self.plain = sine_wav(0.2) + bytes(self.rand.randrange(256) for _ in range(800))
        self.ekey = build_ekey_v1(bytes(range(0x50, 0x70)))
        self.blob = kgm.build_kgg(self.plain, self.ekey)
        self.src = self.work / "a.kgg"
        self.src.write_bytes(self.blob)

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def test_needs_keydb(self):
        with self.assertRaises(kgm.KggKeyError):
            kgm.decrypt_file(self.src, self.work / "a.out")

    def test_with_keydb(self):
        db = kgm.make_key_db(self.work / "kgg.key",
                             {kgm.KGG_SAMPLE_HASH_ID: self.ekey})
        result = kgm.decrypt_file(self.src, self.work / "a.out",
                                  keymap=kgm.KgKeyMap.from_file(db))
        self.assertEqual((self.work / "a.out").read_bytes(), self.plain)
        self.assertEqual(result.ext, "wav")

    def test_keydb_text_format(self):
        path = self.work / "keys.txt"
        path.write_text(f"# 注释\n{kgm.KGG_SAMPLE_HASH_ID}\t{self.ekey}\n", encoding="utf-8")
        keymap = kgm.KgKeyMap.from_file(path)
        self.assertEqual(keymap.lookup(kgm.KGG_SAMPLE_HASH_ID), self.ekey)
        result = kgm.decrypt_file(self.src, self.work / "a.out", keymap=keymap)
        self.assertEqual((self.work / "a.out").read_bytes(), self.plain)

    def test_hash_miss(self):
        db = kgm.make_key_db(self.work / "kgg.key", {"OTHERHASH": self.ekey})
        with self.assertRaises(kgm.KggKeyError):
            kgm.decrypt_file(self.src, self.work / "a.out",
                             keymap=kgm.KgKeyMap.from_file(db))

    def test_bad_keydb(self):
        path = self.work / "not-a-db.txt"
        path.write_text("这行没有密钥\n", encoding="utf-8")
        keymap = kgm.KgKeyMap.from_file(path)
        self.assertEqual(len(keymap), 0)
        with self.assertRaises(kgm.KggKeyError):
            kgm.decrypt_file(self.src, self.work / "a.out", keymap=keymap)

    def test_wrong_schema(self):
        import sqlite3

        path = self.work / "wrong.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE something_else (a TEXT)")
        conn.commit()
        conn.close()
        with self.assertRaises(kgm.KggKeyError):
            kgm.KgKeyMap.from_file(path)


class TestThroughPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix="qmc_kgm_pipe_"))
        cls.src = cls.work / "dl"
        cls.src.mkdir()
        cls.fixtures = build_fixtures(cls.work / "fx",
                                      with_ffmpeg=shutil.which("ffmpeg") is not None)
        for fixture in cls.fixtures:
            (cls.src / fixture.name).write_bytes(fixture.data)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def test_classify_and_convert(self):
        cases = {"kugou_kgm.kgm": "kgm", "kugou_vip.vpr": "vpr", "kugou_new.kgg": "kgg"}
        for name, kind in cases.items():
            self.assertEqual(classify(self.src / name), kind, name)

    def test_convert_kugou_files(self):
        out = self.work / "out"
        fixture = next(f for f in self.fixtures if f.name == "kugou_kgm.kgm")
        result = convert_file(self.src / "kugou_kgm.kgm", Options(out_dir=out))
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.read_bytes(), fixture.expected)

    def test_kgg_via_options(self):
        fixture = next(f for f in self.fixtures if f.name == "kugou_new.kgg")
        out = self.work / "out2"
        db = kgm.make_key_db(self.work / "kgg.key",
                             {kgm.KGG_SAMPLE_HASH_ID: fixture.kgg_ekey})
        result = convert_file(self.src / "kugou_new.kgg",
                              Options(out_dir=out, kgg_keys=str(db)))
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.read_bytes(), fixture.expected)

    def test_keymap_is_cached(self):
        fixture = next(f for f in self.fixtures if f.name == "kugou_new.kgg")
        db = kgm.make_key_db(self.work / "cache.key",
                             {kgm.KGG_SAMPLE_HASH_ID: fixture.kgg_ekey})
        opts = Options(out_dir=self.work / "out3", kgg_keys=str(db))
        first = opts.kugou_keymap()
        second = opts.kugou_keymap()
        self.assertIs(first, second, "同一个 Options 不该反复打开密钥库")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
