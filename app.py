"""Flask application for the public energy-scheduling demo."""

import hmac
import json
import os
import re
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from dotenv import load_dotenv

load_dotenv()

from flask import Flask, jsonify, request, send_from_directory, session
from waitress import serve

from src.agent import evaluate_all_labs, generate_narrative
from src.config import LAB_IDS, PROJECT_ROOT, TARIFF_JOD_PER_KWH, TIME_SLOTS
from device_agent.token_utils import derive_device_token
from src.database import (
    check_database,
    claim_due_device_commands,
    complete_device_command,
    create_device_commands,
    get_registered_device,
    initialize_database,
    load_device_overview,
    load_run_summary,
    load_schedule,
    register_device,
    reset_run,
    save_schedule,
    save_decision,
    toggle_schedule_slot,
)
from src.device_control import (
    ALLOWED_ACTIONS,
    DAY_NAMES,
    JORDAN_TZ,
    build_preview_schedule,
    build_run_now_plan,
    generate_admin_assistant_reply,
    validate_command_schedule,
)
from src.excel_parser import load_schedule_from_excel, parse_interval_schedule
from src.tools import calculate_lab_power_kw, get_lab_specs

app = Flask(__name__, static_folder=str(PROJECT_ROOT / "static"))
secret_key = os.getenv("SECRET_KEY", "").strip()
if os.getenv("APP_ENV") == "production" and not secret_key:
    raise RuntimeError("SECRET_KEY must be configured for production.")
app.config.update(
    SECRET_KEY=secret_key or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("APP_ENV") == "production",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

VALID_DAYS = {"Sunday", "Monday", "Tuesday", "Wednesday"}
DEFAULT_SCHEDULE = load_schedule_from_excel()
WRITE_ENDPOINTS = {
    "api_toggle_slot",
    "api_import_schedule",
    "api_approve",
    "api_reset",
    "api_logout",
    "api_admin_assistant",
    "api_admin_device_commands",
    "api_admin_run_now",
    "api_admin_schedule_preview",
}
ADMIN_READ_ENDPOINTS = {"api_admin_devices"}
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
DEVICE_EVENT_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
DEVICE_STATUS_FIELDS = {
    "active_session",
    "power_actions_enabled",
    "power_policy",
    "updates_enabled",
    "wake_on_lan_enabled",
    "last_update_attempt",
    "reboot_required",
}


def request_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def device_api_authorized(device_id: str) -> bool:
    master_token = os.getenv("DEVICE_AGENT_TOKEN", "").strip()
    supplied_token = request.headers.get("Authorization", "")
    if len(master_token) < 32:
        return False
    scoped_token = derive_device_token(master_token, device_id)
    expected_header = f"Bearer {scoped_token}"
    return hmac.compare_digest(supplied_token.encode("utf-8"), expected_header.encode("utf-8"))


def device_api_unavailable(device_id: str):
    if len(os.getenv("DEVICE_AGENT_TOKEN", "").strip()) < 32:
        return jsonify({
            "ok": False,
            "error": "DEVICE_AGENT_TOKEN must be configured with at least 32 characters.",
        }), 503
    if not device_api_authorized(device_id):
        return jsonify({"ok": False, "error": "Device agent authentication failed."}), 401
    return None


def normalize_scheduled_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=JORDAN_TZ)
    return parsed.astimezone(JORDAN_TZ)


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.before_request
def protect_write_endpoints():
    if request.endpoint == "api_login":
        expected_token = session.get("csrf_token", "")
        supplied_token = request.headers.get("X-CSRF-Token", "")
        if not expected_token or not hmac.compare_digest(expected_token, supplied_token):
            return jsonify({"ok": False, "error": "تعذر التحقق من طلب تسجيل الدخول."}), 403
        return None
    if request.endpoint not in WRITE_ENDPOINTS:
        if request.endpoint in ADMIN_READ_ENDPOINTS and not session.get("admin_authenticated"):
            return jsonify({"ok": False, "error": "تسجيل دخول المشرف مطلوب."}), 401
        return None
    if not session.get("admin_authenticated"):
        return jsonify({"ok": False, "error": "تسجيل دخول المشرف مطلوب."}), 401
    expected_token = session.get("csrf_token", "")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not expected_token or not hmac.compare_digest(expected_token, supplied_token):
        return jsonify({"ok": False, "error": "رمز حماية الطلب غير صالح."}), 403
    return None


@app.route("/")
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/login")
def login_page():
    return send_from_directory(app.static_folder, "login.html")


@app.route("/api/session", methods=["GET"])
def api_session():
    csrf_token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
    return jsonify({
        "authenticated": bool(session.get("admin_authenticated")),
        "csrf_token": csrf_token,
    })


@app.route("/api/login", methods=["POST"])
def api_login():
    configured_username = os.getenv("ADMIN_USERNAME", "")
    configured_password = os.getenv("ADMIN_PASSWORD", "")
    if not configured_username or not configured_password:
        return jsonify({"ok": False, "error": "بيانات دخول المشرف غير مضبوطة على الخادم."}), 503

    body = request_body()
    username = body.get("username", "")
    password = body.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify({"ok": False, "error": "اسم المستخدم أو كلمة المرور غير صحيحة."}), 401
    if not (
        hmac.compare_digest(username.encode("utf-8"), configured_username.encode("utf-8"))
        and hmac.compare_digest(password.encode("utf-8"), configured_password.encode("utf-8"))
    ):
        return jsonify({"ok": False, "error": "اسم المستخدم أو كلمة المرور غير صحيحة."}), 401

    session.clear()
    session.permanent = True
    session["admin_authenticated"] = True
    session["csrf_token"] = secrets.token_urlsafe(32)
    return jsonify({"ok": True, "redirect": "/"})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/healthz", methods=["GET"])
def health_check():
    check_database()
    return jsonify({"ok": True, "database": "connected"})


@app.route("/api/schedule", methods=["GET"])
def api_schedule():
    return jsonify(load_schedule())


@app.route("/api/admin/devices", methods=["GET"])
def api_admin_devices():
    schedule = load_schedule()
    overview = load_device_overview()
    return jsonify({"ok": True, "schedule": schedule, **overview})


@app.route("/api/admin/run-now", methods=["POST"])
def api_admin_run_now():
    schedule = load_schedule()
    now = datetime.now(JORDAN_TZ)
    plan = build_run_now_plan(schedule, now)
    scheduled_for = now.replace(second=0, microsecond=0)

    queued_labs = []
    not_queued_labs = []
    command_count = 0
    control_ready = len(os.getenv("DEVICE_AGENT_TOKEN", "").strip()) >= 32
    for lab_id in plan["active_labs"] + plan["wake_labs"]:
        if not control_ready:
            not_queued_labs.append(lab_id)
            continue
        created = create_device_commands(lab_id, "wake", scheduled_for, "gateway")
        if created:
            queued_labs.append(lab_id)
            command_count += created
        else:
            not_queued_labs.append(lab_id)

    overview = load_device_overview()
    online_windows = [
        device
        for device in overview["devices"]
        if device["device_type"] == "windows" and device["online"]
    ]
    scheduled_labs = plan["active_labs"] + plan["wake_labs"]
    modeled_equipment = [
        get_lab_specs(lab_id)
        for lab_id in scheduled_labs
    ]
    modeled_kw = round(
        sum(
            calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=1.0, tv_on=True)
            for lab_id in scheduled_labs
        ),
        2,
    )
    potential_idle_saving_kw = round(
        sum(
            max(
                0.0,
                calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=1.0, tv_on=True)
                - calculate_lab_power_kw(lab_id, pcs_on=False, ac_ratio=0.0, tv_on=False),
            )
            for lab_id in plan["idle_labs"]
        ),
        2,
    )

    return jsonify({
        "ok": True,
        **plan,
        "queued_labs": queued_labs,
        "not_queued_labs": not_queued_labs,
        "queued_command_count": command_count,
        "control_ready": control_ready,
        "online_windows_before": [device["device_id"] for device in online_windows],
        "modeled_equipment_counts": {
            "pcs": sum(specs["pcs_count"] for specs in modeled_equipment),
            "air_conditioners": sum(specs["ac_units"] for specs in modeled_equipment),
            "displays": sum(specs["smart_tvs"] for specs in modeled_equipment),
        },
        "modeled_active_kw": modeled_kw,
        "estimated_active_jod_per_hour": round(modeled_kw * TARIFF_JOD_PER_KWH, 3),
        "estimated_idle_saving_jod_per_hour": round(
            potential_idle_saving_kw * TARIFF_JOD_PER_KWH,
            3,
        ),
        "cost_basis": "تقدير نموذجي حسب مواصفات وقدرات افتراضية، وليس قراءة عداد كهرباء.",
        "unsupported_equipment": ["air_conditioners", "displays"],
    })


@app.route("/api/admin/schedule-preview", methods=["POST"])
def api_admin_schedule_preview():
    body = request_body()
    day = body.get("day")
    time_value = body.get("time")
    lectures = body.get("lectures", [])
    if day not in DAY_NAMES or not isinstance(time_value, str):
        return jsonify({"ok": False, "error": "اختر اليوم والساعة للمعاينة."}), 400
    try:
        hour_text, minute_text = time_value.split(":")
        hour, minute = int(hour_text), int(minute_text)
        if (
            len(hour_text) != 2
            or len(minute_text) != 2
            or not 0 <= hour < 24
            or not 0 <= minute < 60
        ):
            raise ValueError
    except ValueError:
        return jsonify({"ok": False, "error": "صيغة الساعة غير صالحة."}), 400

    try:
        schedule, custom_schedule = build_preview_schedule(
            load_schedule(),
            day,
            lectures,
        )
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400

    now = datetime.now(JORDAN_TZ)
    days_until = (DAY_NAMES.index(day) - now.weekday()) % len(DAY_NAMES)
    preview_at = now.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    ) + timedelta(days=days_until)
    plan = build_run_now_plan(schedule, preview_at)
    scheduled_labs = plan["active_labs"] + plan["wake_labs"]
    modeled_equipment = [get_lab_specs(lab_id) for lab_id in scheduled_labs]
    modeled_kw = round(
        sum(
            calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=1.0, tv_on=True)
            for lab_id in scheduled_labs
        ),
        2,
    )
    potential_idle_saving_kw = round(
        sum(
            max(
                0.0,
                calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=1.0, tv_on=True)
                - calculate_lab_power_kw(lab_id, pcs_on=False, ac_ratio=0.0, tv_on=False),
            )
            for lab_id in plan["idle_labs"]
        ),
        2,
    )

    return jsonify({
        "ok": True,
        **plan,
        "custom_schedule": custom_schedule,
        "modeled_equipment_counts": {
            "pcs": sum(specs["pcs_count"] for specs in modeled_equipment),
            "air_conditioners": sum(specs["ac_units"] for specs in modeled_equipment),
            "displays": sum(specs["smart_tvs"] for specs in modeled_equipment),
        },
        "estimated_active_jod_per_hour": round(modeled_kw * TARIFF_JOD_PER_KWH, 3),
        "estimated_idle_saving_jod_per_hour": round(
            potential_idle_saving_kw * TARIFF_JOD_PER_KWH,
            3,
        ),
        "execution": "preview_only",
    })


@app.route("/api/admin/assistant", methods=["POST"])
def api_admin_assistant():
    question = request_body().get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        return jsonify({"ok": False, "error": "اكتب سؤالاً لا يتجاوز 2000 حرف."}), 400
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return jsonify({
            "ok": False,
            "error": "المساعد غير مفعّل: أضف GEMINI_API_KEY إلى أسرار Render.",
        }), 503
    schedule = load_schedule()
    overview = load_device_overview()
    try:
        answer = generate_admin_assistant_reply(
            question.strip(),
            schedule,
            overview,
        )
    except Exception:
        app.logger.exception("Admin AI assistant request failed.")
        return jsonify({"ok": False, "error": "تعذر الحصول على إجابة من خدمة الذكاء الاصطناعي."}), 502
    return jsonify({"ok": True, "answer": answer})


@app.route("/api/admin/device-commands", methods=["POST"])
def api_admin_device_commands():
    body = request_body()
    action = body.get("action")
    lab_id = body.get("lab_id")
    scheduled_for = normalize_scheduled_time(body.get("scheduled_for"))
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS or not isinstance(lab_id, str):
        return jsonify({"ok": False, "error": "نوع الإجراء أو المختبر غير صالح."}), 400
    if scheduled_for is None:
        return jsonify({"ok": False, "error": "موعد التنفيذ غير صالح."}), 400
    if scheduled_for.second or scheduled_for.microsecond:
        return jsonify({"ok": False, "error": "اختر موعداً مضبوطاً على بداية الدقيقة."}), 400
    now = datetime.now(JORDAN_TZ)
    if scheduled_for < now + timedelta(minutes=1) or scheduled_for > now + timedelta(days=14):
        return jsonify({"ok": False, "error": "اختر موعداً بعد دقيقة وحتى 14 يوماً من الآن."}), 400
    schedule = load_schedule()
    policy_error = validate_command_schedule(action, lab_id, scheduled_for, schedule)
    if policy_error:
        return jsonify({"ok": False, "error": policy_error}), 400

    target_type = "gateway" if action == "wake" else "windows"
    created = create_device_commands(lab_id, action, scheduled_for, target_type)
    if created == 0:
        return jsonify({
            "ok": False,
            "error": "لا توجد أجهزة متصلة ومصرح بها لهذا المختبر، أو أن الأمر نفسه مجدول مسبقاً.",
        }), 409
    return jsonify({"ok": True, "scheduled_count": created})


@app.route("/api/device/heartbeat", methods=["POST"])
def api_device_heartbeat():
    body = request_body()
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.fullmatch(device_id):
        return jsonify({"ok": False, "error": "Device id is invalid."}), 400
    auth_error = device_api_unavailable(device_id)
    if auth_error:
        return auth_error
    device_type = body.get("device_type")
    lab_id = body.get("lab_id")
    status = body.get("status", {})
    agent_version = body.get("agent_version", "")
    events = body.get("events", [])
    if (
        not isinstance(device_type, str)
        or device_type not in {"gateway", "windows"}
        or not isinstance(lab_id, str)
        or not isinstance(status, dict)
        or not isinstance(agent_version, str)
        or len(agent_version) > 50
        or not isinstance(events, list)
        or len(events) > 10
    ):
        return jsonify({"ok": False, "error": "Device heartbeat is malformed."}), 400
    if (device_type == "gateway" and lab_id != "*") or (
        device_type == "windows" and lab_id not in LAB_IDS
    ):
        return jsonify({"ok": False, "error": "Device lab assignment is invalid."}), 400
    registered = get_registered_device(device_id)
    if registered is not None and (
        registered["device_type"] != device_type or registered["lab_id"] != lab_id
    ):
        return jsonify({"ok": False, "error": "Device identity and lab assignment cannot be changed."}), 409
    if set(status) - DEVICE_STATUS_FIELDS or len(json.dumps(status)) > 2000:
        return jsonify({"ok": False, "error": "Device status contains unsupported fields."}), 400
    if "active_session" in status and not isinstance(status["active_session"], bool):
        return jsonify({"ok": False, "error": "active_session must be boolean."}), 400
    if "updates_enabled" in status and not isinstance(status["updates_enabled"], bool):
        return jsonify({"ok": False, "error": "updates_enabled must be boolean."}), 400
    for field in ("power_actions_enabled", "wake_on_lan_enabled"):
        if field in status and not isinstance(status[field], bool):
            return jsonify({"ok": False, "error": f"{field} must be boolean."}), 400
    if "reboot_required" in status and not isinstance(status["reboot_required"], bool):
        return jsonify({"ok": False, "error": "reboot_required must be boolean."}), 400
    if "last_update_attempt" in status and status["last_update_attempt"] is not None and (
        not isinstance(status["last_update_attempt"], str)
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", status["last_update_attempt"])
    ):
        return jsonify({"ok": False, "error": "last_update_attempt must be an ISO date."}), 400
    power_policy = status.get("power_policy")
    if power_policy is not None and (
        not isinstance(power_policy, str)
        or power_policy not in {"keep_on", "sleep", "shutdown"}
    ):
        return jsonify({"ok": False, "error": "Unsupported power policy."}), 400

    normalized_events = []
    for event in events:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("event_type"), str)
            or not DEVICE_EVENT_PATTERN.fullmatch(event["event_type"])
            or not isinstance(event.get("details", ""), str)
            or len(event.get("details", "")) > 500
            or not isinstance(event.get("metadata", {}), dict)
            or len(json.dumps(event.get("metadata", {}))) > 1000
        ):
            return jsonify({"ok": False, "error": "Device event is malformed."}), 400
        normalized_events.append({
            "event_type": event["event_type"],
            "details": event.get("details", ""),
            "metadata": event.get("metadata", {}),
        })
    if not register_device(
        device_id, device_type, lab_id, status, agent_version, normalized_events
    ):
        return jsonify({"ok": False, "error": "Device identity and lab assignment cannot be changed."}), 409
    return jsonify({"ok": True})


@app.route("/api/device/commands/poll", methods=["GET"])
def api_device_commands_poll():
    device_id = request.args.get("device_id", "")
    if not DEVICE_ID_PATTERN.fullmatch(device_id):
        return jsonify({"ok": False, "error": "Device id is invalid."}), 400
    auth_error = device_api_unavailable(device_id)
    if auth_error:
        return auth_error
    if get_registered_device(device_id) is None:
        return jsonify({"ok": False, "error": "Device must send a heartbeat before polling."}), 404
    commands = claim_due_device_commands(device_id)
    return jsonify({
        "ok": True,
        "commands": [
            {
                **command,
                "id": str(command["id"]),
                "scheduled_for": command["scheduled_for"].isoformat(),
            }
            for command in commands
        ],
    })


@app.route("/api/device/commands/<command_id>/result", methods=["POST"])
def api_device_command_result(command_id):
    try:
        normalized_id = UUID(command_id)
    except ValueError:
        return jsonify({"ok": False, "error": "Command id is invalid."}), 400
    body = request_body()
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.fullmatch(device_id):
        return jsonify({"ok": False, "error": "Device id is invalid."}), 400
    auth_error = device_api_unavailable(device_id)
    if auth_error:
        return auth_error
    status = body.get("status")
    result = body.get("result", "")
    if (
        not isinstance(status, str)
        or status not in {"completed", "failed", "skipped"}
        or not isinstance(result, str)
        or len(result) > 500
    ):
        return jsonify({"ok": False, "error": "Command result is malformed."}), 400
    if not complete_device_command(normalized_id, device_id, status, result):
        return jsonify({"ok": False, "error": "Command was not running for this device."}), 409
    return jsonify({"ok": True})


@app.route("/api/schedule/toggle", methods=["POST"])
def api_toggle_slot():
    body = request_body()
    day = body.get("day")
    lab_id = body.get("lab_id")
    slot_idx = body.get("slot_idx")

    if day not in VALID_DAYS or lab_id not in LAB_IDS:
        return jsonify({"ok": False, "error": "يوم أو مختبر غير صالح"}), 400
    if not isinstance(slot_idx, int) or not (0 <= slot_idx < len(TIME_SLOTS)):
        return jsonify({"ok": False, "error": "فترة زمنية غير صالحة"}), 400

    try:
        value = toggle_schedule_slot(day, lab_id, slot_idx)
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 404
    return jsonify({"ok": True, "value": value})


@app.route("/api/schedule/import", methods=["POST"])
def api_import_schedule():
    uploaded_file = request.files.get("schedule")
    if uploaded_file is None or not uploaded_file.filename:
        return jsonify({"ok": False, "error": "اختر ملف CSV أو Excel أولاً."}), 400
    try:
        schedule = parse_interval_schedule(uploaded_file.filename, uploaded_file.read())
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    save_schedule(schedule)
    return jsonify({"ok": True, "imported": True})


def parse_evaluation_input(body: dict):
    day = body.get("day", "Sunday")
    time_str = str(body.get("time", "08:15")).strip()
    try:
        datetime.strptime(time_str, "%H:%M")
    except ValueError:
        return None, None, None, ("صيغة الوقت غير صحيحة", 400)
    if day not in VALID_DAYS:
        return None, None, None, ("اليوم غير مدعوم", 400)
    try:
        temp_c = float(body.get("temp_c", 32.0))
    except (TypeError, ValueError):
        return None, None, None, ("درجة الحرارة غير صالحة", 400)
    if not -10 <= temp_c <= 55:
        return None, None, None, ("درجة الحرارة خارج النطاق المدعوم", 400)
    return day, time_str, temp_c, None


@app.route("/api/evaluate", methods=["POST"])
def api_evaluate():
    body = request_body()
    day, time_str, temp_c, error = parse_evaluation_input(body)
    if error:
        message, status = error
        return jsonify({"ok": False, "error": message}), status

    schedule = load_schedule()
    result = evaluate_all_labs(schedule["days"][day], time_str, temp_c)
    result["narrative"] = generate_narrative(
        result,
        allow_external=bool(session.get("admin_authenticated")),
    )
    result["executed_savings"], result["audit_logs"] = load_run_summary()
    return jsonify(result)


@app.route("/api/approve", methods=["POST"])
def api_approve():
    body = request_body()
    decision = body.get("decision")
    if decision not in {"APPROVE", "REJECT"}:
        return jsonify({"ok": False, "error": "قرار غير صالح"}), 400

    day, time_str, temp_c, error = parse_evaluation_input(body)
    if error:
        message, status = error
        return jsonify({"ok": False, "error": message}), status

    item_id = body.get("item_id")
    schedule = load_schedule()
    evaluation = evaluate_all_labs(schedule["days"][day], time_str, temp_c)
    item = next(
        (candidate for candidate in evaluation["pending_approvals"] if candidate["id"] == item_id),
        None,
    )
    if item is None:
        return jsonify({"ok": False, "error": "الاقتراح لم يعد صالحاً؛ أعد التقييم."}), 409

    impact = item["impact"] if decision == "APPROVE" else {}
    action_key = f"{day}|{time_str}|{item['lab_id']}"
    saved = save_decision(
        action_key=action_key,
        lab_id=item["lab_id"],
        decision=decision,
        action=item["action_ar"],
        reason=item["reason_ar"] if decision == "APPROVE" else "رفض المشرف الإجراء.",
        impact=impact,
    )
    if not saved:
        return jsonify({"ok": False, "error": "تم اتخاذ قرار لهذا الاقتراح مسبقاً."}), 409

    summary, audit_logs = load_run_summary()
    return jsonify({"ok": True, "executed_savings": summary, "audit_logs": audit_logs})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    reset_run()
    return jsonify({"ok": True})


if __name__ == "__main__":
    initialize_database(DEFAULT_SCHEDULE)
    port = int(os.getenv("PORT", "5000"))
    print(f"Ai power -> http://127.0.0.1:{port}")
    serve(app, host="0.0.0.0", port=port)
