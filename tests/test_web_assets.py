"""前端与后端的一致性：JS 里引用的每个元素/接口都真的存在。

这类检查很便宜，但能挡住"改 HTML 忘了改 JS"这种最烦人的错。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

HTML_PATH = Path(__file__).resolve().parent.parent / "qmcstudio" / "web" / "index.html"
SERVER_PATH = Path(__file__).resolve().parent.parent / "qmcstudio" / "server.py"


def read_html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def script_of(html: str) -> str:
    match = re.search(r"(?s)<script>(.*?)</script>", html)
    assert match, "页面里没有 <script>"
    return match.group(1)


class TestWebAssets(unittest.TestCase):
    def test_html_exists(self):
        self.assertTrue(HTML_PATH.is_file())

    def test_placeholders_present(self):
        html = read_html()
        self.assertIn("__QMC_TOKEN__", html)
        self.assertIn("__QMC_VERSION__", html)

    def test_all_getelementbyid_targets_exist(self):
        html = read_html()
        ids = set(re.findall(r'id="([^"]+)"', html))
        used = set(re.findall(r'getElementById\("([^"]+)"\)', script_of(html)))
        missing = sorted(used - ids)
        self.assertEqual(missing, [], f"JS 引用了不存在的元素：{missing}")

    def test_all_queryselector_ids_exist(self):
        html = read_html()
        ids = set(re.findall(r'id="([^"]+)"', html))
        used = set(re.findall(r'querySelector(?:All)?\("#([A-Za-z0-9_-]+)', script_of(html)))
        missing = sorted(used - ids)
        self.assertEqual(missing, [], f"CSS 选择器指向不存在的元素：{missing}")

    def test_api_paths_match_server_routes(self):
        html = read_html()
        server = SERVER_PATH.read_text(encoding="utf-8")
        used = set(re.findall(r'(?:api|fetch)\(\s*"(/api/[a-z/]+)"', script_of(html)))
        # 带变量的路径（/api/job/...）单独处理
        used |= set(re.findall(r'"(/api/job/)"', script_of(html)))
        for path in used:
            base = path.rstrip("/")
            self.assertIn(base, server, f"前端调用了后端没有的接口：{path}")

    def test_token_is_sent_with_requests(self):
        js = script_of(read_html())
        self.assertIn("X-QMC-Token", js)
        self.assertIn("const TOKEN", js)

    def test_no_inline_onclick_with_dynamic_path(self):
        """路径写在 onclick 里会被引号/反斜杠搞坏，必须走 data-* + 事件委托。"""
        html = read_html()
        bad = [match for match in re.findall(r'onclick="([^"]*)"', html)
               if "${" in match]
        self.assertEqual(bad, [], f"这些 onclick 里带了模板变量：{bad}")

    def test_logo_assets(self):
        assets = HTML_PATH.parent / "assets"
        logo = assets / "logo.png"
        favicon = assets / "favicon.png"
        self.assertTrue(logo.is_file(), "缺少 logo.png")
        self.assertTrue(favicon.is_file(), "缺少 favicon.png")
        for path in (logo, favicon):
            data = path.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", f"{path.name} 不是 PNG")
            # IHDR 第 25 字节是色彩类型：6 = RGBA（带 alpha）
            self.assertEqual(data[25], 6, f"{path.name} 应该带 alpha 通道")
            self.assertLess(path.stat().st_size, 200 * 1024, f"{path.name} 太大了")

    def test_logo_has_transparency(self):
        """顶部 logo 必须是透明底，不能是白底方图。"""
        from PIL import Image

        logo = HTML_PATH.parent / "assets" / "logo.png"
        image = Image.open(logo).convert("RGBA")
        alpha = image.getchannel("A")
        transparent = sum(alpha.histogram()[:8])
        ratio = transparent / (image.width * image.height)
        self.assertGreater(ratio, 0.2, f"透明像素只占 {ratio:.1%}，看起来还是白底图")

    def test_logo_is_referenced(self):
        html = read_html()
        self.assertIn("assets/logo.png", html)
        self.assertIn("assets/favicon.png", html)

    def test_readme_images_exist(self):
        """两份 README 里引用的本地图片必须真的存在（改名时最容易漏）。"""
        root = HTML_PATH.parents[2]   # web → qmcstudio → 仓库根目录
        for name in ("README.md", "README.en.md"):
            text = (root / name).read_text(encoding="utf-8")
            for img in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
                if img.startswith(("http://", "https://")):
                    continue
                self.assertTrue((root / img).is_file(),
                                f"{name} 引用的图片不存在：{img}")

    def test_no_leftover_debug_text(self):
        html = read_html()
        for noise in ("TODO", "FIXME", "console.log", "debugger"):
            self.assertNotIn(noise, html, f"页面里残留了 {noise}")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
