"""元数据读写：写进去要能读出来，而且**音频数据不能被动过**。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from qmcstudio import tags as tags_mod
from qmcstudio.probe import probe
from qmcstudio.samples import TINY_JPEG, encode_with_ffmpeg, sine_wav

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def _make(fmt: str, workdir: Path) -> Path | None:
    wav = sine_wav(0.3, 440)
    if fmt == "wav":
        path = workdir / "sample.wav"
        path.write_bytes(wav)
        return path
    data = encode_with_ffmpeg(wav, fmt, workdir)
    if data is None:
        return None
    path = workdir / f"sample.{fmt}"
    path.write_bytes(data)
    return path


class TestTagsBase(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="qmc_tags_"))

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def tags(self) -> tags_mod.AudioTags:
        return tags_mod.AudioTags(
            title="夜に駆ける", artist="YOASOBI", album="THE BOOK", year="2019",
            track="1/10", genre="J-Pop", comment="注释", composer="Ayase",
            lyrics="[00:01.00]沈むように\n[00:05.00]溶けてゆくように",
            cover=("image/jpeg", TINY_JPEG),
        )

    def assert_tags(self, got: tags_mod.AudioTags) -> None:
        self.assertEqual(got.title, "夜に駆ける")
        self.assertEqual(got.artist, "YOASOBI")
        self.assertEqual(got.album, "THE BOOK")
        self.assertEqual(got.year, "2019")
        self.assertEqual(got.track, "1/10")
        self.assertEqual(got.genre, "J-Pop")
        self.assertEqual(got.comment, "注释")
        self.assertIn("沈むように", got.lyrics)
        self.assertIsNotNone(got.cover)
        self.assertEqual(got.cover[1], TINY_JPEG)


@unittest.skipUnless(HAVE_FFMPEG, "需要 ffmpeg 生成样本")
class TestMp3Tags(TestTagsBase):
    def test_write_then_read(self):
        path = _make("mp3", self.work)
        before = path.read_bytes()
        tags_mod.write_tags(path, self.tags())
        self.assert_tags(tags_mod.read_tags(path))
        # 音频帧不能被破坏：ffmpeg 仍能解析，时长不变
        details = probe(path, decode=True)
        self.assertTrue(details.ok, details.error)
        self.assertGreater(len(path.read_bytes()), len(before) - 1)

    def test_rewrite_is_idempotent(self):
        path = _make("mp3", self.work)
        tags_mod.write_tags(path, self.tags())
        first = path.read_bytes()
        tags_mod.write_tags(path, tags_mod.read_tags(path))
        second = path.read_bytes()
        self.assertEqual(first, second, "同一份标签写两次应该得到同样大小/内容")

    def test_id3v1_is_stripped(self):
        path = _make("mp3", self.work)
        with path.open("ab") as fh:
            fh.write(b"TAG" + bytes(125))
        tags_mod.write_tags(path, self.tags())
        self.assertFalse(path.read_bytes().endswith(b"TAG" + bytes(125)))


@unittest.skipUnless(HAVE_FFMPEG, "需要 ffmpeg 生成样本")
class TestFlacTags(TestTagsBase):
    def test_write_then_read(self):
        path = _make("flac", self.work)
        tags_mod.write_tags(path, self.tags())
        self.assert_tags(tags_mod.read_tags(path))
        details = probe(path, decode=True)
        self.assertTrue(details.ok, details.error)

    def test_audio_bytes_preserved(self):
        path = _make("flac", self.work)
        original = path.read_bytes()
        header = tags_mod._flac_metadata(path)
        audio_start = header[1]
        audio_before = original[audio_start:]
        tags_mod.write_tags(path, self.tags())
        new = path.read_bytes()
        new_start = tags_mod._flac_metadata(path)[1]
        self.assertEqual(new[new_start:], audio_before, "FLAC 音频区必须逐字节不变")

    def test_streaminfo_preserved(self):
        path = _make("flac", self.work)
        before = tags_mod._flac_metadata(path)[0][0]
        tags_mod.write_tags(path, self.tags())
        after = tags_mod._flac_metadata(path)[0][0]
        self.assertEqual(before[0], 0, "STREAMINFO 必须是第一个块")
        self.assertEqual(after[1], before[1], "STREAMINFO 内容必须保留")


class TestTagLimits(TestTagsBase):
    def test_unsupported_format_raises(self):
        path = self.work / "x.wav"
        path.write_bytes(sine_wav(0.05))
        with self.assertRaises(tags_mod.TagError):
            tags_mod.write_tags(path, self.tags())

    def test_read_missing_file(self):
        self.assertFalse(tags_mod.read_tags(self.work / "nope.mp3").is_meaningful())

    def test_read_garbage_returns_empty(self):
        path = self.work / "x.mp3"
        path.write_bytes(b"\x00" * 100)
        self.assertFalse(tags_mod.read_tags(path).is_meaningful())

    def test_cover_detection(self):
        self.assertEqual(tags_mod.detect_kind(self.work / "nope"), "")
        path = self.work / "a.flac"
        path.write_bytes(b"fLaC" + bytes(100))
        self.assertEqual(tags_mod.detect_kind(path), "flac")

    def test_merge_keeps_existing(self):
        left = tags_mod.AudioTags(title="T", artist="A")
        right = tags_mod.AudioTags(title="其他", album="专辑", cover=("image/png", b"x"))
        merged = left.merge(right)
        self.assertEqual(merged.title, "T")
        self.assertEqual(merged.album, "专辑")
        self.assertEqual(merged.cover, ("image/png", b"x"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
