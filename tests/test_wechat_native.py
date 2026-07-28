import time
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
    _UiaBackend,
)


class OutgoingMessageLedgerTests(unittest.TestCase):
    def test_default_ttl_covers_delayed_ui_echoes(self):
        ledger = OutgoingMessageLedger()
        self.assertEqual(ledger.ttl_seconds, 600.0)

    def test_exact_echo_is_consumed(self):
        ledger = OutgoingMessageLedger(ttl_seconds=30)
        ledger.record("Alice", "hello world")
        self.assertTrue(ledger.consume_match("Alice", "hello world"))
        self.assertFalse(ledger.consume_match("Bob", "hello world"))

    def test_whitespace_is_normalized(self):
        ledger = OutgoingMessageLedger(ttl_seconds=30)
        ledger.record("Alice", "line 1\nline 2")
        self.assertTrue(ledger.consume_match("Alice", "line 1  line 2"))

    def test_expired_echo_is_not_consumed(self):
        ledger = OutgoingMessageLedger(ttl_seconds=5)
        ledger.record("Alice", "hello")
        ledger._records[0].expires_at = time.time() - 1
        self.assertFalse(ledger.consume_match("Alice", "hello"))

    def test_timestamp_and_markdown_punctuation_do_not_hide_long_echo(self):
        ledger = OutgoingMessageLedger()
        text = "### 项目状态\n数据采集已经完成，后台任务正在等待下一轮处理。"
        ledger.record("Alice", text)
        echo = (
            "[2026-07-15 Wednesday 16:02:12] "
            "项目状态 数据采集已经完成，后台任务正在等待下一轮处理。"
        )
        self.assertTrue(ledger.consume_match("Alice", echo))


class NativeMessageTests(unittest.TestCase):
    def test_url_extraction(self):
        message = NativeMessage(
            msg_type="link",
            content="Open https://example.com/page.",
            sender="Alice",
            attr="friend",
        )
        self.assertEqual(message.get_url(), "https://example.com/page")

    def test_url_falls_back_to_context_copy(self):
        controller = SimpleNamespace(
            _copy_message_link=lambda message: "https://example.com/from-card"
        )
        message = NativeMessage(
            msg_type="link",
            content="Example card",
            sender="Alice",
            attr="friend",
            controller=controller,
        )
        self.assertEqual(message.get_url(), "https://example.com/from-card")

    def test_capture_without_rectangle_is_safe(self):
        message = NativeMessage(
            msg_type="image",
            content="[image]",
            sender="Alice",
            attr="friend",
        )
        self.assertIsNone(message.capture())

    def test_capture_relocates_message_and_activates_chat_window(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller._activate_window = lambda hwnd: hwnd == 101
        original = ControlSnapshot(
            name="[表情]",
            class_name="mmui::ChatEmojiItemView",
            automation_id="",
            control_type=0,
            runtime_id=(10,),
            rect=Rect(10, 10, 80, 80),
        )
        current = ControlSnapshot(
            name="[表情]",
            class_name="mmui::ChatEmojiItemView",
            automation_id="",
            control_type=0,
            runtime_id=(10,),
            rect=Rect(20, 30, 120, 130),
        )
        controller._find_current_message_snapshot = lambda message: current
        chat = NativeChat(controller, "Alice", 101)
        message = NativeMessage(
            msg_type="emotion",
            content="[表情]",
            sender="Alice",
            attr="friend",
            rect=original.rect,
            controller=controller,
            chat=chat,
            snapshot=original,
        )

        with patch.object(
            NativeMessage,
            "_capture_rect",
            return_value=Path("capture.png"),
        ) as capture_rect, patch("wechat_control.native.time.sleep", return_value=None):
            self.assertEqual(message.capture(), Path("capture.png"))

        capture_rect.assert_called_once_with(current.rect)

    def test_download_prefers_copied_source_image(self):
        from PIL import Image

        controller = NativeWeChat.__new__(NativeWeChat)
        controller._message_context_action = lambda message, names: True
        controller._clipboard_sequence_number = iter((1, 2)).__next__
        message = NativeMessage(
            msg_type="image",
            content="[image]",
            sender="Alice",
            attr="friend",
            controller=controller,
        )
        image = Image.new("RGB", (8, 6), "red")
        output_path = None
        try:
            with patch("PIL.ImageGrab.grabclipboard", return_value=image), patch(
                "wechat_control.native.time.sleep", return_value=None
            ):
                output_path = controller._download_message(message)
            self.assertIsInstance(output_path, Path)
            self.assertTrue(output_path.is_file())
            with Image.open(output_path) as saved:
                self.assertEqual(saved.size, (8, 6))
        finally:
            if output_path:
                Path(output_path).unlink(missing_ok=True)

    def test_download_falls_back_to_bubble_capture(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._message_context_action = lambda message, names: False
        message = NativeMessage(
            msg_type="image",
            content="[image]",
            sender="Alice",
            attr="friend",
            controller=controller,
        )
        with patch.object(message, "capture", return_value=Path("fallback.png")):
            self.assertEqual(
                controller._download_message(message),
                Path("fallback.png"),
            )

    def test_download_rejects_unchanged_clipboard(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._message_context_action = lambda message, names: True
        controller._clipboard_sequence_number = lambda: 9
        message = NativeMessage(
            msg_type="image",
            content="[image]",
            sender="Alice",
            attr="friend",
            controller=controller,
        )
        with patch.object(message, "capture", return_value=Path("fallback.png")):
            self.assertEqual(
                controller._download_message(message),
                Path("fallback.png"),
            )

    def test_rect_dimensions(self):
        rect = Rect(10, 20, 50, 80)
        self.assertEqual(rect.width, 40)
        self.assertEqual(rect.height, 60)
        self.assertEqual(rect.center, (30, 50))

    def test_message_actions_delegate_to_native_controller(self):
        calls = []
        controller = SimpleNamespace(
            _message_context_action=lambda message, names: (
                calls.append(tuple(names)) or True
            )
        )
        message = NativeMessage(
            msg_type="text",
            content="hello",
            sender="self",
            attr="self",
            controller=controller,
        )

        self.assertTrue(message.tickle())
        self.assertTrue(message.select_option("撤回"))
        self.assertEqual(calls[0], ("拍一拍", "拍拍", "Tickle"))
        self.assertEqual(calls[1], ("撤回", "Recall"))

    def test_structured_merged_detail_is_closed_after_reading(self):
        closed = []
        handles = iter(([101], [101, 202]))
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller._top_level_window_handles = lambda: list(next(handles))
        controller._find_current_message_snapshot = lambda message: None
        controller._activate_window = lambda hwnd: True
        controller._send_background_click = lambda hwnd, rect, double=False: True
        controller._window_rect = lambda hwnd: Rect(0, 0, 500, 400)
        controller._read_merged_detail_rows = lambda hwnd, who: [
            ["Alice", "hello", "12:30"]
        ]
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(
                PostMessage=lambda hwnd, message, wparam, lparam: closed.append(hwnd)
            ),
            con=SimpleNamespace(WM_CLOSE=16),
        )
        chat = NativeChat(controller, "Alice", 101)
        snapshot = ControlSnapshot(
            name="聊天记录",
            class_name="mmui::ChatRecordItemView",
            automation_id="chat_message",
            control_type=50007,
            runtime_id=(90,),
            rect=Rect(20, 20, 220, 120),
            element=object(),
        )
        message = NativeMessage(
            msg_type="merge",
            content="聊天记录",
            sender="Alice",
            attr="friend",
            rect=Rect(20, 20, 220, 120),
            controller=controller,
            chat=chat,
            snapshot=snapshot,
        )

        with patch("wechat_control.native.time.sleep", return_value=None):
            rows = controller._read_merged_message(message)

        self.assertEqual(rows, [["Alice", "hello", "12:30"]])
        self.assertEqual(closed, [202])


class NativeMessageParsingTests(unittest.TestCase):
    def test_runtime_id_reuse_with_new_content_has_new_key(self):
        first = ControlSnapshot(
            name="first",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(7, 9),
            rect=Rect(10, 10, 100, 40),
        )
        second = ControlSnapshot(
            name="second",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(7, 9),
            rect=Rect(10, 10, 100, 40),
        )
        self.assertNotEqual(first.key, second.key)

    def test_emotion_type_matches_bot_contract(self):
        self.assertEqual(
            NativeWeChat._classify_message("表情", "", ()),
            ("emotion", ""),
        )

    def test_quote_uses_longest_child_text(self):
        self.assertEqual(
            NativeWeChat._classify_message(
                "我的回复",
                "quote",
                ("引用", "Alice", "这是被引用的完整内容"),
            ),
            ("quote", "这是被引用的完整内容"),
        )

    def test_quote_parser_separates_reply_and_original(self):
        content = "这是回复\n引用 Alice 的消息 : 这是原文"
        self.assertEqual(
            NativeWeChat._parse_quote_message(content),
            ("这是回复", "这是原文"),
        )

    def test_build_message_normalizes_wechat_quote_format(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._outgoing = OutgoingMessageLedger()
        controller._child_names = lambda element: ()
        controller._message_side = lambda chat, snap: "friend"
        chat = NativeChat(controller, "Alice", 101)
        snapshot = ControlSnapshot(
            name="这是回复\n引用 Alice 的消息 : 这是原文",
            class_name="mmui::ChatTextItemView",
            automation_id="message-1",
            control_type=0,
            runtime_id=(92,),
            rect=Rect(100, 100, 500, 180),
        )

        message = controller._build_message(chat, snapshot)

        self.assertEqual(message.type, "quote")
        self.assertEqual(message.content, "这是回复")
        self.assertEqual(message.quote_content, "这是原文")

    def test_system_message_filter_keeps_tickle(self):
        self.assertTrue(NativeWeChat._is_actionable_system_message("Alice 拍了拍我"))
        self.assertFalse(NativeWeChat._is_actionable_system_message("12:30"))

    def test_message_class_matching_tolerates_minor_version_names(self):
        self.assertTrue(
            NativeWeChat._is_message_class_name("mmui::ChatMessageBubbleView")
        )
        self.assertTrue(
            NativeWeChat._is_system_class_name("mmui::ChatSystemItemView")
        )
        self.assertTrue(
            NativeWeChat._is_message_class_name("mmui::ChatImageItemView")
        )
        self.assertTrue(
            NativeWeChat._is_message_class_name("mmui::ChatVoiceItemView")
        )
        self.assertFalse(NativeWeChat._is_message_class_name("SettingsButton"))

    def test_media_placeholders_follow_control_class(self):
        self.assertEqual(
            NativeWeChat._placeholder_for_message_class("mmui::ChatImageItemView"),
            "[图片]",
        )
        self.assertEqual(
            NativeWeChat._placeholder_for_message_class("mmui::ChatVoiceItemView"),
            "[语音]",
        )
        self.assertEqual(
            NativeWeChat._placeholder_for_message_class("mmui::ChatFileItemView"),
            "[文件]",
        )
        self.assertEqual(
            NativeWeChat._placeholder_for_message_class(
                "mmui::ChatPersonalCardItemView"
            ),
            "[名片]",
        )

    def test_voice_transcript_ignores_duration_and_label(self):
        transcript = NativeWeChat._extract_voice_transcript(
            "[语音]",
            ("语音消息", "8秒", "明天下午三点见"),
        )
        self.assertEqual(transcript, "明天下午三点见")

    def test_timestamp_parser_supports_common_wechat_formats(self):
        self.assertEqual(
            NativeWeChat._extract_message_timestamp(("Alice", "今天 12:30")),
            "今天 12:30",
        )
        self.assertEqual(
            NativeWeChat._extract_message_timestamp(("2026-07-14 09:05",)),
            "2026-07-14 09:05",
        )

    def test_group_sender_skips_timestamp_and_uses_member_name(self):
        chat = NativeChat(None, "Test Group", 101, chat_type="group")
        self.assertEqual(
            NativeWeChat._infer_sender(
                chat,
                "hello",
                ("12:30", "Alice", "hello"),
            ),
            "Alice",
        )

    def test_non_tickle_system_notice_is_not_a_friend_message(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._outgoing = OutgoingMessageLedger()
        controller._child_names = lambda element: ()
        controller._message_side = lambda chat, snap: None
        chat = NativeChat(controller, "Alice", 101)
        notice = ControlSnapshot(
            name="Alice 撤回了一条消息",
            class_name="mmui::ChatSystemItemView",
            automation_id="",
            control_type=0,
            runtime_id=(91,),
            rect=Rect(100, 100, 400, 140),
        )

        message = controller._build_message(chat, notice)

        self.assertEqual(message.attr, "system")
        self.assertEqual(message.sender, "Alice")

    def test_merged_rows_preserve_rich_content(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        snapshots = [SimpleNamespace(name=str(index)) for index in range(5)]
        controller._read_message_snapshots = lambda chat: snapshots
        messages = iter(
            (
                SimpleNamespace(
                    type="text",
                    content="hello",
                    sender="Alice",
                    quote_content="",
                    _child_texts=("Alice", "12:30"),
                ),
                SimpleNamespace(
                    type="image",
                    content="[图片]",
                    sender="Bob",
                    quote_content="",
                    _child_texts=("Bob", "12:31"),
                    download=lambda: Path("merged-image.png"),
                ),
                SimpleNamespace(
                    type="voice",
                    content="[语音]",
                    sender="Carol",
                    quote_content="",
                    _child_texts=("Carol", "12:32"),
                    to_text=lambda: "voice text",
                ),
                SimpleNamespace(
                    type="link",
                    content="Example",
                    sender="Dave",
                    quote_content="",
                    _child_texts=("Dave", "12:33"),
                    get_url=lambda: "https://example.com",
                ),
                SimpleNamespace(
                    type="quote",
                    content="reply",
                    sender="Eve",
                    quote_content="original",
                    _child_texts=("Eve", "12:34"),
                ),
            )
        )
        controller._build_message = lambda chat, snap: next(messages)

        rows = controller._read_merged_detail_rows(202, "Forwarded Chat")

        self.assertEqual(rows[0], ["Alice", "hello", "12:30"])
        self.assertEqual(rows[1], ["Bob", Path("merged-image.png"), "12:31"])
        self.assertEqual(rows[2], ["Carol", "voice text", "12:32"])
        self.assertEqual(
            rows[3],
            ["Dave", "Example https://example.com", "12:33"],
        )
        self.assertEqual(
            rows[4],
            ["Eve", "[引用<original>消息]: reply", "12:34"],
        )

    def test_right_aligned_bubble_is_self(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 1000, 800)
        chat = NativeChat(controller, "Alice", 101)
        outgoing = ControlSnapshot(
            name="hello",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(1,),
            rect=Rect(650, 100, 900, 160),
        )
        incoming = ControlSnapshot(
            name="hello",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(2,),
            rect=Rect(100, 100, 350, 160),
        )

        self.assertTrue(controller._is_outgoing_snapshot(chat, outgoing))
        self.assertFalse(controller._is_outgoing_snapshot(chat, incoming))

    def test_descendant_geometry_detects_full_width_message_side(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 1000, 800)
        right_child = ControlSnapshot(
            name="manual self message",
            class_name="mmui::ChatBubbleItemView",
            automation_id="bubble",
            control_type=0,
            runtime_id=(33,),
            rect=Rect(650, 110, 900, 170),
        )
        element = object()
        controller._uia = SimpleNamespace(
            find_all=lambda *args, **kwargs: [element],
            snapshot=lambda value: right_child,
        )
        chat = NativeChat(controller, "Alice", 101)
        full_width = ControlSnapshot(
            name="manual self message",
            class_name="mmui::ChatTextItemView",
            automation_id="message",
            control_type=0,
            runtime_id=(34,),
            rect=Rect(50, 100, 950, 180),
            element=object(),
        )

        self.assertEqual(controller._message_side(chat, full_width), "self")

    def test_pixel_direction_detection_handles_left_and_right_bubbles(self):
        from PIL import Image, ImageDraw

        left = Image.new("RGB", (100, 40), "white")
        ImageDraw.Draw(left).rectangle((8, 12, 35, 28), fill="black")
        right = Image.new("RGB", (100, 40), "white")
        ImageDraw.Draw(right).rectangle((65, 12, 92, 28), fill="black")

        self.assertEqual(NativeWeChat._detect_message_direction_pixels(left), "left")
        self.assertEqual(NativeWeChat._detect_message_direction_pixels(right), "right")

    def test_left_aligned_customer_message_wins_over_echo_ledger(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 1000, 800)
        controller._uia = SimpleNamespace(find_all=lambda *args, **kwargs: [])
        controller._outgoing = OutgoingMessageLedger()
        controller._outgoing.record("Alice", "same text")
        chat = NativeChat(controller, "Alice", 101)
        incoming = ControlSnapshot(
            name="same text",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(3,),
            rect=Rect(100, 100, 350, 160),
        )

        message = controller._build_message(chat, incoming)

        self.assertEqual(message.sender, "Alice")
        self.assertEqual(message.attr, "friend")
        self.assertTrue(controller._outgoing.consume_match("Alice", "same text"))

    def test_self_nickname_child_marks_manual_outgoing_message(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller.nickname = "Tony"
        controller._outgoing = OutgoingMessageLedger()
        controller._child_names = lambda element: ("Tony的头像", "manual message")
        controller._message_side = lambda chat, snap: None
        chat = NativeChat(controller, "Alice", 101)
        outgoing = ControlSnapshot(
            name="manual message",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(35,),
            rect=Rect(50, 100, 950, 180),
        )

        message = controller._build_message(chat, outgoing)

        self.assertEqual(message.sender, "self")
        self.assertEqual(message.attr, "self")

    def test_plain_self_nickname_mention_does_not_mark_incoming_as_self(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller.nickname = "Tony"
        controller._outgoing = OutgoingMessageLedger()
        controller._child_names = lambda element: ("Tony", "Tony 能帮我吗")
        controller._message_side = lambda chat, snap: None
        chat = NativeChat(controller, "Test Group", 101, chat_type="group")
        incoming = ControlSnapshot(
            name="Tony 能帮我吗",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(37,),
            rect=Rect(50, 100, 950, 180),
        )

        message = controller._build_message(chat, incoming)

        self.assertEqual(message.attr, "friend")

    def test_background_window_capture_can_detect_outgoing_bubble(self):
        from PIL import Image, ImageDraw

        window_image = Image.new("RGB", (100, 40), "white")
        ImageDraw.Draw(window_image).rectangle((65, 12, 92, 28), fill="black")
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 100, 40)
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(GetForegroundWindow=lambda: 999)
        )
        chat = NativeChat(controller, "Alice", 101)
        snapshot = ControlSnapshot(
            name="manual message",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(36,),
            rect=Rect(0, 0, 100, 40),
        )

        with patch("PIL.ImageGrab.grab", return_value=window_image) as grab:
            self.assertEqual(
                controller._visible_message_side(chat, snapshot),
                "self",
            )

        grab.assert_called_once_with(window=101)


class NativeSearchFlowTests(unittest.TestCase):
    @staticmethod
    def _controller(events, *, activate=True):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller.hwnd = 101
        controller.search_wait = 0.3
        controller._win32 = SimpleNamespace(
            con=SimpleNamespace(VK_RETURN=13, VK_DOWN=40),
        )
        controller._activate_window = lambda hwnd: (
            events.append(("activate", hwnd)) or activate
        )
        controller._ensure_main_window = lambda: 101
        controller._set_clipboard_text = lambda text: events.append(
            ("clipboard", text)
        )
        controller._ctrl_letter = lambda letter: events.append(("ctrl", letter))
        controller._key = lambda key: events.append(("key", key))
        controller._current_chat_name = lambda hwnd: ""
        controller._find_session_item = lambda who: None
        controller._uia = SimpleNamespace()
        controller._find_chat_search_input = lambda hwnd: None
        controller._find_exact_search_result = lambda who: ControlSnapshot(
            name=who,
            class_name="SearchResult",
            automation_id="",
            control_type=50007,
            runtime_id=(2,),
            rect=Rect(20, 60, 300, 100),
        )
        controller._wait_for_current_chat_name = lambda *args, **kwargs: "Nickname"
        return controller

    def test_contact_search_uses_expected_keyboard_sequence(self):
        events = []
        controller = self._controller(events)

        with patch("wechat_control.native.time.sleep", return_value=None):
            controller._open_chat_in_main("Nickname")

        self.assertEqual(
            events,
            [
                ("activate", 101),
                ("clipboard", "Nickname"),
                ("ctrl", "F"),
                ("ctrl", "A"),
                ("ctrl", "V"),
                ("activate", 101),
                ("key", 13),
            ],
        )

    def test_contact_search_aborts_before_input_without_foreground(self):
        events = []
        controller = self._controller(events, activate=False)

        with self.assertRaises(NativeControlError):
            controller._open_chat_in_main("Nickname")

        self.assertEqual(events, [("activate", 101)])

    def test_current_exact_chat_skips_session_and_global_search(self):
        events = []
        controller = self._controller(events)
        controller._current_chat_name = lambda hwnd: "Nickname"

        controller._open_chat_in_main("Nickname")

        self.assertEqual(events, [])

    def test_file_transfer_helper_uses_exact_background_session_without_search(self):
        events = []
        controller = self._controller(events)
        session_item = ControlSnapshot(
            name="文件传输助手 recent message",
            class_name="mmui::ChatSessionCell",
            automation_id="session_item_文件传输助手",
            control_type=50007,
            runtime_id=(5,),
            rect=Rect(10, 100, 300, 150),
        )
        controller._find_session_item = lambda who: session_item
        controller._send_background_click = lambda hwnd, rect: (
            events.append(("background", hwnd, rect)) or True
        )
        controller._wait_for_current_chat_name = lambda *args, **kwargs: "文件传输助手"

        controller._open_chat_in_main("文件传输助手")

        self.assertIn(("background", 101, session_item.rect), events)
        self.assertNotIn(("ctrl", "F"), events)

    def test_recent_main_chat_cache_can_be_forced(self):
        events = []
        controller = self._controller(events)

        with patch("wechat_control.native.time.sleep", return_value=None), patch(
            "wechat_control.native.time.time",
            return_value=10.0,
        ):
            controller._open_chat_in_main("Nickname")
            first_count = len(events)
            controller._open_chat_in_main("Nickname")
            self.assertEqual(len(events), first_count)
            controller._open_chat_in_main("Nickname", force=True)

        self.assertGreater(len(events), first_count)

    def test_recent_cache_reopens_when_user_switched_main_chat(self):
        events = []
        controller = self._controller(events)
        controller._active_main_chat = "Nickname"
        controller._active_main_chat_at = 9.5
        current_names = iter(("Other Chat", "Other Chat"))
        controller._current_chat_name = lambda hwnd: next(current_names)

        with patch("wechat_control.native.time.sleep", return_value=None), patch(
            "wechat_control.native.time.time",
            return_value=10.0,
        ):
            controller._open_chat_in_main("Nickname")

        self.assertIn(("clipboard", "Nickname"), events)
        self.assertIn(("key", 13), events)

    def test_contact_search_rejects_empty_name(self):
        events = []
        controller = self._controller(events)

        with self.assertRaises(ValueError):
            controller._open_chat_in_main("  ")

        self.assertEqual(events, [])

    def test_exact_search_result_is_confirmed_with_keyboard_enter(self):
        events = []
        controller = self._controller(events)
        controller._uia = SimpleNamespace(
            scroll_into_view=lambda element: events.append(("scroll",)) or True,
            select=lambda element: events.append(("select",)) or True,
        )
        search_input = ControlSnapshot(
            name="",
            class_name="Edit",
            automation_id="search",
            control_type=50004,
            runtime_id=(1,),
            rect=Rect(20, 20, 220, 50),
            element=object(),
        )
        result = ControlSnapshot(
            name="Nickname",
            class_name="SearchResult",
            automation_id="",
            control_type=50007,
            runtime_id=(2,),
            rect=Rect(20, 60, 300, 100),
        )
        controller._find_chat_search_input = lambda hwnd: search_input
        controller._find_exact_search_result = lambda who: result
        controller._focus_control = lambda control: (
            events.append(("focus-search",)) or True
        )
        with patch("wechat_control.native.time.sleep", return_value=None):
            controller._open_chat_in_main("Nickname")

        self.assertIn(("focus-search",), events)
        self.assertIn(("ctrl", "F"), events)
        self.assertIn(("key", 13), events)
        self.assertFalse(any(event[0] == "select" for event in events))

    def test_search_uses_arrow_keys_for_later_safe_chat_result(self):
        events = []
        controller = self._controller(events)
        controller._search_result_down_steps = 2

        with patch("wechat_control.native.time.sleep", return_value=None):
            controller._open_chat_in_main("Nickname")

        self.assertEqual(events.count(("key", 40)), 2)
        self.assertEqual(events.count(("key", 13)), 1)

    def test_wrong_search_result_is_rejected_before_send(self):
        events = []
        controller = self._controller(events)
        controller._uia = object()
        controller._find_chat_search_input = lambda hwnd: None
        controller._find_exact_search_result = lambda who: None
        controller._current_chat_name = lambda hwnd: "Wrong Contact"

        with patch("wechat_control.native.time.sleep", return_value=None), self.assertRaises(
            NativeControlError
        ):
            controller._open_chat_in_main("Nickname")

    def test_empty_current_chat_is_not_treated_as_success(self):
        events = []
        controller = self._controller(events)
        controller._uia = object()
        controller._find_chat_search_input = lambda hwnd: None
        controller._find_exact_search_result = lambda who: None
        controller._current_chat_name = lambda hwnd: ""

        with patch("wechat_control.native.time.sleep", return_value=None), patch(
            "wechat_control.native.time.time",
            side_effect=[0.0, 0.0, 1.0, 1.0, 3.0],
        ), self.assertRaises(NativeControlError):
            controller._open_chat_in_main("Nickname")

    def test_search_result_scoring_matches_name_or_wechat_id_only(self):
        self.assertGreater(
            NativeWeChat._search_result_score("Alice\n微信号: wxid_alice", "Alice"),
            0,
        )
        self.assertGreater(
            NativeWeChat._search_result_score("Alice\n微信号: wxid_alice", "wxid_alice"),
            0,
        )
        self.assertEqual(
            NativeWeChat._search_result_score("Alice Smith", "Alice"),
            0,
        )
        self.assertEqual(
            NativeWeChat._search_result_score("群聊1\n公众号", "群聊1"),
            0,
        )
        self.assertGreater(
            NativeWeChat._search_result_score("群聊1\n群聊", "群聊1"),
            0,
        )

    def test_search_result_prefers_safe_chat_section_over_public_account(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._search_popover_snapshots = lambda: [
            ControlSnapshot(
                name="公众号",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(1,),
                rect=Rect(10, 10, 300, 50),
            ),
            ControlSnapshot(
                name="群聊1",
                class_name="mmui::SearchContentCellView",
                automation_id="",
                control_type=50007,
                runtime_id=(2,),
                rect=Rect(10, 50, 300, 100),
            ),
            ControlSnapshot(
                name="群聊",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(3,),
                rect=Rect(10, 100, 300, 150),
            ),
            ControlSnapshot(
                name="群聊1",
                class_name="mmui::SearchContentCellView",
                automation_id="",
                control_type=50007,
                runtime_id=(4,),
                rect=Rect(10, 150, 300, 200),
            ),
        ]

        result = controller._find_exact_search_result("群聊1")

        self.assertEqual(result.runtime_id, (4,))
        self.assertEqual(controller._search_result_down_steps, 1)

    def test_search_result_rejects_public_account_when_no_chat_match_exists(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._search_popover_snapshots = lambda: [
            ControlSnapshot(
                name="公众号",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(1,),
                rect=Rect(10, 10, 300, 50),
            ),
            ControlSnapshot(
                name="群聊1",
                class_name="mmui::SearchContentCellView",
                automation_id="",
                control_type=50007,
                runtime_id=(2,),
                rect=Rect(10, 50, 300, 100),
            ),
        ]

        self.assertIsNone(controller._find_exact_search_result("群聊1"))

    def test_file_transfer_helper_uses_safe_function_result_after_web_rows(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._search_popover_snapshots = lambda: [
            ControlSnapshot(
                name="搜索网络结果",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(1,),
                rect=Rect(10, 10, 300, 50),
            ),
            ControlSnapshot(
                name="文件传输助手",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(2,),
                rect=Rect(10, 50, 300, 100),
            ),
            ControlSnapshot(
                name="文件传输助手怎么开启",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(3,),
                rect=Rect(10, 100, 300, 150),
            ),
            ControlSnapshot(
                name="功能",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(4,),
                rect=Rect(10, 150, 300, 200),
            ),
            ControlSnapshot(
                name="文件传输助手",
                class_name="mmui::XTableCell",
                automation_id="",
                control_type=50007,
                runtime_id=(5,),
                rect=Rect(10, 200, 300, 250),
            ),
        ]

        result = controller._find_exact_search_result("文件传输助手")

        self.assertEqual(result.runtime_id, (5,))
        self.assertEqual(controller._search_result_down_steps, 2)


class NativeControlActionTests(unittest.TestCase):
    def test_uia_invoke_casts_unknown_to_invoke_pattern(self):
        calls = []
        interface = object()
        invoke_pattern = SimpleNamespace(Invoke=lambda: calls.append("invoke"))
        unknown = SimpleNamespace(
            QueryInterface=lambda requested: (
                calls.append(("query", requested)) or invoke_pattern
            )
        )
        element = SimpleNamespace(
            GetCurrentPattern=lambda pattern_id: (
                calls.append(("pattern", pattern_id)) or unknown
            )
        )
        backend = _UiaBackend.__new__(_UiaBackend)
        backend._load_module = lambda: SimpleNamespace(
            IUIAutomationInvokePattern=interface
        )

        self.assertTrue(backend.invoke(element))
        self.assertIn(("query", interface), calls)
        self.assertEqual(calls[-1], "invoke")

    def test_keyboard_context_action_uses_shift_f10(self):
        events = []
        controller = NativeWeChat.__new__(NativeWeChat)
        target = ControlSnapshot(
            name="Alice",
            class_name="mmui::ChatSessionCell",
            automation_id="session_item_Alice",
            control_type=50007,
            runtime_id=(1,),
            rect=Rect(10, 10, 200, 80),
            element=object(),
        )
        option = ControlSnapshot(
            name="独立窗口显示",
            class_name="mmui::XMenuView",
            automation_id="XMenuItem",
            control_type=50011,
            runtime_id=(2,),
            rect=Rect(200, 10, 400, 60),
            element=object(),
        )
        controller._win32 = SimpleNamespace(con=SimpleNamespace(VK_F10=121))
        controller._activate_window = lambda hwnd: True
        controller._focus_control = lambda control: (
            events.append(("focus", control.name)) or True
        )
        controller._key = lambda key, **kwargs: events.append(
            ("key", key, kwargs)
        )
        controller._find_control_across_windows = lambda names, **kwargs: option
        controller._window_containing_rect = lambda rect, **kwargs: 202
        controller._send_background_click = lambda hwnd, rect, **kwargs: (
            events.append(("background", hwnd, rect)) or True
        )

        with patch("wechat_control.native.time.sleep", return_value=None):
            self.assertTrue(
                controller._keyboard_context_action(
                    target,
                    101,
                    ("独立窗口显示",),
                )
            )

        self.assertIn(("key", 121, {"shift": True}), events)
        self.assertIn(("background", 202, option.rect), events)

    def test_background_double_click_never_reads_or_moves_cursor(self):
        events = []
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(
                ScreenToClient=lambda hwnd, point: (30, 40),
                SendMessage=lambda hwnd, message, wparam, lparam: events.append(
                    (hwnd, message, wparam, lparam)
                ),
            )
        )

        with patch("wechat_control.native.time.sleep", return_value=None):
            self.assertTrue(
                controller._send_background_click(
                    101,
                    Rect(10, 10, 100, 100),
                    double=True,
                )
            )

        self.assertEqual([event[1] for event in events], [0x0201, 0x0202, 0x0203, 0x0202])

    def test_submit_prefers_exact_send_button_background_click(self):
        events = []
        controller = NativeWeChat.__new__(NativeWeChat)
        send_button = ControlSnapshot(
            name="发送(S)",
            class_name="Button",
            automation_id="send_button",
            control_type=50000,
            runtime_id=(70,),
            rect=Rect(700, 600, 780, 640),
        )
        controller._find_named_control = lambda hwnd, names, **kwargs: send_button
        controller._activate_window = lambda hwnd: True
        controller._send_background_click = lambda hwnd, rect: (
            events.append(("background", hwnd, rect)) or True
        )
        controller._wait_for_chat_input_text = lambda *args, **kwargs: True
        controller._activate_control = lambda control: False
        controller._key = lambda key: events.append(("key", key))
        controller._win32 = SimpleNamespace(con=SimpleNamespace(VK_RETURN=13))

        self.assertTrue(controller._submit_chat_input(101, verify_clear=True))
        self.assertEqual(events, [("background", 101, send_button.rect)])

    def test_submit_falls_back_to_alt_s(self):
        events = []
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._find_named_control = lambda hwnd, names, **kwargs: None
        controller._activate_window = lambda hwnd: True
        controller._key = lambda key, **kwargs: events.append((key, kwargs))

        self.assertTrue(controller._submit_chat_input(101))
        self.assertEqual(events, [(ord("S"), {"alt": True})])

    def test_voice_call_uses_direct_control(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller.listen = {}
        controller.hwnd = 101
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(IsWindow=lambda hwnd: True)
        )
        controller._open_chat_in_main = lambda who, force=False: None
        controller._activate_window = lambda hwnd: True
        call_button = ControlSnapshot(
            name="语音通话",
            class_name="Button",
            automation_id="voice_call",
            control_type=50000,
            runtime_id=(71,),
            rect=Rect(700, 20, 760, 60),
        )
        controller._find_named_control = lambda hwnd, names: call_button
        controller._activate_control = lambda control: control is call_button

        self.assertTrue(controller.VoiceCall("Alice"))


class NativeKnownUiaStructureTests(unittest.TestCase):
    def test_main_window_prefers_known_uia_class(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._wechat_windows = lambda: [
            (101, "Alice", "Qt51514QWindowIcon", "weixin.exe"),
            (202, "Owner", "Qt51514QWindowIcon", "weixin.exe"),
        ]
        controller._window_uia_class = lambda hwnd: {
            101: "mmui::FramelessMainWindow",
            202: "mmui::MainWindow",
        }[hwnd]
        controller._window_rect = lambda hwnd: Rect(0, 0, 900, 700)
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(IsWindowVisible=lambda hwnd: True)
        )

        self.assertEqual(controller._find_main_window(), 202)

    def test_existing_subwindow_can_match_header_when_title_is_generic(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller.hwnd = 101
        controller._wechat_windows = lambda: [
            (303, "Weixin", "Qt51514QWindowIcon", "weixin.exe")
        ]
        controller._window_uia_class = lambda hwnd: "mmui::FramelessMainWindow"
        controller._current_chat_name = lambda hwnd: "Alice"
        controller._window_rect = lambda hwnd: Rect(0, 0, 900, 700)
        controller._win32 = SimpleNamespace(
            gui=SimpleNamespace(IsWindowVisible=lambda hwnd: True)
        )

        self.assertEqual(controller._find_chat_window("Alice"), 303)

    def test_known_chat_input_class_is_preferred(self):
        root = object()
        input_element = object()
        input_snapshot = ControlSnapshot(
            name="",
            class_name="mmui::ChatInputField",
            automation_id="",
            control_type=50004,
            runtime_id=(4,),
            rect=Rect(300, 500, 800, 680),
            element=input_element,
        )

        def find_first(_root, property_id, value, scope=None):
            if value == "mmui::ChatInputField":
                return input_element
            return None

        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 900, 700)
        controller._uia = SimpleNamespace(
            element_from_handle=lambda hwnd: root,
            find_first_by_property=find_first,
            snapshot=lambda element: input_snapshot,
        )

        self.assertIs(controller._find_chat_input(101), input_snapshot)

    def test_known_message_view_yields_its_list(self):
        root = object()
        message_view = object()
        message_list = object()
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._window_rect = lambda hwnd: Rect(0, 0, 900, 700)
        controller._uia = SimpleNamespace(
            element_from_handle=lambda hwnd: root,
            find_first_by_property=lambda _root, property_id, value: (
                message_view if value == "mmui::MessageView" else None
            ),
            find_all=lambda element, *args, **kwargs: (
                [message_list] if element is message_view else []
            ),
            property=lambda element, property_id, default=None: (
                50008 if element is message_list else default
            ),
            _as_int=lambda value: int(value),
        )

        self.assertIs(controller._find_message_list(101), message_list)

    def test_chat_count_automation_id_marks_group(self):
        root = object()
        count_element = object()

        def property_value(element, property_id, default=None):
            if property_id == 30011:
                return "header.current_chat_count_label"
            if property_id == 30005:
                return "(8)"
            return default

        controller = NativeWeChat.__new__(NativeWeChat)
        controller._uia = SimpleNamespace(
            element_from_handle=lambda hwnd: root,
            find_all=lambda root, limit=700: [count_element],
            property=property_value,
        )

        self.assertEqual(controller._detect_chat_type(101), "group")


class NativeListenerRecoveryTests(unittest.TestCase):
    def test_recovery_reopens_main_window_and_rebaselines(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._listen_lock = threading.RLock()
        controller._operation_lock = threading.RLock()
        controller.hwnd = 202
        chat = NativeChat(controller, "Alice", 101)
        old = ControlSnapshot(
            name="old",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(1,),
            rect=Rect(10, 10, 100, 40),
        )
        baseline = ControlSnapshot(
            name="baseline",
            class_name="mmui::ChatTextItemView",
            automation_id="",
            control_type=0,
            runtime_id=(2,),
            rect=Rect(10, 50, 100, 80),
        )
        state = _ListenState(chat, deque([old.key]), {old.key}, 4, 0.0)
        controller.listen = {"Alice": chat}
        controller._states = {"Alice": state}
        controller._open_independent_chat = lambda who: (_ for _ in ()).throw(
            NativeControlError("closed")
        )
        controller._open_chat_in_main = lambda who: None
        controller._detect_chat_type = lambda hwnd: "friend"
        controller._read_message_snapshots = lambda active_chat: [baseline]

        with patch("wechat_control.native.time.time", return_value=100.0):
            self.assertTrue(controller._recover_listener(state))

        self.assertEqual(chat.hwnd, 202)
        self.assertEqual(chat.window_mode, "main")
        self.assertEqual(state.seen_set, {baseline.key})
        self.assertEqual(state.consecutive_failures, 0)

class NativeListenerFallbackTests(unittest.TestCase):
    def test_listener_falls_back_to_main_window(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller._listen_lock = threading.RLock()
        controller.listen = {}
        controller._states = {}
        controller.hwnd = 501
        controller._open_independent_chat = lambda who: (_ for _ in ()).throw(
            NativeControlError("subwindow unavailable")
        )
        controller._current_chat_name = lambda hwnd: "Alice"
        controller._detect_chat_type = lambda hwnd: "friend"
        controller._read_message_snapshots = lambda chat: []
        controller._ensure_poll_thread = lambda: None

        chat = controller.AddListenChat("Alice", lambda message, active_chat: None)

        self.assertEqual(chat.hwnd, 501)
        self.assertEqual(chat.window_mode, "main")
        self.assertIs(controller.listen["Alice"], chat)

    def test_listener_does_not_fall_back_to_wrong_main_chat(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller._listen_lock = threading.RLock()
        controller.listen = {}
        controller._states = {}
        controller.hwnd = 501
        controller._open_independent_chat = lambda who: (_ for _ in ()).throw(
            NativeControlError("search selected another chat")
        )
        controller._current_chat_name = lambda hwnd: "Bob"

        with self.assertRaises(NativeControlError):
            controller.AddListenChat("Alice", lambda message, active_chat: None)

    def test_existing_listener_restarts_poller_and_updates_callback(self):
        controller = NativeWeChat.__new__(NativeWeChat)
        controller._operation_lock = threading.RLock()
        controller._listen_lock = threading.RLock()
        old_callback = lambda message, chat: None
        new_callback = lambda message, chat: None
        chat = NativeChat(controller, "Alice", 501, old_callback)
        controller.listen = {"Alice": chat}
        starts = []
        controller._ensure_poll_thread = lambda: starts.append(True)

        returned = controller.AddListenChat("Alice", new_callback)

        self.assertIs(returned, chat)
        self.assertIs(chat.callback, new_callback)
        self.assertEqual(starts, [True])


class NativeKeepRunningTests(unittest.TestCase):
    def test_dead_poll_thread_is_restarted(self):
        class StopEvent:
            def __init__(self):
                self.wait_count = 0

            def wait(self, timeout):
                self.wait_count += 1
                return self.wait_count >= 2

        controller = NativeWeChat.__new__(NativeWeChat)
        controller._stop_event = StopEvent()
        controller._poll_thread = SimpleNamespace(is_alive=lambda: False)
        starts = []
        controller._ensure_poll_thread = lambda: starts.append(True)

        with self.assertLogs("wechat_control.native", level="ERROR"):
            controller.KeepRunning()

        self.assertEqual(starts, [True, True])


if __name__ == "__main__":
    unittest.main()
