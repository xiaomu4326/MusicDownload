"""多语言文案：词条完整性、回退规则、接口与前端的一致性。

重点不是"能不能取到文案"，而是**三种语言不能有任何一条缺项**，以及
前端引用过的每个键都真的存在（否则界面上会出现裸键名）。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from qmcstudio import i18n

HTML_PATH = Path(__file__).resolve().parent.parent / "qmcstudio" / "web" / "index.html"


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


class TestDictionary(unittest.TestCase):
    def test_supported_languages(self):
        self.assertEqual(list(i18n.LANGUAGES), ["zh", "en", "ja"])
        self.assertEqual(i18n.DEFAULT_LANGUAGE, "zh")

    def test_every_entry_has_all_languages(self):
        missing = [key for key, values in i18n._RAW.items()
                   if len(values) != 3 or any(not (value or "").strip() for value in values)]
        self.assertEqual(missing, [], f"这些词条缺语言：{missing}")

    def test_placeholders_match_across_languages(self):
        broken = []
        for key, values in i18n._RAW.items():
            zh = placeholders(values[0])
            if any(placeholders(values[i]) != zh for i in (1, 2)):
                broken.append(key)
        self.assertEqual(broken, [], f"占位符不一致：{broken}")

    def test_tables_have_same_keys(self):
        keys = [set(i18n.table(code)) for code in i18n.LANGUAGES]
        self.assertTrue(all(group == keys[0] for group in keys), "不同语言的键集合不一致")

    def test_no_duplicate_keys_in_source(self):
        # 字典字面量里重复键会被后者覆盖，这里靠行数粗查
        source = Path(i18n.__file__).read_text(encoding="utf-8")
        keys = re.findall(r'^\s{4}"([a-z0-9._]+)":', source, re.M)
        duplicates = {key for key in keys if keys.count(key) > 1}
        self.assertEqual(duplicates, set(), f"重复定义：{duplicates}")


class TestLookup(unittest.TestCase):
    def test_normalize(self):
        cases = {
            "en": "en", "en-US": "en", "English": "en",
            "ja": "ja", "ja_JP": "ja", "Japanese": "ja", "日本語": "ja",
            "zh": "zh", "zh-CN": "zh", "中文": "zh",
            "fr": "zh", "": "zh", None: "zh",
        }
        for raw, expected in cases.items():
            self.assertEqual(i18n.normalize(raw), expected, repr(raw))

    def test_detect_from_env(self):
        import os

        saved = os.environ.get(i18n.ENV_VAR)
        try:
            os.environ[i18n.ENV_VAR] = "ja"
            self.assertEqual(i18n.detect(), "ja")
            self.assertEqual(i18n.detect("en"), "en")   # 显式优先
            os.environ[i18n.ENV_VAR] = "xx"
            self.assertEqual(i18n.detect(), "zh")        # 未知回退
        finally:
            if saved is None:
                os.environ.pop(i18n.ENV_VAR, None)
            else:
                os.environ[i18n.ENV_VAR] = saved

    def test_unknown_key_returns_key(self):
        self.assertEqual(i18n.t("no.such.key", "en"), "no.such.key")

    def test_formatting(self):
        text = i18n.t("toast.jobDone", "en", ok=3, bad=1)
        self.assertEqual(text, "Job finished: 3 done, 1 failed")
        self.assertNotIn("{", text)

    def test_three_languages_differ(self):
        for key in ("app.title", "convert.start", "lyrics.save"):
            values = {i18n.t(key, code) for code in i18n.LANGUAGES}
            self.assertEqual(len(values), 3, f"{key} 三种语言应该各不相同")


class TestFrontendKeys(unittest.TestCase):
    """前端引用的键必须都在词条表里，否则界面会出现裸键名。"""

    def setUp(self):
        self.html = HTML_PATH.read_text(encoding="utf-8")

    def test_data_i18n_keys_exist(self):
        used = set(re.findall(r'data-i18n="([^"]+)"', self.html))
        used |= set(re.findall(r'data-i18n-placeholder="([^"]+)"', self.html))
        used |= set(re.findall(r'data-i18n-title="([^"]+)"', self.html))
        missing = sorted(used - set(i18n._RAW))
        self.assertEqual(missing, [], f"HTML 引用了不存在的词条：{missing}")

    def test_js_t_keys_exist(self):
        script = re.search(r"(?s)<script>(.*?)</script>", self.html).group(1)
        used = set(re.findall(r'\bt\("([a-z0-9._]+)"', script))
        # statusLabel 之类是拼出来的键，单独校验
        used |= set(re.findall(r't\("([a-z0-9._]+)"', script))
        missing = sorted(used - set(i18n._RAW))
        self.assertEqual(missing, [], f"JS 引用了不存在的词条：{missing}")

    def test_status_keys_exist(self):
        for status in ("pending", "running", "converted", "skipped", "failed", "cancelled"):
            self.assertIn(f"status.{status}", i18n._RAW)


class TestEndpoint(unittest.TestCase):
    def test_api_i18n_all_languages(self):
        from qmcstudio import server

        for code in i18n.LANGUAGES:
            data = server.api_i18n({"lang": [code]})
            self.assertEqual(data["lang"], code)
            self.assertEqual(len(data["texts"]), len(i18n._RAW))
            self.assertEqual(data["texts"]["app.title"], i18n.t("app.title", code))

    def test_api_i18n_default_and_unknown(self):
        from qmcstudio import server

        self.assertEqual(server.api_i18n({})["lang"], i18n.DEFAULT_LANGUAGE)
        self.assertEqual(server.api_i18n({"lang": ["fr"]})["lang"], i18n.DEFAULT_LANGUAGE)

    def test_state_exposes_languages(self):
        from qmcstudio import server

        state = server.STATE.state()
        self.assertEqual(list(state["languages"]), list(i18n.LANGUAGES))
        self.assertIn(state["lang"], i18n.LANGUAGES)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
