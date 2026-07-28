import ast
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_helpers():
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    names = {"_strip_group_at_mention", "_strip_group_start_keyword"}
    selected = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {"re": re}
    exec(compile(ast.Module(body=selected, type_ignores=[]), "bot.py", "exec"), namespace)
    return namespace


class GroupTriggerHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helpers = _load_helpers()

    def test_at_mention_triggers_anywhere_and_is_removed(self):
        triggered, content = self.helpers["_strip_group_at_mention"](
            "你好 @Dickdamn\u2005帮我查一下",
            robot_name="Dickdamn",
        )

        self.assertTrue(triggered)
        self.assertEqual(content, "你好 帮我查一下")

    def test_at_alias_works_when_detected_nickname_is_self(self):
        triggered, content = self.helpers["_strip_group_at_mention"](
            "请处理 @Dickdamn 这个问题",
            robot_name="self",
            mention_aliases=["Dickdamn"],
        )

        self.assertTrue(triggered)
        self.assertEqual(content, "请处理 这个问题")

    def test_non_matching_at_name_does_not_trigger(self):
        self.assertEqual(
            self.helpers["_strip_group_at_mention"](
                "你好 @Other 人呢",
                robot_name="Dickdamn",
            ),
            (False, "你好 @Other 人呢"),
        )

    def test_keyword_only_triggers_at_message_start(self):
        helper = self.helpers["_strip_group_start_keyword"]

        self.assertEqual(helper("bot 帮我找资料", ["bot"]), (True, "帮我找资料"))
        self.assertEqual(helper("bot帮我找资料", ["bot"]), (True, "帮我找资料"))
        self.assertEqual(helper("请让bot帮我找资料", ["bot"]), (False, "请让bot帮我找资料"))

    def test_keyword_does_not_match_longer_ascii_word(self):
        self.assertEqual(
            self.helpers["_strip_group_start_keyword"]("botany", ["bot"]),
            (False, "botany"),
        )


if __name__ == "__main__":
    unittest.main()
