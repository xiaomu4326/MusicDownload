"""流密码内核：v1 偏移语义、Map/RC4、NCM 盒表。

这里刻意写了"教科书版"的逐字节实现当参照物，用它对拍优化后的分块实现，
免得只有自己和自己一致（自洽但错误）。
"""

from __future__ import annotations

import random
import unittest

from qmcstudio import cipher


def naive_v1(key: bytes, data: bytes, offset: int = 0) -> bytes:
    """逐字节版 v1 变换，直接照公开规则写，不做任何分块优化。"""
    out = bytearray()
    for index, value in enumerate(data):
        pos = offset + index
        if pos > 0x7FFF:
            pos %= 0x7FFF
        out.append(value ^ key[pos % 128])
    return bytes(out)


def naive_ncm(data: bytes, box: bytes, offset: int = 0) -> bytes:
    """逐字节版 NCM 异或（第 i 字节用 box[(i+1) % 256]）。"""
    out = bytearray(data)
    for index in range(len(out)):
        out[index] ^= box[(offset + index + 1) % 256]
    return bytes(out)


class TestV1Transform(unittest.TestCase):
    def setUp(self):
        self.rand = random.Random(11)
        self.key = bytes(self.rand.randrange(256) for _ in range(128))

    def test_key_index_boundaries(self):
        self.assertEqual(cipher.v1_key_index(0), 0)
        self.assertEqual(cipher.v1_key_index(127), 127)
        self.assertEqual(cipher.v1_key_index(128), 0)
        self.assertEqual(cipher.v1_key_index(0x7FFF), 127)
        # 关键语义：0x8000 处不是回到 0，而是 (0x8000 % 0x7FFF) % 128 == 1
        self.assertEqual(cipher.v1_key_index(0x8000), 1)
        self.assertEqual(cipher.v1_key_index(0x8001), 2)
        self.assertEqual(cipher.v1_key_index(2 * 0x7FFF + 5), 5)

    def test_matches_naive_across_offsets(self):
        rand = random.Random(12)
        for offset in (0, 1, 127, 128, 0x7FF0, 0x7FFE, 0x7FFF, 0x8000, 0x8001,
                       0x10000, 0x2FFFE):
            for length in (0, 1, 64, 129, 1000, 5000):
                data = bytes(rand.randrange(256) for _ in range(length))
                self.assertEqual(cipher.v1_transform(self.key, data, offset),
                                 naive_v1(self.key, data, offset),
                                 f"offset={offset} len={length}")

    def test_is_involution(self):
        data = bytes(range(200))
        once = cipher.v1_transform(self.key, data, 0)
        self.assertEqual(cipher.v1_transform(self.key, once, 0), data)

    def test_rejects_wrong_key_size(self):
        with self.assertRaises(ValueError):
            cipher.v1_transform(b"short", b"data")

    def test_static_key_size(self):
        self.assertEqual(len(cipher.V1_STATIC_KEY), 128)
        self.assertNotEqual(cipher.V1_STATIC_KEY.count(0), 0)


class TestMapCipher(unittest.TestCase):
    def test_compress_key_is_deterministic_and_128(self):
        key = bytes(range(200))
        first = cipher.compress_key(key)
        self.assertEqual(len(first), 128)
        self.assertEqual(first, cipher.compress_key(key))

    def test_compress_rejects_empty(self):
        with self.assertRaises(ValueError):
            cipher.compress_key(b"")

    def test_stream_roundtrip(self):
        rand = random.Random(3)
        for key_len in (1, 32, 300):
            key = bytes(rand.randrange(256) for _ in range(key_len))
            stream = cipher.make_stream(key)
            self.assertIsInstance(stream, cipher.MapStream)
            data = bytes(rand.randrange(256) for _ in range(3000))
            self.assertEqual(stream.decrypt(stream.encrypt(data, 0), 0), data)

    def test_map_matches_naive_with_compressed_key(self):
        rand = random.Random(4)
        key = bytes(rand.randrange(256) for _ in range(64))
        mapped = cipher.compress_key(key)
        data = bytes(rand.randrange(256) for _ in range(2000))
        stream = cipher.MapStream(key)
        self.assertEqual(stream.decrypt(data, 0x7FF0), naive_v1(mapped, data, 0x7FF0))


class TestRc4Cipher(unittest.TestCase):
    def make(self, length: int, seed: int = 5) -> cipher.Rc4Stream:
        rand = random.Random(seed)
        return cipher.Rc4Stream(bytes(rand.randrange(1, 256) for _ in range(length)))

    def test_selection_by_key_length(self):
        self.assertIsInstance(cipher.make_stream(bytes(300)), cipher.MapStream)
        self.assertIsInstance(cipher.make_stream(bytes(301)), cipher.Rc4Stream)

    def test_key_stream_length(self):
        stream = self.make(301)
        self.assertEqual(len(stream._stream), cipher._RC4_STREAM_CACHE)

    def test_roundtrip_across_segment_boundaries(self):
        stream = self.make(400)
        rand = random.Random(6)
        data = bytes(rand.randrange(256) for _ in range(0x1400 * 3 + 777))
        self.assertEqual(stream.decrypt(stream.encrypt(data, 0), 0), data)

    def test_chunked_equals_whole(self):
        stream = self.make(512)
        rand = random.Random(7)
        data = bytes(rand.randrange(256) for _ in range(60000))
        whole = stream.decrypt(data, 0)
        for chunk in (128, 1000, 0x1400, 4096, 65536):
            pieces = []
            for offset in range(0, len(data), chunk):
                pieces.append(stream.decrypt(data[offset:offset + chunk], offset))
            self.assertEqual(b"".join(pieces), whole, f"chunk={chunk}")

    def test_nonzero_start_offset(self):
        stream = self.make(320)
        rand = random.Random(8)
        data = bytes(rand.randrange(256) for _ in range(5000))
        whole = stream.decrypt(bytes(20000) + data, 0)[-len(data):]
        self.assertEqual(stream.decrypt(data, 20000), whole)

    def test_hash_matches_uint32_overflow(self):
        # 全部为 1 时连乘会很快触发 32 位回绕
        self.assertEqual(cipher.key_hash(b"\x01" * 40), float(1))
        values = (2, 3, 5, 7, 11)
        expected = 1
        for value in values:
            expected = (expected * value) & 0xFFFFFFFF
        self.assertEqual(cipher.key_hash(bytes(values)), float(expected))

    def test_segment_key_zero_seed(self):
        self.assertEqual(cipher.segment_key(5, 0, 12345.0), 0)


class TestNcmBox(unittest.TestCase):
    def test_box_size(self):
        self.assertEqual(len(cipher.ncm_box(bytes(range(1, 33))), ), 256)

    def test_matches_naive(self):
        rand = random.Random(9)
        for key_len in (16, 32, 256):
            key = bytes(rand.randrange(256) for _ in range(key_len))
            box = cipher.ncm_box(key)
            data = bytes(rand.randrange(256) for _ in range(1000))
            self.assertEqual(cipher.ncm_process(data, box), naive_ncm(data, box))

    def test_offset_support(self):
        box = cipher.ncm_box(bytes(range(1, 40)))
        rand = random.Random(10)
        data = bytes(rand.randrange(256) for _ in range(700))
        whole = cipher.ncm_process(bytes(3000) + data, box, 0)[-len(data):]
        self.assertEqual(cipher.ncm_process(data, box, 3000), whole)

    def test_rejects_bad_box(self):
        with self.assertRaises(ValueError):
            cipher.ncm_process(b"data", b"\x00" * 16)


class TestXorHelpers(unittest.TestCase):
    def test_xor_bytes_roundtrip(self):
        rand = random.Random(13)
        left = bytes(rand.randrange(256) for _ in range(333))
        right = bytes(rand.randrange(256) for _ in range(333))
        self.assertEqual(cipher.xor_bytes(cipher.xor_bytes(left, right), right), left)

    def test_xor_bytes_length_mismatch(self):
        with self.assertRaises(ValueError):
            cipher.xor_bytes(b"abc", b"ab")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
