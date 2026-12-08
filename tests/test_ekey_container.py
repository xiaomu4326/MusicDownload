"""EKey 派生与文件尾部元数据解析。"""

from __future__ import annotations

import unittest

from qmcstudio.container import FooterError, parse_footer
from qmcstudio.ekey import EKeyError, derive_master_key, looks_like_ekey
from qmcstudio.qmc import build_footer_pc_v1, build_footer_qtag, build_footer_stag
from qmcstudio.samples import build_ekey_v1, build_ekey_v2


class TestEKey(unittest.TestCase):
    def test_simple_key_values_are_stable(self):
        # 这 8 个字节是算法写死的表；改动会导致所有 v1 EKey 解不开
        from qmcstudio.ekey import SIMPLE_KEY
        self.assertEqual(len(SIMPLE_KEY), 8)
        self.assertEqual(list(SIMPLE_KEY), [105, 86, 70, 56, 43, 32, 21, 11])

    def test_v1_roundtrip(self):
        for length in (8, 16, 32, 64, 300, 512):
            master = bytes((i * 13 + 7) & 0xFF for i in range(length))
            ekey = build_ekey_v1(master)
            self.assertTrue(looks_like_ekey(ekey.encode("ascii")))
            self.assertEqual(derive_master_key(ekey), master, f"长度 {length}")

    def test_v2_roundtrip(self):
        for length in (16, 64, 320, 700):
            master = bytes((i * 31 + 5) & 0xFF for i in range(length))
            ekey = build_ekey_v2(master)
            self.assertTrue(ekey.startswith("UVFNdXNpYyBFbmNWMixLZXk6"))
            self.assertEqual(derive_master_key(ekey), master, f"长度 {length}")

    def test_rejects_empty(self):
        with self.assertRaises(EKeyError):
            derive_master_key(b"")

    def test_rejects_garbage(self):
        with self.assertRaises(EKeyError):
            derive_master_key(b"!!!!not-base64!!!!")

    def test_accepts_bytes(self):
        master = bytes(range(1, 40))
        self.assertEqual(derive_master_key(build_ekey_v1(master).encode("ascii")), master)

    def test_looks_like_ekey(self):
        self.assertFalse(looks_like_ekey(b"abc"))
        self.assertFalse(looks_like_ekey(b"\x00\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b"))
        self.assertTrue(looks_like_ekey(b"A" * 40))


class TestFooter(unittest.TestCase):
    def test_pc_v1(self):
        ekey = build_ekey_v1(bytes(range(64)))
        footer = parse_footer(b"\x00" * 40 + build_footer_pc_v1(ekey))
        self.assertIsNotNone(footer)
        self.assertEqual(footer.kind, "PcV1Legacy")
        self.assertEqual(footer.ekey, ekey)
        self.assertEqual(footer.size, len(ekey) + 4)
        self.assertTrue(footer.has_key)

    def test_qtag(self):
        ekey = build_ekey_v2(bytes(range(80)))
        footer = parse_footer(b"audio" * 10 + build_footer_qtag(ekey, 98765))
        self.assertIsNotNone(footer)
        self.assertEqual(footer.kind, "QTag")
        self.assertEqual(footer.ekey, ekey)
        self.assertEqual(footer.extra["resource_id"], 98765)

    def test_stag_has_no_key(self):
        footer = parse_footer(b"audio" * 10 + build_footer_stag(1234, "001ABC"))
        self.assertIsNotNone(footer)
        self.assertEqual(footer.kind, "STag")
        self.assertFalse(footer.has_key)
        self.assertEqual(footer.extra["media_mid"], "001ABC")
        self.assertEqual(footer.extra["resource_id"], 1234)

    def test_musicex(self):
        # 结构：inner(0xB0) + 长度(0xC0, LE) + 版本(1, LE) + "musicex\0"，共 0xC0 字节
        inner = bytearray(0xB0 - 0)
        inner = bytearray(0xC0 - 0x10)
        mid = "001abcDEF".encode("utf-16-le")
        name = "AIM0000xyz".encode("utf-16-le")
        inner[12:12 + len(mid)] = mid
        inner[12 + 60:12 + 60 + len(name)] = name
        tail = bytes(inner) + (0xC0).to_bytes(4, "little") + (1).to_bytes(4, "little") + b"musicex\x00"
        self.assertEqual(len(tail), 0xC0)

        footer = parse_footer(b"audio" * 20 + tail)
        self.assertIsNotNone(footer, "musicex 应该被识别")
        self.assertEqual(footer.kind, "PcV2MusicEx")
        self.assertFalse(footer.has_key)
        self.assertEqual(footer.extra["mid"], "001abcDEF")
        self.assertEqual(footer.extra["media_filename"], "AIM0000xyz")
        self.assertEqual(footer.size, 0xC0)

    def test_unknown_returns_none(self):
        self.assertIsNone(parse_footer(b"\x00" * 1024))

    def test_truncated_known_marker_raises(self):
        with self.assertRaises(FooterError):
            parse_footer(b"\x00" * 8 + b"QTag")

    def test_describe(self):
        ekey = build_ekey_v1(bytes(range(64)))
        footer = parse_footer(build_footer_pc_v1(ekey))
        text = footer.describe()
        self.assertIn("PcV1Legacy", text)
        self.assertIn("内嵌 EKey", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
