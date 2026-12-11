"""文档体检：README 里的命令、锚点、表格必须和代码/自身对得上。

README 是使用者照抄的地方，写错一个参数就是一次事故，所以把它锁进测试。
"""

from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path

from qmcstudio import __version__
from qmcstudio.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
READMES = ("README.md", "README.en.md")


def readme(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def slug(title: str) -> str:
    """GitHub 风格的标题锚点（近似实现，够用就好）。"""
    text = re.sub(r"[`*_~]", "", title.strip().lower())
    text = re.sub(r"[^\w\u4e00-\u9fff \-]", "", text)
    return text.replace(" ", "-")


def argparse_options(parser: argparse.ArgumentParser) -> set[str]:
    return {opt for action in parser._actions for opt in action.option_strings}  # noqa: SLF001


class ReadmeStructureTest(unittest.TestCase):
    def test_code_fences_are_balanced(self) -> None:
        for name in READMES:
            lines = readme(name).split("\n")
            fences = [i for i, ln in enumerate(lines, 1) if ln.lstrip().startswith("```")]
            self.assertEqual(
                len(fences) % 2, 0,
                f"{name}: 代码块数量为奇数（最后一个在 {fences[-1]} 行）",
            )

    def test_internal_anchors_resolve(self) -> None:
        for name in READMES:
            text = readme(name)
            anchors = {slug(ln.lstrip("#")) for ln in text.split("\n") if ln.startswith("#")}
            for lineno, line in enumerate(text.split("\n"), 1):
                for target in re.findall(r"\]\(#([^)]+)\)", line):
                    with self.subTest(file=name, line=lineno, anchor=target):
                        self.assertIn(target, anchors, f"{name}:{lineno} 锚点 #{target} 没有对应标题")

    def test_chapter_numbers_are_consecutive(self) -> None:
        for name in READMES:
            numbers = [
                int(m.group(1))
                for m in (re.match(r"^## (\d+)\. ", ln) for ln in readme(name).split("\n"))
                if m
            ]
            self.assertTrue(numbers, name)
            self.assertEqual(numbers, list(range(1, len(numbers) + 1)), f"{name}: 章节编号 {numbers}")

    def test_table_columns_are_consistent(self) -> None:
        for name in READMES:
            block: list[tuple[int, int]] = []
            in_fence = False
            for lineno, line in enumerate(readme(name).split("\n") + [""], 1):
                if line.lstrip().startswith("```"):
                    in_fence = not in_fence
                    block = []
                    continue
                if in_fence:
                    continue
                stripped = line.strip()
                if stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 1:
                    block.append((lineno, len(stripped.split("|")) - 2))
                elif block:
                    with self.subTest(file=name, line=block[0][0]):
                        self.assertEqual(
                            len({c for _, c in block}), 1,
                            f"{name}:{block[0][0]} 表格列数不一致 {sorted({c for _, c in block})}",
                        )
                    block = []

    def test_both_languages_are_linked(self) -> None:
        self.assertIn("README.en.md", readme("README.md"))
        self.assertIn("README.md", readme("README.en.md"))


class DocumentedCommandTest(unittest.TestCase):
    """README 里出现的每条 `python -m qmcstudio ...` 都要能被真实 argparse 接受。"""

    COMMAND = re.compile(r"python -m qmcstudio ([^\n`]+)")
    TOKEN = re.compile(r'"[^"]*"|`[^`]*`|\S+')

    @classmethod
    def setUpClass(cls) -> None:
        parser = build_parser()
        cls.top = argparse_options(parser)
        cls.subs: dict[str, argparse.ArgumentParser] = {}
        for action in parser._actions:  # noqa: SLF001
            if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
                cls.subs = dict(action.choices)

    def test_every_documented_command_is_valid(self) -> None:
        self.assertTrue(self.subs, "没解析出任何子命令")
        checked = 0
        for name in READMES:
            for lineno, line in enumerate(readme(name).split("\n"), 1):
                if line.lstrip().startswith("#"):
                    continue
                for raw in self.COMMAND.findall(line):
                    tokens = [t.strip("`") for t in self.TOKEN.findall(raw.split("#", 1)[0].strip())]
                    if not tokens or tokens[0].startswith("-"):
                        continue
                    sub = tokens[0]
                    with self.subTest(file=name, line=lineno, sub=sub):
                        self.assertIn(sub, self.subs, f"{name}:{lineno} 未知子命令 {sub!r}")
                        known = self.top | argparse_options(self.subs[sub])
                        for token in tokens[1:]:
                            if not token.startswith("-") or token == "-" or re.match(r"^-\d", token):
                                continue
                            opt = token.split("=", 1)[0]
                            if opt in known or (len(opt) > 2 and opt[:2] in known):
                                continue
                            self.fail(f"{name}:{lineno} {sub}: 未定义的选项 {opt!r}")
                    checked += 1
        self.assertGreaterEqual(checked, 40, f"只检查到 {checked} 条命令，解析可能失效")


class VersionConsistencyTest(unittest.TestCase):
    def test_pyproject_matches_package(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        found = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(found, "pyproject.toml 里没有 version")
        self.assertEqual(found.group(1), __version__)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
