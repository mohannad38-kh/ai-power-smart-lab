import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from device_agent import gateway
from device_agent import windows_agent


JORDAN_TZ = ZoneInfo("Asia/Amman")


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        fixed = cls(2026, 12, 9, 12, 0, tzinfo=JORDAN_TZ)
        return fixed if tz is None else fixed.astimezone(tz)


class WindowsAgentCommandTests(unittest.TestCase):
    def test_scheduled_shutdown_after_class_is_not_cancelled_as_sleep(self):
        schedule = {
            "times": ["08:30", "09:00"],
            "days": {"Wednesday": {"C1": [1, 0]}},
        }
        state = {
            "last_update_attempt": None,
            "pending_action": None,
            "reboot_required": False,
        }
        config = {
            "schedule_url": "https://example.invalid/api/schedule",
            "lab_id": "C1",
            "workday_end": "16:30",
            "enable_power_actions": True,
            "enable_windows_updates": False,
        }

        def claim_shutdown(_config, _schedule, agent_state, _state_path):
            agent_state["pending_action"] = "shutdown"
            return {"shutdown"}

        with (
            patch.object(windows_agent, "datetime", FixedDateTime),
            patch.object(windows_agent, "fetch_schedule", return_value=schedule),
            patch.object(windows_agent, "has_active_user_session", return_value=False),
            patch.object(windows_agent, "read_state", return_value=state),
            patch.object(windows_agent, "process_remote_commands", side_effect=claim_shutdown),
            patch.object(windows_agent, "cancel_shutdown") as cancel_shutdown,
            patch.object(windows_agent, "enter_sleep") as enter_sleep,
        ):
            windows_agent.run_cycle(config, Path("agent-state.json"))

        cancel_shutdown.assert_not_called()
        enter_sleep.assert_not_called()

    def test_gateway_accepts_admin_wake_for_active_lecture(self):
        config = {
            "api_base_url": "https://example.invalid",
            "api_token": "a" * 64,
            "device_id": "campus-gateway",
            "enable_wake_on_lan": True,
            "devices": [{"lab_id": "C1", "mac": "00:11:22:33:44:55"}],
        }
        schedule = {"times": ["08:30"], "days": {"Wednesday": {"C1": [1]}}}
        command = {"id": "command-1", "lab_id": "C1", "action": "wake"}

        class FixedGatewayDateTime:
            @classmethod
            def now(cls):
                return datetime(2026, 12, 9, 8, 45, tzinfo=JORDAN_TZ)

        with (
            patch.object(gateway, "datetime", FixedGatewayDateTime),
            patch.object(gateway, "poll_device_commands", return_value=[command]),
            patch.object(gateway, "wake_events", return_value=[]),
            patch.object(gateway, "lecture_active", return_value=True),
            patch.object(gateway, "send_magic_packet") as send_packet,
            patch.object(gateway, "report_command_result") as report_result,
        ):
            completed = gateway.process_remote_commands(config, schedule)

        self.assertEqual(completed, 1)
        send_packet.assert_called_once_with("00:11:22:33:44:55", "255.255.255.255")
        self.assertEqual(report_result.call_args.args[4], "completed")
        self.assertIn("1 configured workstation", report_result.call_args.args[5])


if __name__ == "__main__":
    unittest.main()
