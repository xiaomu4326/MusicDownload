"""EKey 来源：SQLite 密钥库、文本列表、默认路径探测。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from qmcstudio.keysdb import (KeyStore, KeyStoreError, guess_default_stores,
                              load_key_file, load_key_store)


class TestKeyStore(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="qmc_keys_"))
        self.db = self.work / "player_process_db"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE audio_file_ekey_table (file_path TEXT, ekey TEXT)")
        conn.executemany(
            "INSERT INTO audio_file_ekey_table VALUES (?, ?)",
            [("/sdcard/qqmusic/AIM0000abc123.mflac", "EKEY_ONE"),
             ("/sdcard/qqmusic/song two.mgg", "EKEY_TWO"),
             (None, "SHOULD_BE_SKIPPED")],
        )
        conn.execute("CREATE TABLE unrelated (x TEXT)")
        conn.commit()
        conn.close()

    def test_load_sqlite(self):
        rows = load_key_store(self.db)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "AIM0000abc123.mflac")
        self.assertEqual(rows[0][1], "EKEY_ONE")

    def test_lookup_by_basename(self):
        store = KeyStore.from_path(self.db)
        self.assertEqual(store.lookup("AIM0000abc123.mflac"), "EKEY_ONE")
        self.assertEqual(store.lookup(r"D:\elsewhere\song two.mgg"), "EKEY_TWO")

    def test_lookup_by_substring_mid(self):
        store = KeyStore.from_path(self.db)
        self.assertEqual(store.lookup(None, "0000abc123"), "EKEY_ONE")

    def test_lookup_miss(self):
        store = KeyStore.from_path(self.db)
        self.assertIsNone(store.lookup("nothing.mflac"))

    def test_iter_keys_dedupes(self):
        store = KeyStore([("a", "K"), ("b", "K"), ("c", "L")], "内存")
        self.assertEqual([k for _, k in store.iter_keys()], ["K", "L"])

    def test_len_and_bool(self):
        self.assertFalse(KeyStore())
        self.assertTrue(KeyStore([("a", "K")]))
        self.assertEqual(len(KeyStore([("a", "K")])), 1)

    def test_unknown_schema_raises(self):
        other = self.work / "other.db"
        conn = sqlite3.connect(other)
        conn.execute("CREATE TABLE nothing_here (x TEXT)")
        conn.commit()
        conn.close()
        with self.assertRaises(KeyStoreError):
            load_key_store(other)

    def test_missing_file_raises(self):
        with self.assertRaises(KeyStoreError):
            KeyStore.from_path(self.work / "nope.db")

    def test_text_file(self):
        path = self.work / "ekey.txt"
        path.write_text("# 注释\nAIM1.mflac\tEKEY_A\nEKEY_B\n", encoding="utf-8")
        rows = load_key_file(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], ("AIM1.mflac", "EKEY_A"))
        self.assertEqual(rows[1][1], "EKEY_B")
        store = KeyStore.from_path(path)
        self.assertEqual(store.lookup("AIM1.mflac"), "EKEY_A")

    def test_text_file_bad_encoding_does_not_crash(self):
        path = self.work / "bad.txt"
        path.write_bytes(b"\xff\xfe garbage line\n")
        self.assertTrue(isinstance(load_key_file(path), list))

    def test_guess_default_stores_returns_paths(self):
        for path in guess_default_stores():
            self.assertIsInstance(path, Path)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
