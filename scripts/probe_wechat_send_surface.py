#!/usr/bin/env python3
"""Inspect a WeChat chat input/send surface without typing or sending."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_control.native import NativeWeChat


def _serialize(snapshot) -> dict:
    rect = snapshot.rect
    return {
        "name": snapshot.name,
        "class_name": snapshot.class_name,
        "automation_id": snapshot.automation_id,
        "control_type": snapshot.control_type,
        "runtime_id": list(snapshot.runtime_id),
        "rect": [rect.left, rect.top, rect.right, rect.bottom] if rect else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contact", help="Exact contact or group name.")
    parser.add_argument(
        "--output",
        default="data/diagnostics/wechat_send_surface.json",
    )
    args = parser.parse_args()

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    controller = NativeWeChat()
    chat = controller.AddListenChat(args.contact, lambda *_args: None)
    hwnd = chat.hwnd
    root = controller._uia.element_from_handle(hwnd)
    root_rect = controller._window_rect(hwnd)
    snapshots = [
        controller._uia.snapshot(element)
        for element in controller._uia.find_all(root, limit=1600)
    ]
    chat_input = controller._find_chat_input(hwnd)
    input_value = (
        controller._uia.property(chat_input.element, 30045, None)
        if chat_input and chat_input.element is not None
        else None
    )
    named_send = controller._find_named_control(
        hwnd,
        ("发送", "发送(S)", "发送（S）", "Send", "Send(S)"),
        limit=1600,
        exact_only=True,
    )
    lower_boundary = (
        root_rect.top + int(root_rect.height * 0.55) if root_rect else 0
    )
    bottom_controls = [
        snapshot
        for snapshot in snapshots
        if snapshot.rect
        and snapshot.rect.top >= lower_boundary
        and (
            snapshot.name
            or snapshot.automation_id
            or snapshot.control_type in {50000, 50004, 50020, 50030}
        )
    ]
    report = {
        "contact": args.contact,
        "hwnd": hwnd,
        "window_mode": chat.window_mode,
        "window_rect": (
            [root_rect.left, root_rect.top, root_rect.right, root_rect.bottom]
            if root_rect
            else None
        ),
        "chat_input": _serialize(chat_input) if chat_input else None,
        "chat_input_value_supported": input_value is not None,
        "chat_input_value_empty": str(input_value or "") == "",
        "chat_input_value_length": len(str(input_value or "")),
        "named_send": _serialize(named_send) if named_send else None,
        "bottom_controls": [_serialize(snapshot) for snapshot in bottom_controls],
    }
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    controller.StopListening()
    print(f"Captured send surface without typing: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
