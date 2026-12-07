"""
src/agent.py
منطق الوكيل الذكي (AI Agent Reasoning Loop):
1. Observe: قراءة حالة المختبرات، الوقت، ودرجة الحرارة.
2. Reason: كشف المحاضرات النشطة، المحاضرات القادمة خلال 15 دقيقة، وفترات الفراغ.
3. Plan: اختيار الإجراء الآمن وتوليد حزمة البروتوكولات الميدانية.
4. Human-in-the-Loop: إرسال قرارات الإيقاف والتوفير للمشرف البشري للموافقة أو الرفض.
"""

import os
from src.config import TIME_SLOTS, get_weather_hvac_policy
from src.tools import (
    get_lab_specs,
    calculate_lab_power_kw,
    calculate_impact_metrics,
    enforce_safety_guardrails,
    build_hardware_protocol_payload
)


def time_to_minutes(t_str: str) -> int:
    h, m = map(int, t_str.split(":"))
    return h * 60 + m


def evaluate_all_labs(day_schedule: dict, current_time_str: str, outside_temp_c: float) -> dict:
    now_mins = time_to_minutes(current_time_str)
    hvac_policy = get_weather_hvac_policy(outside_temp_c)

    labs_output = []
    pending_approvals = []
    total_baseline_kw = 0.0
    total_proposed_kw = 0.0

    for lab_id, slots in day_schedule.items():
        specs = get_lab_specs(lab_id)
        lecture_active = False
        upcoming_in_15m = False
        next_lecture_str = None

        for idx, slot_str in enumerate(TIME_SLOTS):
            if slots[idx] == 1:
                s_start = time_to_minutes(slot_str)
                s_end = s_start + 30
                if s_start <= now_mins < s_end:
                    lecture_active = True
                elif 0 < (s_start - now_mins) <= 15:
                    upcoming_in_15m = True
                    next_lecture_str = slot_str

        baseline_kw = calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=1.0, tv_on=True)
        total_baseline_kw += baseline_kw

        if lecture_active:
            active_kw = calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=hvac_policy["ac_active_ratio"], tv_on=True)
            total_proposed_kw += active_kw
            labs_output.append({
                "lab_id": lab_id,
                "label": specs["label"],
                "pcs_count": specs["pcs_count"],
                "ac_units": specs["ac_units"],
                "status": "LECTURE_ACTIVE",
                "status_ar": "محاضرة نشطة",
                "pcs_on": True,
                "tv_on": True,
                "ac_mode_ar": hvac_policy["mode_ar"],
                "power_kw": active_kw,
                "note_ar": "محاضرة جارية حالياً — حماية كاملة ومنع الإيقاف.",
                "protocols": None
            })

        elif upcoming_in_15m:
            prep_kw = calculate_lab_power_kw(lab_id, pcs_on=True, ac_ratio=hvac_policy["ac_active_ratio"], tv_on=True)
            total_proposed_kw += prep_kw
            protocols = build_hardware_protocol_payload(lab_id, "PRE_LECTURE_WAKE", hvac_policy)
            labs_output.append({
                "lab_id": lab_id,
                "label": specs["label"],
                "pcs_count": specs["pcs_count"],
                "ac_units": specs["ac_units"],
                "status": "PRE_LECTURE_PREP",
                "status_ar": f"تجهيز لمحاضرة {next_lecture_str}",
                "pcs_on": True,
                "tv_on": True,
                "ac_mode_ar": hvac_policy["mode_ar"],
                "power_kw": prep_kw,
                "note_ar": f"تجهيز استباقي قبل 15 دقيقة: {hvac_policy['reason_ar']}",
                "protocols": protocols
            })

        else:
            guard = enforce_safety_guardrails(lab_id, "GRACEFUL_SLEEP", lecture_active=False)
            idle_kw = calculate_lab_power_kw(lab_id, pcs_on=False, ac_ratio=0.0, tv_on=False)
            saved_kw = max(0.0, baseline_kw - idle_kw)
            total_proposed_kw += idle_kw
            impact = calculate_impact_metrics(saved_kw, duration_hours=0.5)
            protocols = build_hardware_protocol_payload(lab_id, "GRACEFUL_SLEEP", hvac_policy)

            reason_ar = (
                f"فترة فراغ في {lab_id} ({specs['pcs_count']} جهاز، {specs['ac_units']} مكيف): "
                f"اقتراح وضع السكون الآمن (Graceful Sleep) وإطفاء التكييف لتوفير {impact['saved_kwh']} kWh."
            )

            labs_output.append({
                "lab_id": lab_id,
                "label": specs["label"],
                "pcs_count": specs["pcs_count"],
                "ac_units": specs["ac_units"],
                "status": "IDLE_OPPORTUNITY",
                "status_ar": "فراغ — فرصة توفير",
                "pcs_on": False,
                "tv_on": False,
                "ac_mode_ar": "مطفأ (توفير)",
                "power_kw": idle_kw,
                "note_ar": reason_ar,
                "protocols": protocols
            })

            if guard["allowed"]:
                pending_approvals.append({
                    "id": f"SLEEP_{lab_id}_{current_time_str}",
                    "lab_id": lab_id,
                    "action_ar": f"وضع السكون الآمن (Graceful Sleep) للمختبر {lab_id}",
                    "reason_ar": reason_ar,
                    "protocols": protocols,
                    "impact": impact
                })

    saved_total_kw = max(0.0, total_baseline_kw - total_proposed_kw)
    summary = calculate_impact_metrics(saved_total_kw, duration_hours=0.5)
    summary["baseline_kw"] = round(total_baseline_kw, 2)
    summary["proposed_kw"] = round(total_proposed_kw, 2)

    return {
        "time": current_time_str,
        "temp_c": outside_temp_c,
        "hvac_policy": hvac_policy,
        "labs": labs_output,
        "pending_approvals": pending_approvals,
        "proposed_summary": summary
    }


def generate_narrative(result: dict, allow_external: bool = True) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip() if allow_external else ""
    active_n = sum(1 for x in result["labs"] if x["status"] == "LECTURE_ACTIVE")
    prep_n = sum(1 for x in result["labs"] if x["status"] == "PRE_LECTURE_PREP")
    idle_n = sum(1 for x in result["labs"] if x["status"] == "IDLE_OPPORTUNITY")

    local_summary = (
        f"الساعة {result['time']} | الحرارة الخارجية {result['temp_c']}°C ({result['hvac_policy']['mode_ar']}): "
        f"يرصد الوكيل {active_n} مختبر في محاضرة نشطة (محمية)، "
        f"و{prep_n} مختبر قيد التجهيز الاستباقي قبل المحاضرة بـ 15 دقيقة، "
        f"و{idle_n} مختبر فارغ مع اقتراح توفير داخل المحاكي بانتظار موافقة المشرف."
    )

    if not api_key or api_key == "your_api_key_here":
        return local_summary

    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            contents=f"صغ ملخصاً تنفيذياً من سطرين بالعربية لقرار وكيل الطاقة التالي:\n{local_summary}"
        )
        return resp.text.strip()
    except Exception:
        return local_summary
