# -*- coding: utf-8 -*-
"""Persistent localhost notification queue for WeChatbot Lite."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Optional


TERMINAL_STATUSES = {"sent", "failed", "cancelled"}


class NotificationValidationError(ValueError):
    pass


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def now_text(value: Optional[datetime] = None) -> str:
    return (value or datetime.now()).replace(microsecond=0).isoformat(sep=" ")


def normalize_datetime(value, *, default_now: bool = False) -> Optional[str]:
    if value in (None, ""):
        return now_text() if default_now else None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
    if parsed is not None:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return now_text(parsed)
    raise NotificationValidationError("send_at must use YYYY-MM-DD HH:MM[:SS]")


def _connect(db_path: str) -> sqlite3.Connection:
    absolute_path = os.path.abspath(str(db_path))
    parent = os.path.dirname(absolute_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(
        absolute_path,
        timeout=15,
        factory=_ClosingConnection,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db(db_path: str) -> None:
    with _connect(db_path) as conn:
        conn.executescript(
            """
CREATE TABLE IF NOT EXISTS local_notifications (
    id TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    message TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_attempt_at TEXT,
    last_error TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_local_notifications_due
    ON local_notifications(status, scheduled_at, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_local_notifications_created
    ON local_notifications(created_at DESC);
"""
        )


def _row(value) -> Optional[dict]:
    if value is None:
        return None
    result = dict(value)
    try:
        result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
    except (TypeError, ValueError):
        result["metadata"] = {}
        result.pop("metadata_json", None)
    return result


def enqueue_notification(
    db_path: str,
    *,
    target: str,
    message: str,
    notification_id: Optional[str] = None,
    send_at=None,
    max_attempts: int = 3,
    metadata: Optional[dict] = None,
) -> tuple[dict, bool]:
    target = str(target or "").strip()
    message = str(message or "").strip()
    event_id = str(notification_id or uuid.uuid4().hex).strip()
    if not target or len(target) > 128:
        raise NotificationValidationError("target is required and must be at most 128 characters")
    if not message or len(message) > 4000:
        raise NotificationValidationError("message is required and must be at most 4000 characters")
    if not event_id or len(event_id) > 128:
        raise NotificationValidationError("id must be at most 128 characters")
    try:
        max_attempts = max(1, min(10, int(max_attempts)))
    except (TypeError, ValueError) as exc:
        raise NotificationValidationError("max_attempts must be an integer") from exc
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise NotificationValidationError("metadata must be an object")

    init_db(db_path)
    created_at = now_text()
    scheduled_at = normalize_datetime(send_at, default_now=True)
    metadata_json = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM local_notifications WHERE id = ?", (event_id,)
        ).fetchone()
        if existing is not None:
            conn.commit()
            return _row(existing), False
        conn.execute(
            """
            INSERT INTO local_notifications (
                id, target, message, scheduled_at, status, attempt_count,
                max_attempts, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
            """,
            (
                event_id,
                target,
                message,
                scheduled_at,
                max_attempts,
                metadata_json,
                created_at,
                created_at,
            ),
        )
        conn.commit()
    return get_notification(db_path, event_id), True


def get_notification(db_path: str, notification_id: str) -> Optional[dict]:
    init_db(db_path)
    with _connect(db_path) as conn:
        return _row(
            conn.execute(
                "SELECT * FROM local_notifications WHERE id = ?",
                (str(notification_id),),
            ).fetchone()
        )


def list_notifications(db_path: str, *, status: Optional[str] = None, limit: int = 50) -> list[dict]:
    init_db(db_path)
    limit = max(1, min(200, int(limit)))
    sql = "SELECT * FROM local_notifications"
    params = []
    if status:
        sql += " WHERE status = ?"
        params.append(str(status))
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    with _connect(db_path) as conn:
        return [_row(item) for item in conn.execute(sql, params).fetchall()]


def recover_stale_claims(db_path: str, *, stale_seconds: int = 300) -> int:
    init_db(db_path)
    cutoff = now_text(datetime.now() - timedelta(seconds=max(30, int(stale_seconds))))
    updated_at = now_text()
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE local_notifications
            SET status = 'queued', claimed_at = NULL, next_attempt_at = ?,
                last_error = COALESCE(last_error, 'worker interrupted'), updated_at = ?
            WHERE status = 'sending' AND claimed_at < ?
            """,
            (updated_at, updated_at, cutoff),
        )
        return int(cursor.rowcount or 0)


def claim_due_notification(db_path: str) -> Optional[dict]:
    init_db(db_path)
    current = now_text()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        candidate = conn.execute(
            """
            SELECT id FROM local_notifications
            WHERE status = 'queued'
              AND scheduled_at <= ?
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
            ORDER BY scheduled_at, created_at
            LIMIT 1
            """,
            (current, current),
        ).fetchone()
        if candidate is None:
            conn.commit()
            return None
        event_id = candidate["id"]
        conn.execute(
            """
            UPDATE local_notifications
            SET status = 'sending', attempt_count = attempt_count + 1,
                claimed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (current, current, event_id),
        )
        claimed = conn.execute(
            "SELECT * FROM local_notifications WHERE id = ?", (event_id,)
        ).fetchone()
        conn.commit()
        return _row(claimed)


def mark_sent(db_path: str, notification_id: str) -> Optional[dict]:
    current = now_text()
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE local_notifications
            SET status = 'sent', sent_at = ?, updated_at = ?, last_error = NULL,
                claimed_at = NULL, next_attempt_at = NULL
            WHERE id = ?
            """,
            (current, current, str(notification_id)),
        )
    return get_notification(db_path, notification_id)


def mark_failed(
    db_path: str,
    notification_id: str,
    error,
    *,
    retry_base_seconds: int = 5,
) -> Optional[dict]:
    item = get_notification(db_path, notification_id)
    if item is None:
        return None
    attempts = int(item.get("attempt_count") or 0)
    max_attempts = int(item.get("max_attempts") or 1)
    current = datetime.now()
    if attempts >= max_attempts:
        status = "failed"
        next_attempt_at = None
    else:
        status = "queued"
        delay = min(300, max(1, int(retry_base_seconds)) * (2 ** max(0, attempts - 1)))
        next_attempt_at = now_text(current + timedelta(seconds=delay))
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE local_notifications
            SET status = ?, next_attempt_at = ?, last_error = ?,
                claimed_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (status, next_attempt_at, str(error or "send failed")[:1000], now_text(current), str(notification_id)),
        )
    return get_notification(db_path, notification_id)


def cancel_notification(db_path: str, notification_id: str) -> Optional[dict]:
    current = now_text()
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE local_notifications
            SET status = 'cancelled', updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (current, str(notification_id)),
        )
    return get_notification(db_path, notification_id)


def queue_stats(db_path: str) -> dict:
    init_db(db_path)
    result = {"queued": 0, "sending": 0, "sent": 0, "failed": 0, "cancelled": 0}
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS amount FROM local_notifications GROUP BY status"
        ).fetchall()
    for item in rows:
        result[str(item["status"])] = int(item["amount"])
    return result
