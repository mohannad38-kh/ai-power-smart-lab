"""PostgreSQL persistence for the public application."""

import os
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.config import LAB_IDS, TIME_SLOTS


def _connect():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required. Set it to the Neon connection string.")
    return psycopg.connect(
        database_url,
        sslmode="require",
        connect_timeout=10,
        row_factory=dict_row,
    )


def initialize_database(default_schedule: dict) -> None:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_slots (
                    day TEXT NOT NULL,
                    lab_id TEXT NOT NULL,
                    slot_idx SMALLINT NOT NULL CHECK (slot_idx >= 0),
                    occupied BOOLEAN NOT NULL,
                    PRIMARY KEY (day, lab_id, slot_idx)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_state (
                    id SMALLINT PRIMARY KEY CHECK (id = 1),
                    active_run_id UUID NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS decision_events (
                    id BIGSERIAL PRIMARY KEY,
                    run_id UUID NOT NULL,
                    action_key TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    lab_id TEXT NOT NULL,
                    decision TEXT NOT NULL CHECK (decision IN ('APPROVE', 'REJECT')),
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    saved_kwh NUMERIC(12, 3) NOT NULL DEFAULT 0,
                    saved_jod NUMERIC(12, 3) NOT NULL DEFAULT 0,
                    saved_co2_kg NUMERIC(12, 3) NOT NULL DEFAULT 0,
                    UNIQUE (run_id, action_key)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS device_registry (
                    device_id TEXT PRIMARY KEY,
                    device_type TEXT NOT NULL CHECK (device_type IN ('gateway', 'windows')),
                    lab_id TEXT NOT NULL,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    status JSONB NOT NULL DEFAULT '{}'::jsonb,
                    agent_version TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS device_events (
                    id BIGSERIAL PRIMARY KEY,
                    device_id TEXT NOT NULL REFERENCES device_registry(device_id),
                    event_type TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS device_commands (
                    id UUID PRIMARY KEY,
                    device_id TEXT NOT NULL REFERENCES device_registry(device_id),
                    lab_id TEXT NOT NULL,
                    action TEXT NOT NULL CHECK (
                        action IN ('wake', 'sleep', 'shutdown', 'windows_update')
                    ),
                    scheduled_for TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (
                        status IN ('pending', 'running', 'completed', 'failed', 'skipped')
                    ),
                    result TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    started_at TIMESTAMPTZ,
                    completed_at TIMESTAMPTZ,
                    CONSTRAINT device_commands_device_lab_action_scheduled_for_key
                        UNIQUE (device_id, lab_id, action, scheduled_for)
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE device_commands
                DROP CONSTRAINT IF EXISTS device_commands_device_id_action_scheduled_for_key
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS device_commands_device_lab_action_scheduled_for_key
                ON device_commands (device_id, lab_id, action, scheduled_for)
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS device_events_created_idx ON device_events (created_at DESC)"
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS device_commands_due_idx
                ON device_commands (device_id, status, scheduled_for)
                """
            )
            cur.execute(
                """
                INSERT INTO app_state (id, active_run_id)
                VALUES (1, %s)
                ON CONFLICT (id) DO NOTHING
                """,
                (uuid4(),),
            )
            cur.executemany(
                """
                INSERT INTO schedule_slots (day, lab_id, slot_idx, occupied)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (day, lab_id, slot_idx) DO NOTHING
                """,
                (
                    (day, lab_id, idx, bool(value))
                    for day, labs in default_schedule["days"].items()
                    for lab_id, slots in labs.items()
                    for idx, value in enumerate(slots)
                ),
            )


def load_schedule() -> dict:
    days = {
        day: {lab_id: [0] * len(TIME_SLOTS) for lab_id in LAB_IDS}
        for day in ("Sunday", "Monday", "Tuesday", "Wednesday")
    }
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT day, lab_id, slot_idx, occupied FROM schedule_slots")
            for row in cur.fetchall():
                if row["day"] in days and row["lab_id"] in days[row["day"]]:
                    if 0 <= row["slot_idx"] < len(TIME_SLOTS):
                        days[row["day"]][row["lab_id"]][row["slot_idx"]] = int(row["occupied"])
    return {"times": TIME_SLOTS, "days": days}


def toggle_schedule_slot(day: str, lab_id: str, slot_idx: int) -> int:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE schedule_slots
                SET occupied = NOT occupied
                WHERE day = %s AND lab_id = %s AND slot_idx = %s
                RETURNING occupied
                """,
                (day, lab_id, slot_idx),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError("The requested schedule slot does not exist.")
            return int(row["occupied"])


def save_schedule(schedule: dict) -> None:
    rows = [
        (day, lab_id, idx, bool(value))
        for day, labs in schedule["days"].items()
        for lab_id, slots in labs.items()
        for idx, value in enumerate(slots)
    ]
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO schedule_slots (day, lab_id, slot_idx, occupied)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (day, lab_id, slot_idx)
                DO UPDATE SET occupied = EXCLUDED.occupied
                """,
                rows,
            )


def save_decision(
    action_key: str,
    lab_id: str,
    decision: str,
    action: str,
    reason: str,
    impact: dict,
) -> bool:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_run_id FROM app_state WHERE id = 1 FOR UPDATE")
            state = cur.fetchone()
            if state is None:
                raise RuntimeError("Application state has not been initialized.")
            cur.execute(
                """
                INSERT INTO decision_events (
                    run_id, action_key, lab_id, decision, action, reason,
                    saved_kwh, saved_jod, saved_co2_kg
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, action_key) DO NOTHING
                RETURNING id
                """,
                (
                    state["active_run_id"],
                    action_key,
                    lab_id,
                    decision,
                    action,
                    reason,
                    impact.get("saved_kwh", 0) if decision == "APPROVE" else 0,
                    impact.get("saved_jod", 0) if decision == "APPROVE" else 0,
                    impact.get("saved_co2_kg", 0) if decision == "APPROVE" else 0,
                ),
            )
            return cur.fetchone() is not None


def load_run_summary() -> tuple[dict, list]:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_run_id FROM app_state WHERE id = 1")
            state = cur.fetchone()
            if state is None:
                raise RuntimeError("Application state has not been initialized.")
            run_id = state["active_run_id"]
            cur.execute(
                """
                SELECT
                    COALESCE(SUM(saved_kwh) FILTER (WHERE decision = 'APPROVE'), 0) AS kwh,
                    COALESCE(SUM(saved_jod) FILTER (WHERE decision = 'APPROVE'), 0) AS jod,
                    COALESCE(SUM(saved_co2_kg) FILTER (WHERE decision = 'APPROVE'), 0) AS co2_kg,
                    COUNT(*) FILTER (WHERE decision = 'APPROVE') AS approved,
                    COUNT(*) FILTER (WHERE decision = 'REJECT') AS rejected
                FROM decision_events
                WHERE run_id = %s
                """,
                (run_id,),
            )
            totals = cur.fetchone()
            cur.execute(
                """
                SELECT created_at, lab_id, action, decision, reason,
                       saved_kwh, saved_jod, saved_co2_kg
                FROM decision_events
                WHERE run_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT 12
                """,
                (run_id,),
            )
            logs = cur.fetchall()

    summary = {
        "kwh": round(float(totals["kwh"]), 3),
        "jod": round(float(totals["jod"]), 3),
        "co2_kg": round(float(totals["co2_kg"]), 3),
        "approved": totals["approved"],
        "rejected": totals["rejected"],
    }
    audit_logs = [
        {
            "timestamp": row["created_at"].astimezone().strftime("%H:%M:%S"),
            "lab_id": row["lab_id"],
            "action": row["action"],
            "status": "معتمد في المحاكي" if row["decision"] == "APPROVE" else "مرفوض من المشرف",
            "reason": row["reason"],
            "metrics": {
                "saved_kwh": float(row["saved_kwh"]),
                "saved_jod": float(row["saved_jod"]),
                "saved_co2_kg": float(row["saved_co2_kg"]),
            },
        }
        for row in logs
    ]
    return summary, audit_logs


def reset_run() -> None:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE app_state SET active_run_id = %s WHERE id = 1",
                (uuid4(),),
            )


def check_database() -> None:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")


def register_device(
    device_id: str,
    device_type: str,
    lab_id: str,
    status: dict,
    agent_version: str,
    events: list[dict],
) -> bool:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO device_registry (
                    device_id, device_type, lab_id, last_seen, status, agent_version
                )
                VALUES (%s, %s, %s, NOW(), %s, %s)
                ON CONFLICT (device_id) DO UPDATE SET
                    device_type = EXCLUDED.device_type,
                    lab_id = EXCLUDED.lab_id,
                    last_seen = NOW(),
                    status = device_registry.status || EXCLUDED.status,
                    agent_version = EXCLUDED.agent_version
                WHERE device_registry.device_type = EXCLUDED.device_type
                  AND device_registry.lab_id = EXCLUDED.lab_id
                RETURNING device_id
                """,
                (device_id, device_type, lab_id, Jsonb(status), agent_version),
            )
            if cur.fetchone() is None:
                return False
            cur.executemany(
                """
                INSERT INTO device_events (device_id, event_type, details, metadata)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    (device_id, event["event_type"], event["details"], Jsonb(event["metadata"]))
                    for event in events
                ),
            )
            return True


def load_device_overview() -> dict:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT device_id, device_type, lab_id, last_seen, status, agent_version
                FROM device_registry
                ORDER BY lab_id, device_type, device_id
                """
            )
            devices = cur.fetchall()
            cur.execute(
                """
                SELECT e.device_id, r.lab_id, e.event_type, e.details, e.metadata, e.created_at
                FROM device_events AS e
                JOIN device_registry AS r ON r.device_id = e.device_id
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT 40
                """
            )
            events = cur.fetchall()
            cur.execute(
                """
                SELECT id, device_id, lab_id, action, scheduled_for, status, result, created_at
                FROM device_commands
                ORDER BY created_at DESC, scheduled_for DESC
                LIMIT 200
                """
            )
            commands = cur.fetchall()

    now = datetime.now(timezone.utc)
    return {
        "devices": [
            {
                **row,
                "last_seen": row["last_seen"].isoformat(),
                "online": (now - row["last_seen"]).total_seconds() <= 180,
            }
            for row in devices
        ],
        "events": [
            {
                **row,
                "metadata": row["metadata"] or {},
                "created_at": row["created_at"].isoformat(),
            }
            for row in events
        ],
        "commands": [
            {
                **row,
                "id": str(row["id"]),
                "scheduled_for": row["scheduled_for"].isoformat(),
                "created_at": row["created_at"].isoformat(),
            }
            for row in commands
        ],
    }


def get_registered_device(device_id: str) -> dict | None:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT device_id, device_type, lab_id
                FROM device_registry
                WHERE device_id = %s
                """,
                (device_id,),
            )
            return cur.fetchone()


def create_device_commands(
    lab_id: str,
    action: str,
    scheduled_for: datetime,
    target_type: str,
) -> int:
    gateway_lab_filter = target_type == "gateway"
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT device_id
                FROM device_registry
                WHERE device_type = %s
                  AND (lab_id = %s OR (%s AND lab_id = '*'))
                  AND last_seen >= NOW() - INTERVAL '3 minutes'
                ORDER BY device_id
                """,
                (target_type, lab_id, gateway_lab_filter),
            )
            device_ids = [row["device_id"] for row in cur.fetchall()]
            if not device_ids:
                return 0
            created = 0
            for index, device_id in enumerate(device_ids):
                device_scheduled_for = scheduled_for
                if action == "windows_update":
                    device_scheduled_for += timedelta(minutes=index * 3)
                cur.execute(
                    """
                    INSERT INTO device_commands (
                        id, device_id, lab_id, action, scheduled_for
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (device_id, lab_id, action, scheduled_for) DO NOTHING
                    RETURNING id
                    """,
                    (uuid4(), device_id, lab_id, action, device_scheduled_for),
                )
                created += int(cur.fetchone() is not None)
            return created


def claim_due_device_commands(device_id: str) -> list[dict]:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, lab_id, action, scheduled_for
                FROM device_commands
                WHERE device_id = %s
                  AND status = 'pending'
                  AND scheduled_for <= NOW()
                ORDER BY scheduled_for, created_at
                LIMIT 10
                FOR UPDATE SKIP LOCKED
                """,
                (device_id,),
            )
            commands = cur.fetchall()
            if commands:
                cur.executemany(
                    """
                    UPDATE device_commands
                    SET status = 'running', started_at = NOW()
                    WHERE id = %s AND device_id = %s AND status = 'pending'
                    """,
                    ((command["id"], device_id) for command in commands),
                )
            return commands


def complete_device_command(
    command_id: UUID,
    device_id: str,
    status: str,
    result: str,
) -> bool:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE device_commands
                SET status = %s, result = %s, completed_at = NOW()
                WHERE id = %s
                  AND device_id = %s
                  AND status = 'running'
                RETURNING lab_id, action
                """,
                (status, result, command_id, device_id),
            )
            command = cur.fetchone()
            if command is None:
                return False
            cur.execute(
                """
                INSERT INTO device_events (device_id, event_type, details, metadata)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    device_id,
                    f"command_{status}",
                    result,
                    Jsonb({"action": command["action"], "lab_id": command["lab_id"]}),
                ),
            )
            return True
