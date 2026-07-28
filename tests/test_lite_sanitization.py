import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEXT_FILES = [
    ROOT / "bot.py",
    ROOT / "config.py",
    ROOT / "config_editor.py",
    ROOT / "knowledge_base.py",
    ROOT / "readme.md",
    ROOT / "CODEX.md",
    ROOT / "templates" / "config_editor.html",
    ROOT / "templates" / "knowledge_base.html",
]


class LiteSanitizationTests(unittest.TestCase):
    def test_directed_defaults_are_absent(self):
        forbidden = [
            "\u53cb\u90a6",
            "\u4fdd\u9669",
            "\u4fdd\u5355",
            "\u7406\u8d54",
            "\u739b\u96c5",
            "\u751f\u547d\u6570\u5b57",
            "\u661f\u5ea7",
        ]
        for path in TEXT_FILES:
            content = path.read_text(encoding="utf-8")
            for term in forbidden:
                self.assertNotIn(term, content, "{} contains a directed default".format(path))

    def test_legacy_controller_names_are_absent(self):
        legacy_names = ["wx" + "auto", "wx" + "autox"]
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or path.suffix.lower() not in {
                ".py", ".md", ".txt", ".html", ".bat"
            }:
                continue
            content = path.read_text(encoding="utf-8", errors="ignore").lower()
            for name in legacy_names:
                self.assertNotIn(name, content, "{} references {}".format(path, name))

    def test_no_openai_style_secret_is_committed(self):
        pattern = re.compile(r"sk-[A-Za-z0-9_-]{16,}")
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            if path.suffix.lower() not in {".py", ".md", ".txt", ".html", ".json"}:
                continue
            content = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(pattern.search(content), "possible secret in {}".format(path))


if __name__ == "__main__":
    unittest.main()
