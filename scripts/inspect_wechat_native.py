#!/usr/bin/env python
"""Inspect and smoke-test the repository-owned WeChat controller."""

from __future__ import annotations

import argparse
import json
import platform
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from wechat_control.native import NativeControlError, NativeWeChat


REPORT_SCHEMA_VERSION = 1
DEFAULT_REPORT = "native_wechat_test_report.json"
DEFAULT_LOG = "native_wechat_test.log"
DEFAULT_DUMP = "native_wechat_uia_dump.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _output_path(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path.resolve()


def _snapshot_to_dict(snapshot) -> dict:
    rect = snapshot.rect
    return {
        "name": snapshot.name,
        "class_name": snapshot.class_name,
        "automation_id": snapshot.automation_id,
        "control_type": snapshot.control_type,
        "runtime_id": list(snapshot.runtime_id),
        "rect": (
            [rect.left, rect.top, rect.right, rect.bottom]
            if rect
            else None
        ),
    }


class DiagnosticReporter:
    """Persist each smoke-test stage so a failed desktop run remains inspectable."""

    def __init__(self, report_path: Path, log_path: Path, arguments: dict) -> None:
        self.report_path = report_path
        self.log_path = log_path
        self._write_lock = threading.RLock()
        self.started_at = _now_iso()
        self.data: dict[str, Any] = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "status": "running",
            "stage": "startup",
            "started_at": self.started_at,
            "finished_at": None,
            "exit_code": None,
            "arguments": arguments,
            "environment": {
                "python": platform.python_version(),
                "python_executable": sys.executable,
                "platform": platform.platform(),
                "current_desktop": None,
                "wechat_process_ids": [],
            },
            "controller": {},
            "verification": {
                "control_ready": False,
                "contact_opened": False,
                "inbound_verified": False,
                "outbound_requested": arguments["send_text_requested"],
                "outbound_verified": False,
                "complete": False,
            },
            "received_messages": [],
            "errors": [],
            "artifacts": {
                "report": str(report_path),
                "log": str(log_path),
                "uia_dump": None,
            },
        }
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text("", encoding="utf-8")
        self.checkpoint("startup")

    def log(self, message: str, *, error: bool = False) -> None:
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        level = "ERROR" if error else "INFO"
        line = f"[{timestamp}] [{level}] {message}"
        print(line, file=sys.stderr if error else sys.stdout, flush=True)
        with self._write_lock:
            with self.log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")

    def checkpoint(self, stage: str, **updates: Any) -> None:
        self.data["stage"] = stage
        self.data.update(updates)
        self._write_report()

    def add_error(self, stage: str, exc: BaseException) -> None:
        self.data["errors"].append(
            {
                "stage": stage,
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                ),
            }
        )
        self._write_report()

    def finish(self, status: str, exit_code: int) -> None:
        verification = self.data["verification"]
        verification["complete"] = bool(
            verification["control_ready"]
            and verification["contact_opened"]
            and verification["inbound_verified"]
            and verification["outbound_verified"]
        )
        self.data.update(
            {
                "status": status,
                "stage": "finished",
                "finished_at": _now_iso(),
                "exit_code": exit_code,
            }
        )
        self._write_report()

    def _write_report(self) -> None:
        with self._write_lock:
            temporary = self.report_path.with_suffix(self.report_path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(self.report_path)


def _safe_environment_snapshot() -> dict:
    try:
        process_ids = sorted(NativeWeChat._wechat_process_ids())
    except Exception:
        process_ids = []
    try:
        desktop = NativeWeChat._current_desktop_name() or "unknown"
    except Exception:
        desktop = "unknown"
    return {
        "current_desktop": desktop,
        "wechat_process_ids": process_ids,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect WeChat 4.x through the repository-owned controller."
    )
    parser.add_argument("--contact", help="Open and listen to this exact contact/group name.")
    parser.add_argument(
        "--self-nickname",
        default="",
        help="Logged-in WeChat nickname when automatic detection is unavailable.",
    )
    parser.add_argument(
        "--send-text",
        default="",
        help="Explicit smoke-test text to send to --contact.",
    )
    parser.add_argument(
        "--watch",
        type=float,
        default=0,
        help="Seconds to print incoming message events after opening --contact.",
    )
    parser.add_argument(
        "--include-message-content",
        action="store_true",
        help="Store received message text in the local report (off by default).",
    )
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="Fail unless contact open, inbound receive, and outbound send are all verified.",
    )
    parser.add_argument(
        "--require-inbound",
        action="store_true",
        help="Fail unless a non-self friend/tickle message is received.",
    )
    parser.add_argument(
        "--stop-after-inbound",
        action="store_true",
        help="End the watch period as soon as a verified inbound message arrives.",
    )
    parser.add_argument(
        "--dump",
        default=DEFAULT_DUMP,
        help="Path for the UIA control snapshot JSON.",
    )
    parser.add_argument(
        "--report",
        default=DEFAULT_REPORT,
        help="Path for the persistent structured test report.",
    )
    parser.add_argument(
        "--log",
        default=DEFAULT_LOG,
        help="Path for the persistent text log.",
    )
    parser.add_argument("--limit", type=int, default=1200)
    return parser


def _status_for_success(reporter: DiagnosticReporter, has_contact: bool) -> str:
    verification = reporter.data["verification"]
    if verification["complete"]:
        return "passed"
    if verification["inbound_verified"] and not verification["outbound_requested"]:
        return "inbound_passed"
    if not has_contact:
        return "inspection_only"
    return "partial"


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.watch < 0:
        raise SystemExit("--watch must be zero or greater")
    if args.send_text and not args.contact:
        raise SystemExit("--send-text requires --contact")
    if args.require_inbound and not args.contact:
        raise SystemExit("--require-inbound requires --contact")
    if args.stop_after_inbound and args.watch <= 0:
        raise SystemExit("--stop-after-inbound requires --watch greater than zero")

    report_path = _output_path(args.report)
    log_path = _output_path(args.log)
    dump_path = _output_path(args.dump)
    reporter = DiagnosticReporter(
        report_path,
        log_path,
        {
            "contact": args.contact or "",
            "self_nickname_supplied": bool(args.self_nickname),
            "send_text_requested": bool(args.send_text),
            "send_text_length": len(args.send_text),
            "watch_seconds": args.watch,
            "include_message_content": args.include_message_content,
            "require_complete": args.require_complete,
            "require_inbound": args.require_inbound,
            "stop_after_inbound": args.stop_after_inbound,
            "uia_limit": max(50, args.limit),
        },
    )
    reporter.log(f"Report: {report_path}")
    reporter.log(f"Log: {log_path}")

    environment = _safe_environment_snapshot()
    reporter.data["environment"].update(environment)
    reporter.checkpoint("controller_initialization")
    controller = None
    try:
        controller = NativeWeChat(self_nickname=args.self_nickname)
        reporter.data["verification"]["control_ready"] = True
        reporter.log("Repository-owned WeChat controller initialized.")

        reporter.checkpoint("uia_snapshot")
        diagnostic = controller.diagnostic_snapshot(limit=max(50, args.limit))
        payload = {
            key: value for key, value in diagnostic.items() if key != "controls"
        }
        payload["controls"] = [
            _snapshot_to_dict(snapshot) for snapshot in diagnostic["controls"]
        ]
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        dump_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        reporter.data["artifacts"]["uia_dump"] = str(dump_path)
        reporter.data["controller"] = {
            key: value for key, value in diagnostic.items() if key != "controls"
        }
        reporter.log(
            f"Driver={diagnostic['driver']} hwnd={diagnostic['hwnd']} "
            f"title={diagnostic['window_title']!r}"
        )
        reporter.log(
            f"Desktop={diagnostic['desktop']!r} nickname={diagnostic['nickname']!r} "
            f"UIA controls={diagnostic['control_count']}"
        )
        reporter.log(f"UIA dump: {dump_path}")
        reporter.checkpoint("uia_snapshot_complete")

        if not args.contact:
            reporter.log("No contact supplied; no chat was opened and no message was sent.")
            controller.StopListening()
            controller = None
            exit_code = 3 if (args.require_complete or args.require_inbound) else 0
            reporter.finish("inspection_only", exit_code)
            return exit_code

        inbound_event = threading.Event()

        def on_message(message, chat) -> None:
            is_inbound = bool(
                str(message.attr or "").casefold() in {"friend", "tickle"}
                and str(message.sender or "").casefold() != "self"
            )
            event = {
                "received_at": _now_iso(),
                "chat": chat.who,
                "type": message.type,
                "sender": message.sender,
                "attr": message.attr,
                "content_length": len(str(message.content or "")),
                "counts_as_inbound": is_inbound,
            }
            if args.include_message_content:
                event["content"] = message.content
            reporter.data["received_messages"].append(event)
            if is_inbound:
                reporter.data["verification"]["inbound_verified"] = True
                inbound_event.set()
            reporter.checkpoint("watching")
            reporter.log(
                f"Incoming chat={chat.who!r} type={message.type!r} "
                f"sender={message.sender!r} attr={message.attr!r} "
                f"length={event['content_length']} verified={is_inbound}"
            )

        reporter.checkpoint("opening_contact")
        chat = controller.AddListenChat(args.contact, on_message)
        reporter.data["verification"]["contact_opened"] = True
        reporter.data["controller"]["listen_chat"] = {
            "name": chat.who,
            "hwnd": chat.hwnd,
            "type": chat.chat_type,
            "window_mode": getattr(chat, "window_mode", "unknown"),
        }
        reporter.log(f"Listener opened for {chat.who!r}, hwnd={chat.hwnd}, type={chat.chat_type}.")
        reporter.checkpoint("contact_opened")

        if args.send_text:
            reporter.checkpoint("sending_text")
            send_result = controller.SendMsg(args.send_text, args.contact)
            if send_result is not True:
                raise NativeControlError(
                    "The controller did not confirm that the smoke-test text was sent."
                )
            reporter.data["verification"]["outbound_verified"] = True
            reporter.log(f"Smoke-test text sent ({len(args.send_text)} characters).")
            reporter.checkpoint("text_sent")

        if args.watch > 0:
            deadline = time.monotonic() + args.watch
            reporter.log(f"Watching for {args.watch:g} seconds...")
            reporter.checkpoint("watching")
            try:
                while time.monotonic() < deadline:
                    if args.stop_after_inbound and inbound_event.is_set():
                        reporter.log("Verified inbound message received; ending watch early.")
                        break
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
            except KeyboardInterrupt:
                reporter.log("Watch stopped by the user.")

        controller.StopListening()
        controller = None
        verification = reporter.data["verification"]
        verification["complete"] = bool(
            verification["control_ready"]
            and verification["contact_opened"]
            and verification["inbound_verified"]
            and verification["outbound_verified"]
        )
        status = _status_for_success(reporter, has_contact=True)
        complete_failed = args.require_complete and status != "passed"
        inbound_failed = (
            args.require_inbound
            and not reporter.data["verification"]["inbound_verified"]
        )
        exit_code = 3 if complete_failed or inbound_failed else 0
        reporter.finish(status, exit_code)
        reporter.log(
            f"Result={status}; inbound={verification['inbound_verified']}; "
            f"outbound={verification['outbound_verified']}."
        )
        if exit_code:
            if complete_failed:
                reporter.log(
                    "Complete verification was required but inbound and outbound checks did not both pass.",
                    error=True,
                )
            elif inbound_failed:
                reporter.log(
                    "Inbound verification was required but no external message arrived.",
                    error=True,
                )
        return exit_code
    except NativeControlError as exc:
        stage = reporter.data["stage"]
        reporter.add_error(stage, exc)
        reporter.log(str(exc), error=True)
        reporter.log(
            f"Current Windows desktop: {environment['current_desktop']}",
            error=True,
        )
        process_ids = environment["wechat_process_ids"]
        if process_ids:
            reporter.log(
                "Detected WeChat process IDs: "
                + ", ".join(str(pid) for pid in process_ids),
                error=True,
            )
        else:
            reporter.log("No WeChat or Weixin process was detected.", error=True)
        reporter.finish("failed", 2)
        return 2
    except Exception as exc:
        stage = reporter.data["stage"]
        reporter.add_error(stage, exc)
        reporter.log(f"Unexpected failure during {stage}: {exc}", error=True)
        reporter.finish("failed", 1)
        return 1
    finally:
        if controller is not None:
            try:
                controller.StopListening()
            except Exception as exc:
                reporter.add_error("stop_listening", exc)
                reporter.log(f"Failed to stop listener cleanly: {exc}", error=True)


if __name__ == "__main__":
    raise SystemExit(main())
