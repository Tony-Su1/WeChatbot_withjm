"""Repository-owned WeChat 4.x control layer.

This module talks to the Windows UI Automation COM API directly through the
project's ``comtypes`` dependency and implements the controller/message
contract used by ``bot.py``.

Text/file sending and polling work with independent chat windows and can fall
back to the main window. Rich-message helpers use conservative UI Automation
fallbacks because their control trees vary between WeChat builds.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple


logger = logging.getLogger(__name__)


TREE_SCOPE_ELEMENT = 0x1
TREE_SCOPE_CHILDREN = 0x2
TREE_SCOPE_DESCENDANTS = 0x4
TREE_SCOPE_SUBTREE = TREE_SCOPE_ELEMENT | TREE_SCOPE_CHILDREN | TREE_SCOPE_DESCENDANTS

UIA_RUNTIME_ID_PROPERTY_ID = 30000
UIA_BOUNDING_RECTANGLE_PROPERTY_ID = 30001
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_AUTOMATION_ID_PROPERTY_ID = 30011
UIA_CLASS_NAME_PROPERTY_ID = 30012
UIA_IS_OFFSCREEN_PROPERTY_ID = 30022
UIA_VALUE_VALUE_PROPERTY_ID = 30045

UIA_INVOKE_PATTERN_ID = 10000
UIA_VALUE_PATTERN_ID = 10002
UIA_SELECTION_ITEM_PATTERN_ID = 10010
UIA_SCROLL_ITEM_PATTERN_ID = 10017

UIA_BUTTON_CONTROL_TYPE_ID = 50000
UIA_EDIT_CONTROL_TYPE_ID = 50004
UIA_LIST_ITEM_CONTROL_TYPE_ID = 50007
UIA_LIST_CONTROL_TYPE_ID = 50008
UIA_TEXT_CONTROL_TYPE_ID = 50020
UIA_DOCUMENT_CONTROL_TYPE_ID = 50030

MESSAGE_CLASS_NAMES = {
    "mmui::ChatTextItemView",
    "mmui::ChatBubbleItemView",
    "mmui::ChatImageItemView",
    "mmui::ChatEmojiItemView",
    "mmui::ChatVoiceItemView",
    "mmui::ChatFileItemView",
    "mmui::ChatVideoItemView",
    "mmui::ChatLinkItemView",
    "mmui::ChatQuoteItemView",
    "mmui::ChatRecordItemView",
    "mmui::ChatPersonalCardItemView",
}
TIME_OR_SYSTEM_CLASS_NAMES = {"mmui::ChatItemView"}
MAIN_WINDOW_UIA_CLASS_NAME = "mmui::MainWindow"
SUB_WINDOW_UIA_CLASS_NAMES = {
    "mmui::ChatSingleWindow",
    "mmui::FramelessMainWindow",
}
MESSAGE_VIEW_UIA_CLASS_NAME = "mmui::MessageView"
SEARCH_FIELD_UIA_CLASS_NAME = "mmui::XSearchField"
CHAT_INPUT_AUTOMATION_IDS = {
    "chat_input_field",
    "input_field",
    "msg_input",
    "edit_input",
}
CHAT_INPUT_CLASS_NAMES = {
    "mmui::ChatInputField",
    "mmui::XTextEdit",
    "mmui::XValidatorTextEdit",
    "mmui::XEditEx",
    "mmui::XRichEdit",
}
WECHAT_PROCESS_NAMES = {"wechat.exe", "weixin.exe"}


class NativeControlError(RuntimeError):
    """Raised when the built-in control layer cannot complete an action."""


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


@dataclass(frozen=True)
class ControlSnapshot:
    name: str
    class_name: str
    automation_id: str
    control_type: int
    runtime_id: Tuple[int, ...]
    rect: Optional[Rect]
    element: object = None

    @property
    def key(self) -> Tuple[object, ...]:
        if self.runtime_id:
            content_digest = hashlib.sha1(
                f"{self.class_name}\0{self.name}".encode("utf-8", errors="ignore")
            ).hexdigest()[:16]
            return ("runtime",) + self.runtime_id + (content_digest,)
        rect_key = None
        if self.rect:
            rect_key = (self.rect.left, self.rect.top, self.rect.right, self.rect.bottom)
        digest = hashlib.sha1(
            f"{self.class_name}\0{self.name}\0{rect_key}".encode("utf-8", errors="ignore")
        ).hexdigest()[:20]
        return ("fallback", digest)


def _snapshot_occurrence_tokens(
    snapshots: Sequence[ControlSnapshot],
) -> List[Tuple[object, ...]]:
    """Identify repeated visible bubbles by their position in each key sequence."""
    counts: Dict[Tuple[object, ...], int] = {}
    tokens: List[Tuple[object, ...]] = []
    for snapshot in snapshots:
        key = snapshot.key
        occurrence = counts.get(key, 0) + 1
        counts[key] = occurrence
        tokens.append(key + ("occurrence", occurrence))
    return tokens


def _suffix_prefix_overlap(
    previous: Sequence[Tuple[object, ...]],
    current: Sequence[Tuple[object, ...]],
) -> int:
    """Return the largest previous suffix that matches the current prefix."""
    for size in range(min(len(previous), len(current)), 0, -1):
        if list(previous[-size:]) == list(current[:size]):
            return size
    return 0


@dataclass
class _OutgoingRecord:
    who: str
    normalized_text: str
    expires_at: float
    remaining_hits: int


class OutgoingMessageLedger:
    """Tracks our own sends so UIA echo messages cannot trigger the bot."""

    def __init__(self, ttl_seconds: float = 600.0, max_records: int = 500):
        self.ttl_seconds = max(5.0, float(ttl_seconds))
        self.max_records = max(20, int(max_records))
        self._records: Deque[_OutgoingRecord] = deque()
        self._lock = threading.Lock()

    @staticmethod
    def normalize(text: object) -> str:
        value = str(text or "")
        value = value.replace("\u2005", " ").replace("\u200b", "").replace("\xa0", " ")
        value = re.sub(
            r'^\[\d{4}-\d{2}-\d{2}\s+[^\]]*?\d{2}:\d{2}:\d{2}\]\s*',
            '',
            value,
        )
        return re.sub(r"\s+", " ", value).strip()

    def record(self, who: str, text: object, remaining_hits: int = 2) -> None:
        normalized = self.normalize(text)
        if not normalized:
            return
        with self._lock:
            self._purge_locked(time.time())
            self._records.append(
                _OutgoingRecord(
                    who=str(who),
                    normalized_text=normalized,
                    expires_at=time.time() + self.ttl_seconds,
                    remaining_hits=max(1, int(remaining_hits)),
                )
            )
            while len(self._records) > self.max_records:
                self._records.popleft()

    def consume_match(self, who: str, text: object) -> bool:
        normalized = self.normalize(text)
        if not normalized:
            return False
        with self._lock:
            self._purge_locked(time.time())
            for index, record in enumerate(self._records):
                if record.who != str(who):
                    continue
                if not self._same_message(record.normalized_text, normalized):
                    continue
                record.remaining_hits -= 1
                if record.remaining_hits <= 0:
                    del self._records[index]
                return True
        return False

    def _purge_locked(self, now: float) -> None:
        if not self._records:
            return
        self._records = deque(record for record in self._records if record.expires_at >= now)

    @staticmethod
    def _same_message(expected: str, actual: str) -> bool:
        if expected == actual:
            return True
        expected_fingerprint = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', expected.lower())
        actual_fingerprint = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', actual.lower())
        shorter, longer = sorted((expected_fingerprint, actual_fingerprint), key=len)
        allowed_wrapper = max(24, int(len(shorter) * 0.12))
        return (
            len(shorter) >= 12
            and shorter in longer
            and len(longer) - len(shorter) <= allowed_wrapper
        )


class NativeMessage:
    """Compatibility message object consumed by ``bot.message_listener``."""

    def __init__(
        self,
        *,
        msg_type: str,
        content: str,
        sender: str,
        attr: str,
        rect: Optional[Rect] = None,
        quote_content: str = "",
        child_texts: Sequence[str] = (),
        controller: Optional["NativeWeChat"] = None,
        chat: Optional["NativeChat"] = None,
        snapshot: Optional[ControlSnapshot] = None,
    ):
        self.type = msg_type
        self.content = content
        self.sender = sender
        self.attr = attr
        self.quote_content = quote_content
        self._rect = rect
        self._child_texts = tuple(child_texts)
        self._controller = controller
        self._chat = chat
        self._snapshot = snapshot

    def to_text(self) -> str:
        if self._controller and self._chat and self._snapshot:
            return self._controller._voice_to_text(self)
        return self.content

    def get_url(self) -> str:
        text = " ".join((self.content,) + self._child_texts)
        match = re.search(r"https?://[^\s<>]+", text)
        if match:
            return match.group(0).rstrip(".,;，。；")
        if self._controller:
            return self._controller._copy_message_link(self)
        return ""

    def get_messages(self) -> list:
        if self._controller and self._chat and self._snapshot:
            return self._controller._read_merged_message(self)
        return []

    def capture(self):
        if self._controller and self._chat and self._snapshot:
            return self._controller._capture_message(self)
        return self._capture_rect(self._rect)

    @staticmethod
    def _capture_rect(rect: Optional[Rect]):
        if not rect or rect.width <= 0 or rect.height <= 0:
            return None
        try:
            from PIL import ImageGrab

            output_dir = Path(tempfile.gettempdir()) / "wechatbot-native-captures"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"message-{uuid.uuid4().hex}.png"
            image = ImageGrab.grab(
                bbox=(rect.left, rect.top, rect.right, rect.bottom),
                all_screens=True,
            )
            image.save(output_path)
            return output_path
        except Exception as exc:
            logger.warning("Native message capture failed: %s", exc)
            return None

    def download(self):
        if self._controller and self._chat and self._snapshot:
            return self._controller._download_message(self)
        return self.capture()

    def tickle(self) -> bool:
        if not self._controller:
            return False
        return self._controller._message_context_action(
            self,
            ("拍一拍", "拍拍", "Tickle"),
        )

    def select_option(self, option: str) -> bool:
        if not self._controller:
            return False
        option_name = str(option or "").strip()
        aliases = {
            "撤回": ("撤回", "Recall"),
            "删除": ("删除", "Delete"),
            "复制": ("复制", "Copy"),
        }
        return self._controller._message_context_action(
            self,
            aliases.get(option_name, (option_name,)),
        )


class _UiaBackend:
    """Small thread-local wrapper around the Windows UI Automation COM API."""

    _module = None
    _module_lock = threading.Lock()

    def __init__(self):
        self._local = threading.local()

    @classmethod
    def _load_module(cls):
        if cls._module is not None:
            return cls._module
        with cls._module_lock:
            if cls._module is not None:
                return cls._module
            try:
                from comtypes.client import GetModule

                module = GetModule("UIAutomationCore.dll")
            except Exception as exc:
                raise NativeControlError(
                    "Unable to initialize Windows UI Automation through comtypes. "
                    "Run Run.bat once to install the core dependencies."
                ) from exc
            cls._module = module
            return module

    def automation(self):
        automation = getattr(self._local, "automation", None)
        if automation is not None:
            return automation
        try:
            import comtypes
            from comtypes.client import CreateObject

            comtypes.CoInitialize()
            module = self._load_module()
            automation = CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=module.IUIAutomation,
            )
            self._local.automation = automation
            return automation
        except NativeControlError:
            raise
        except Exception as exc:
            raise NativeControlError(f"Unable to create UI Automation client: {exc}") from exc

    def element_from_handle(self, hwnd: int):
        try:
            return self.automation().ElementFromHandle(int(hwnd))
        except Exception as exc:
            raise NativeControlError(f"Unable to bind UIA to window {hwnd}: {exc}") from exc

    def root_element(self):
        try:
            return self.automation().GetRootElement()
        except Exception as exc:
            raise NativeControlError(f"Unable to read the desktop UIA root: {exc}") from exc

    def _pattern(self, element, pattern_id: int, interface_name: str):
        try:
            unknown = element.GetCurrentPattern(int(pattern_id))
            interface = getattr(self._load_module(), interface_name)
            return unknown.QueryInterface(interface)
        except Exception:
            return None

    def invoke(self, element) -> bool:
        try:
            pattern = self._pattern(
                element,
                UIA_INVOKE_PATTERN_ID,
                "IUIAutomationInvokePattern",
            )
            if pattern is None:
                return False
            pattern.Invoke()
            return True
        except Exception:
            return False

    def select(self, element) -> bool:
        try:
            pattern = self._pattern(
                element,
                UIA_SELECTION_ITEM_PATTERN_ID,
                "IUIAutomationSelectionItemPattern",
            )
            if pattern is None:
                return False
            pattern.Select()
            return True
        except Exception:
            return False

    def scroll_into_view(self, element) -> bool:
        try:
            pattern = self._pattern(
                element,
                UIA_SCROLL_ITEM_PATTERN_ID,
                "IUIAutomationScrollItemPattern",
            )
            if pattern is None:
                return False
            pattern.ScrollIntoView()
            return True
        except Exception:
            return False

    def set_value(self, element, value: str) -> bool:
        try:
            pattern = self._pattern(
                element,
                UIA_VALUE_PATTERN_ID,
                "IUIAutomationValuePattern",
            )
            if pattern is None:
                return False
            pattern.SetValue(str(value))
            return True
        except Exception:
            return False

    @staticmethod
    def focus(element) -> bool:
        try:
            element.SetFocus()
            return True
        except Exception:
            return False

    def find_first_by_property(self, root, property_id: int, value: object, scope: int = TREE_SCOPE_DESCENDANTS):
        try:
            automation = self.automation()
            condition = automation.CreatePropertyCondition(int(property_id), value)
            return root.FindFirst(int(scope), condition)
        except Exception:
            return None

    def find_all(self, root, scope: int = TREE_SCOPE_DESCENDANTS, limit: int = 2000) -> list:
        try:
            automation = self.automation()
            array = root.FindAll(int(scope), automation.CreateTrueCondition())
            length = int(getattr(array, "Length"))
            return [array.GetElement(index) for index in range(min(length, limit))]
        except Exception:
            return []

    @staticmethod
    def property(element, property_id: int, default=None):
        try:
            value = element.GetCurrentPropertyValue(int(property_id))
            return default if value is None else value
        except Exception:
            return default

    def snapshot(self, element) -> ControlSnapshot:
        runtime_id: Tuple[int, ...] = ()
        try:
            runtime_id = tuple(int(value) for value in (element.GetRuntimeId() or ()))
        except Exception:
            raw_runtime_id = self.property(element, UIA_RUNTIME_ID_PROPERTY_ID, ())
            try:
                runtime_id = tuple(int(value) for value in (raw_runtime_id or ()))
            except Exception:
                runtime_id = ()
        rect_value = None
        try:
            rect_value = element.CurrentBoundingRectangle
        except Exception:
            rect_value = self.property(element, UIA_BOUNDING_RECTANGLE_PROPERTY_ID)
        return ControlSnapshot(
            name=str(self.property(element, UIA_NAME_PROPERTY_ID, "") or "").strip(),
            class_name=str(self.property(element, UIA_CLASS_NAME_PROPERTY_ID, "") or ""),
            automation_id=str(self.property(element, UIA_AUTOMATION_ID_PROPERTY_ID, "") or ""),
            control_type=self._as_int(
                self.property(element, UIA_CONTROL_TYPE_PROPERTY_ID, 0)
            ),
            runtime_id=runtime_id,
            rect=self._rect(rect_value),
            element=element,
        )

    @staticmethod
    def _as_int(value, default: int = 0) -> int:
        try:
            return int(value or default)
        except Exception:
            return default

    @staticmethod
    def _rect(value) -> Optional[Rect]:
        if value is None:
            return None
        try:
            if isinstance(value, (tuple, list)) and len(value) >= 4:
                left, top, width, height = (int(round(float(item))) for item in value[:4])
                # UIA's BoundingRectangle property returns x, y, width, height.
                return Rect(left, top, left + max(0, width), top + max(0, height))
            left = int(getattr(value, "left"))
            top = int(getattr(value, "top"))
            right = int(getattr(value, "right"))
            bottom = int(getattr(value, "bottom"))
            return Rect(left, top, right, bottom)
        except Exception:
            return None


@dataclass
class NativeChat:
    controller: "NativeWeChat"
    who: str
    hwnd: int
    callback: Optional[Callable] = None
    chat_type: str = "friend"
    window_mode: str = "independent"

    def ChatInfo(self) -> dict:
        return {
            "who": self.who,
            "chat_type": "group" if self.chat_type == "group" else "friend",
            "window_mode": self.window_mode,
        }


@dataclass
class _ListenState:
    chat: NativeChat
    seen_order: Deque[Tuple[object, ...]]
    seen_set: set
    consecutive_failures: int = 0
    last_recovery_at: float = 0.0
    last_message_count: int = -1
    last_snapshot_tokens: Optional[List[Tuple[object, ...]]] = None

    def remember(self, key: Tuple[object, ...], max_seen: int = 600) -> None:
        if key in self.seen_set:
            return
        self.seen_order.append(key)
        self.seen_set.add(key)
        while len(self.seen_order) > max_seen:
            self.seen_set.discard(self.seen_order.popleft())


class NativeWeChat:
    """Repository-owned WeChat 4.x controller used by the Bot."""

    driver_name = "native"

    def __init__(
        self,
        *,
        self_nickname: str = "",
        poll_interval: float = 0.35,
        search_wait: float = 1.0,
        enable_accessibility_bootstrap: bool = True,
    ):
        if os.name != "nt":
            raise NativeControlError("The built-in WeChat controller only runs on Windows.")
        self._enable_dpi_awareness()
        self._win32 = self._load_win32()
        self._uia = _UiaBackend()
        self._operation_lock = threading.RLock()
        self._listen_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._poll_thread_lock = threading.Lock()
        self._states: Dict[str, _ListenState] = {}
        self.listen: Dict[str, NativeChat] = {}
        self._active_main_chat = ""
        self._active_main_chat_at = 0.0
        self._outgoing = OutgoingMessageLedger()
        self.poll_interval = max(0.15, float(poll_interval))
        self.search_wait = max(0.3, float(search_wait))

        if enable_accessibility_bootstrap:
            self._enable_accessibility_tree()
        self.hwnd = self._find_main_window()
        if not self.hwnd:
            process_ids = sorted(self._wechat_process_ids())
            desktop_name = self._current_desktop_name() or "unknown"
            if process_ids:
                raise NativeControlError(
                    "WeChat is running in the background, but no top-level window is visible "
                    f"(process IDs: {', '.join(str(pid) for pid in process_ids)}). "
                    f"Current Windows desktop: {desktop_name}. "
                    "Open WeChat from the taskbar or notification area and leave the main "
                    "window visible before starting the Bot."
                )
            raise NativeControlError(
                "WeChat 4.x is not running. Open and log in to WeChat first."
            )
        self._activate_window(self.hwnd)
        self._uia.element_from_handle(self.hwnd)
        self.nickname = (
            str(self_nickname or os.getenv("WECHAT_SELF_NICKNAME", "")).strip()
            or self._detect_self_nickname()
            or "self"
        )
        logger.info(
            "Built-in WeChat controller connected: hwnd=%s, nickname=%s",
            self.hwnd,
            self.nickname,
        )

    @staticmethod
    def _enable_dpi_awareness() -> None:
        """Keep UIA, window, screenshot, and pointer coordinates in one scale."""
        try:
            user32 = ctypes.windll.user32
            setter = getattr(user32, "SetProcessDpiAwarenessContext", None)
            if setter:
                per_monitor_v2 = ctypes.c_void_p(-4)
                if setter(per_monitor_v2):
                    return
            legacy_setter = getattr(user32, "SetProcessDPIAware", None)
            if legacy_setter:
                legacy_setter()
        except Exception as exc:
            logger.debug("Unable to set process DPI awareness: %s", exc)

    @staticmethod
    def _load_win32():
        try:
            import win32api
            import win32clipboard
            import win32con
            import win32gui
            import win32process
        except Exception as exc:
            raise NativeControlError(
                "pywin32 is required by the built-in WeChat controller. "
                "Run scripts\\repair_pywin32.py if win32 modules fail to import."
            ) from exc

        class Win32Modules:
            pass

        modules = Win32Modules()
        modules.api = win32api
        modules.clipboard = win32clipboard
        modules.con = win32con
        modules.gui = win32gui
        modules.process = win32process
        return modules

    @staticmethod
    def _current_desktop_name() -> str:
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            get_thread_desktop = user32.GetThreadDesktop
            get_thread_desktop.argtypes = [ctypes.wintypes.DWORD]
            get_thread_desktop.restype = ctypes.wintypes.HANDLE
            get_user_object_information = user32.GetUserObjectInformationW
            get_user_object_information.argtypes = [
                ctypes.wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.wintypes.DWORD,
                ctypes.POINTER(ctypes.wintypes.DWORD),
            ]
            get_user_object_information.restype = ctypes.wintypes.BOOL
            desktop = get_thread_desktop(kernel32.GetCurrentThreadId())
            if not desktop:
                return ""
            needed = ctypes.wintypes.DWORD()
            uoi_name = 2
            get_user_object_information(
                desktop,
                uoi_name,
                None,
                0,
                ctypes.byref(needed),
            )
            if not needed.value:
                return ""
            buffer = ctypes.create_unicode_buffer(max(1, needed.value // 2))
            if not get_user_object_information(
                desktop,
                uoi_name,
                buffer,
                needed.value,
                ctypes.byref(needed),
            ):
                return ""
            return buffer.value
        except Exception:
            return ""

    def _enable_accessibility_tree(self) -> None:
        """Ask Qt/WeChat to expose its accessibility tree to UI Automation."""
        try:
            spi_get_screen_reader = 0x0046
            spi_set_screen_reader = 0x0047
            spif_update_ini = 0x01
            spif_send_change = 0x02
            enabled = ctypes.wintypes.BOOL()
            ctypes.windll.user32.SystemParametersInfoW(
                spi_get_screen_reader, 0, ctypes.byref(enabled), 0
            )
            if not enabled.value:
                ctypes.windll.user32.SystemParametersInfoW(
                    spi_set_screen_reader,
                    1,
                    0,
                    spif_update_ini | spif_send_change,
                )
                logger.info("Enabled the Windows screen-reader flag for WeChat UIA visibility.")
        except Exception as exc:
            logger.warning("Unable to enable the screen-reader flag: %s", exc)

        try:
            import winreg

            path = r"SOFTWARE\Microsoft\Narrator\NoRoam"
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                path,
                0,
                winreg.KEY_READ | winreg.KEY_WRITE,
            ) as key:
                try:
                    value, _ = winreg.QueryValueEx(key, "RunningState")
                except FileNotFoundError:
                    value = None
                if value != 1:
                    winreg.SetValueEx(key, "RunningState", 0, winreg.REG_DWORD, 1)
                    logger.warning(
                        "Updated Narrator RunningState for UIA visibility. "
                        "Restart WeChat once if its control tree is still empty."
                    )
        except Exception as exc:
            logger.warning("Unable to update the UIA accessibility registry setting: %s", exc)

    @staticmethod
    def _wechat_process_ids() -> Dict[int, str]:
        """Return WeChat process IDs without querying every desktop window."""
        th32cs_snapp_process = 0x00000002
        max_path = 260
        ulong_ptr = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong

        class ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.wintypes.DWORD),
                ("cntUsage", ctypes.wintypes.DWORD),
                ("th32ProcessID", ctypes.wintypes.DWORD),
                ("th32DefaultHeapID", ulong_ptr),
                ("th32ModuleID", ctypes.wintypes.DWORD),
                ("cntThreads", ctypes.wintypes.DWORD),
                ("th32ParentProcessID", ctypes.wintypes.DWORD),
                ("pcPriClassBase", ctypes.wintypes.LONG),
                ("dwFlags", ctypes.wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * max_path),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_snapshot = kernel32.CreateToolhelp32Snapshot
        create_snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
        create_snapshot.restype = ctypes.wintypes.HANDLE
        process_first = kernel32.Process32FirstW
        process_first.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
        process_first.restype = ctypes.wintypes.BOOL
        process_next = kernel32.Process32NextW
        process_next.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
        process_next.restype = ctypes.wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.wintypes.HANDLE]
        close_handle.restype = ctypes.wintypes.BOOL

        snapshot = create_snapshot(th32cs_snapp_process, 0)
        invalid_handle = ctypes.c_void_p(-1).value
        if not snapshot or int(snapshot) == invalid_handle:
            return {}
        processes: Dict[int, str] = {}
        try:
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(ProcessEntry32W)
            if not process_first(snapshot, ctypes.byref(entry)):
                return processes
            while True:
                exe_name = str(entry.szExeFile or "").lower()
                if exe_name in WECHAT_PROCESS_NAMES:
                    processes[int(entry.th32ProcessID)] = exe_name
                if not process_next(snapshot, ctypes.byref(entry)):
                    break
        finally:
            close_handle(snapshot)
        return processes

    def _wechat_windows(self) -> List[Tuple[int, str, str, str]]:
        windows: List[Tuple[int, str, str, str]] = []
        process_ids = self._wechat_process_ids()
        if not process_ids:
            return windows

        def callback(hwnd, _extra):
            try:
                _thread_id, pid = self._win32.process.GetWindowThreadProcessId(hwnd)
                if int(pid) not in process_ids:
                    return True
                title = self._win32.gui.GetWindowText(hwnd) or ""
                class_name = self._win32.gui.GetClassName(hwnd) or ""
                windows.append((int(hwnd), title, class_name, process_ids[int(pid)]))
            except Exception:
                pass
            return True

        try:
            self._win32.gui.EnumWindows(callback, None)
        except Exception as exc:
            if not windows:
                raise NativeControlError(f"Unable to enumerate WeChat windows: {exc}") from exc
            logger.debug("Window enumeration ended after candidates were found: %s", exc)
        return windows

    def _find_main_window(self) -> Optional[int]:
        candidates = []
        for hwnd, title, class_name, image_path in self._wechat_windows():
            score = 0
            if os.path.basename(image_path).lower() in WECHAT_PROCESS_NAMES:
                score += 100
            if class_name.startswith("Qt"):
                score += 40
            if title in {"微信", "WeChat"}:
                score += 30
            if self._win32.gui.IsWindowVisible(hwnd):
                score += 10
            rect = self._window_rect(hwnd)
            if rect and rect.width >= 600 and rect.height >= 500:
                score += 20
            uia_class = self._window_uia_class(hwnd)
            if uia_class == MAIN_WINDOW_UIA_CLASS_NAME:
                score += 400
            elif uia_class in SUB_WINDOW_UIA_CLASS_NAMES:
                score -= 300
            candidates.append((score, hwnd))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def _window_uia_class(self, hwnd: int) -> str:
        try:
            root = self._uia.element_from_handle(int(hwnd))
            return str(
                self._uia.property(root, UIA_CLASS_NAME_PROPERTY_ID, "") or ""
            )
        except Exception:
            return ""

    def _window_rect(self, hwnd: int) -> Optional[Rect]:
        try:
            left, top, right, bottom = self._win32.gui.GetWindowRect(int(hwnd))
            return Rect(int(left), int(top), int(right), int(bottom))
        except Exception:
            return None

    def _ensure_main_window(self) -> int:
        current = int(getattr(self, "hwnd", 0) or 0)
        if current:
            try:
                if self._win32.gui.IsWindow(current):
                    return current
            except Exception:
                pass
        replacement = self._find_main_window()
        if not replacement:
            raise NativeControlError(
                "The WeChat main window is unavailable. Open WeChat from the taskbar "
                "or notification area, then retry."
            )
        self.hwnd = int(replacement)
        self._active_main_chat = ""
        self._active_main_chat_at = 0.0
        logger.info("Reconnected to the WeChat main window: hwnd=%s", self.hwnd)
        return self.hwnd

    def _activate_window(self, hwnd: int) -> bool:
        try:
            self._win32.gui.ShowWindow(int(hwnd), self._win32.con.SW_RESTORE)
            self._win32.gui.SetForegroundWindow(int(hwnd))
            time.sleep(0.15)
            if self._win32.gui.GetForegroundWindow() == int(hwnd):
                return True
            # A harmless Alt press is a common Win32 foreground-lock fallback.
            self._win32.api.keybd_event(self._win32.con.VK_MENU, 0, 0, 0)
            self._win32.api.keybd_event(
                self._win32.con.VK_MENU,
                0,
                self._win32.con.KEYEVENTF_KEYUP,
                0,
            )
            self._win32.gui.SetForegroundWindow(int(hwnd))
            time.sleep(0.15)
            return self._win32.gui.GetForegroundWindow() == int(hwnd)
        except Exception as exc:
            logger.debug("Unable to activate WeChat window %s: %s", hwnd, exc)
            return False

    def _detect_self_nickname(self) -> str:
        try:
            root = self._uia.element_from_handle(self.hwnd)
            root_rect = self._window_rect(self.hwnd)
            candidates = []
            for element in self._uia.find_all(root, limit=1000):
                snap = self._uia.snapshot(element)
                if not snap.name or not snap.rect or not root_rect:
                    continue
                marker = f"{snap.class_name} {snap.automation_id}".lower()
                if "avatar" not in marker and "profile" not in marker and "account" not in marker:
                    continue
                if snap.rect.left > root_rect.left + root_rect.width * 0.35:
                    continue
                candidates.append((snap.rect.top, snap.name))
            if candidates:
                candidates.sort()
                return candidates[0][1]
        except Exception:
            pass
        logger.warning(
            "Unable to detect the logged-in nickname. Set WECHAT_SELF_NICKNAME in config.py "
            "for accurate self-account validation."
        )
        return ""

    def _set_clipboard_text(self, text: str) -> None:
        deadline = time.time() + 5.0
        last_error = None
        while time.time() < deadline:
            try:
                self._win32.clipboard.OpenClipboard()
                self._win32.clipboard.EmptyClipboard()
                self._win32.clipboard.SetClipboardData(
                    self._win32.con.CF_UNICODETEXT, str(text)
                )
                return
            except Exception as exc:
                last_error = exc
                time.sleep(0.05)
            finally:
                try:
                    self._win32.clipboard.CloseClipboard()
                except Exception:
                    pass
        raise NativeControlError(f"Unable to write text to the clipboard: {last_error}")

    def _get_clipboard_text(self) -> str:
        deadline = time.time() + 2.0
        while time.time() < deadline:
            try:
                self._win32.clipboard.OpenClipboard()
                if self._win32.clipboard.IsClipboardFormatAvailable(
                    self._win32.con.CF_UNICODETEXT
                ):
                    return str(self._win32.clipboard.GetClipboardData() or "")
                return ""
            except Exception:
                time.sleep(0.05)
            finally:
                try:
                    self._win32.clipboard.CloseClipboard()
                except Exception:
                    pass
        return ""

    @staticmethod
    def _clipboard_sequence_number() -> int:
        try:
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return 0

    def _set_clipboard_files(self, paths: Iterable[str]) -> None:
        normalized = [os.path.abspath(os.fspath(path)) for path in paths]
        missing = [path for path in normalized if not os.path.exists(path)]
        if missing:
            raise FileNotFoundError(missing[0])

        class DropFiles(ctypes.Structure):
            _fields_ = [
                ("pFiles", ctypes.c_uint),
                ("x", ctypes.c_long),
                ("y", ctypes.c_long),
                ("fNC", ctypes.c_int),
                ("fWide", ctypes.c_bool),
            ]

        header = DropFiles()
        header.pFiles = ctypes.sizeof(DropFiles)
        header.fWide = True
        payload = ("\0".join(normalized).replace("/", "\\") + "\0\0").encode("utf-16le")
        data = bytes(header) + payload
        deadline = time.time() + 5.0
        last_error = None
        while time.time() < deadline:
            try:
                self._win32.clipboard.OpenClipboard()
                self._win32.clipboard.EmptyClipboard()
                self._win32.clipboard.SetClipboardData(
                    self._win32.clipboard.CF_HDROP, data
                )
                return
            except Exception as exc:
                last_error = exc
                time.sleep(0.05)
            finally:
                try:
                    self._win32.clipboard.CloseClipboard()
                except Exception:
                    pass
        raise NativeControlError(f"Unable to write files to the clipboard: {last_error}")

    def _key(
        self,
        virtual_key: int,
        *,
        ctrl: bool = False,
        shift: bool = False,
        alt: bool = False,
    ) -> None:
        modifiers = []
        if ctrl:
            modifiers.append(getattr(self._win32.con, "VK_CONTROL", 0x11))
        if shift:
            modifiers.append(getattr(self._win32.con, "VK_SHIFT", 0x10))
        if alt:
            modifiers.append(getattr(self._win32.con, "VK_MENU", 0x12))
        for modifier in modifiers:
            self._win32.api.keybd_event(modifier, 0, 0, 0)
            time.sleep(0.03)
        try:
            self._win32.api.keybd_event(int(virtual_key), 0, 0, 0)
            time.sleep(0.03)
            self._win32.api.keybd_event(
                int(virtual_key), 0, self._win32.con.KEYEVENTF_KEYUP, 0
            )
        finally:
            for modifier in reversed(modifiers):
                time.sleep(0.03)
                self._win32.api.keybd_event(
                    modifier, 0, self._win32.con.KEYEVENTF_KEYUP, 0
                )

    def _ctrl_letter(self, letter: str) -> None:
        self._key(ord(letter.upper()), ctrl=True)

    def _send_background_click(
        self,
        hwnd: int,
        rect: Rect,
        *,
        double: bool = False,
    ) -> bool:
        """Dispatch a click to a WeChat window without moving the real cursor."""
        try:
            x, y = self._win32.gui.ScreenToClient(int(hwnd), rect.center)
            lparam = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
            send_message = self._win32.gui.SendMessage
            left_down = 0x0201
            left_up = 0x0202
            left_double = 0x0203
            mouse_key_left = 0x0001
            send_message(int(hwnd), left_down, mouse_key_left, lparam)
            send_message(int(hwnd), left_up, 0, lparam)
            if double:
                time.sleep(0.06)
                send_message(int(hwnd), left_double, mouse_key_left, lparam)
                send_message(int(hwnd), left_up, 0, lparam)
            return True
        except Exception as exc:
            logger.debug(
                "Unable to dispatch background activation to window %s: %s",
                hwnd,
                exc,
            )
            return False

    def _window_containing_rect(
        self,
        rect: Rect,
        *,
        preferred: Sequence[int] = (),
    ) -> Optional[int]:
        x, y = rect.center
        handles = []
        seen = set()
        for hwnd in tuple(preferred) + tuple(self._top_level_window_handles()):
            hwnd = int(hwnd)
            if not hwnd or hwnd in seen:
                continue
            seen.add(hwnd)
            window_rect = self._window_rect(hwnd)
            if (
                window_rect
                and window_rect.left <= x < window_rect.right
                and window_rect.top <= y < window_rect.bottom
            ):
                handles.append((window_rect.width * window_rect.height, hwnd))
        if not handles:
            return None
        handles.sort()
        return handles[0][1]

    def _find_named_control(
        self,
        hwnd: int,
        names: Sequence[str],
        *,
        limit: int = 1800,
        exact_only: bool = False,
    ) -> Optional[ControlSnapshot]:
        expected = {str(name).strip().casefold() for name in names if str(name).strip()}
        if not expected:
            return None
        try:
            root = self._uia.element_from_handle(hwnd)
        except Exception:
            return None
        candidates = []
        for element in self._uia.find_all(root, limit=limit):
            snap = self._uia.snapshot(element)
            normalized = snap.name.strip().casefold()
            marker = f"{snap.automation_id} {snap.class_name}".casefold()
            score = 0
            if normalized in expected:
                score += 100
            elif not exact_only and any(name in normalized for name in expected):
                score += 50
            if not exact_only and any(
                name.replace(" ", "_") in marker for name in expected
            ):
                score += 30
            if snap.control_type == UIA_BUTTON_CONTROL_TYPE_ID:
                score += 10
            if score and snap.rect:
                candidates.append((score, snap))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _activate_control(self, control: ControlSnapshot) -> bool:
        if control.element is not None and self._uia.invoke(control.element):
            return True
        if control.element is None:
            return False
        if self._uia.focus(control.element):
            self._key(self._win32.con.VK_RETURN)
            return True
        self._uia.scroll_into_view(control.element)
        if self._uia.select(control.element) and self._uia.focus(control.element):
            self._key(self._win32.con.VK_RETURN)
            return True
        return False

    def _focus_control(self, control: ControlSnapshot) -> bool:
        if control.element is None:
            return False
        if self._uia.focus(control.element):
            return True
        self._uia.scroll_into_view(control.element)
        return bool(
            self._uia.select(control.element)
            and self._uia.focus(control.element)
        )

    def _keyboard_context_action(
        self,
        control: ControlSnapshot,
        hwnd: int,
        option_names: Sequence[str],
        *,
        timeout: float = 2.5,
    ) -> bool:
        if not option_names or not self._activate_window(hwnd):
            return False
        if not self._focus_control(control):
            return False
        self._key(getattr(self._win32.con, "VK_F10", 0x79), shift=True)
        deadline = time.time() + max(0.2, float(timeout))
        while time.time() < deadline:
            option = self._find_control_across_windows(
                option_names,
                preferred=(hwnd,),
                exact_only=True,
            )
            if option:
                owner = (
                    self._window_containing_rect(
                        option.rect,
                        preferred=(hwnd,),
                    )
                    if option.rect
                    else None
                )
                if owner and self._send_background_click(owner, option.rect):
                    time.sleep(0.15)
                    return True
                if self._activate_control(option):
                    time.sleep(0.15)
                    return True
            time.sleep(0.12)
        self._dismiss_popup()
        return False

    def _dismiss_popup(self) -> None:
        try:
            self._key(self._win32.con.VK_ESCAPE)
        except Exception:
            pass

    def _top_level_window_handles(self) -> List[int]:
        return [hwnd for hwnd, _title, _class, _process in self._wechat_windows()]

    def _find_control_across_windows(
        self,
        names: Sequence[str],
        *,
        preferred: Sequence[int] = (),
        exact_only: bool = False,
    ) -> Optional[ControlSnapshot]:
        handles = []
        seen = set()
        for hwnd in tuple(preferred) + tuple(self._top_level_window_handles()):
            hwnd = int(hwnd)
            if not hwnd or hwnd in seen:
                continue
            seen.add(hwnd)
            handles.append(hwnd)
        for hwnd in handles:
            control = self._find_named_control(
                hwnd,
                names,
                limit=700,
                exact_only=exact_only,
            )
            if control:
                return control
        return None

    def _find_chat_search_input(self, hwnd: int) -> Optional[ControlSnapshot]:
        try:
            root = self._uia.element_from_handle(hwnd)
            root_rect = self._window_rect(hwnd)
            search_field = self._uia.find_first_by_property(
                root,
                UIA_CLASS_NAME_PROPERTY_ID,
                SEARCH_FIELD_UIA_CLASS_NAME,
            )
            if search_field:
                for element in self._uia.find_all(
                    search_field,
                    TREE_SCOPE_DESCENDANTS,
                    limit=40,
                ):
                    snap = self._uia.snapshot(element)
                    if snap.control_type == UIA_EDIT_CONTROL_TYPE_ID and snap.rect:
                        return snap

            candidates = []
            for element in self._uia.find_all(root, limit=900):
                snap = self._uia.snapshot(element)
                if snap.control_type != UIA_EDIT_CONTROL_TYPE_ID or not snap.rect:
                    continue
                marker = f"{snap.class_name} {snap.automation_id}".casefold()
                score = 0
                if "search" in marker:
                    score += 100
                if root_rect:
                    if snap.rect.left <= root_rect.left + root_rect.width * 0.48:
                        score += 30
                    if snap.rect.top <= root_rect.top + root_rect.height * 0.35:
                        score += 20
                if score:
                    candidates.append((score, snap))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                return candidates[0][1]
        except Exception:
            pass
        return None

    @staticmethod
    def _search_result_score(value: str, who: str) -> int:
        text = str(value or "").strip()
        expected = str(who or "").strip()
        if not text or not expected:
            return 0
        folded = text.casefold()
        non_chat_markers = (
            "公众号",
            "搜一搜",
            "搜索网络",
            "网络结果",
            "文章",
            "小程序",
            "视频号",
            "official account",
            "web result",
            "mini program",
            "channels",
        )
        if any(marker in folded for marker in non_chat_markers):
            return 0
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if text == expected:
            return 300
        if lines and lines[0] == expected:
            return 260
        for match in re.finditer(
            r"(?:微信号|昵称)\s*[:：]\s*([^\n]+)",
            text,
            re.IGNORECASE,
        ):
            if match.group(1).strip().casefold() == expected.casefold():
                return 240
        return 0

    def _search_popover_snapshots(self) -> List[ControlSnapshot]:
        handles = [self.hwnd] + self._top_level_window_handles()
        seen_handles = set()
        snapshots: List[ControlSnapshot] = []
        seen_runtime_ids = set()
        for hwnd in handles:
            hwnd = int(hwnd)
            if not hwnd or hwnd in seen_handles:
                continue
            seen_handles.add(hwnd)
            try:
                root = self._uia.element_from_handle(hwnd)
                root_class = str(
                    self._uia.property(root, UIA_CLASS_NAME_PROPERTY_ID, "") or ""
                )
                popovers = []
                if root_class == "mmui::SearchContentPopover":
                    popovers.append(root)
                for element in self._uia.find_all(root, limit=1200):
                    if str(
                        self._uia.property(element, UIA_CLASS_NAME_PROPERTY_ID, "") or ""
                    ) == "mmui::SearchContentPopover":
                        popovers.append(element)
                for popover in popovers:
                    for element in self._uia.find_all(popover, limit=400):
                        snap = self._uia.snapshot(element)
                        identity = snap.runtime_id or snap.key
                        if identity in seen_runtime_ids:
                            continue
                        seen_runtime_ids.add(identity)
                        snapshots.append(snap)
            except Exception:
                continue
        return snapshots

    def _find_exact_search_result(self, who: str) -> Optional[ControlSnapshot]:
        section_headers = {
            "最近联系人",
            "联系人",
            "好友",
            "企业微信联系人",
            "群聊",
            "公众号",
            "聊天记录",
            "小程序",
            "视频号",
            "搜索网络结果",
            "功能",
        }
        safe_chat_sections = {
            "最近联系人",
            "联系人",
            "好友",
            "企业微信联系人",
            "群聊",
        }
        ordered = sorted(
            self._search_popover_snapshots(),
            key=lambda snap: (
                snap.rect.top if snap.rect else 10**9,
                snap.rect.left if snap.rect else 10**9,
            ),
        )
        current_section = ""
        keyboard_rows = []
        for snap in ordered:
            if snap.name in section_headers and snap.class_name == "mmui::XTableCell":
                current_section = snap.name
                continue
            class_name = snap.class_name.casefold()
            if (
                "searchcontentcellview" in class_name
                or "searchmessagecellview" in class_name
                or (snap.class_name == "mmui::XTableCell" and bool(current_section))
            ):
                keyboard_rows.append((snap, current_section))

        best = None
        for keyboard_index, (snap, section) in enumerate(keyboard_rows):
            class_name = snap.class_name.casefold()
            direct_chat = (
                section in safe_chat_sections
                and "searchcontentcellview" in class_name
            )
            built_in_helper = (
                section == "功能"
                and who == "文件传输助手"
                and snap.name == who
            )
            if not direct_chat and not built_in_helper:
                continue
            score = self._search_result_score(snap.name, who)
            if score and snap.rect and (best is None or score > best[0]):
                best = (score, keyboard_index, snap, section)
        if best:
            self._search_result_down_steps = best[1]
            logger.debug(
                "Matched WeChat search result %s in section %s at keyboard index %s.",
                who,
                best[3],
                best[1],
            )
            return best[2]

        if keyboard_rows:
            self._search_result_down_steps = 0
            return None

        # Older WeChat builds may expose direct chat rows under a different class.
        self._search_result_down_steps = 0
        for snap in ordered:
            marker = f"{snap.class_name} {snap.automation_id}".casefold()
            if not any(token in marker for token in ("searchcontent", "contact", "chat")):
                continue
            if "message" in marker:
                continue
            score = self._search_result_score(snap.name, who)
            if score and snap.rect and (best is None or score > best[0]):
                best = (score, snap)
        return best[1] if best else None

    def _current_chat_name(self, hwnd: int) -> str:
        try:
            root = self._uia.element_from_handle(hwnd)
            for element in self._uia.find_all(root, limit=900):
                automation_id = str(
                    self._uia.property(element, UIA_AUTOMATION_ID_PROPERTY_ID, "") or ""
                )
                if automation_id.endswith("current_chat_name_label"):
                    return str(
                        self._uia.property(element, UIA_NAME_PROPERTY_ID, "") or ""
                    ).strip()
        except Exception:
            pass
        return ""

    def _wait_for_current_chat_name(
        self,
        hwnd: int,
        who: str,
        *,
        timeout: float,
    ) -> str:
        selected_name = ""
        deadline = time.time() + max(0.2, float(timeout))
        while time.time() < deadline:
            current_name = self._current_chat_name(hwnd)
            if current_name:
                selected_name = current_name
                if current_name == who:
                    break
            time.sleep(0.1)
        return selected_name

    def _open_chat_in_main(self, who: str, *, force: bool = False) -> None:
        who = str(who or "").strip()
        if not who:
            raise ValueError("who must not be empty")
        hwnd = self._ensure_main_window()
        cache_age = time.time() - float(getattr(self, "_active_main_chat_at", 0.0))
        if not force and getattr(self, "_active_main_chat", "") == who and cache_age <= 2.0:
            current_name = self._current_chat_name(hwnd)
            if not current_name or current_name == who:
                return
            logger.info(
                "Main-window chat changed from %s to %s; reopening the listener target.",
                who,
                current_name,
            )
        if not force and self._current_chat_name(hwnd) == who:
            self._active_main_chat = who
            self._active_main_chat_at = time.time()
            return
        if not self._activate_window(hwnd):
            raise NativeControlError(
                "WeChat could not be moved to the foreground; keyboard input was not sent."
            )

        if who == "文件传输助手":
            session_item = self._find_session_item(who)
            if (
                session_item
                and session_item.rect
                and self._send_background_click(hwnd, session_item.rect)
            ):
                selected_name = self._wait_for_current_chat_name(
                    hwnd,
                    who,
                    timeout=max(1.2, float(self.search_wait)),
                )
                if selected_name == who:
                    self._active_main_chat = who
                    self._active_main_chat_at = time.time()
                    return

        self._set_clipboard_text(who)
        # WeChat 4.x can report SetFocus success for the dormant search edit
        # without actually opening its result popover. Ctrl+F is the stable
        # public shortcut and mirrors the legacy controller's observable flow.
        self._ctrl_letter("F")
        time.sleep(0.25)
        search_input = self._find_chat_search_input(hwnd)
        if search_input:
            self._focus_control(search_input)
        self._ctrl_letter("A")
        self._ctrl_letter("V")
        result = None
        if hasattr(self, "_uia"):
            deadline = time.time() + self.search_wait
            while time.time() < deadline and result is None:
                result = self._find_exact_search_result(who)
                if result is None:
                    time.sleep(0.1)
        else:
            time.sleep(self.search_wait)
        if not self._activate_window(hwnd):
            raise NativeControlError(
                "WeChat lost foreground focus during contact search; Enter was not sent."
            )
        if result is None:
            self._dismiss_popup()
            raise NativeControlError(
                f"No exact chat result was found for {who!r}; WeChat's ranked "
                "search suggestion was not opened."
            )
        logger.debug("Exact WeChat chat search result is ready for %s.", who)
        down_steps = max(0, int(getattr(self, "_search_result_down_steps", 0)))
        for _ in range(down_steps):
            self._key(getattr(self._win32.con, "VK_DOWN", 0x28))
        self._key(self._win32.con.VK_RETURN)

        selected_name = self._wait_for_current_chat_name(
            hwnd,
            who,
            timeout=max(1.8, float(self.search_wait)),
        )
        if selected_name != who:
            self._dismiss_popup()
            opened = repr(selected_name) if selected_name else "no chat"
            raise NativeControlError(
                f"WeChat opened {opened} while {who!r} was requested; "
                "the action was stopped to avoid using the wrong conversation."
            )
        self._active_main_chat = who
        self._active_main_chat_at = time.time()

    def _find_session_item(self, who: str) -> Optional[ControlSnapshot]:
        root = self._uia.element_from_handle(self.hwnd)
        root_rect = self._window_rect(self.hwnd)
        if not root_rect:
            return None
        candidates = []
        expected_automation_id = f"session_item_{who}".casefold()
        for element in self._uia.find_all(root, limit=1600):
            snap = self._uia.snapshot(element)
            if not snap.rect:
                continue
            if snap.rect.left > root_rect.left + root_rect.width * 0.48:
                continue
            automation_id = snap.automation_id.casefold()
            exact_automation_id = automation_id == expected_automation_id
            name_matches = (
                snap.name == who
                or snap.name.startswith(f"{who} ")
                or snap.name.startswith(f"{who}\n")
            )
            if not exact_automation_id and not name_matches:
                continue
            score = 0
            if exact_automation_id:
                score += 500
            if snap.name == who:
                score += 100
            if snap.control_type == UIA_LIST_ITEM_CONTROL_TYPE_ID:
                score += 60
            marker = f"{snap.class_name} {snap.automation_id}".casefold()
            if any(token in marker for token in ("session", "conversation", "cell")):
                score += 40
            score += max(0, int(30 - (snap.rect.left - root_rect.left) / 20))
            candidates.append((score, snap))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _find_chat_window(self, who: str, exclude: Sequence[int] = ()) -> Optional[int]:
        excluded = {int(hwnd) for hwnd in exclude}
        candidates = []
        for hwnd, title, class_name, _image_path in self._wechat_windows():
            if hwnd in excluded or hwnd == self.hwnd:
                continue
            if who and who not in title:
                if self._current_chat_name(hwnd) != who:
                    continue
            score = 0
            score += 100
            uia_class = self._window_uia_class(hwnd)
            if uia_class in SUB_WINDOW_UIA_CLASS_NAMES:
                score += 300
            elif uia_class == MAIN_WINDOW_UIA_CLASS_NAME:
                continue
            if class_name.startswith("Qt"):
                score += 20
            if self._win32.gui.IsWindowVisible(hwnd):
                score += 10
            rect = self._window_rect(hwnd)
            if rect and rect.width >= 360 and rect.height >= 300:
                score += 10
            if score:
                candidates.append((score, hwnd))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def _open_independent_chat(self, who: str) -> int:
        existing = self._find_chat_window(who)
        if existing:
            try:
                if self._find_message_list(existing):
                    return existing
            except Exception:
                pass
        before = {hwnd for hwnd, _title, _class, _path in self._wechat_windows()}
        self._open_chat_in_main(who)

        deadline = time.time() + 1.5
        while time.time() < deadline:
            current = self._find_chat_window(who)
            if current:
                try:
                    if self._find_message_list(current):
                        return current
                except Exception:
                    pass
            time.sleep(0.15)

        session_item = self._find_session_item(who)
        if session_item and session_item.rect and self._activate_window(self.hwnd):
            self._send_background_click(
                self.hwnd,
                session_item.rect,
                double=True,
            )

        deadline = time.time() + 5.0
        while time.time() < deadline:
            windows = self._wechat_windows()
            for hwnd, title, _class_name, _path in windows:
                if hwnd != self.hwnd and (hwnd not in before or who in title):
                    rect = self._window_rect(hwnd)
                    if rect and rect.width >= 360 and rect.height >= 300:
                        try:
                            if self._find_message_list(hwnd):
                                return hwnd
                        except Exception:
                            pass
            time.sleep(0.2)
        raise NativeControlError(
            f"Opened chat {who!r} but could not create its independent chat window. "
            "Run scripts\\inspect_wechat_native.py --contact <name> to capture the UI tree."
        )

    def _find_chat_input(self, hwnd: int) -> Optional[ControlSnapshot]:
        root = self._uia.element_from_handle(hwnd)
        root_rect = self._window_rect(hwnd)
        if not root_rect:
            return None
        for class_name in CHAT_INPUT_CLASS_NAMES:
            element = self._uia.find_first_by_property(
                root, UIA_CLASS_NAME_PROPERTY_ID, class_name
            )
            if element:
                snap = self._uia.snapshot(element)
                if snap.rect:
                    return snap
        for automation_id in CHAT_INPUT_AUTOMATION_IDS:
            element = self._uia.find_first_by_property(
                root, UIA_AUTOMATION_ID_PROPERTY_ID, automation_id
            )
            if element:
                snap = self._uia.snapshot(element)
                if snap.rect:
                    return snap

        candidates = []
        for element in self._uia.find_all(root, limit=1600):
            snap = self._uia.snapshot(element)
            if not snap.rect:
                continue
            if snap.control_type not in {UIA_EDIT_CONTROL_TYPE_ID, UIA_DOCUMENT_CONTROL_TYPE_ID}:
                continue
            if snap.rect.top < root_rect.top + root_rect.height * 0.48:
                continue
            if snap.rect.width < 120:
                continue
            score = snap.rect.width
            if snap.automation_id in CHAT_INPUT_AUTOMATION_IDS:
                score += 1000
            if snap.class_name in CHAT_INPUT_CLASS_NAMES:
                score += 800
            score += int((snap.rect.top - root_rect.top) / 4)
            candidates.append((score, snap))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _focus_chat_input(self, hwnd: int) -> ControlSnapshot:
        if not self._activate_window(hwnd):
            raise NativeControlError(
                f"Chat window {hwnd} could not be moved to the foreground; input was not sent."
            )
        chat_input = self._find_chat_input(hwnd)
        if not chat_input or not chat_input.rect:
            raise NativeControlError(f"Chat input was not found in window {hwnd}.")
        if not self._focus_control(chat_input):
            raise NativeControlError(
                f"Chat input in window {hwnd} could not receive keyboard focus."
            )
        time.sleep(0.15)
        if not self._uia.set_value(chat_input.element, ""):
            self._ctrl_letter("A")
            self._key(self._win32.con.VK_DELETE)
        return chat_input

    def _chat_input_value(self, hwnd: int) -> Optional[str]:
        chat_input = self._find_chat_input(hwnd)
        if not chat_input or chat_input.element is None:
            return None
        value = self._uia.property(
            chat_input.element,
            UIA_VALUE_VALUE_PROPERTY_ID,
            None,
        )
        return None if value is None else str(value)

    @staticmethod
    def _normalized_input_text(value: str) -> str:
        return str(value or "").replace("\r\n", "\n").replace("\r", "\n")

    def _wait_for_chat_input_text(
        self,
        hwnd: int,
        expected: str,
        *,
        timeout: float,
    ) -> Optional[bool]:
        expected = self._normalized_input_text(expected)
        deadline = time.time() + max(0.1, float(timeout))
        supported = False
        while time.time() < deadline:
            value = self._chat_input_value(hwnd)
            if value is None:
                time.sleep(0.08)
                continue
            supported = True
            if self._normalized_input_text(value) == expected:
                return True
            time.sleep(0.08)
        return False if supported else None

    def _submit_chat_input(self, hwnd: int, *, verify_clear: bool = False) -> bool:
        send_control = self._find_named_control(
            hwnd,
            (
                "发送",
                "发送(S)",
                "发送（S）",
                "Send",
                "Send(S)",
            ),
            limit=1200,
            exact_only=True,
        )
        attempted = False

        def confirmed() -> Optional[bool]:
            if not verify_clear:
                return None
            return self._wait_for_chat_input_text(hwnd, "", timeout=0.9)

        if send_control and send_control.rect and self._activate_window(hwnd):
            attempted = self._send_background_click(hwnd, send_control.rect)
            state = confirmed()
            if state is True or (state is None and attempted):
                return True

        if send_control and self._activate_control(send_control):
            attempted = True
            state = confirmed()
            if state is True or state is None:
                return True

        if not self._activate_window(hwnd):
            return False
        self._key(ord("S"), alt=True)
        attempted = True
        state = confirmed()
        if state is True or state is None:
            return True
        return False if verify_clear else attempted

    def SendMsg(self, msg: str, who: str, **_kwargs):
        text = str(msg or "")
        if not text:
            return False
        with self._operation_lock:
            chat = self.listen.get(who)
            hwnd = chat.hwnd if chat and self._win32.gui.IsWindow(chat.hwnd) else None
            if not hwnd or (chat and chat.window_mode == "main"):
                self._open_chat_in_main(who, force=True)
                hwnd = self.hwnd
            self._focus_chat_input(hwnd)
            self._set_clipboard_text(text)
            if not self._activate_window(hwnd):
                raise NativeControlError(
                    "The target chat lost foreground focus before paste; message was not sent."
                )
            self._ctrl_letter("V")
            time.sleep(0.12)
            pasted = self._wait_for_chat_input_text(hwnd, text, timeout=0.8)
            if pasted is False:
                raise NativeControlError(
                    "The message was not observed in the WeChat input after paste."
                )
            if not self._activate_window(hwnd):
                raise NativeControlError(
                    "The target chat lost foreground focus before Enter; message was not sent."
                )
            if not self._submit_chat_input(hwnd, verify_clear=True):
                raise NativeControlError(
                    "WeChat did not clear the input after the send action; "
                    "the message is still unsent."
                )
            self._outgoing.record(who, text)
            time.sleep(0.2)
            return True

    def SendFiles(self, filepath, who: str, **_kwargs):
        paths = [filepath] if isinstance(filepath, (str, os.PathLike)) else list(filepath)
        with self._operation_lock:
            chat = self.listen.get(who)
            hwnd = chat.hwnd if chat and self._win32.gui.IsWindow(chat.hwnd) else None
            if not hwnd or (chat and chat.window_mode == "main"):
                self._open_chat_in_main(who, force=True)
                hwnd = self.hwnd
            self._focus_chat_input(hwnd)
            self._set_clipboard_files(paths)
            if not self._activate_window(hwnd):
                raise NativeControlError(
                    "The target chat lost foreground focus before file paste; file was not sent."
                )
            self._ctrl_letter("V")
            time.sleep(0.5)
            if not self._activate_window(hwnd):
                raise NativeControlError(
                    "The target chat lost foreground focus before file confirmation; file was not sent."
                )
            if not self._submit_chat_input(hwnd):
                raise NativeControlError("WeChat file send action could not be dispatched.")
            for path in paths:
                suffix = Path(os.fspath(path)).suffix.casefold()
                self._outgoing.record(who, Path(os.fspath(path)).name)
                if suffix in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}:
                    self._outgoing.record(who, "[图片]")
                else:
                    self._outgoing.record(who, "[文件]")
            time.sleep(0.3)
            return True

    def AddListenChat(self, nickname: str, callback: Callable, **_kwargs):
        who = str(nickname or "").strip()
        if not who:
            raise ValueError("nickname must not be empty")
        with self._operation_lock:
            with self._listen_lock:
                existing = self.listen.get(who)
                if existing:
                    existing.callback = callback
            if existing:
                self._ensure_poll_thread()
                return existing
            window_mode = "independent"
            try:
                hwnd = self._open_independent_chat(who)
            except NativeControlError as exc:
                logger.warning(
                    "Independent chat window unavailable for %s; using main-window polling: %s",
                    who,
                    exc,
                )
                # _open_independent_chat already selected the target before it
                # attempted to detach the session. Do not repeat the search.
                current_name = self._current_chat_name(self.hwnd)
                if current_name != who:
                    raise
                hwnd = self.hwnd
                window_mode = "main"
            chat_type = self._detect_chat_type(hwnd)
            chat = NativeChat(self, who, hwnd, callback, chat_type, window_mode)
            baseline = self._read_message_snapshots(chat)
            seen_order: Deque[Tuple[object, ...]] = deque()
            seen_set = set()
            state = _ListenState(chat=chat, seen_order=seen_order, seen_set=seen_set)
            for snap in baseline:
                state.remember(snap.key)
            state.last_message_count = len(baseline)
            state.last_snapshot_tokens = _snapshot_occurrence_tokens(baseline)
            with self._listen_lock:
                self.listen[who] = chat
                self._states[who] = state
            self._ensure_poll_thread()
            logger.info("Native listener added: %s (hwnd=%s, baseline=%s)", who, hwnd, len(baseline))
            return chat

    def RemoveListenChat(self, nickname: str) -> bool:
        who = str(nickname or "").strip()
        with self._listen_lock:
            removed = self.listen.pop(who, None)
            self._states.pop(who, None)
        return removed is not None

    def _ensure_poll_thread(self) -> None:
        lock = getattr(self, "_poll_thread_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._poll_thread_lock = lock
        with lock:
            thread = getattr(self, "_poll_thread", None)
            if thread and thread.is_alive() and not self._stop_event.is_set():
                return
            if thread and thread.is_alive() and thread is threading.current_thread():
                self._stop_event.clear()
                return
            if (
                thread
                and thread.is_alive()
                and thread is not threading.current_thread()
            ):
                thread.join(timeout=1.0)
                if thread.is_alive():
                    return
            self._stop_event.clear()
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                name="NativeWeChatPoller",
                daemon=True,
            )
            self._poll_thread.start()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._listen_lock:
                states = list(self._states.values())
            for state in states:
                if self._stop_event.is_set():
                    break
                try:
                    self._poll_chat(state)
                    state.consecutive_failures = 0
                except Exception as exc:
                    state.consecutive_failures += 1
                    if state.consecutive_failures in {1, 5, 20}:
                        logger.warning(
                            "Native listener poll failed for %s (%s): %s",
                            state.chat.who,
                            state.consecutive_failures,
                            exc,
                        )
                    if state.consecutive_failures >= 3:
                        self._recover_listener(state)
            self._stop_event.wait(self.poll_interval)

    def _recover_listener(self, state: _ListenState) -> bool:
        with self._listen_lock:
            if self._states.get(state.chat.who) is not state:
                return False
        now = time.time()
        if now - state.last_recovery_at < 8.0:
            return False
        state.last_recovery_at = now
        who = state.chat.who
        try:
            with self._operation_lock:
                window_mode = "independent"
                try:
                    hwnd = self._open_independent_chat(who)
                except NativeControlError:
                    self._open_chat_in_main(who)
                    hwnd = self.hwnd
                    window_mode = "main"
                state.chat.hwnd = hwnd
                state.chat.window_mode = window_mode
                state.chat.chat_type = self._detect_chat_type(hwnd)
                baseline = self._read_message_snapshots(state.chat)
            state.seen_order.clear()
            state.seen_set.clear()
            for snap in baseline:
                state.remember(snap.key)
            state.last_message_count = len(baseline)
            state.last_snapshot_tokens = _snapshot_occurrence_tokens(baseline)
            state.consecutive_failures = 0
            logger.info(
                "Native listener recovered: %s (hwnd=%s, baseline=%s)",
                who,
                hwnd,
                len(baseline),
            )
            return True
        except Exception as exc:
            logger.warning("Native listener recovery failed for %s: %s", who, exc)
            return False

    def _poll_chat(self, state: _ListenState) -> None:
        if state.chat.window_mode == "main":
            with self._operation_lock:
                self._open_chat_in_main(state.chat.who)
                state.chat.hwnd = self.hwnd
                snapshots = self._read_message_snapshots(state.chat)
        else:
            snapshots = self._read_message_snapshots(state.chat)
        previous_count = state.last_message_count
        if previous_count < 0:
            previous_count = len(state.seen_set)
        current_count = len(snapshots)
        count_increase = max(0, current_count - previous_count)
        current_tokens = _snapshot_occurrence_tokens(snapshots)
        sequence_new_start = None
        if state.last_snapshot_tokens:
            overlap = _suffix_prefix_overlap(
                state.last_snapshot_tokens,
                current_tokens,
            )
            inferred_new_count = current_count - overlap
            if 0 < overlap < current_count and inferred_new_count <= 20:
                sequence_new_start = overlap
        candidate_count = max(20, count_increase)
        candidate_start = max(0, current_count - candidate_count)
        forced_start = current_count - count_increase
        for index, snap in enumerate(
            snapshots[candidate_start:],
            start=candidate_start,
        ):
            is_new_tail_position = count_increase > 0 and index >= forced_start
            is_new_sequence_position = (
                sequence_new_start is not None and index >= sequence_new_start
            )
            if (
                snap.key in state.seen_set
                and not is_new_tail_position
                and not is_new_sequence_position
            ):
                continue
            message = self._build_message(state.chat, snap)
            # Parsing can fail while WeChat is mutating the UIA tree. Remember
            # only after a message object exists so the next poll can retry it.
            state.remember(snap.key)
            callback = state.chat.callback
            if callback:
                try:
                    callback(message, state.chat)
                except Exception:
                    logger.exception(
                        "Listener callback failed for %s; the message will not be replayed.",
                        state.chat.who,
                    )
        state.last_message_count = current_count
        state.last_snapshot_tokens = current_tokens

    def _find_message_list(self, hwnd: int):
        root = self._uia.element_from_handle(hwnd)
        root_rect = self._window_rect(hwnd)
        message_view = self._uia.find_first_by_property(
            root,
            UIA_CLASS_NAME_PROPERTY_ID,
            MESSAGE_VIEW_UIA_CLASS_NAME,
        )
        if message_view:
            for element in self._uia.find_all(
                message_view,
                TREE_SCOPE_DESCENDANTS,
                limit=120,
            ):
                if self._uia._as_int(
                    self._uia.property(element, UIA_CONTROL_TYPE_PROPERTY_ID, 0)
                ) == UIA_LIST_CONTROL_TYPE_ID:
                    return element
        direct = self._uia.find_first_by_property(
            root, UIA_AUTOMATION_ID_PROPERTY_ID, "chat_message_list"
        )
        if direct:
            return direct
        candidates = []
        for element in self._uia.find_all(root, limit=1400):
            snap = self._uia.snapshot(element)
            if snap.control_type != UIA_LIST_CONTROL_TYPE_ID:
                continue
            children = self._uia.find_all(element, TREE_SCOPE_CHILDREN, limit=80)
            score = 0
            marker = f"{snap.name} {snap.class_name} {snap.automation_id}".lower()
            if "chat_message" in marker or "message_list" in marker or "消息" in marker:
                score += 40
            if (
                root_rect
                and snap.rect
                and snap.rect.left > root_rect.left + root_rect.width * 0.18
                and snap.rect.height > root_rect.height * 0.35
            ):
                score += 5
            for child in children[-15:]:
                class_name = str(
                    self._uia.property(child, UIA_CLASS_NAME_PROPERTY_ID, "") or ""
                )
                if self._is_message_class_name(class_name):
                    score += 10
                elif self._is_system_class_name(class_name):
                    score += 2
            if score:
                candidates.append((score, element))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _read_message_snapshots(self, chat: NativeChat) -> List[ControlSnapshot]:
        message_list = self._find_message_list(chat.hwnd)
        if not message_list:
            raise NativeControlError(f"Message list was not found for {chat.who!r}.")
        elements = self._uia.find_all(message_list, TREE_SCOPE_CHILDREN, limit=300)
        if not any(
            self._is_message_class_name(
                str(self._uia.property(element, UIA_CLASS_NAME_PROPERTY_ID, "") or "")
            )
            or self._is_system_class_name(
                str(self._uia.property(element, UIA_CLASS_NAME_PROPERTY_ID, "") or "")
            )
            for element in elements
        ):
            elements = self._uia.find_all(message_list, TREE_SCOPE_DESCENDANTS, limit=800)
        snapshots = []
        for element in elements:
            snap = self._uia.snapshot(element)
            is_message = self._is_message_class_name(snap.class_name)
            is_system = self._is_system_class_name(snap.class_name)
            if not is_message and not is_system:
                continue
            child_names = self._child_names(element)
            if not snap.name:
                if child_names:
                    snap = ControlSnapshot(
                        name=child_names[-1],
                        class_name=snap.class_name,
                        automation_id=snap.automation_id,
                        control_type=snap.control_type,
                        runtime_id=snap.runtime_id,
                        rect=snap.rect,
                        element=snap.element,
                    )
                elif is_message:
                    snap = ControlSnapshot(
                        name=self._placeholder_for_message_class(snap.class_name),
                        class_name=snap.class_name,
                        automation_id=snap.automation_id,
                        control_type=snap.control_type,
                        runtime_id=snap.runtime_id,
                        rect=snap.rect,
                        element=snap.element,
                    )
            if not snap.name:
                continue
            if is_system and not self._is_actionable_system_message(snap.name, child_names):
                continue
            snapshots.append(snap)
        return snapshots

    @staticmethod
    def _is_message_class_name(class_name: str) -> bool:
        value = str(class_name or "")
        if value in MESSAGE_CLASS_NAMES:
            return True
        lowered = value.casefold().replace("_", "")
        return "chat" in lowered and any(
            token in lowered
            for token in (
                "message",
                "bubble",
                "textitem",
                "mediaitem",
                "imageitem",
                "emojiitem",
                "stickeritem",
                "voiceitem",
                "fileitem",
                "videoitem",
                "linkitem",
                "carditem",
                "quoteitem",
                "recorditem",
                "locationitem",
            )
        )

    @staticmethod
    def _placeholder_for_message_class(class_name: str) -> str:
        lowered = str(class_name or "").casefold()
        if "voice" in lowered:
            return "[语音]"
        if "file" in lowered:
            return "[文件]"
        if "emoji" in lowered or "sticker" in lowered:
            return "[表情]"
        if "video" in lowered:
            return "[视频]"
        if "personalcard" in lowered:
            return "[名片]"
        if "link" in lowered or "card" in lowered:
            return "[链接]"
        if "record" in lowered:
            return "[聊天记录]"
        if "location" in lowered:
            return "[位置]"
        return "[图片]"

    @staticmethod
    def _is_system_class_name(class_name: str) -> bool:
        value = str(class_name or "")
        if value in TIME_OR_SYSTEM_CLASS_NAMES:
            return True
        lowered = value.casefold().replace("_", "")
        return "chat" in lowered and any(
            token in lowered for token in ("systemitem", "timeitem", "noticeitem")
        )

    @staticmethod
    def _is_actionable_system_message(
        content: str,
        child_names: Sequence[str] = (),
    ) -> bool:
        combined = " ".join((str(content or ""),) + tuple(child_names))
        return any(
            marker in combined
            for marker in (
                "拍了拍",
                "撤回了一条消息",
                "recalled a message",
                "nudged",
            )
        )

    def _child_names(self, element) -> Tuple[str, ...]:
        names = []
        for child in self._uia.find_all(element, TREE_SCOPE_DESCENDANTS, limit=80):
            name = str(self._uia.property(child, UIA_NAME_PROPERTY_ID, "") or "").strip()
            if name and name not in names:
                names.append(name)
        return tuple(names)

    def _build_message(self, chat: NativeChat, snap: ControlSnapshot) -> NativeMessage:
        child_names = self._child_names(snap.element)
        content = snap.name.strip()
        side = self._message_side(chat, snap)
        if side == "self":
            own_message = True
            self._outgoing.consume_match(chat.who, content)
        elif side == "friend":
            own_message = False
        elif self._contains_self_identity(content, child_names, snap.element):
            own_message = True
            self._outgoing.consume_match(chat.who, content)
        else:
            own_message = self._outgoing.consume_match(chat.who, content)
        sender = "self" if own_message else self._infer_sender(chat, content, child_names)
        if "拍了拍" in content or "nudged" in content.casefold():
            attr = "tickle"
        elif self._is_system_class_name(snap.class_name):
            attr = "system"
        else:
            attr = "self" if own_message else "friend"
        msg_type, quote_content = self._classify_message(content, snap.class_name, child_names)
        if msg_type == "quote":
            reply, parsed_quote = self._parse_quote_message(content)
            if parsed_quote:
                content = reply
                quote_content = parsed_quote
        return NativeMessage(
            msg_type=msg_type,
            content=content,
            sender=sender,
            attr=attr,
            rect=snap.rect,
            quote_content=quote_content,
            child_texts=child_names,
            controller=self,
            chat=chat,
            snapshot=snap,
        )

    def _contains_self_identity(
        self,
        content: str,
        child_names: Sequence[str],
        element=None,
    ) -> bool:
        nickname = str(getattr(self, "nickname", "") or "").strip()
        if not nickname or nickname.casefold() == "self":
            return False
        expected = nickname.casefold()
        content_value = str(content or "").strip().casefold()
        if element is not None:
            try:
                for child_element in self._uia.find_all(
                    element,
                    TREE_SCOPE_DESCENDANTS,
                    limit=80,
                ):
                    child = self._uia.snapshot(child_element)
                    marker = (
                        f"{child.class_name} {child.automation_id}"
                    ).casefold()
                    value = str(child.name or "").strip().casefold()
                    if (
                        value == expected
                        and any(token in marker for token in ("avatar", "head", "头像"))
                    ):
                        return True
            except Exception:
                pass
        for child_name in child_names:
            value = str(child_name or "").strip().casefold()
            if not value or value == content_value:
                continue
            compact = re.sub(r"\s+", "", value)
            if compact in {
                f"{expected}头像",
                f"{expected}的头像",
                f"avatar:{expected}",
                f"avatar：{expected}",
            }:
                return True
        return False

    def _is_outgoing_snapshot(self, chat: NativeChat, snap: ControlSnapshot) -> bool:
        return self._message_side(chat, snap) == "self"

    def _message_side(
        self,
        chat: NativeChat,
        snap: ControlSnapshot,
    ) -> Optional[str]:
        window_rect = self._window_rect(chat.hwnd)
        if not window_rect or not snap.rect:
            return None
        midpoint = window_rect.left + window_rect.width * 0.5
        if snap.rect.left >= midpoint:
            return "self"
        try:
            descendants = self._uia.find_all(
                snap.element,
                TREE_SCOPE_DESCENDANTS,
                limit=80,
            )
            avatar_positions = []
            for element in descendants:
                child = self._uia.snapshot(element)
                marker = f"{child.name} {child.class_name} {child.automation_id}".casefold()
                if child.rect and any(
                    token in marker for token in ("avatar", "head", "头像")
                ):
                    avatar_positions.append(child.rect.center[0])
            if avatar_positions:
                right_edge = window_rect.left + window_rect.width * 0.68
                left_edge = window_rect.left + window_rect.width * 0.42
                if max(avatar_positions) >= right_edge:
                    return "self"
                if min(avatar_positions) <= left_edge:
                    return "friend"

            weighted_positions = []
            for element in descendants:
                child = self._uia.snapshot(element)
                if not child.rect or child.rect.width <= 2 or child.rect.height <= 2:
                    continue
                if child.rect.width >= window_rect.width * 0.72:
                    continue
                marker = (
                    f"{child.name} {child.class_name} {child.automation_id}"
                ).casefold()
                if not child.name and not any(
                    token in marker
                    for token in (
                        "bubble",
                        "avatar",
                        "image",
                        "emoji",
                        "voice",
                        "file",
                        "card",
                        "text",
                    )
                ):
                    continue
                weight = max(1, min(child.rect.width * child.rect.height, 120000))
                weighted_positions.append((child.rect.center[0], weight))
            if weighted_positions:
                left_weight = sum(
                    weight for center, weight in weighted_positions if center < midpoint
                )
                right_weight = sum(
                    weight for center, weight in weighted_positions if center > midpoint
                )
                if right_weight > left_weight * 1.35:
                    return "self"
                if left_weight > right_weight * 1.35:
                    return "friend"
        except Exception:
            pass
        if snap.rect.right <= midpoint:
            return "friend"
        visual_side = self._visible_message_side(chat, snap)
        if visual_side:
            return visual_side
        return None

    def _visible_message_side(
        self,
        chat: NativeChat,
        snap: ControlSnapshot,
    ) -> Optional[str]:
        if not snap.rect or snap.rect.width <= 4 or snap.rect.height <= 4:
            return None
        try:
            from PIL import ImageGrab

            image = self._capture_window_region(ImageGrab, chat.hwnd, snap.rect)
            if image is None:
                if self._win32.gui.GetForegroundWindow() != int(chat.hwnd):
                    return None
                image = ImageGrab.grab(
                    bbox=(
                        snap.rect.left,
                        snap.rect.top,
                        snap.rect.right,
                        snap.rect.bottom,
                    ),
                    all_screens=True,
                )
            direction = self._detect_message_direction_pixels(image)
            return {"left": "friend", "right": "self"}.get(direction)
        except Exception as exc:
            logger.debug("Unable to inspect message direction pixels: %s", exc)
            return None

    def _capture_window_region(self, image_grab, hwnd: int, target: Rect):
        """Capture a row from one WeChat window without requiring foreground focus."""
        window_rect = self._window_rect(hwnd)
        if not window_rect:
            return None
        try:
            window_image = image_grab.grab(window=int(hwnd))
        except (TypeError, OSError, ValueError):
            return None
        if window_image is None:
            return None
        scale_x = window_image.width / max(1, window_rect.width)
        scale_y = window_image.height / max(1, window_rect.height)
        left = int(round((target.left - window_rect.left) * scale_x))
        top = int(round((target.top - window_rect.top) * scale_y))
        right = int(round((target.right - window_rect.left) * scale_x))
        bottom = int(round((target.bottom - window_rect.top) * scale_y))
        left = max(0, min(window_image.width, left))
        top = max(0, min(window_image.height, top))
        right = max(left, min(window_image.width, right))
        bottom = max(top, min(window_image.height, bottom))
        if right - left <= 2 or bottom - top <= 2:
            return None
        return window_image.crop((left, top, right, bottom))

    @staticmethod
    def _detect_message_direction_pixels(image) -> str:
        image = image.convert("RGB")
        width, height = image.size
        if width <= 2 or height <= 2:
            return ""
        band_height = max(1, int(height * 0.8))
        y0 = max(0, (height - band_height) // 2)
        y1 = min(height, y0 + band_height)
        pixels = image.load()

        def is_uniform_column(x: int, tolerance: int = 3) -> bool:
            base = pixels[x, y0]
            for y in range(y0, y1):
                value = pixels[x, y]
                if any(abs(value[index] - base[index]) > tolerance for index in range(3)):
                    return False
            return True

        left_distance = None
        for x in range(width):
            if not is_uniform_column(x):
                left_distance = x
                break
        right_distance = None
        for distance, x in enumerate(range(width - 1, -1, -1)):
            if not is_uniform_column(x):
                right_distance = distance
                break
        if left_distance is None and right_distance is None:
            return ""
        if right_distance is None or (
            left_distance is not None and left_distance <= right_distance
        ):
            return "left"
        return "right"

    def _message_context_action(
        self,
        message: NativeMessage,
        option_names: Sequence[str],
    ) -> bool:
        chat = message._chat
        rect = message._rect
        if not chat or not rect or not option_names:
            return False
        with self._operation_lock:
            if message._snapshot is not None:
                try:
                    current = self._find_current_message_snapshot(message)
                except Exception:
                    current = None
                if not current or not current.rect:
                    logger.warning(
                        "Message is no longer visible for context action in %s.",
                        chat.who,
                    )
                    return False
                rect = current.rect
            target = current or message._snapshot
            if target and self._keyboard_context_action(
                target,
                chat.hwnd,
                option_names,
            ):
                return True
        logger.warning(
            "Message context option was not found for %s: %s",
            chat.who,
            ", ".join(option_names),
        )
        return False

    def _copy_message_link(self, message: NativeMessage) -> str:
        sequence_before = self._clipboard_sequence_number()
        copied = self._message_context_action(
            message,
            ("复制链接", "复制网址", "Copy Link"),
        )
        if not copied:
            return ""
        sequence_after = self._clipboard_sequence_number()
        if sequence_before and sequence_after == sequence_before:
            return ""
        clipboard_text = self._get_clipboard_text().strip()
        match = re.search(r"https?://[^\s<>]+", clipboard_text)
        return match.group(0).rstrip(".,;，。；") if match else ""

    def _capture_message(self, message: NativeMessage):
        chat = message._chat
        rect = message._rect
        if not chat or not rect:
            return NativeMessage._capture_rect(rect)
        with self._operation_lock:
            try:
                current = self._find_current_message_snapshot(message)
            except Exception:
                current = None
            if current and current.rect:
                rect = current.rect
            if not self._activate_window(chat.hwnd):
                logger.warning("Unable to activate %s before message capture.", chat.who)
                return None
            time.sleep(0.1)
            return NativeMessage._capture_rect(rect)

    def _download_message(self, message: NativeMessage):
        """Copy an image bubble at source quality, with screenshot fallback."""
        sequence_before = self._clipboard_sequence_number()
        copied = self._message_context_action(message, ("复制", "Copy"))
        if copied:
            try:
                from PIL import Image, ImageGrab

                time.sleep(0.2)
                sequence_after = self._clipboard_sequence_number()
                if sequence_before and sequence_after == sequence_before:
                    return message.capture()
                clipboard_value = ImageGrab.grabclipboard()
                output_dir = Path(tempfile.gettempdir()) / "wechatbot-native-captures"
                output_dir.mkdir(parents=True, exist_ok=True)
                if isinstance(clipboard_value, Image.Image):
                    output_path = output_dir / f"message-{uuid.uuid4().hex}.png"
                    clipboard_value.save(output_path, format="PNG")
                    return output_path
                if isinstance(clipboard_value, list):
                    for candidate in clipboard_value:
                        source = Path(candidate)
                        if not source.is_file():
                            continue
                        suffix = source.suffix.lower()
                        if suffix not in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}:
                            continue
                        output_path = output_dir / f"message-{uuid.uuid4().hex}{suffix}"
                        shutil.copy2(source, output_path)
                        return output_path
            except Exception as exc:
                logger.debug("Unable to read copied image from the clipboard: %s", exc)
        return message.capture()

    @staticmethod
    def _extract_voice_transcript(
        content: str,
        child_texts: Sequence[str],
    ) -> str:
        ignored = {
            str(content or "").strip(),
            "语音",
            "语音消息",
            "转文字",
            "转换为文字",
            "Voice",
        }
        candidates = []
        for value in child_texts:
            text = str(value or "").strip()
            if not text or text in ignored:
                continue
            if re.fullmatch(r"\d{1,3}[\"'秒sS]*", text):
                continue
            if text.startswith("[") and text.endswith("]"):
                continue
            candidates.append(text)
        if not candidates:
            return ""
        return max(candidates, key=len)

    def _find_current_message_snapshot(
        self,
        message: NativeMessage,
    ) -> Optional[ControlSnapshot]:
        chat = message._chat
        original = message._snapshot
        if not chat or not original:
            return None
        snapshots = self._read_message_snapshots(chat)
        for snap in snapshots:
            if snap.key == original.key:
                return snap
        if original.rect:
            for snap in reversed(snapshots):
                if not snap.rect:
                    continue
                if (
                    abs(snap.rect.top - original.rect.top) <= 12
                    and abs(snap.rect.bottom - original.rect.bottom) <= 40
                ):
                    return snap
        return None

    def _voice_to_text(self, message: NativeMessage) -> str:
        transcript = self._extract_voice_transcript(
            message.content,
            message._child_texts,
        )
        if transcript:
            return transcript
        converted = self._message_context_action(
            message,
            ("转文字", "转换为文字", "Convert to Text"),
        )
        if converted:
            deadline = time.time() + 6.0
            while time.time() < deadline:
                try:
                    snap = self._find_current_message_snapshot(message)
                    if snap:
                        child_texts = self._child_names(snap.element)
                        transcript = self._extract_voice_transcript(
                            snap.name,
                            child_texts,
                        )
                        if transcript:
                            return transcript
                except Exception:
                    pass
                time.sleep(0.25)
        return message.content or "[语音消息，未能转成文字]"

    @staticmethod
    def _extract_message_timestamp(values: Sequence[str]) -> str:
        patterns = (
            r"\d{1,2}:\d{2}",
            r"(?:今天|昨天|前天)\s*\d{1,2}:\d{2}",
            r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?\s+\d{1,2}:\d{2}",
            r"\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}",
        )
        for value in values:
            text = str(value or "").strip()
            if any(re.fullmatch(pattern, text) for pattern in patterns):
                return text
        return ""

    def _read_merged_detail_rows(self, detail_hwnd: int, fallback_who: str) -> list:
        detail_chat = NativeChat(
            self,
            fallback_who,
            int(detail_hwnd),
            callback=None,
            # A merged record can contain several senders even when it was
            # forwarded from a private conversation.
            chat_type="group",
            window_mode="independent",
        )
        snapshots = self._read_message_snapshots(detail_chat)
        rows = []
        for snap in snapshots:
            message = self._build_message(detail_chat, snap)
            content = message.content
            if message.type in {"image", "emotion"}:
                downloaded = message.download()
                if downloaded:
                    content = downloaded
            elif message.type == "voice":
                content = message.to_text()
            elif message.type == "link":
                url = message.get_url()
                if url and url not in str(content):
                    content = f"{content} {url}".strip()
            elif message.type == "quote" and message.quote_content:
                content = f"[引用<{message.quote_content}>消息]: {content}"
            timestamp = self._extract_message_timestamp(message._child_texts)
            rows.append([message.sender or fallback_who, content, timestamp])
        return rows

    def _read_merged_message(self, message: NativeMessage) -> list:
        chat = message._chat
        if not chat or not message._rect:
            return []
        preview = [
            text
            for text in message._child_texts
            if text and text != message.content
        ]
        with self._operation_lock:
            try:
                current = self._find_current_message_snapshot(message)
            except Exception:
                current = None
            target = current or message._snapshot
            before = set(self._top_level_window_handles())
            if (
                target is None
                or target.rect is None
                or not self._activate_window(chat.hwnd)
                or not self._send_background_click(
                    chat.hwnd,
                    target.rect,
                    double=True,
                )
            ):
                return [[chat.who, text, ""] for text in preview]
            deadline = time.time() + 4.0
            detail_hwnd = None
            while time.time() < deadline and detail_hwnd is None:
                for hwnd in self._top_level_window_handles():
                    if hwnd in before or hwnd == chat.hwnd:
                        continue
                    rect = self._window_rect(hwnd)
                    if rect and rect.width >= 320 and rect.height >= 260:
                        detail_hwnd = hwnd
                        break
                time.sleep(0.15)
            if detail_hwnd:
                try:
                    try:
                        rows = self._read_merged_detail_rows(detail_hwnd, chat.who)
                        if rows:
                            return rows
                    except Exception as exc:
                        logger.debug(
                            "Unable to parse structured merged-message rows: %s",
                            exc,
                        )
                    try:
                        root = self._uia.element_from_handle(detail_hwnd)
                        values = []
                        for element in self._uia.find_all(root, limit=2400):
                            name = str(
                                self._uia.property(
                                    element,
                                    UIA_NAME_PROPERTY_ID,
                                    "",
                                )
                                or ""
                            ).strip()
                            if name and name not in values:
                                values.append(name)
                        ignored = {
                            message.content,
                            "聊天记录",
                            "Chat History",
                            "关闭",
                            "Close",
                        }
                        values = [value for value in values if value not in ignored]
                        if values:
                            return [[chat.who, value, ""] for value in values]
                    except Exception as exc:
                        logger.warning("Unable to parse merged message detail: %s", exc)
                finally:
                    try:
                        self._win32.gui.PostMessage(
                            detail_hwnd,
                            self._win32.con.WM_CLOSE,
                            0,
                            0,
                        )
                    except Exception:
                        pass
        return [[chat.who, text, ""] for text in preview]

    @staticmethod
    def _infer_sender(chat: NativeChat, content: str, child_names: Sequence[str]) -> str:
        if chat.chat_type != "group":
            return chat.who
        inline = re.match(r"^([^\n:：]{1,40})[：:]\s*.+$", content)
        if inline:
            return inline.group(1).strip()
        ignored = {
            content,
            "头像",
            "Avatar",
            "已读",
            "未读",
            "Read",
            "Unread",
        }
        for name in child_names:
            value = name.strip()
            if not value or value in ignored or len(value) > 40:
                continue
            if NativeWeChat._extract_message_timestamp((value,)):
                continue
            if value in content and len(value) > 12:
                continue
            if value:
                return value
        # WeChat 4.x often does not expose a group sender in the UIA tree.
        return chat.who

    @staticmethod
    def _parse_quote_message(content: str) -> Tuple[str, str]:
        text = str(content or "")
        patterns = (
            r"^(?P<reply>.*?)\n\s*引用\s+.+?\s+的消息\s*[:：]\s*(?P<quote>.*)$",
            r"^(?P<reply>.*?)\n\s*Quote\s+from\s+.+?\s*[:：]\s*(?P<quote>.*)$",
        )
        for pattern in patterns:
            match = re.match(pattern, text, re.DOTALL | re.IGNORECASE)
            if match:
                return match.group("reply").strip(), match.group("quote").strip()
        return text.strip(), ""

    @staticmethod
    def _classify_message(
        content: str, class_name: str, child_names: Sequence[str]
    ) -> Tuple[str, str]:
        combined = " ".join((class_name, content) + tuple(child_names)).lower()
        if "[语音]" in content or "语音消息" in combined or "voice" in combined:
            return "voice", ""
        if "聊天记录" in combined or "合并转发" in combined:
            return "merge", ""
        _reply, parsed_quote = NativeWeChat._parse_quote_message(content)
        if parsed_quote or "引用" in combined or "quote" in combined:
            quote_candidates = [
                name.strip()
                for name in child_names
                if name.strip()
                and name.strip() != content
                and name.strip().casefold() not in {"引用", "quote", "回复", "reply"}
            ]
            quote = parsed_quote or (
                max(quote_candidates, key=len) if quote_candidates else ""
            )
            return "quote", quote
        if re.search(r"https?://", combined) or "链接" in combined or "link" in combined:
            return "link", ""
        if "[图片]" in content or "图片" == content or "image" in combined or "photo" in combined:
            return "image", ""
        if "表情" in combined or "emoji" in combined or "sticker" in combined:
            return "emotion", ""
        if "文件" in combined or "file" in combined:
            return "file", ""
        if "视频" in combined or "video" in combined:
            return "file", ""
        return "text", ""

    def _detect_chat_type(self, hwnd: int) -> str:
        try:
            root = self._uia.element_from_handle(hwnd)
            names = []
            markers = []
            for element in self._uia.find_all(root, limit=700):
                name = str(self._uia.property(element, UIA_NAME_PROPERTY_ID, "") or "")
                if name:
                    names.append(name)
                class_name = str(
                    self._uia.property(element, UIA_CLASS_NAME_PROPERTY_ID, "") or ""
                )
                automation_id = str(
                    self._uia.property(element, UIA_AUTOMATION_ID_PROPERTY_ID, "") or ""
                )
                if automation_id.endswith("current_chat_count_label"):
                    return "group"
                markers.append(f"{class_name} {automation_id}".casefold())
            combined = " ".join(names)
            if any(
                marker in combined
                for marker in (
                    "群公告",
                    "群聊名称",
                    "群成员",
                    "群聊信息",
                    "查看全部群成员",
                    "Group Notice",
                    "Group Members",
                )
            ) or any(
                token in marker
                for marker in markers
                for token in ("group_info", "group_member", "chatroom")
            ):
                return "group"
        except Exception:
            pass
        return "friend"

    def GetAllSubWindow(self) -> list:
        with self._listen_lock:
            return list(self.listen.values())

    def VoiceCall(self, who: str) -> bool:
        target = str(who or "").strip()
        if not target:
            return False
        with self._operation_lock:
            chat = self.listen.get(target)
            hwnd = chat.hwnd if chat and self._win32.gui.IsWindow(chat.hwnd) else None
            if not hwnd or (chat and chat.window_mode == "main"):
                self._open_chat_in_main(target, force=True)
                hwnd = self.hwnd
            if not self._activate_window(hwnd):
                return False
            call_names = (
                "语音通话",
                "语音聊天",
                "发起语音通话",
                "Voice Call",
            )
            control = self._find_named_control(hwnd, call_names)
            if control and self._activate_control(control):
                return True

            more = self._find_named_control(hwnd, ("更多", "More"))
            if more and self._activate_control(more):
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    control = self._find_control_across_windows(
                        call_names,
                        preferred=(hwnd,),
                    )
                    if control and self._activate_control(control):
                        return True
                    time.sleep(0.12)
            self._dismiss_popup()
        logger.warning("Voice-call control was not found for %s.", target)
        return False

    def StopListening(self) -> None:
        self._stop_event.set()
        thread = getattr(self, "_poll_thread", None)
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        if thread and not thread.is_alive():
            self._poll_thread = None

    def KeepRunning(self) -> None:
        self._ensure_poll_thread()
        while not self._stop_event.wait(0.5):
            thread = getattr(self, "_poll_thread", None)
            if not thread or not thread.is_alive():
                logger.error("Native listener thread stopped unexpectedly; restarting it.")
                self._ensure_poll_thread()

    def close(self) -> None:
        self.StopListening()

    def diagnostic_snapshot(self, limit: int = 500) -> dict:
        root = self._uia.element_from_handle(self.hwnd)
        controls = [self._uia.snapshot(element) for element in self._uia.find_all(root, limit=limit)]
        return {
            "driver": self.driver_name,
            "hwnd": self.hwnd,
            "nickname": self.nickname,
            "desktop": self._current_desktop_name(),
            "window_title": self._win32.gui.GetWindowText(self.hwnd),
            "window_class": self._win32.gui.GetClassName(self.hwnd),
            "control_count": len(controls),
            "controls": controls,
        }


__all__ = [
    "ControlSnapshot",
    "NativeChat",
    "NativeControlError",
    "NativeMessage",
    "NativeWeChat",
    "OutgoingMessageLedger",
    "Rect",
]
