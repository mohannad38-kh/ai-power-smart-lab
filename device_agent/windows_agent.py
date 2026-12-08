"""Windows endpoint agent with fixed schedule-based power and Windows Update actions."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import subprocess
import time
from ctypes import wintypes
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import URLError

if __package__:
    from .automation_common import (
        SCOPED_TOKEN_PATTERN,
        desired_power_action,
        fetch_schedule,
        lecture_active,
        next_lecture_within,
        parse_clock,
        poll_device_commands,
        report_command_result,
        report_device_heartbeat,
        seconds_until_next_check,
    )
else:
    from automation_common import (
        SCOPED_TOKEN_PATTERN,
        desired_power_action,
        fetch_schedule,
        lecture_active,
        next_lecture_within,
        parse_clock,
        poll_device_commands,
        report_command_result,
        report_device_heartbeat,
        seconds_until_next_check,
    )

UPDATE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$session = New-Object -ComObject Microsoft.Update.Session
$searcher = $session.CreateUpdateSearcher()
$result = $searcher.Search("IsInstalled=0 and Type='Software' and IsHidden=0 and AutoSelectOnWebSites=1")
$updates = New-Object -ComObject Microsoft.Update.UpdateColl
foreach ($update in $result.Updates) {
    if (-not $update.EulaAccepted) { $update.AcceptEula() }
    [void]$updates.Add($update)
}
if ($updates.Count -eq 0) { exit 0 }
$downloader = $session.CreateUpdateDownloader()
$downloader.Updates = $updates
$downloadResult = $downloader.Download()
if ($downloadResult.ResultCode -notin @(2, 3)) { exit 2 }
$installer = $session.CreateUpdateInstaller()
$installer.Updates = $updates
$installResult = $installer.Install()
if ($installResult.ResultCode -notin @(2, 3)) { exit 3 }
if ($installResult.RebootRequired) { exit 10 }
exit 0
"""

WTS_ACTIVE = 0
WTS_CONNECTED = 1
WTS_DISCONNECTED = 4
USER_SESSION_STATES = {WTS_ACTIVE, WTS_CONNECTED, WTS_DISCONNECTED}
WTS_CURRENT_SERVER_HANDLE = wintypes.HANDLE(0)


class WtsSessionInfo(ctypes.Structure):
    _fields_ = [
        ("SessionId", wintypes.DWORD),
        ("pWinStationName", wintypes.LPWSTR),
        ("State", ctypes.c_int),
    ]


def has_active_user_session() -> bool:
    if os.name != "nt":
        raise OSError("The endpoint agent can only run on Windows.")

    sessions = ctypes.POINTER(WtsSessionInfo)()
    count = wintypes.DWORD()
    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    enumerate_sessions = wtsapi32.WTSEnumerateSessionsW
    enumerate_sessions.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(WtsSessionInfo)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    enumerate_sessions.restype = wintypes.BOOL
    free_memory = wtsapi32.WTSFreeMemory
    free_memory.argtypes = [ctypes.c_void_p]
    free_memory.restype = None

    if not enumerate_sessions(WTS_CURRENT_SERVER_HANDLE, 0, 1, ctypes.byref(sessions), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return any(
            sessions[index].State in USER_SESSION_STATES and sessions[index].SessionId != 0
            for index in range(count.value)
        )
    finally:
        free_memory(sessions)


def read_state(path: Path) -> dict:
    if not path.exists():
        return {
            "last_update_attempt": None,
            "pending_action": None,
            "reboot_required": False,
        }
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("Agent state must be a JSON object.")
    state.setdefault("last_update_attempt", None)
    state.setdefault("pending_action", None)
    state.setdefault("reboot_required", False)
    return state


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary_path, path)


def run_windows_updates() -> bool:
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            UPDATE_SCRIPT,
        ],
        capture_output=True,
        text=True,
        timeout=4 * 60 * 60,
        check=False,
    )
    if result.stdout.strip():
        logging.info("Windows Update: %s", result.stdout.strip())
    if result.stderr.strip():
        logging.warning("Windows Update: %s", result.stderr.strip())
    if result.returncode == 10:
        return True
    if result.returncode != 0:
        raise RuntimeError(f"Windows Update failed with exit code {result.returncode}.")
    return False


def invoke_shutdown(action: str, delay_seconds: int = 300) -> None:
    if action not in {"shutdown", "restart"}:
        raise ValueError("Unsupported power action.")
    command = "/s" if action == "shutdown" else "/r"
    subprocess.run(
        [
            "shutdown.exe",
            command,
            "/t",
            str(delay_seconds),
            "/c",
            "Ai power scheduled maintenance",
        ],
        check=True,
        timeout=10,
    )


def cancel_shutdown() -> None:
    result = subprocess.run(
        ["shutdown.exe", "/a"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if result.returncode:
        raise RuntimeError(f"Could not cancel the pending power action: {result.stderr.strip()}")


def enter_sleep() -> None:
    powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
    set_suspend_state = powrprof.SetSuspendState
    set_suspend_state.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
    set_suspend_state.restype = wintypes.BOOLEAN
    if not set_suspend_state(False, True, True):
        raise ctypes.WinError(ctypes.get_last_error())


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("Agent configuration must be a JSON object.")
    if not isinstance(config.get("schedule_url"), str):
        raise ValueError("Agent config requires schedule_url.")
    if not isinstance(config.get("lab_id"), str) or not config["lab_id"].strip():
        raise ValueError("Agent config requires lab_id.")
    control_values = (
        config.get("api_base_url"),
        config.get("api_token"),
        config.get("device_id"),
    )
    if any(value is not None for value in control_values) and not all(
        isinstance(value, str) and value.strip() for value in control_values
    ):
        raise ValueError("Configure api_base_url, api_token, and device_id together.")
    if isinstance(config.get("api_token"), str) and not SCOPED_TOKEN_PATTERN.fullmatch(
        config["api_token"]
    ):
        raise ValueError("api_token must be the 64-character device-scoped token.")
    parse_clock(config.get("workday_end", "16:30"))
    poll_seconds = config.get("poll_seconds", 60)
    if not isinstance(poll_seconds, int) or not 15 <= poll_seconds <= 600:
        raise ValueError("poll_seconds must be between 15 and 600.")
    for setting in ("enable_power_actions", "enable_windows_updates"):
        if not isinstance(config.get(setting, False), bool):
            raise ValueError(f"{setting} must be true or false.")
    return config


def report_event(config: dict, event_type: str, details: str, metadata: dict | None = None) -> None:
    if not config.get("api_base_url"):
        return
    try:
        report_device_heartbeat(
            config["api_base_url"],
            config["api_token"],
            config["device_id"],
            "windows",
            config["lab_id"],
            {"power_policy": "keep_on"},
            [{
                "event_type": event_type,
                "details": details[:500],
                "metadata": metadata or {},
            }],
        )
    except (OSError, RuntimeError, ValueError, URLError, TimeoutError):
        logging.exception("Could not report device event to the control API.")


def process_remote_commands(
    config: dict,
    schedule: dict,
    state: dict,
    state_path: Path,
) -> set[str]:
    if not config.get("api_base_url"):
        return set()

    commands = poll_device_commands(
        config["api_base_url"],
        config["api_token"],
        config["device_id"],
    )
    handled = set()
    for command in commands:
        command_id = command.get("id")
        action = command.get("action")
        status = "completed"
        result = "Command completed."
        try:
            if command.get("lab_id") != config["lab_id"]:
                raise ValueError("Command targets a different lab.")
            if action not in {"sleep", "shutdown", "windows_update"}:
                raise ValueError("Windows agent received an unsupported action.")

            now = datetime.now().astimezone()
            if has_active_user_session() or lecture_active(schedule, config["lab_id"], now):
                status = "skipped"
                result = "Skipped because a user session or lecture is active."
            elif action in {"sleep", "shutdown"}:
                power_policy = desired_power_action(
                    schedule,
                    config["lab_id"],
                    now,
                    config.get("workday_end", "16:30"),
                    active_session=False,
                )
                permitted_policy = (
                    power_policy == "sleep"
                    if action == "sleep"
                    else power_policy in {"sleep", "shutdown"}
                )
                if not config.get("enable_power_actions", False) or not permitted_policy:
                    status = "skipped"
                    result = "Skipped because local power policy does not allow this action now."
                elif action == "sleep":
                    enter_sleep()
                    result = "Entered sleep under the local schedule policy."
                else:
                    invoke_shutdown("shutdown")
                    state["pending_action"] = "shutdown"
                    write_state(state_path, state)
                    result = "Shutdown scheduled after the local safety checks."
            elif action == "windows_update":
                today = now.date().isoformat()
                if (
                    not config.get("enable_windows_updates", False)
                    or now.hour * 60 + now.minute < parse_clock(config.get("workday_end", "16:30"))
                    or next_lecture_within(schedule, config["lab_id"], now, 120)
                    or state["last_update_attempt"] == today
                ):
                    status = "skipped"
                    result = "Skipped because update safety conditions are not satisfied."
                else:
                    state["last_update_attempt"] = today
                    write_state(state_path, state)
                    report_event(
                        config,
                        "windows_update_started",
                        "A scheduled Windows software update started.",
                    )
                    reboot_required = run_windows_updates()
                    state["reboot_required"] = reboot_required
                    write_state(state_path, state)
                    if reboot_required:
                        if has_active_user_session() or lecture_active(
                            schedule, config["lab_id"], datetime.now().astimezone()
                        ):
                            status = "skipped"
                            result = "Updates installed; restart deferred because the workstation is in use."
                        elif config.get("enable_power_actions") is True:
                            invoke_shutdown("restart")
                            state["pending_action"] = "restart"
                            write_state(state_path, state)
                            result = "Updates installed; restart scheduled after the safety checks."
                        else:
                            result = "Updates installed; restart is required but power actions are disabled."
                    else:
                        result = "Windows software updates completed."
                    report_event(config, "windows_update_finished", result)
            handled.add(action)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            status = "failed"
            result = str(error)
            logging.exception("Remote device command failed.")
        report_command_result(
            config["api_base_url"],
            config["api_token"],
            config["device_id"],
            str(command_id),
            status,
            result,
        )
    return handled


def boot_marker() -> int:
    get_tick_count = ctypes.WinDLL("kernel32", use_last_error=True).GetTickCount64
    get_tick_count.restype = ctypes.c_ulonglong
    return int(get_tick_count())


def run_cycle(config: dict, state_path: Path) -> None:
    schedule = fetch_schedule(config["schedule_url"])
    known_labs = {
        lab_id
        for day_labs in schedule["days"].values()
        for lab_id in day_labs
    }
    if config["lab_id"] not in known_labs:
        raise ValueError(f"Configured lab is not present in the schedule: {config['lab_id']}.")
    now = datetime.now().astimezone()
    active_session = has_active_user_session()
    action = desired_power_action(
        schedule,
        config["lab_id"],
        now,
        config.get("workday_end", "16:30"),
        active_session,
    )
    state = read_state(state_path)
    today = now.date().isoformat()
    if config.get("api_base_url"):
        try:
            report_device_heartbeat(
                config["api_base_url"],
                config["api_token"],
                config["device_id"],
                "windows",
                config["lab_id"],
                {
                    "active_session": active_session,
                    "power_actions_enabled": config.get("enable_power_actions", False),
                    "power_policy": action,
                    "updates_enabled": config.get("enable_windows_updates", False),
                    "last_update_attempt": state["last_update_attempt"],
                    "reboot_required": state.get("reboot_required", False),
                },
            )
        except (OSError, RuntimeError, ValueError, URLError, TimeoutError):
            logging.exception("Could not send device heartbeat; local policy will continue.")
    try:
        handled_commands = process_remote_commands(config, schedule, state, state_path)
    except (OSError, RuntimeError, ValueError, URLError, TimeoutError):
        logging.exception("Could not retrieve remote commands; local policy will continue.")
        handled_commands = set()

    if state["pending_action"]:
        if active_session or action not in {"sleep", "shutdown"}:
            cancel_shutdown()
            logging.info("Cancelled pending power action because use is active or scheduled.")
            state["pending_action"] = None
            write_state(state_path, state)
        else:
            return

    if action == "keep_on":
        logging.info("Keeping workstation on for a class or active user session.")
        return
    if action == "sleep":
        if config.get("enable_power_actions", False):
            logging.info("Entering sleep; no class is active or due within 15 minutes.")
            report_event(config, "scheduled_sleep", "The local schedule entered sleep mode.")
            enter_sleep()
        else:
            logging.info("Would sleep; enable_power_actions is false.")
        return

    if active_session or lecture_active(schedule, config["lab_id"], now):
        logging.warning("Skipping maintenance because a session or lecture is active.")
        return

    reboot_required = False
    if (
        config.get("enable_windows_updates") is True
        and state["last_update_attempt"] != today
        and "windows_update" not in handled_commands
    ):
        if next_lecture_within(schedule, config["lab_id"], now, 120):
            logging.info("Skipping Windows Update; a lecture is due within two hours.")
        else:
            state["last_update_attempt"] = today
            write_state(state_path, state)
            try:
                report_event(
                    config,
                    "windows_update_started",
                    "The automatic end-of-day Windows software update started.",
                )
                reboot_required = run_windows_updates()
                state["reboot_required"] = reboot_required
            except (OSError, subprocess.SubprocessError, RuntimeError):
                logging.exception("Automatic Windows Update failed.")
                report_event(
                    config,
                    "windows_update_failed",
                    "The automatic Windows software update failed.",
                )
            else:
                report_event(
                    config,
                    "windows_update_finished",
                    "The automatic Windows software update completed.",
                )
            write_state(state_path, state)

    if has_active_user_session() or lecture_active(schedule, config["lab_id"], datetime.now().astimezone()):
        logging.warning("Skipping shutdown because a session or lecture became active.")
        return

    if config.get("enable_power_actions") is not True:
        planned_action = "restart" if reboot_required or state.get("reboot_required") else "shut down"
        logging.info("Would %s at the end of the workday.", planned_action)
        return

    pending_action = "restart" if reboot_required or state.get("reboot_required") else "shutdown"
    report_event(
        config,
        "scheduled_" + pending_action,
        f"The local schedule queued {pending_action} after its safety checks.",
    )
    invoke_shutdown(pending_action)
    state["pending_action"] = pending_action
    write_state(state_path, state)
    logging.info("Scheduled %s in five minutes.", pending_action)


def run(config_path: Path) -> None:
    if os.name != "nt":
        raise OSError("The endpoint agent can only run on Windows.")
    config = load_config(config_path)
    state_path = Path(
        config.get(
            "state_file",
            str(Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "AiPower" / "agent-state.json"),
        )
    )
    if not state_path.is_absolute():
        state_path = config_path.resolve().parent / state_path
    state_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[RotatingFileHandler(state_path.with_suffix(".log"), maxBytes=5_000_000, backupCount=3)],
    )
    state = read_state(state_path)
    current_boot_marker = boot_marker()
    previous_boot_marker = state.get("boot_marker")
    if previous_boot_marker is not None and current_boot_marker < previous_boot_marker:
        state["pending_action"] = None
        state["reboot_required"] = False
    state["boot_marker"] = current_boot_marker
    write_state(state_path, state)
    logging.info(
        "Windows agent started for lab %s; schedule endpoint: %s",
        config["lab_id"],
        config["schedule_url"],
    )

    while True:
        try:
            run_cycle(config, state_path)
        except (URLError, TimeoutError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            logging.exception("Agent cycle failed; no new power action was taken.")
        now = datetime.now().astimezone()
        time.sleep(seconds_until_next_check(now, config.get("poll_seconds", 60)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    run(args.config)


if __name__ == "__main__":
    main()
