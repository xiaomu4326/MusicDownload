"""歌词模块：LRC 处理、文件名解析、相似度匹配、接口封装。

默认只跑离线部分；想连真实接口跑一遍就设环境变量 ``QMC_LIVE=1``。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from qmcstudio import lyrics as L
from qmcstudio.samples import sine_wav

LIVE = os.environ.get("QMC_LIVE") == "1"


class TestLrcNormalize(unittest.TestCase):
    def test_pads_timestamps(self):
        self.assertEqual(L.normalize_lrc("[0:1.5]甲乙"), "[00:01.50]甲乙\n")
        self.assertEqual(L.normalize_lrc("[00:02]丙"), "[00:02.00]丙\n")

    def test_keeps_metadata_lines(self):
        text = L.normalize_lrc("[ti:标题]\n[ar:歌手]\n[00:01.00]词")
        self.assertIn("[ti:标题]", text)
        self.assertIn("[ar:歌手]", text)

    def test_strips_bom_and_crlf(self):
        self.assertEqual(L.normalize_lrc("\ufeff[00:01.00]词\r\n"), "[00:01.00]词\n")

    def test_drops_empty_lines(self):
        self.assertEqual(L.normalize_lrc("[00:01.00]甲\n\n\n[00:02.00]乙"),
                         "[00:01.00]甲\n[00:02.00]乙\n")

    def test_has_timestamps(self):
        self.assertTrue(L.has_timestamps("[00:01.00]x"))
        self.assertFalse(L.has_timestamps("纯文本"))


class TestMergeTranslation(unittest.TestCase):
    def test_merge(self):
        lrc = "[00:01.50]hello\n[00:03.00]world\n"
        trans = "[00:01.50]你好\n[00:03.00]世界\n"
        self.assertEqual(L.merge_translation(lrc, trans),
                         "[00:01.50]hello // 你好\n[00:03.00]world // 世界\n")

    def test_keeps_untranslated_lines(self):
        lrc = "[00:01.00]a\n[00:02.00]b\n"
        trans = "[00:01.00]甲\n"
        self.assertEqual(L.merge_translation(lrc, trans),
                         "[00:01.00]a // 甲\n[00:02.00]b\n")

    def test_empty_translation_is_noop(self):
        lrc = "[00:01.00]a\n"
        self.assertEqual(L.merge_translation(lrc, ""), lrc)

    def test_custom_separator(self):
        merged = L.merge_translation("[00:01.00]a\n", "[00:01.00]甲\n", sep=" / ")
        self.assertIn("a / 甲", merged)

    def test_multiple_timestamps_on_one_line(self):
        merged = L.merge_translation("[00:01.00][00:05.00]重复\n", "[00:05.00]重复翻译\n")
        self.assertIn("[00:01.00][00:05.00]重复 // 重复翻译", merged)


class TestQrcLike(unittest.TestCase):
    def test_bracket_pairs(self):
        out = L.from_qrc_like("[1000,500]第一句\n[2500,400]第二句")
        self.assertEqual(out, "[00:01.00]第一句\n[00:02.50]第二句\n")

    def test_json_array(self):
        out = L.from_qrc_like('{"lyric":[[1000,500,0,"甲"],[2000,600,0,"乙"]]}')
        self.assertEqual(out, "[00:01.00]甲\n[00:02.00]乙\n")

    def test_plain_lrc_untouched(self):
        self.assertEqual(L.from_qrc_like("[00:01.00]甲"), "")


class TestFileNameGuess(unittest.TestCase):
    def cases(self):
        return [
            ("YOASOBI - 夜に駆ける.mflac", ("夜に駆ける", "YOASOBI")),
            ("01. 米津玄師 - Lemon.flac", ("Lemon", "米津玄師")),
            ("周杰伦《晴天》.flac", ("晴天", "周杰伦")),
            ("Ayase - 群青 (高音质).mp3", ("群青", "Ayase")),
            ("ただの歌.m4a", ("ただの歌", "")),
            ("CD1-03  Artists - T i t l e.mp3", ("T i t l e", "Artists")),
            ("F0M0000abc.mflac", ("F0M0000abc", "")),
        ]

    def test_guess(self):
        for name, expected in self.cases():
            self.assertEqual(L.guess_from_name(name), expected, name)

    def test_noise_removed(self):
        title, artist = L.guess_from_name("歌手 - 歌名 [mqms2].flac")
        self.assertEqual((title, artist), ("歌名", "歌手"))


class TestMatching(unittest.TestCase):
    def hits(self):
        return [
            L.SongHit("qq", "a", "夜に駆ける", "YOASOBI"),
            L.SongHit("qq", "b", "夜に駆ける - From THE FIRST TAKE", "YOASOBI"),
            L.SongHit("qq", "c", "群青", "YOASOBI"),
            L.SongHit("qq", "d", "夜に駆ける", "别人"),
        ]

    def test_similarity_normalizes(self):
        self.assertEqual(L.similarity("ＬＥＭＯＮ", "lemon"), 1.0)
        self.assertGreater(L.similarity("夜に駆ける", "夜に駆ける (Live)"), 0.8)
        self.assertLess(L.similarity("完全不同的歌", "Lemon"), 0.5)

    def test_match_prefers_artist(self):
        best = L.match_best(self.hits(), "夜に駆ける", "YOASOBI")
        self.assertEqual(best.song_id, "a")

    def test_match_without_artist(self):
        best = L.match_best(self.hits(), "群青", "")
        self.assertEqual(best.song_id, "c")

    def test_match_empty(self):
        self.assertIsNone(L.match_best([], "x", ""))

    def test_scores_are_set(self):
        hits = self.hits()
        L.match_best(hits, "夜に駆ける", "YOASOBI")
        self.assertTrue(all(hit.score > 0 for hit in hits))

    def test_describe_hits(self):
        text = L.describe_hits(self.hits()[:2])
        self.assertIn("1.", text)
        self.assertIn("YOASOBI", text)


class TestAutoTimestamp(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(L.auto_timestamp(""), "")
        self.assertEqual(L.auto_timestamp("  \n\n "), "")

    def test_even_spacing(self):
        self.assertEqual(L.auto_timestamp("甲\n乙", interval=1.0),
                         "[00:00.00]甲\n[00:01.00]乙\n")

    def test_start_offset_and_blank_lines(self):
        self.assertEqual(L.auto_timestamp("甲\n\n乙", interval=2.0, start=1.0),
                         "[00:01.00]甲\n[00:03.00]乙\n")

    def test_keeps_metadata_lines(self):
        self.assertEqual(L.auto_timestamp("[ti:T]\n[ar:A]\n甲", interval=2.0),
                         "[ti:T]\n[ar:A]\n[00:00.00]甲\n")

    def test_never_double_stamps(self):
        src = "[00:01.00]甲\n[00:02.00]乙"
        self.assertEqual(L.auto_timestamp(src, interval=2.0),
                         "[00:01.00]甲\n[00:02.00]乙\n")

    def test_interval_floor(self):
        self.assertEqual(L.auto_timestamp("甲", interval=0), "[00:00.00]甲\n")


class TestShiftLrc(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(L.shift_lrc("[00:01.00]甲", 0.5), "[00:01.50]甲\n")

    def test_negative(self):
        self.assertEqual(L.shift_lrc("[00:01.00]甲", -0.5), "[00:00.50]甲\n")

    def test_clamped_at_zero(self):
        self.assertEqual(L.shift_lrc("[00:00.10]甲", -5), "[00:00.00]甲\n")

    def test_metadata_untouched(self):
        self.assertEqual(L.shift_lrc("[ti:x]\n[00:01.00]甲", 1),
                         "[ti:x]\n[00:02.00]甲\n")

    def test_multiple_stamps(self):
        self.assertEqual(L.shift_lrc("[00:01.00][00:03.00]副歌", 0.25),
                         "[00:01.25][00:03.25]副歌\n")

    def test_minute_carry(self):
        self.assertEqual(L.shift_lrc("[00:59.90]甲", 0.2), "[01:00.10]甲\n")

    def test_empty(self):
        self.assertEqual(L.shift_lrc("", 1), "")


class TestReadAndAttach(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="qmc_lrc2_"))

    def test_read_encodings(self):
        payload = "[00:01.00]中文 テスト\n"
        for enc in ("utf-8", "utf-8-sig", "gb18030"):
            path = self.dir / f"{enc}.lrc"
            path.write_bytes(payload.encode(enc))
            self.assertEqual(L.read_lrc_file(path), payload, enc)
        path = self.dir / "u16.lrc"
        path.write_bytes("[00:01.00]十六\n".encode("utf-16"))
        self.assertEqual(L.read_lrc_file(path), "[00:01.00]十六\n")

    def test_attach_writes_sidecar(self):
        audio = self.dir / "song.wav"
        audio.write_bytes(sine_wav(0.2))
        target = L.attach_lrc(audio, "[00:01.00]甲")
        self.assertEqual(target.name, "song.lrc")
        self.assertEqual(target.read_text(encoding="utf-8"), "[00:01.00]甲\n")

    def test_attach_refuses_overwrite(self):
        audio = self.dir / "song.wav"
        audio.write_bytes(sine_wav(0.2))
        L.attach_lrc(audio, "[00:01.00]甲")
        with self.assertRaises(FileExistsError):
            L.attach_lrc(audio, "[00:02.00]乙", overwrite=False)
        self.assertEqual(audio.with_suffix(".lrc").read_text(encoding="utf-8"),
                         "[00:01.00]甲\n")

    def test_attach_embed_into_mp3(self):
        import shutil as _shutil

        from qmcstudio.samples import encode_with_ffmpeg
        from qmcstudio.tags import read_tags

        if not _shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg 生成 mp3")
        data = encode_with_ffmpeg(sine_wav(0.3), "mp3", self.dir)
        audio = self.dir / "song.mp3"
        audio.write_bytes(data)
        L.attach_lrc(audio, "[00:01.00]甲\n[00:03.00]乙", embed=True)
        self.assertIn("甲", read_tags(audio).lyrics)


class TestWriteLrc(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="qmc_lrc_"))

    def test_utf8(self):
        path = L.write_lrc(self.dir / "a.lrc", "[00:01.00]甲", "utf-8")
        self.assertEqual(path.read_bytes()[:3], b"[00")
        self.assertEqual(path.read_text(encoding="utf-8"), "[00:01.00]甲\n")

    def test_utf8_sig(self):
        path = L.write_lrc(self.dir / "b.lrc", "[00:01.00]甲", "utf-8-sig")
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_gbk(self):
        path = L.write_lrc(self.dir / "c.lrc", "[00:01.00]甲", "gbk")
        self.assertEqual(path.read_bytes().decode("gb18030"), "[00:01.00]甲\n")

    def test_creates_parent_dir(self):
        path = L.write_lrc(self.dir / "sub" / "d.lrc", "[00:01.00]甲")
        self.assertTrue(path.exists())


class TestProviders(unittest.TestCase):
    def test_alias_resolution(self):
        self.assertEqual(L.get_provider("QQ音乐").name, "qq")
        self.assertEqual(L.get_provider("163").name, "netease")
        self.assertEqual(L.get_provider("网易云").name, "netease")

    def test_unknown_source(self):
        with self.assertRaises(L.LyricError):
            L.get_provider("酷狗")

    def test_rsa_encrypt_shape(self):
        out = L._rsa_encrypt("0123456789abcdef")
        self.assertEqual(len(out), 256)
        int(out, 16)  # 必须是合法十六进制
        self.assertEqual(out, out.lower())

    def test_rsa_encrypt_deterministic(self):
        self.assertEqual(L._rsa_encrypt("abc"), L._rsa_encrypt("abc"))

    def test_empty_search_returns_empty(self):
        self.assertEqual(L.search(""), [])


@unittest.skipUnless(LIVE, "需要联网：设 QMC_LIVE=1 打开")
class TestLive(unittest.TestCase):
    def test_qq(self):
        hits = L.search("夜に駆ける", "qq", limit=5)
        self.assertTrue(hits)
        doc = L.fetch(hits[0].song_id, "qq", hits[0])
        self.assertTrue(L.has_timestamps(doc.lrc))

    def test_netease(self):
        hits = L.search("夜に駆ける", "netease", limit=5)
        self.assertTrue(hits)
        doc = L.fetch(hits[0].song_id, "netease", hits[0])
        self.assertTrue(L.has_timestamps(doc.lrc))

    def test_auto_find(self):
        found = L.auto_find("夜に駆ける", "YOASOBI", "qq")
        self.assertIsNotNone(found)
        hit, doc = found
        self.assertIn("夜", hit.title)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
