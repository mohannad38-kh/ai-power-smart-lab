"""Shared, allow-listed schedule logic for the campus gateway and Windows agent."""

from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

SCHEDULE_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
SLOT_MINUTES = 30
MAX_SCHEDULE_BYTES = 2 * 1024 * 1024
MAX_CONTROL_RESPONSE_BYTES = 256 * 1024
SCOPED_TOKEN_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, _request, _file_pointer, _code, _message, _headers, _new_url):
        return None


def fetch_schedule(schedule_url: str) -> dict:
    parsed = urlparse(schedule_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("schedule_url must be an absolute HTTPS URL.")

    request = Request(
        schedule_url,
        headers={"Accept": "application/json", "User-Agent": "AiPower-DeviceAgent/1.0"},
    )
    with urlopen(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"Schedule API returned HTTP {response.status}.")
        if urlparse(response.geturl()).scheme != "https":
            raise ValueError("Schedule API redirected to a non-HTTPS URL.")
        payload = response.read(MAX_SCHEDULE_BYTES + 1)
    if len(payload) > MAX_SCHEDULE_BYTES:
        raise ValueError("Schedule response exceeds the configured size limit.")
    schedule = json.loads(payload)
    validate_schedule(schedule)
    return schedule


def call_control_api(
    api_base_url: str,
    path: str,
    api_token: str,
    payload: dict | None = None,
) -> dict:
    parsed = urlparse(api_base_url)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("api_base_url must be an HTTPS URL without embedded credentials.")
    if not SCOPED_TOKEN_PATTERN.fullmatch(api_token):
        raise ValueError("api_token must be a 64-character device-scoped token.")
    if not path.startswith("/api/device/"):
        raise ValueError("Control API path is not allow-listed.")

    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        api_base_url.rstrip("/") + path,
        data=body,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "User-Agent": "AiPower-DeviceAgent/1.0",
        },
        method="GET" if body is None else "POST",
    )
    with build_opener(_RejectRedirects).open(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"Device API returned HTTP {response.status}.")
        if urlparse(response.geturl()).scheme != "https":
            raise ValueError("Device API redirected to a non-HTTPS URL.")
        content = response.read(MAX_CONTROL_RESPONSE_BYTES + 1)
    if len(content) > MAX_CONTROL_RESPONSE_BYTES:
        raise ValueError("Device API response exceeds the configured size limit.")
    result = json.loads(content)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Device API returned an unsuccessful response.")
    return result


def report_device_heartbeat(
    api_base_url: str,
    api_token: str,
    device_id: str,
    device_type: str,
    lab_id: str,
    status: dict,
    events: list[dict] | None = None,
) -> None:
    call_control_api(
        api_base_url,
        "/api/device/heartbeat",
        api_token,
        {
            "device_id": device_id,
            "device_type": device_type,
            "lab_id": lab_id,
            "status": status,
            "agent_version": "1.0",
            "events": events or [],
        },
    )


def poll_device_commands(api_base_url: str, api_token: str, device_id: str) -> list[dict]:
    path = "/api/device/commands/poll?" + urlencode({"device_id": device_id})
    result = call_control_api(api_base_url, path, api_token)
    commands = result.get("commands")
    if not isinstance(commands, list) or any(not isinstance(item, dict) for item in commands):
        raise ValueError("Device API returned malformed commands.")
    return commands


def report_command_result(
    api_base_url: str,
    api_token: str,
    device_id: str,
    command_id: str,
    status: str,
    result: str,
) -> None:
    call_control_api(
        api_base_url,
        f"/api/device/commands/{command_id}/result",
        api_token,
        {"device_id": device_id, "status": status, "result": result[:500]},
    )


def validate_schedule(schedule: object) -> None:
    if not isinstance(schedule, dict):
        raise ValueError("Schedule response must be a JSON object.")
    times = schedule.get("times")
    days = schedule.get("days")
    if not isinstance(times, list) or not times or not isinstance(days, dict) or not days:
        raise ValueError("Schedule response is missing its times or days.")

    slot_minutes = [parse_clock(value) for value in times]
    if any(
        next_minute - minute != SLOT_MINUTES
        for minute, next_minute in zip(slot_minutes, slot_minutes[1:])
    ):
        raise ValueError("Schedule time slots must be consecutive 30-minute intervals.")

    for day, labs in days.items():
        if day not in SCHEDULE_DAYS or not isinstance(labs, dict):
            raise ValueError(f"Unsupported schedule day: {day!r}.")
        for lab_id, slots in labs.items():
            if not isinstance(lab_id, str) or not isinstance(slots, list) or len(slots) != len(times):
                raise ValueError(f"Malformed slot data for lab {lab_id!r}.")
            if any(value not in (0, 1, False, True) for value in slots):
                raise ValueError(f"Invalid slot value for lab {lab_id!r}.")


def parse_clock(value: object) -> int:
    if not isinstance(value, str):
        raise ValueError("Schedule times must use HH:MM strings.")
    parts = value.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid schedule time: {value!r}.")
    hour, minute = (int(part) for part in parts)
    if not 0 <= hour < 24 or minute not in (0, 30):
        raise ValueError(f"Invalid schedule time: {value!r}.")
    return hour * 60 + minute


def format_clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def current_day(now: datetime) -> str:
    return WEEKDAYS[now.weekday()]


def lab_intervals(schedule: dict, day: str, lab_id: str) -> list[tuple[int, int]]:
    day_labs = schedule["days"].get(day, {})
    slots = day_labs.get(lab_id, [0] * len(schedule["times"]))
    intervals = []
    start = None

    for index, occupied in enumerate(slots):
        slot_start = parse_clock(schedule["times"][index])
        if occupied and start is None:
            start = slot_start
        if start is not None and (not occupied or index == len(slots) - 1):
            end = slot_start if not occupied else slot_start + SLOT_MINUTES
            intervals.append((start, end))
            start = None
    return intervals


def wake_events(
    schedule: dict,
    now: datetime,
    lead_minutes: int = 15,
) -> list[tuple[str, int, str]]:
    """Return lab wake events whose lead window has started but class has not."""
    day = current_day(now)
    now_minutes = now.hour * 60 + now.minute
    events = []
    for lab_id in schedule["days"].get(day, {}):
        for start, _ in lab_intervals(schedule, day, lab_id):
            if start - lead_minutes <= now_minutes < start:
                event_id = f"{now.date().isoformat()}|{lab_id}|{format_clock(start)}"
                events.append((lab_id, start, event_id))
    return events


def desired_power_action(
    schedule: dict,
    lab_id: str,
    now: datetime,
    workday_end: str,
    active_session: bool,
    wake_lead_minutes: int = 15,
) -> str:
    """Return only a fixed action name; never a command received from the server."""
    if active_session:
        return "keep_on"

    day = current_day(now)
    now_minutes = now.hour * 60 + now.minute
    intervals = lab_intervals(schedule, day, lab_id)
    if any(start <= now_minutes < end for start, end in intervals):
        return "keep_on"
    if now_minutes >= parse_clock(workday_end):
        return "shutdown"
    if any(now_minutes < start <= now_minutes + wake_lead_minutes for start, _ in intervals):
        return "keep_on"
    return "sleep"


def lecture_active(schedule: dict, lab_id: str, now: datetime) -> bool:
    now_minutes = now.hour * 60 + now.minute
    return any(
        start <= now_minutes < end
        for start, end in lab_intervals(schedule, current_day(now), lab_id)
    )


def next_lecture_within(
    schedule: dict,
    lab_id: str,
    now: datetime,
    minutes: int,
) -> bool:
    now_minutes = now.hour * 60 + now.minute
    return any(
        now_minutes < start <= now_minutes + minutes
        for start, _ in lab_intervals(schedule, current_day(now), lab_id)
    )


def seconds_until_next_check(now: datetime, interval_seconds: int) -> int:
    next_tick = (int(now.timestamp()) // interval_seconds + 1) * interval_seconds
    return max(1, int(next_tick - now.timestamp()))
