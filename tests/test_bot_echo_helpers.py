import ast
import re
import threading
import time
import unittest
from collections import deque
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class _Logger:
    def warning(self, *args, **kwargs):
        return None


def _load_helpers():
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    names = {
        "_record_bot_sent_text",
        "_normalize_bot_echo_text",
        "_compact_bot_echo_text",
        "_bot_echo_texts_match",
        "_is_recent_bot_sent_text",
        "_filter_recent_bot_echo_messages",
        "_sanitize_chat_context_history",
    }
    selected = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {
        "deque": deque,
        "logger": _Logger(),
        "re": re,
        "recent_bot_sent_texts": {},
        "recent_bot_sent_texts_lock": threading.Lock(),
        "time": time,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), "bot.py", "exec"), namespace)
    return namespace


class BotEchoHelperTests(unittest.TestCase):
    def setUp(self):
        self.helpers = _load_helpers()

    def test_delayed_timestamped_echo_is_still_detected(self):
        sent = "### 项目状态\n数据采集已经完成，后台任务正在等待下一轮处理。"
        self.helpers["_record_bot_sent_text"]("Alice", sent)
        entries = self.helpers["recent_bot_sent_texts"]["Alice"]
        text, _ = entries[0]
        entries[0] = (text, time.time() - 120)

        incoming = (
            "[2026-07-15 Wednesday 16:02:12] "
            "项目状态 数据采集已经完成，后台任务正在等待下一轮处理。"
        )
        self.assertTrue(self.helpers["_is_recent_bot_sent_text"]("Alice", incoming))

    def test_queue_filter_removes_echo_but_keeps_real_question(self):
        sent = "这是一段足够长的机器人回答，用来验证微信延迟回显不会再次进入模型上下文。"
        self.helpers["_record_bot_sent_text"]("Alice", sent)
        messages = [
            "[2026-07-15 Wednesday 16:02:12] " + sent,
            "[2026-07-15 Wednesday 16:02:15] 我还想问另一个问题",
        ]

        kept = self.helpers["_filter_recent_bot_echo_messages"]("Alice", messages)

        self.assertEqual(len(kept), 1)
        self.assertIn("另一个问题", kept[0])

    def test_short_overlap_is_not_treated_as_echo(self):
        self.assertFalse(
            self.helpers["_bot_echo_texts_match"]("好的，我知道了", "好的，我还有问题")
        )

    def test_history_sanitizer_keeps_question_and_drops_echo_chain(self):
        reply = "这是一段足够长的机器人报告，用来验证历史记录中的延迟回显会被准确清理。"
        contaminated_reply = "这是被回显触发的另一段错误回答，也不应该继续留在聊天历史中。"
        history = [
            {"role": "assistant", "content": reply},
            {
                "role": "user",
                "content": (
                    "[2026-07-15 Wednesday 16:01:37] 请重新分析 "
                    "[2026-07-15 Wednesday 16:01:40] " + reply
                ),
            },
            {"role": "assistant", "content": contaminated_reply},
            {
                "role": "user",
                "content": "[2026-07-15 Wednesday 16:02:10] " + contaminated_reply,
            },
            {"role": "assistant", "content": "第三段衍生错误回答，同样应被删除。"},
        ]

        cleaned, removed = self.helpers["_sanitize_chat_context_history"](history)

        self.assertGreaterEqual(removed, 4)
        self.assertEqual([item["role"] for item in cleaned], ["assistant", "user"])
        self.assertIn("请重新分析", cleaned[1]["content"])
        self.assertNotIn(reply, cleaned[1]["content"])


if __name__ == "__main__":
    unittest.main()
