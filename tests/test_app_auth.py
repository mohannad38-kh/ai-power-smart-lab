import os
import unittest
from unittest.mock import patch

os.environ["ADMIN_USERNAME"] = "test-admin"
os.environ["ADMIN_PASSWORD"] = "test-password"
os.environ["APP_ENV"] = "development"
os.environ["SECRET_KEY"] = "test-only-secret"

import app as application


class ApplicationAuthTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()

    def login(self):
        csrf_token = self.client.get("/api/session").get_json()["csrf_token"]
        response = self.client.post(
            "/api/login",
            json={"username": "test-admin", "password": "test-password"},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(response.status_code, 200)
        csrf_token = self.client.get("/api/session").get_json()["csrf_token"]
        return {"X-CSRF-Token": csrf_token}

    def test_login_requires_csrf_token(self):
        response = self.client.post(
            "/api/login",
            json={"username": "test-admin", "password": "test-password"},
        )
        self.assertEqual(response.status_code, 403)

    def test_public_users_cannot_change_schedule_or_decisions(self):
        self.assertEqual(self.client.post("/api/schedule/toggle", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/approve", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/reset", json={}).status_code, 401)

    def test_write_requests_require_csrf_token(self):
        self.login()
        with patch.object(application, "reset_run") as reset_run:
            response = self.client.post(
                "/api/reset",
                json={},
                headers={"X-CSRF-Token": "invalid"},
            )
        self.assertEqual(response.status_code, 403)
        reset_run.assert_not_called()

    def test_approval_uses_server_candidate_and_rejects_replay(self):
        headers = self.login()
        summary = {"kwh": 0, "jod": 0, "co2_kg": 0, "approved": 0, "rejected": 0}
        with (
            patch.object(application, "load_schedule", return_value=application.DEFAULT_SCHEDULE),
            patch.object(application, "load_run_summary", return_value=(summary, [])),
            patch.object(application, "generate_narrative", return_value="summary"),
        ):
            evaluated = self.client.post(
                "/api/evaluate",
                json={"day": "Sunday", "time": "08:15", "temp_c": 32},
            )
            self.assertEqual(evaluated.status_code, 200)
            candidate = evaluated.get_json()["pending_approvals"][0]

            with patch.object(application, "save_decision", return_value=True) as save_decision:
                response = self.client.post(
                    "/api/approve",
                    json={
                        "decision": "APPROVE",
                        "item_id": candidate["id"],
                        "day": "Sunday",
                        "time": "08:15",
                        "temp_c": 32,
                        "item": {"impact": {"saved_kwh": 999999}},
                    },
                    headers=headers,
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(save_decision.call_args.kwargs["impact"], candidate["impact"])

            with patch.object(application, "save_decision", return_value=False):
                replay = self.client.post(
                    "/api/approve",
                    json={
                        "decision": "APPROVE",
                        "item_id": candidate["id"],
                        "day": "Sunday",
                        "time": "08:15",
                        "temp_c": 32,
                    },
                    headers=headers,
                )
            self.assertEqual(replay.status_code, 409)


if __name__ == "__main__":
    unittest.main()
