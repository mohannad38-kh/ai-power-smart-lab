import hashlib
import hmac
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import app as application
from src.device_control import build_run_now_plan, validate_command_schedule


JORDAN_TZ = ZoneInfo("Asia/Amman")


class DeviceControlApiTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()

    def login(self):
        csrf = self.client.get("/api/session").get_json()["csrf_token"]
        response = self.client.post(
            "/api/login",
            json={"username": "test-admin", "password": "test-password"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status_code, 200)
        return {
            "X-CSRF-Token": self.client.get("/api/session").get_json()["csrf_token"]
        }

    def test_device_dashboard_and_assistant_require_existing_admin_session(self):
        self.assertEqual(self.client.get("/api/admin/devices").status_code, 401)
        self.assertEqual(
            self.client.post("/api/admin/assistant", json={"question": "حالة C1"}).status_code,
            401,
        )

        self.login()
        response = self.client.post(
            "/api/admin/assistant",
            json={"question": "حالة C1"},
        )
        self.assertEqual(response.status_code, 403)

    def test_device_heartbeat_requires_bearer_token_and_known_lab(self):
        payload = {
            "device_id": "C1-PC01",
            "device_type": "windows",
            "lab_id": "C1",
            "status": {"active_session": False, "power_policy": "sleep"},
        }
        master_token = "a" * 40
        scoped_token = hmac.new(
            master_token.encode(),
            payload["device_id"].encode(),
            hashlib.sha256,
        ).hexdigest()
        with patch.dict(os.environ, {"DEVICE_AGENT_TOKEN": master_token}):
            unauthorized = self.client.post("/api/device/heartbeat", json=payload)
            self.assertEqual(unauthorized.status_code, 401)

            headers = {"Authorization": f"Bearer {scoped_token}"}
            other_device = {**payload, "device_id": "C1-PC02"}
            self.assertEqual(
                self.client.post(
                    "/api/device/heartbeat",
                    json=other_device,
                    headers=headers,
                ).status_code,
                401,
            )
            invalid_lab = {**payload, "lab_id": "unknown"}
            self.assertEqual(
                self.client.post(
                    "/api/device/heartbeat",
                    json=invalid_lab,
                    headers=headers,
                ).status_code,
                400,
            )
            with (
                patch.object(application, "get_registered_device", return_value=None),
                patch.object(application, "register_device") as register_device,
            ):
                response = self.client.post(
                    "/api/device/heartbeat",
                    json=payload,
                    headers=headers,
                )
            self.assertEqual(response.status_code, 200)
            register_device.assert_called_once()

    def test_scoped_device_token_polls_only_its_command_queue(self):
        device_id = "C1-PC01"
        master_token = "b" * 40
        scoped_token = hmac.new(
            master_token.encode(),
            device_id.encode(),
            hashlib.sha256,
        ).hexdigest()
        headers = {"Authorization": f"Bearer {scoped_token}"}
        with (
            patch.dict(os.environ, {"DEVICE_AGENT_TOKEN": master_token}),
            patch.object(
                application,
                "get_registered_device",
                return_value={"device_id": device_id, "device_type": "windows", "lab_id": "C1"},
            ),
            patch.object(application, "claim_due_device_commands", return_value=[]) as claim,
        ):
            response = self.client.get(
                "/api/device/commands/poll",
                query_string={"device_id": device_id},
                headers=headers,
            )
            forged = self.client.get(
                "/api/device/commands/poll",
                query_string={"device_id": "C1-PC02"},
                headers=headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["commands"], [])
        self.assertEqual(forged.status_code, 401)
        claim.assert_called_once_with(device_id)

    def test_schedule_policy_allows_only_defined_schedule_windows(self):
        schedule = {
            "times": ["08:30", "09:00", "09:30", "10:00"],
            "days": {
                "Sunday": {
                    "C1": [1, 0, 1, 0],
                },
            },
        }

        def at(hour, minute):
            return datetime(2026, 12, 13, hour, minute, tzinfo=JORDAN_TZ)

        self.assertIsNone(validate_command_schedule("wake", "C1", at(8, 15), schedule))
        self.assertIsNotNone(validate_command_schedule("wake", "C1", at(8, 0), schedule))
        self.assertIsNone(validate_command_schedule("sleep", "C1", at(9, 0), schedule))
        self.assertIsNotNone(validate_command_schedule("shutdown", "C1", at(9, 15), schedule))
        self.assertIsNotNone(
            validate_command_schedule("windows_update", "C1", at(16, 29), schedule)
        )
        self.assertIsNone(
            validate_command_schedule("windows_update", "C1", at(16, 30), schedule)
        )
        self.assertIsNotNone(validate_command_schedule("shell", "C1", at(16, 30), schedule))

    def test_run_now_plan_detects_active_and_fifteen_minute_prep_labs(self):
        schedule = {
            "times": ["08:30", "09:00", "09:30"],
            "days": {
                "Wednesday": {
                    "C1": [1, 0, 0],
                    "C2": [0, 1, 0],
                    "C3": [0, 0, 1],
                },
            },
        }
        now = datetime(2026, 12, 9, 8, 45, tzinfo=JORDAN_TZ)

        plan = build_run_now_plan(schedule, now)

        self.assertEqual(plan["active_labs"], ["C1"])
        self.assertEqual(plan["wake_labs"], ["C2"])
        self.assertIn("C3", plan["idle_labs"])

    def test_run_now_requires_admin_and_queues_only_scheduled_labs(self):
        self.assertEqual(self.client.post("/api/admin/run-now", json={}).status_code, 401)
        headers = self.login()
        schedule = {
            "times": ["08:30", "09:00", "09:30"],
            "days": {
                "Wednesday": {
                    "C1": [1, 0, 0],
                    "C2": [0, 1, 0],
                    "C3": [0, 0, 1],
                },
            },
        }
        overview = {
            "devices": [
                {
                    "device_id": "C1-PC01",
                    "device_type": "windows",
                    "lab_id": "C1",
                    "online": True,
                },
            ],
        }

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                fixed = cls(2026, 12, 9, 8, 45, tzinfo=JORDAN_TZ)
                return fixed if tz is None else fixed.astimezone(tz)

        with (
            patch.object(application, "datetime", FixedDateTime),
            patch.object(application, "load_schedule", return_value=schedule),
            patch.object(application, "load_device_overview", return_value=overview),
            patch.object(application, "create_device_commands", side_effect=[1, 1]) as create,
            patch.dict(os.environ, {"DEVICE_AGENT_TOKEN": "x" * 40}),
        ):
            response = self.client.post(
                "/api/admin/run-now",
                json={},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["active_labs"], ["C1"])
        self.assertEqual(result["wake_labs"], ["C2"])
        self.assertEqual(result["queued_labs"], ["C1", "C2"])
        self.assertEqual(result["queued_command_count"], 2)
        self.assertEqual(result["modeled_equipment_counts"]["pcs"], 60)
        self.assertEqual(create.call_count, 2)

    def test_run_now_does_not_queue_commands_without_device_master_token(self):
        headers = self.login()
        schedule = {
            "times": ["08:30"],
            "days": {"Wednesday": {"C1": [1]}},
        }
        with (
            patch.object(application, "datetime") as mock_datetime,
            patch.object(application, "load_schedule", return_value=schedule),
            patch.object(application, "load_device_overview", return_value={"devices": []}),
            patch.object(application, "create_device_commands") as create,
            patch.dict(os.environ, {}, clear=True),
        ):
            mock_datetime.now.return_value = datetime(
                2026, 12, 9, 8, 45, tzinfo=JORDAN_TZ
            )
            response = self.client.post(
                "/api/admin/run-now",
                json={},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["control_ready"])
        self.assertEqual(response.get_json()["not_queued_labs"], ["C1"])
        create.assert_not_called()

    def test_schedule_preview_uses_custom_day_and_time_without_sending_commands(self):
        headers = self.login()
        schedule = {
            "times": ["08:30", "09:00", "09:30"],
            "days": {"Sunday": {"C2": [1, 0, 0]}},
        }
        with (
            patch.object(application, "load_schedule", return_value=schedule),
            patch.object(application, "create_device_commands") as create_commands,
            patch.object(application, "save_schedule") as save_schedule,
        ):
            response = self.client.post(
                "/api/admin/schedule-preview",
                json={
                    "day": "Wednesday",
                    "time": "08:15",
                    "lectures": [
                        {"lab_id": "C1", "start": "08:30", "end": "09:30"},
                    ],
                },
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["execution"], "preview_only")
        self.assertTrue(result["custom_schedule"])
        self.assertEqual(result["wake_labs"], ["C1"])
        self.assertEqual(result["active_labs"], [])
        self.assertEqual(result["modeled_equipment_counts"]["pcs"], 30)
        create_commands.assert_not_called()
        save_schedule.assert_not_called()

    def test_schedule_preview_rejects_overlapping_or_off_grid_lectures(self):
        headers = self.login()
        schedule = {"times": ["08:30", "09:00", "09:30"], "days": {}}
        with patch.object(application, "load_schedule", return_value=schedule):
            overlap = self.client.post(
                "/api/admin/schedule-preview",
                json={
                    "day": "Wednesday",
                    "time": "08:15",
                    "lectures": [
                        {"lab_id": "C1", "start": "08:30", "end": "09:30"},
                        {"lab_id": "C1", "start": "09:00", "end": "09:30"},
                    ],
                },
                headers=headers,
            )
            off_grid = self.client.post(
                "/api/admin/schedule-preview",
                json={
                    "day": "Wednesday",
                    "time": "08:15",
                    "lectures": [
                        {"lab_id": "C1", "start": "08:45", "end": "09:30"},
                    ],
                },
                headers=headers,
            )

        self.assertEqual(overlap.status_code, 400)
        self.assertEqual(off_grid.status_code, 400)

    def test_admin_schedules_wake_only_for_a_real_fifteen_minute_window(self):
        headers = self.login()
        schedule = {
            "times": ["08:30", "09:00"],
            "days": {"Sunday": {"C1": [1, 0]}},
        }
        now = datetime.now(JORDAN_TZ)
        days_until_sunday = (6 - now.weekday()) % 7
        scheduled_for = now.replace(hour=8, minute=15, second=0, microsecond=0)
        scheduled_for += timedelta(days=days_until_sunday)
        if scheduled_for < now + timedelta(minutes=1):
            scheduled_for += timedelta(days=7)

        with (
            patch.object(application, "load_schedule", return_value=schedule),
            patch.object(application, "create_device_commands", return_value=1) as create_commands,
        ):
            valid = self.client.post(
                "/api/admin/device-commands",
                json={
                    "action": "wake",
                    "lab_id": "C1",
                    "scheduled_for": scheduled_for.strftime("%Y-%m-%dT%H:%M"),
                },
                headers=headers,
            )
            invalid = self.client.post(
                "/api/admin/device-commands",
                json={
                    "action": "wake",
                    "lab_id": "C1",
                    "scheduled_for": scheduled_for.replace(minute=0).strftime("%Y-%m-%dT%H:%M"),
                },
                headers=headers,
            )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(invalid.status_code, 400)
        create_commands.assert_called_once()


if __name__ == "__main__":
    unittest.main()
