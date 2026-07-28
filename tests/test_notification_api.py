import os
import tempfile
import unittest
from unittest.mock import patch

import config_editor


class NotificationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "notifications.db")
        self.config = {
            "ENABLE_LOCAL_NOTIFICATION_GATEWAY": True,
            "LOCAL_NOTIFICATION_TOKEN": "test-token",
            "LOCAL_NOTIFICATION_DB_PATH": self.db_path,
            "LOCAL_NOTIFICATION_MAX_ATTEMPTS": 3,
        }
        self.parse_patch = patch.object(
            config_editor, "parse_config", return_value=self.config
        )
        self.parse_patch.start()
        config_editor.app.config.update(TESTING=True)
        self.client = config_editor.app.test_client()

    def tearDown(self):
        self.parse_patch.stop()
        self.temp_dir.cleanup()

    @property
    def headers(self):
        return {"Authorization": "Bearer test-token"}

    def test_write_requires_loopback_and_token(self):
        payload = {"target": "File Transfer", "message": "hello"}
        response = self.client.post("/api/notifications", json=payload)
        self.assertEqual(401, response.status_code)

        response = self.client.post(
            "/api/notifications",
            json=payload,
            headers=self.headers,
            environ_base={"REMOTE_ADDR": "192.0.2.10"},
        )
        self.assertEqual(403, response.status_code)

    def test_create_deduplicate_list_and_cancel(self):
        payload = {
            "id": "api-event",
            "target": "File Transfer",
            "message": "hello",
            "send_at": "2099-01-01T00:00:00+08:00",
        }
        first = self.client.post(
            "/api/notifications", json=payload, headers=self.headers
        )
        second = self.client.post(
            "/api/notifications", json=payload, headers=self.headers
        )
        self.assertEqual(201, first.status_code)
        self.assertTrue(first.get_json()["created"])
        self.assertEqual(200, second.status_code)
        self.assertFalse(second.get_json()["created"])

        listing = self.client.get("/api/notifications", headers=self.headers)
        self.assertEqual(200, listing.status_code)
        self.assertEqual(1, len(listing.get_json()["notifications"]))

        cancelled = self.client.delete(
            "/api/notifications/api-event", headers=self.headers
        )
        self.assertEqual(200, cancelled.status_code)
        self.assertEqual("cancelled", cancelled.get_json()["notification"]["status"])

    def test_invalid_payload_is_rejected(self):
        response = self.client.post(
            "/api/notifications", json={"message": "missing target"}, headers=self.headers
        )
        self.assertEqual(400, response.status_code)


if __name__ == "__main__":
    unittest.main()
