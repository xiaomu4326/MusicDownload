"""TEA（tc_tea 变种 CBC）的正确性。"""

from __future__ import annotations

import random
import unittest

from qmcstudio.tea import tea_cbc_decrypt, tea_cbc_encrypt, tea_decrypt_block, tea_encrypt_block


class TestTea(unittest.TestCase):
    def test_block_roundtrip(self):
        rand = random.Random(1)
        for _ in range(50):
            key = bytes(rand.randrange(256) for _ in range(16))
            block = rand.getrandbits(64)
            words = tuple(int.from_bytes(key[i:i + 4], "big") for i in range(0, 16, 4))
            self.assertEqual(tea_decrypt_block(tea_encrypt_block(block, words), words), block)

    def test_cbc_roundtrip_many_lengths(self):
        rand = random.Random(2)
        salt = bytes(range(0xA0, 0xAA))
        for length in list(range(0, 40)) + [63, 64, 65, 200]:
            key = bytes(rand.randrange(256) for _ in range(16))
            plain = bytes(rand.randrange(256) for _ in range(length))
            cipher = tea_cbc_encrypt(plain, key, salt)
            self.assertEqual(len(cipher) % 8, 0)
            self.assertEqual(tea_cbc_decrypt(cipher, key), plain, f"长度 {length}")

    def test_rejects_short_ciphertext(self):
        with self.assertRaises(ValueError):
            tea_cbc_decrypt(b"\x00" * 8, bytes(16))

    def test_rejects_wrong_key(self):
        key = bytes(range(16))
        cipher = tea_cbc_encrypt(b"hello world", key, bytes(10))
        with self.assertRaises(ValueError):
            tea_cbc_decrypt(cipher, bytes(reversed(range(16))))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
