"""AES 实现的正确性。

用 FIPS-197 / NIST SP800-38A 官方向量。如果本机装了 pycryptodomex，
再做一轮随机差分校验（不是必须依赖）。
"""

from __future__ import annotations

import random
import unittest

from qmcstudio.aes import (AES, aes_cbc_decrypt, aes_cbc_encrypt, aes_ecb_decrypt,
                           aes_ecb_encrypt, pkcs7_pad, pkcs7_unpad)

PLAIN = bytes.fromhex("00112233445566778899aabbccddeeff")


class TestAesKnownVectors(unittest.TestCase):
    def test_fips197_c1_128(self):
        aes = AES(bytes.fromhex("000102030405060708090a0b0c0d0e0f"))
        cipher = aes.encrypt_block(PLAIN)
        self.assertEqual(cipher.hex(), "69c4e0d86a7b0430d8cdb78070b4c55a")
        self.assertEqual(aes.decrypt_block(cipher), PLAIN)

    def test_fips197_c2_192(self):
        aes = AES(bytes.fromhex("000102030405060708090a0b0c0d0e0f1011121314151617"))
        cipher = aes.encrypt_block(PLAIN)
        self.assertEqual(cipher.hex(), "dda97ca4864cdfe06eaf70a0ec0d7191")
        self.assertEqual(aes.decrypt_block(cipher), PLAIN)

    def test_fips197_c3_256(self):
        aes = AES(bytes.fromhex(
            "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"))
        cipher = aes.encrypt_block(PLAIN)
        self.assertEqual(cipher.hex(), "8ea2b7ca516745bfeafc49904b496089")
        self.assertEqual(aes.decrypt_block(cipher), PLAIN)

    def test_sp800_38a_cbc(self):
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plain = bytes.fromhex(
            "6bc1bee22e409f96e93d7e117393172a"
            "ae2d8a571e03ac9c9eb76fac45af8e51"
            "30c81c46a35ce411e5fbc1191a0a52ef"
            "f69f2445df4f9b17ad2b417be66c3710"
        )
        expected = (
            "7649abac8119b246cee98e9b12e9197d"
            "5086cb9b507219ee95db113a917678b2"
            "73bed6b8e3c1743b7116e69e22229516"
            "3ff1caa1681fac09120eca307586e1a7"
        )
        self.assertEqual(aes_cbc_encrypt(key, iv, plain).hex(), expected)
        self.assertEqual(aes_cbc_decrypt(key, iv, bytes.fromhex(expected)), plain)


class TestAesModes(unittest.TestCase):
    def test_ecb_roundtrip(self):
        key = bytes(range(16))
        data = bytes(range(64))
        self.assertEqual(aes_ecb_decrypt(key, aes_ecb_encrypt(key, data)), data)

    def test_ecb_rejects_partial_block(self):
        with self.assertRaises(ValueError):
            aes_ecb_encrypt(bytes(16), b"1234567890")

    def test_pkcs7(self):
        for length in (0, 1, 15, 16, 17, 31, 32):
            payload = bytes(length)
            padded = pkcs7_pad(payload)
            self.assertEqual(len(padded) % 16, 0)
            self.assertEqual(pkcs7_unpad(padded), payload)

    def test_pkcs7_rejects_garbage(self):
        with self.assertRaises(ValueError):
            pkcs7_unpad(b"\x00" * 16)

    def test_bad_key_length(self):
        with self.assertRaises(ValueError):
            AES(b"short key")


class TestAesDifferential(unittest.TestCase):
    """有 pycryptodomex 就顺带对拍一遍，没有就跳过。"""

    @classmethod
    def setUpClass(cls):
        try:
            from Cryptodome.Cipher import AES as ReferenceAES  # noqa: N813
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("没有 pycryptodomex，跳过差分校验")
        cls.ref = ReferenceAES

    def test_random_blocks(self):
        rand = random.Random(20241208)
        for key_len in (16, 24, 32):
            key = bytes(rand.randrange(256) for _ in range(key_len))
            reference = self.ref.new(key, self.ref.MODE_ECB)
            for _ in range(8):
                block = bytes(rand.randrange(256) for _ in range(16))
                self.assertEqual(AES(key).encrypt_block(block), reference.encrypt(block))

    def test_random_cbc(self):
        rand = random.Random(7)
        key = bytes(rand.randrange(256) for _ in range(16))
        iv = bytes(rand.randrange(256) for _ in range(16))
        data = bytes(rand.randrange(256) for _ in range(160))
        reference = self.ref.new(key, self.ref.MODE_CBC, iv)
        self.assertEqual(aes_cbc_encrypt(key, iv, data), reference.encrypt(data))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
