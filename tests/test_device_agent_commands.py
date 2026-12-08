import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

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


if __name__ == "__main__":
    unittest.main()
