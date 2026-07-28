#!/usr/bin/env python3
"""Submit one notification to a local WeChatbot Lite instance."""

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, help="WeChat chat name")
    parser.add_argument("--message", required=True, help="Message to send")
    parser.add_argument("--id", dest="notification_id", help="Stable idempotency key")
    parser.add_argument("--send-at", help="Local time or ISO 8601 timestamp")
    parser.add_argument("--metadata", default="{}", help="JSON object")
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:5000/api/notifications",
        help="Notification endpoint",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("WECHATBOT_NOTIFICATION_TOKEN", ""),
        help="API token; defaults to WECHATBOT_NOTIFICATION_TOKEN",
    )
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not args.token:
        parser.error("set --token or WECHATBOT_NOTIFICATION_TOKEN")
    try:
        metadata = json.loads(args.metadata)
    except json.JSONDecodeError as exc:
        parser.error("--metadata must be a JSON object: {}".format(exc))
    if not isinstance(metadata, dict):
        parser.error("--metadata must be a JSON object")

    payload = {
        "target": args.target,
        "message": args.message,
        "metadata": metadata,
    }
    if args.notification_id:
        payload["id"] = args.notification_id
    if args.send_at:
        payload["send_at"] = args.send_at

    request = Request(
        args.url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer {}".format(args.token),
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print("HTTP {}: {}".format(exc.code, body), file=sys.stderr)
        return 1
    except URLError as exc:
        print("Request failed: {}".format(exc), file=sys.stderr)
        return 1

    print(json.dumps(json.loads(body), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
