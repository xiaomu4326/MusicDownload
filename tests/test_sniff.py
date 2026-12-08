"""音频格式嗅探。"""

from __future__ import annotations

import unittest

from qmcstudio.sniff import is_audio, mp3_frame_length, sniff, sniff_audio, tag_prefix_size


def mp3_frames(count: int = 3, frame_len: int = 417) -> bytes:
    """造几帧合法的 MPEG-1 Layer III 帧头（0xFFFB9000, 128kbps/44.1kHz）。"""
    header = bytes((0xFF, 0xFB, 0x90, 0x00))
    frame = header + bytes(frame_len - 4)
    return frame * count


def id3_header(size: int) -> bytes:
    return b"ID3\x03\x00\x00" + bytes(((size >> 21) & 0x7F, (size >> 14) & 0x7F,
                                      (size >> 7) & 0x7F, size & 0x7F))


class TestMagic(unittest.TestCase):
    def test_known_formats(self):
        cases = {
            b"fLaC" + bytes(200): "flac",
            b"OggS" + bytes(200): "ogg",
            b"RIFF\x00\x00\x00\x00WAVEfmt " + bytes(200): "wav",
            b"MAC " + bytes(200): "ape",
            b"FRM8" + bytes(200): "dff",
            b"\x1a\x45\xdf\xa3" + bytes(200): "mka",
            b"\x00\x00\x00\x20ftypM4A " + bytes(200): "m4a",
            b"\x00\x00\x00\x20ftypisom" + bytes(200): "m4a",
        }
        for data, expected in cases.items():
            self.assertEqual(sniff(data), expected, expected)

    def test_mp3_without_id3(self):
        self.assertEqual(sniff(mp3_frames()), "mp3")

    def test_mp3_with_id3(self):
        data = id3_header(100) + bytes(100) + mp3_frames()
        self.assertEqual(sniff(data), "mp3")

    def test_flac_with_id3_and_ape_tags(self):
        ape = b"APETAGEX" + bytes(8) + (0).to_bytes(4, "little") + bytes(12)
        data = id3_header(50) + bytes(50) + ape + b"fLaC" + bytes(200)
        self.assertEqual(sniff(data), "flac")

    def test_aac_adts(self):
        self.assertEqual(sniff(b"\xff\xf1\x50\x80" + bytes(300)), "aac")

    def test_garbage(self):
        self.assertEqual(sniff(b"\x00" * 5000), "bin")

    def test_too_short_returns_none(self):
        self.assertIsNone(sniff(b"\x00\x01"))

    def test_incremental_need(self):
        ext, need = sniff_audio(b"\x00\x00\x00\x00")
        self.assertIsNone(ext)
        self.assertGreater(need, 0)

    def test_is_audio(self):
        self.assertTrue(is_audio(b"fLaC" + bytes(100)))
        self.assertFalse(is_audio(b"\x01" * 8))


class TestMp3Frames(unittest.TestCase):
    def test_frame_length_mpeg1_layer3(self):
        header = int.from_bytes(bytes((0xFF, 0xFB, 0x90, 0x00)), "big")
        self.assertEqual(mp3_frame_length(header), 417)

    def test_invalid_headers(self):
        self.assertEqual(mp3_frame_length(0), 0)
        self.assertEqual(mp3_frame_length(int.from_bytes(b"\xff\xe9\x00\x00", "big")), 0)

    def test_two_frames_is_not_enough(self):
        # 只有两帧时判定过于草率，应该不下结论
        self.assertNotEqual(sniff(mp3_frames(2) + bytes(4000)), "mp3")


class TestTagPrefix(unittest.TestCase):
    def test_id3_size(self):
        data = id3_header(128) + bytes(128) + b"fLaC" + bytes(64)
        offset, need = tag_prefix_size(data)
        self.assertEqual(offset, 10 + 128)
        self.assertEqual(need, 0)

    def test_asks_for_more_when_buffer_ends_at_tag(self):
        # 标签刚好贴在缓冲区末尾时，函数会要求更多字节以便确认后面没有第二个标签
        data = id3_header(128) + bytes(128) + b"fLaC"
        offset, need = tag_prefix_size(data)
        self.assertEqual(offset, 10 + 128)
        self.assertGreater(need, len(data))

    def test_nested_prefixes(self):
        data = id3_header(10) + bytes(10) + id3_header(20) + bytes(20) + b"fLaC"
        offset, _ = tag_prefix_size(data)
        self.assertEqual(offset, 10 + 10 + 10 + 20)

    def test_needs_more(self):
        _, need = tag_prefix_size(b"ID3\x03")
        self.assertGreater(need, 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
