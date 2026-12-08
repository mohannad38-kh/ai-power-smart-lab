"""Campus gateway: poll the public schedule and send WoL to configured lab PCs only."""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import URLError

if __package__:
    from .automation_common import (
        SCOPED_TOKEN_PATTERN,
        fetch_schedule,
        poll_device_commands,
        report_command_result,
        report_device_heartbeat,
        lecture_active,
        wake_events,
    )
else:
    from automation_common import (
        SCOPED_TOKEN_PATTERN,
        fetch_schedule,
        poll_device_commands,
        report_command_result,
        report_device_heartbeat,
        lecture_active,
        wake_events,
    )

MAC_PATTERN = re.compile(r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("Gateway configuration must be a JSON object.")
    schedule_url = config.get("schedule_url")
    devices = config.get("devices")
    if not isinstance(schedule_url, str) or not isinstance(devices, list):
        raise ValueError("Gateway config requires schedule_url and a devices list.")
    if not isinstance(config.get("enable_wake_on_lan", False), bool):
        raise ValueError("enable_wake_on_lan must be true or false.")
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
    broadcast_address = config.get("broadcast_address", "255.255.255.255")
    if not isinstance(broadcast_address, str):
        raise ValueError("broadcast_address must be an IPv4 broadcast address.")
    parsed_broadcast = ipaddress.ip_address(broadcast_address)
    if parsed_broadcast.version != 4 or (
        not parsed_broadcast.is_private and str(parsed_broadcast) != "255.255.255.255"
    ):
        raise ValueError("broadcast_address must be an IPv4 address.")
    poll_seconds = config.get("poll_seconds", 30)
    if not isinstance(poll_seconds, int) or not 10 <= poll_seconds <= 600:
        raise ValueError("poll_seconds must be between 10 and 600.")
    retry_seconds = config.get("retry_seconds", 60)
    if not isinstance(retry_seconds, int) or not 20 <= retry_seconds <= 180:
        raise ValueError("retry_seconds must be between 20 and 180.")
    device_ids = set()
    for device in devices:
        if not isinstance(device, dict):
            raise ValueError("Every gateway device entry must be an object.")
        device_id = device.get("id")
        if not isinstance(device_id, str) or not device_id.strip() or device_id in device_ids:
            raise ValueError("Every device must have a unique, non-empty id.")
        device_ids.add(device_id)
        if not isinstance(device.get("lab_id"), str) or not MAC_PATTERN.fullmatch(
            str(device.get("mac", ""))
        ):
            raise ValueError(f"Device {device_id!r} must have a lab_id and valid MAC address.")
    return config


def send_magic_packet(mac_address: str, broadcast_address: str, port: int = 9) -> None:
    if not MAC_PATTERN.fullmatch(mac_address):
        raise ValueError("Invalid MAC address.")
    mac_bytes = bytes.fromhex(mac_address.replace(":", "").replace("-", ""))
    packet = b"\xff" * 6 + mac_bytes * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast_address, port))


def initialize_state(state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(state_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS wake_events (
                device_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY (device_id, event_id)
            )
            """
        )


def send_due_wake_events(
    config: dict,
    state_path: Path,
    schedule: dict,
    now: datetime,
) -> int:
    sent_count = 0
    broadcast_address = config.get("broadcast_address", "255.255.255.255")
    retry_seconds = config.get("retry_seconds", 60)
    known_labs = {
        lab_id
        for day_labs in schedule["days"].values()
        for lab_id in day_labs
    }
    configured_labs = {device["lab_id"] for device in config["devices"]}
    unknown_labs = configured_labs - known_labs
    if unknown_labs:
        raise ValueError(f"Gateway config contains unknown lab(s): {', '.join(sorted(unknown_labs))}.")
    with sqlite3.connect(state_path) as connection:
        for lab_id, _, event_id in wake_events(schedule, now):
            for device in config["devices"]:
                if device["lab_id"] != lab_id:
                    continue
                previous = connection.execute(
                    "SELECT sent_at FROM wake_events WHERE device_id = ? AND event_id = ?",
                    (device["id"], event_id),
                ).fetchone()
                if previous and (
                    now - datetime.fromisoformat(previous[0])
                ).total_seconds() < retry_seconds:
                    continue
                send_magic_packet(device["mac"], broadcast_address)
                connection.execute(
                    """
                    INSERT INTO wake_events (device_id, event_id, sent_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (device_id, event_id)
                    DO UPDATE SET sent_at = excluded.sent_at
                    """,
                    (device["id"], event_id, now.isoformat()),
                )
                sent_count += 1
    return sent_count


def process_remote_commands(config: dict, schedule: dict) -> int:
    if not config.get("api_base_url"):
        return 0
    commands = poll_device_commands(
        config["api_base_url"],
        config["api_token"],
        config["device_id"],
    )
    completed = 0
    for command in commands:
        command_id = command.get("id")
        lab_id = command.get("lab_id")
        status = "completed"
        result = "Wake-on-LAN packets sent."
        try:
            if command.get("action") != "wake":
                raise ValueError("Gateway accepts only the allow-listed wake action.")
            now = datetime.now().astimezone()
            scheduled_labs = {
                wake_lab
                for wake_lab, _, _ in wake_events(schedule, now)
            }
            if (
                lab_id not in scheduled_labs
                and not lecture_active(schedule, lab_id, now)
            ):
                raise ValueError("Wake command is outside an active lecture or the local 15-minute preparation window.")
            if config.get("enable_wake_on_lan") is not True:
                raise RuntimeError("Wake-on-LAN is disabled in local gateway configuration.")
            targets = [device for device in config["devices"] if device["lab_id"] == lab_id]
            if not targets:
                raise ValueError("No locally configured MAC addresses exist for this lab.")
            for device in targets:
                send_magic_packet(device["mac"], config.get("broadcast_address", "255.255.255.255"))
            result = (
                f"Wake-on-LAN packets sent to {len(targets)} configured workstation(s); "
                "physical power-on is not confirmed."
            )
            logging.info("Executed scheduled wake for %s (%s endpoint(s)).", lab_id, len(targets))
        except (OSError, RuntimeError, ValueError) as error:
            status = "failed"
            result = str(error)
            logging.exception("Scheduled wake command failed for %s.", lab_id)
        report_command_result(
            config["api_base_url"],
            config["api_token"],
            config["device_id"],
            str(command_id),
            status,
            result,
        )
        completed += 1
    return completed


def run(config_path: Path) -> None:
    config = load_config(config_path)
    state_file = config.get("state_file")
    if state_file:
        state_path = Path(state_file)
    elif os.name == "nt":
        state_path = config_path.resolve().parent / "gateway-state.sqlite3"
    else:
        state_path = Path("/var/lib/aipower/gateway-state.sqlite3")
    if not state_path.is_absolute():
        state_path = config_path.resolve().parent / state_path
    state_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[RotatingFileHandler(state_path.with_suffix(".log"), maxBytes=5_000_000, backupCount=3)],
    )
    if config.get("enable_wake_on_lan") is not True:
        raise RuntimeError("Set enable_wake_on_lan=true after campus IT approves the pilot.")
    if not config["devices"]:
        raise RuntimeError("Add at least one approved pilot device before enabling Wake-on-LAN.")
    initialize_state(state_path)
    poll_seconds = config.get("poll_seconds", 30)
    logging.info("Gateway started; schedule endpoint: %s", config["schedule_url"])

    while True:
        try:
            schedule = fetch_schedule(config["schedule_url"])
            sent = send_due_wake_events(config, state_path, schedule, datetime.now().astimezone())
            if sent:
                logging.info("Sent %s Wake-on-LAN packet(s).", sent)
            if config.get("api_base_url"):
                events = []
                if sent:
                    events.append({
                        "event_type": "wake_packets_sent",
                        "details": f"Sent {sent} scheduled Wake-on-LAN packet(s).",
                        "metadata": {"packet_count": sent},
                    })
                report_device_heartbeat(
                    config["api_base_url"],
                    config["api_token"],
                    config["device_id"],
                    "gateway",
                    "*",
                    {
                        "power_policy": "keep_on",
                        "wake_on_lan_enabled": config.get("enable_wake_on_lan", False),
                    },
                    events,
                )
                process_remote_commands(config, schedule)
        except (URLError, TimeoutError, OSError, ValueError, RuntimeError, sqlite3.Error):
            logging.exception("Gateway cycle failed; no wake action was taken for this cycle.")
        time.sleep(poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    run(args.config)


if __name__ == "__main__":
    main()
