"""转换流水线：扫描、分类、命名、重名策略、临时文件清理、转码。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from qmcstudio.pipeline import (Options, classify, convert_file, pick_output_path,
                                render_name, sanitize, scan)
from qmcstudio.samples import build_fixtures, sine_wav
from qmcstudio.tags import AudioTags, read_tags

WORK: Path
SOURCE: Path
FIXTURES: list = []


def setUpModule() -> None:
    global WORK, SOURCE, FIXTURES
    WORK = Path(tempfile.mkdtemp(prefix="qmc_pipe_"))
    SOURCE = WORK / "download"
    SOURCE.mkdir()
    FIXTURES = build_fixtures(WORK / "fx", with_ffmpeg=shutil.which("ffmpeg") is not None)
    for fixture in FIXTURES:
        (SOURCE / fixture.name).write_bytes(fixture.data)


def tearDownModule() -> None:
    shutil.rmtree(WORK, ignore_errors=True)


def expected_of(name: str) -> bytes:
    for fixture in FIXTURES:
        if fixture.name == name:
            return fixture.expected
    raise AssertionError(name)


def strip_id3(data: bytes) -> bytes:
    """去掉开头的 ID3v2 标签（写元数据会加/换标签，音频数据才是要比对的东西）。"""
    if len(data) < 10 or data[:3] != b"ID3":
        return data
    size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
    return data[10 + size:]


class TestScanAndClassify(unittest.TestCase):
    def test_scan_finds_encrypted(self):
        files = scan([SOURCE], recursive=True)
        names = {f.name for f in files}
        self.assertIn("pc_map.mflac", names)
        self.assertIn("netease.ncm", names)
        self.assertEqual(len(files), len(FIXTURES))

    def test_scan_skips_plain_when_default(self):
        plain = WORK / "plain"
        plain.mkdir(exist_ok=True)
        (plain / "a.mp3").write_bytes(sine_wav(0.02))
        self.assertEqual(scan([plain]), [])
        found = scan([plain], exts=frozenset({"mp3"}))
        self.assertEqual(len(found), 1)

    def test_scan_recursive(self):
        nested = WORK / "nested" / "sub"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "x.mflac").write_bytes(b"\x00" * 20)
        self.assertTrue(scan([WORK / "nested"], recursive=True))
        self.assertFalse([p for p in scan([WORK / "nested"], recursive=False)
                          if p.name == "x.mflac"])

    def test_scan_hides_dotfiles(self):
        hidden = WORK / "hidden"
        hidden.mkdir(exist_ok=True)
        (hidden / ".secret.mflac").write_bytes(b"\x00" * 20)
        self.assertEqual(scan([hidden]), [])

    def test_classify(self):
        self.assertEqual(classify(SOURCE / "pc_map.mflac"), "qmc")
        self.assertEqual(classify(SOURCE / "netease.ncm"), "ncm")
        plain = WORK / "p.mp3"
        plain.write_bytes(sine_wav(0.02))
        self.assertEqual(classify(plain), "plain")
        fake = WORK / "x.kgm"
        fake.write_bytes(b"\x7c\x40" + bytes(50))   # 扩展名像酷狗，但魔数不对
        self.assertEqual(classify(fake), "unsupported")

        self.assertEqual(classify(SOURCE / "kugou_kgm.kgm"), "kgm")
        self.assertEqual(classify(SOURCE / "kugou_vip.vpr"), "vpr")
        self.assertEqual(classify(SOURCE / "kugou_new.kgg"), "kgg")


class TestNaming(unittest.TestCase):
    def test_render_template(self):
        tags = AudioTags(title="Lemon", artist="米津玄師", album="STRAY SHEEP",
                         year="2018", track="01")
        src = Path("F0M0000abc.mflac")
        self.assertEqual(render_name("{artist} - {title}", tags, src), "米津玄師 - Lemon")
        self.assertEqual(render_name("{track}. {title}", tags, src), "01. Lemon")
        self.assertEqual(render_name("{year} {album}/{title}", tags, src), "2018 STRAY SHEEP_Lemon")

    def test_render_unknown_field_is_empty(self):
        tags = AudioTags(title="T")
        self.assertEqual(render_name("{nope} {title}", tags, Path("x.mflac")), "T")

    def test_render_without_tags_falls_back_to_stem(self):
        self.assertEqual(render_name("{artist} - {title}", AudioTags(), Path("abc.mflac")), "abc")

    def test_sanitize(self):
        self.assertEqual(sanitize('a<b>c'), "a_b_c")
        self.assertEqual(sanitize("a/b\\c"), "a_b_c")
        self.assertEqual(sanitize("CON"), "_CON")
        self.assertEqual(sanitize("   "), "track")
        self.assertLessEqual(len(sanitize("x" * 400)), 140)

    def test_pick_output_path_conflict(self):
        out = WORK / "conflict"
        out.mkdir(exist_ok=True)
        (out / "song.flac").write_bytes(b"x")
        self.assertEqual(pick_output_path(out, "song", "flac", conflict="suffix").name,
                         "song (2).flac")
        self.assertEqual(pick_output_path(out, "song", "flac", conflict="skip").name,
                         "song.flac")
        self.assertEqual(pick_output_path(out, "song", "flac", conflict="overwrite").name,
                         "song.flac")
        (out / "song (2).flac").write_bytes(b"x")
        self.assertEqual(pick_output_path(out, "song", "flac", conflict="suffix").name,
                         "song (3).flac")


class TestConvert(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="qmc_out_", dir=WORK))

    def test_convert_qmc(self):
        opts = Options(out_dir=self.out)
        result = convert_file(SOURCE / "pc_map.mflac", opts)
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.read_bytes(), expected_of("pc_map.mflac"))
        self.assertEqual(result.out.suffix, ".flac")

    def test_convert_ncm_uses_meta_for_name(self):
        opts = Options(out_dir=self.out)
        result = convert_file(SOURCE / "netease.ncm", opts)
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.name, "测试歌手 - 测试曲目.mp3")
        # 音频数据必须与原始一致；差别只应该是多了元数据标签
        self.assertEqual(strip_id3(result.out.read_bytes()),
                         strip_id3(expected_of("netease.ncm")))

    def test_convert_with_verify(self):
        opts = Options(out_dir=self.out, verify=True)
        result = convert_file(SOURCE / "pc_rc4.qmcflac", opts)
        self.assertEqual(result.status, "converted", result.message)
        self.assertIn("校验", " ".join(result.notes))

    def test_convert_kugou(self):
        for name, ext in (("kugou_kgm.kgm", ".mp3"), ("kugou_vip.vpr", ".flac")):
            result = convert_file(SOURCE / name, Options(out_dir=self.out))
            self.assertEqual(result.status, "converted", f"{name}: {result.message}")
            self.assertEqual(result.out.read_bytes(), expected_of(name))
            self.assertEqual(result.out.suffix, ext)

    def test_convert_kgg_needs_keydb(self):
        result = convert_file(SOURCE / "kugou_new.kgg", Options(out_dir=self.out))
        self.assertEqual(result.status, "failed")
        self.assertIn("kgg", result.message.lower() + " ".join(result.notes).lower())

    def test_convert_kgg_with_keydb(self):
        from qmcstudio import kgm as kgm_mod

        fixture = next(f for f in FIXTURES if f.name == "kugou_new.kgg")
        db = kgm_mod.make_key_db(self.out / "kgg.key",
                                 {kgm_mod.KGG_SAMPLE_HASH_ID: fixture.kgg_ekey})
        opts = Options(out_dir=self.out, kgg_keys=str(db))
        result = convert_file(SOURCE / "kugou_new.kgg", opts)
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.read_bytes(), expected_of("kugou_new.kgg"))

    def test_keep_original_stem(self):
        opts = Options(out_dir=self.out, keep_original_stem=True)
        result = convert_file(SOURCE / "netease.ncm", opts)
        self.assertEqual(result.out.name, "netease.mp3")

    def test_plain_file_is_skipped(self):
        plain = self.out / "already.mp3"
        plain.write_bytes(sine_wav(0.02))
        result = convert_file(plain, Options(out_dir=self.out))
        self.assertEqual(result.status, "skipped")

    def test_missing_key_reports_reason(self):
        result = convert_file(SOURCE / "nokey_stag.qmc0", Options(out_dir=self.out))
        self.assertEqual(result.status, "failed")
        self.assertIn("密钥", result.message)
        self.assertTrue(any("EKey" in note for note in result.notes))

    def test_failure_leaves_no_temp_files(self):
        convert_file(SOURCE / "garbage.qmc3", Options(out_dir=self.out))
        leftovers = list(self.out.glob(".qmc_tmp_*")) + list(self.out.glob("*.bin"))
        self.assertEqual(leftovers, [], f"留下了临时文件: {leftovers}")

    def test_conflict_suffix(self):
        opts = Options(out_dir=self.out)
        first = convert_file(SOURCE / "pc_map.mflac", opts)
        second = convert_file(SOURCE / "pc_map.mflac", opts)
        self.assertNotEqual(first.out, second.out)
        self.assertEqual(second.out.name, "pc_map (2).flac")

    def test_conflict_skip(self):
        opts = Options(out_dir=self.out, conflict="skip")
        first = convert_file(SOURCE / "pc_map.mflac", opts)
        second = convert_file(SOURCE / "pc_map.mflac", opts)
        self.assertEqual(second.status, "skipped")
        self.assertEqual(first.out, second.out)

    def test_delete_source(self):
        copy = self.out / "delete_me.mflac"
        copy.write_bytes((SOURCE / "pc_map.mflac").read_bytes())
        result = convert_file(copy, Options(out_dir=self.out, delete_source=True))
        self.assertEqual(result.status, "converted")
        self.assertFalse(copy.exists())

    def test_tags_written_when_naming_from_meta(self):
        result = convert_file(SOURCE / "netease.ncm", Options(out_dir=self.out))
        tags = read_tags(result.out)
        self.assertEqual(tags.title, "测试曲目")
        self.assertEqual(tags.artist, "测试歌手")
        self.assertEqual(tags.album, "测试专辑")
        self.assertIsNotNone(tags.cover)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg")
    def test_transcode(self):
        opts = Options(out_dir=self.out, transcode="mp3")
        result = convert_file(SOURCE / "pc_map.mflac", opts)
        self.assertEqual(result.status, "converted", result.message)
        self.assertEqual(result.out.suffix, ".mp3")
        self.assertTrue(any("转码" in note for note in result.notes))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
