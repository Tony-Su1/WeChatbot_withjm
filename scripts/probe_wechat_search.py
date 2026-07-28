#!/usr/bin/env python3
"""Capture WeChat's search suggestions without opening or sending anything."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_control.native import NativeControlError, NativeWeChat


def _snapshot_dict(snapshot, query: str) -> dict:
    rect = snapshot.rect
    return {
        "name": snapshot.name,
        "class_name": snapshot.class_name,
        "automation_id": snapshot.automation_id,
        "control_type": snapshot.control_type,
        "runtime_id": list(snapshot.runtime_id),
        "rect": [rect.left, rect.top, rect.right, rect.bottom] if rect else None,
        "match_score": NativeWeChat._search_result_score(snapshot.name, query),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect WeChat 4.x search ranking before Enter is pressed."
    )
    parser.add_argument("query", help="Exact contact or group name to type.")
    parser.add_argument(
        "--output",
        default="data/diagnostics/wechat_search_probe.json",
        help="JSON report path.",
    )
    parser.add_argument("--wait", type=float, default=1.5)
    parser.add_argument(
        "--verify-open",
        action="store_true",
        help="After capture, force the main window to open the verified chat result.",
    )
    args = parser.parse_args()

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    controller = NativeWeChat()
    hwnd = controller._ensure_main_window()
    if not controller._activate_window(hwnd):
        raise NativeControlError("Unable to activate WeChat.")

    controller._set_clipboard_text(args.query)
    controller._ctrl_letter("F")
    time.sleep(0.25)
    controller._ctrl_letter("A")
    controller._ctrl_letter("V")
    time.sleep(max(0.3, args.wait))

    snapshots = controller._search_popover_snapshots()
    report = {
        "query": args.query,
        "main_hwnd": hwnd,
        "current_chat": controller._current_chat_name(hwnd),
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "snapshots": [_snapshot_dict(snapshot, args.query) for snapshot in snapshots],
    }
    controller._dismiss_popup()
    if args.verify_open:
        try:
            controller._open_chat_in_main(args.query, force=True)
            report["verified_open_chat"] = controller._current_chat_name(hwnd)
        except Exception as exc:
            report["verify_open_error"] = f"{type(exc).__name__}: {exc}"
            output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            raise
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Captured {len(snapshots)} search controls: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
