import os
import tempfile
import unittest
from datetime import datetime, timedelta

import notification_gateway as gateway


class NotificationGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "notifications.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_enqueue_is_idempotent(self):
        first, created = gateway.enqueue_notification(
            self.db_path,
            notification_id="event-1",
            target="File Transfer",
            message="price condition met",
            metadata={"source": "test"},
        )
        second, created_again = gateway.enqueue_notification(
            self.db_path,
            notification_id="event-1",
            target="Different Target",
            message="must not replace the original",
        )

        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual("File Transfer", second["target"])
        self.assertEqual({"source": "test"}, second["metadata"])

    def test_scheduled_notification_is_claimed_only_when_due(self):
        future = datetime.now() + timedelta(hours=1)
        gateway.enqueue_notification(
            self.db_path,
            notification_id="future",
            target="File Transfer",
            message="later",
            send_at=future,
        )
        self.assertIsNone(gateway.claim_due_notification(self.db_path))

        gateway.enqueue_notification(
            self.db_path,
            notification_id="now",
            target="File Transfer",
            message="now",
        )
        claimed = gateway.claim_due_notification(self.db_path)
        self.assertEqual("now", claimed["id"])
        self.assertEqual("sending", claimed["status"])
        self.assertEqual(1, claimed["attempt_count"])

    def test_timezone_timestamp_is_normalized_to_local_time(self):
        actual = gateway.normalize_datetime("2026-07-28T22:30:00+08:00")
        expected = (
            datetime.fromisoformat("2026-07-28T22:30:00+08:00")
            .astimezone()
            .replace(tzinfo=None, microsecond=0)
            .isoformat(sep=" ")
        )
        self.assertEqual(expected, actual)

    def test_retry_then_terminal_failure(self):
        gateway.enqueue_notification(
            self.db_path,
            notification_id="retry",
            target="File Transfer",
            message="retry me",
            max_attempts=2,
        )
        first = gateway.claim_due_notification(self.db_path)
        self.assertEqual(1, first["attempt_count"])
        queued = gateway.mark_failed(
            self.db_path, "retry", "temporary", retry_base_seconds=1
        )
        self.assertEqual("queued", queued["status"])

        with gateway._connect(self.db_path) as conn:
            conn.execute(
                "UPDATE local_notifications SET next_attempt_at = ? WHERE id = ?",
                (gateway.now_text(datetime.now() - timedelta(seconds=1)), "retry"),
            )
        second = gateway.claim_due_notification(self.db_path)
        self.assertEqual(2, second["attempt_count"])
        failed = gateway.mark_failed(self.db_path, "retry", "permanent")
        self.assertEqual("failed", failed["status"])
        self.assertIsNone(failed["next_attempt_at"])

    def test_mark_sent_and_cancel(self):
        gateway.enqueue_notification(
            self.db_path,
            notification_id="sent",
            target="File Transfer",
            message="done",
        )
        gateway.claim_due_notification(self.db_path)
        sent = gateway.mark_sent(self.db_path, "sent")
        self.assertEqual("sent", sent["status"])
        self.assertIsNone(sent["claimed_at"])

        gateway.enqueue_notification(
            self.db_path,
            notification_id="cancel",
            target="File Transfer",
            message="cancel",
            send_at=datetime.now() + timedelta(hours=1),
        )
        cancelled = gateway.cancel_notification(self.db_path, "cancel")
        self.assertEqual("cancelled", cancelled["status"])


if __name__ == "__main__":
    unittest.main()
