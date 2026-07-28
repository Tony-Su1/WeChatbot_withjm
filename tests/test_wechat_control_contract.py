import ast
import threading
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wechat_control.native import (
    ControlSnapshot,
    NativeChat,
    NativeControlError,
    NativeMessage,
    NativeWeChat,
    OutgoingMessageLedger,
    Rect,
    _ListenState,
    _snapshot_occurrence_tokens,
)


ROOT = Path(__file__).resolve().parents[1]


class WeChatControlContractTests(unittest.TestCase):
    def test_controller_covers_every_bot_call(self):
        tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
        bot_calls = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "wx"
        }
        native_tree = ast.parse(
            (ROOT / "wechat_control" / "native.py").read_text(encoding="utf-8")
        )
        native_class = next(
            node
            for node in native_tree.body
            if isinstance(node, ast.ClassDef) and node.name == "NativeWeChat"
        )
        initializer = next(
            node
            for node in native_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "__init__"
        )
        instance_fields = {
            node.attr
            for node in ast.walk(initializer)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and isinstance(node.ctx, ast.Store)
        }
        available = set(dir(NativeWeChat)) | instance_fields
        missing = sorted(bot_calls - available)
        self.assertEqual(missing, [])

    def test_message_object_covers_every_listener_call(self):
        required = {
            "type",
            "content",
            "sender",
            "attr",
            "quote_content",
            "to_text",
            "get_url",
            "get_messages",
            "capture",
            "download",
            "tickle",
            "select_option",
        }
        message = NativeMessage(
            msg_type="text",
            content="hello",
            sender="Alice",
            attr="friend",
        )
        self.assertEqual(sorted(name for name in required if not hasattr(message, name)), [])

    def test_initial_listener_failure_is_logged_without_stopping_startup(self):
        source = (ROOT / "bot.py").read_text(encoding="utf-8")
        start = source.index("listener_failures = []")
        end = source.index("# 初始化所有用户的自动消息计时器", start)
        listener_block = source[start:end]

        self.assertIn("except Exception as exc:", listener_block)
        self.assertIn("continue", listener_block)
        self.assertIn("listener_successes", listener_block)

    def test_control_layer_has_no_network_transport_or_remote_endpoint(self):
        banned_roots = {
            "aiohttp",
            "http",
            "httpx",
            "requests",
            "socket",
            "urllib",
            "websocket",
            "websockets",
        }
        imported = set()
        source_text = []
        for path in (ROOT / "wechat_control").glob("*.py"):
            text = path.read_text(encoding="utf-8")
            source_text.append(text)
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".", 1)[0])

        self.assertEqual(sorted(imported & banned_roots), [])
        combined = "\n".join(source_text).casefold()
        self.assertNotIn("http://", combined)
        self.assertNotIn("https://", combined)

    def test_control_layer_never_moves_or_clicks_the_physical_pointer(self):
        source = (ROOT / "wechat_control" / "native.py").read_text(
            encoding="utf-8"
        ).casefold()
        banned_pointer_apis = (
            "setcursorpos",
            "mouse_event",
            "mouseeventf_",
        )
        self.assertEqual(
            [marker for marker in banned_pointer_apis if marker in source],
            [],
        )

    def test_self_messages_cannot_be_reclassified_as_incoming(self):
        source = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertNotIn("_should_recover_self_stamped_message", source)
        self.assertNotIn("疑似 self 误标", source)


class NativeSendIntegrationTests(unittest.TestCase):
    @staticmethod
    def _controller(events):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller.listen = {}
        controller.hwnd = 101
        controller._outgoing = OutgoingMessageLedger()
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(IsWindow=lambda hwnd: True),
            con=SimpleNamespace(VK_RETURN=13),
        )
        controller._open_chat_in_main = lambda who, **kwargs: events.append(
            ("open", who, kwargs.get("force", False))
        )
        controller._focus_chat_input = lambda hwnd: events.append(("focus", hwnd))
        controller._set_clipboard_text = lambda text: events.append(("text", text))
        controller._set_clipboard_files = lambda paths: events.append(
            ("files", tuple(paths))
        )
        controller._activate_window = lambda hwnd: (
            events.append(("activate", hwnd)) or True
        )
        controller._ctrl_letter = lambda letter: events.append(("ctrl", letter))
        controller._wait_for_chat_input_text = lambda *args, **kwargs: True
        controller._key = lambda key, **kwargs: events.append(
            ("key", key, kwargs) if kwargs else ("key", key)
        )
        return controller

    def test_text_send_opens_target_and_confirms(self):
        events = []
        controller = self._controller(events)

        with patch("wechat_control.native.time.sleep", return_value=None):
            self.assertTrue(controller.SendMsg("hello", "Alice"))

        self.assertEqual(
            events,
            [
                ("open", "Alice", True),
                ("focus", 101),
                ("text", "hello"),
                ("activate", 101),
                ("ctrl", "V"),
                ("activate", 101),
                ("activate", 101),
                ("key", ord("S"), {"alt": True}),
            ],
        )
        self.assertTrue(controller._outgoing.consume_match("Alice", "hello"))

    def test_text_send_failure_is_not_recorded_as_outgoing(self):
        events = []
        controller = self._controller(events)
        controller._submit_chat_input = lambda *args, **kwargs: False

        with patch("wechat_control.native.time.sleep", return_value=None), self.assertRaises(
            NativeControlError
        ):
            controller.SendMsg("not sent", "Alice")

        self.assertFalse(controller._outgoing.consume_match("Alice", "not sent"))

    def test_file_send_uses_file_clipboard(self):
        events = []
        controller = self._controller(events)

        with patch("wechat_control.native.time.sleep", return_value=None):
            self.assertTrue(controller.SendFiles(["one.pdf", "two.docx"], "Alice"))

        self.assertIn(("files", ("one.pdf", "two.docx")), events)
        self.assertEqual(events[-1], ("key", ord("S"), {"alt": True}))
        self.assertTrue(controller._outgoing.consume_match("Alice", "one.pdf"))
        self.assertTrue(controller._outgoing.consume_match("Alice", "[文件]"))

    def test_image_send_records_image_echo(self):
        events = []
        controller = self._controller(events)

        with patch("wechat_control.native.time.sleep", return_value=None):
            self.assertTrue(controller.SendFiles("photo.png", "Alice"))

        self.assertTrue(controller._outgoing.consume_match("Alice", "photo.png"))
        self.assertTrue(controller._outgoing.consume_match("Alice", "[图片]"))


class NativePollingIntegrationTests(unittest.TestCase):
    def test_poll_delivers_only_unseen_messages(self):
        delivered = []
        controller = NativeWeChat.__new__(NativeWeChat)
        chat = NativeChat(
            controller,
            "Alice",
            101,
            lambda message, active_chat: delivered.append(
                (message.content, active_chat.who)
            ),
        )
        old = ControlSnapshot(
            name="old",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(1,),
            rect=Rect(10, 10, 100, 40),
        )
        new = ControlSnapshot(
            name="new",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(2,),
            rect=Rect(10, 50, 100, 80),
        )
        state = _ListenState(chat, deque([old.key]), {old.key})
        controller._read_message_snapshots = lambda active_chat: [old, new]
        controller._build_message = lambda active_chat, snap: NativeMessage(
            msg_type="text",
            content=snap.name,
            sender=active_chat.who,
            attr="friend",
        )

        controller._poll_chat(state)
        controller._poll_chat(state)

        self.assertEqual(delivered, [("new", "Alice")])

    def test_count_growth_delivers_repeated_runtime_id_and_text_once(self):
        delivered = []
        controller = NativeWeChat.__new__(NativeWeChat)
        chat = NativeChat(
            controller,
            "Alice",
            101,
            lambda message, active_chat: delivered.append(message.content),
        )
        original = ControlSnapshot(
            name="same message",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(9,),
            rect=Rect(10, 10, 100, 40),
        )
        repeated = ControlSnapshot(
            name="same message",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(9,),
            rect=Rect(10, 50, 100, 80),
        )
        state = _ListenState(
            chat,
            deque([original.key]),
            {original.key},
            last_message_count=1,
        )
        controller._read_message_snapshots = lambda active_chat: [original, repeated]
        controller._build_message = lambda active_chat, snap: NativeMessage(
            msg_type="text",
            content=snap.name,
            sender=active_chat.who,
            attr="friend",
        )

        controller._poll_chat(state)
        controller._poll_chat(state)

        self.assertEqual(delivered, ["same message"])

    def test_stable_count_delivers_new_identical_image_occurrence_once(self):
        delivered = []
        controller = NativeWeChat.__new__(NativeWeChat)
        chat = NativeChat(
            controller,
            "Alice",
            101,
            lambda message, active_chat: delivered.append(message.content),
        )
        anchor = ControlSnapshot(
            name="earlier text",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(3,),
            rect=Rect(10, 10, 100, 40),
        )
        original = ControlSnapshot(
            name="[图片]",
            class_name="mmui::ChatImageItemView",
            automation_id="",
            control_type=0,
            runtime_id=(9,),
            rect=Rect(10, 50, 100, 80),
        )
        repeated = ControlSnapshot(
            name="[图片]",
            class_name="mmui::ChatImageItemView",
            automation_id="",
            control_type=0,
            runtime_id=(9,),
            rect=Rect(10, 90, 100, 120),
        )
        state = _ListenState(
            chat,
            deque([anchor.key, original.key]),
            {anchor.key, original.key},
            last_message_count=2,
            last_snapshot_tokens=_snapshot_occurrence_tokens([anchor, original]),
        )
        controller._read_message_snapshots = lambda active_chat: [original, repeated]
        controller._build_message = lambda active_chat, snap: NativeMessage(
            msg_type="image",
            content=snap.name,
            sender=active_chat.who,
            attr="friend",
        )

        controller._poll_chat(state)
        controller._poll_chat(state)

        self.assertEqual(delivered, ["[图片]"])

    def test_callback_failure_does_not_become_window_failure(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        chat = NativeChat(
            controller,
            "Alice",
            101,
            lambda message, active_chat: (_ for _ in ()).throw(
                RuntimeError("handler failed")
            ),
        )
        snapshot = ControlSnapshot(
            name="new",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(4,),
            rect=Rect(10, 50, 100, 80),
        )
        state = _ListenState(chat, deque(), set())
        controller._read_message_snapshots = lambda active_chat: [snapshot]
        controller._build_message = lambda active_chat, snap: NativeMessage(
            msg_type="text",
            content=snap.name,
            sender=active_chat.who,
            attr="friend",
        )

        with self.assertLogs("wechat_control.native", level="ERROR"):
            controller._poll_chat(state)

        self.assertIn(snapshot.key, state.seen_set)

    def test_transient_parse_failure_does_not_drop_message(self):
        delivered = []
        controller = NativeWeChat.__new__(NativeWeChat)
        chat = NativeChat(
            controller,
            "Alice",
            101,
            lambda message, active_chat: delivered.append(message.content),
        )
        snapshot = ControlSnapshot(
            name="retry me",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(8,),
            rect=Rect(10, 50, 100, 80),
        )
        state = _ListenState(chat, deque(), set())
        controller._read_message_snapshots = lambda active_chat: [snapshot]
        attempts = iter((RuntimeError("UIA tree changed"), None))

        def build_message(active_chat, snap):
            failure = next(attempts)
            if failure:
                raise failure
            return NativeMessage(
                msg_type="text",
                content=snap.name,
                sender=active_chat.who,
                attr="friend",
            )

        controller._build_message = build_message

        with self.assertRaisesRegex(RuntimeError, "UIA tree changed"):
            controller._poll_chat(state)
        self.assertNotIn(snapshot.key, state.seen_set)

        controller._poll_chat(state)
        self.assertEqual(delivered, ["retry me"])
        self.assertIn(snapshot.key, state.seen_set)


if __name__ == "__main__":
    unittest.main()
