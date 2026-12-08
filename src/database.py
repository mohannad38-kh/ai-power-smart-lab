"""PostgreSQL persistence for the public application."""

import os
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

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
