"""Flask application for the public energy-scheduling demo."""

import hmac
import os
import secrets
from datetime import datetime, timedelta

from dotenv import load_dotenv

load_dotenv()

from flask import Flask, jsonify, request, send_from_directory, session
from waitress import serve

from src.agent import evaluate_all_labs, generate_narrative
from src.config import LAB_IDS, PROJECT_ROOT, TIME_SLOTS
from src.database import (
    check_database,
    initialize_database,
    load_run_summary,
    load_schedule,
    reset_run,
    save_schedule,
    save_decision,
    toggle_schedule_slot,
)
from src.excel_parser import load_schedule_from_excel, parse_interval_schedule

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
WRITE_ENDPOINTS = {"api_toggle_slot", "api_import_schedule", "api_approve", "api_reset", "api_logout"}


def request_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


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
