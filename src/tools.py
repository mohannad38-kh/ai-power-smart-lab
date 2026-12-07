"""
src/tools.py
أدوات التنفيذ والحماية وحساب الأثر للوكيل الذكي (Agent Tools & Guardrails):
1. قيود حماية صارمة (Guardrails): تمنع لمس السيرفرات الـ 12، تمنع إطفاء محاضرة شغالة، وتمنع القطع الكهربائي المباشر.
2. طبقة المحاكاة للتنفيذ الميداني (Hardware Bridge Blueprint): توضح كيف يترجم القرار إلى Wake-on-LAN / Sleep / IR-BACnet.
"""

from datetime import datetime
from src.config import (
    DEFAULT_LAB_SPECS, CUSTOM_LAB_SPECS, POWER_KW,
    TARIFF_JOD_PER_KWH, CO2_KG_PER_KWH, PROTECTED_INFRASTRUCTURE
)


def get_lab_specs(lab_id: str) -> dict:
    specs = DEFAULT_LAB_SPECS.copy()
    if lab_id in CUSTOM_LAB_SPECS:
        specs.update(CUSTOM_LAB_SPECS[lab_id])
    return specs


def calculate_lab_power_kw(lab_id: str, pcs_on: bool, ac_ratio: float, tv_on: bool) -> float:
    specs = get_lab_specs(lab_id)
    pcs_kw = specs["pcs_count"] * (POWER_KW["pc_active"] if pcs_on else POWER_KW["pc_sleep"])
    ac_kw = specs["ac_units"] * POWER_KW["ac_unit_full"] * ac_ratio
    tv_kw = specs["smart_tvs"] * (POWER_KW["smart_tv"] if tv_on else 0.0)
    return round(pcs_kw + ac_kw + tv_kw, 2)


def calculate_impact_metrics(saved_kw: float, duration_hours: float = 0.5) -> dict:
    kwh = round(saved_kw * duration_hours, 3)
    jod = round(kwh * TARIFF_JOD_PER_KWH, 3)
    co2 = round(kwh * CO2_KG_PER_KWH, 3)
    return {
        "saved_kw": round(saved_kw, 2),
        "saved_kwh": kwh,
        "saved_jod": jod,
        "saved_co2_kg": co2
    }


def enforce_safety_guardrails(target_id: str, action_type: str, lecture_active: bool) -> dict:
    """بوابة الحماية الهندسية (تعمل قبل أي قرار ولا يمكن تجاوزها)."""
    if target_id.upper().startswith("SERVER") or target_id == "CORE_SERVERS":
        return {
            "allowed": False,
            "code": "ERR_PROTECTED_SERVER",
            "reason": f"خط أحمر: {PROTECTED_INFRASTRUCTURE['servers_count']} سيرفر مركزي محمي 24/7."
        }
    if action_type == "HARD_POWER_CUT":
        return {
            "allowed": False,
            "code": "ERR_UNSAFE_POWER_CUT",
            "reason": "مرفوض هندسياً: القطع الكهربائي المباشر يتلف وحدات التغذية (PSU). يُستخدم Graceful Sleep فقط."
        }
    if action_type == "GRACEFUL_SLEEP" and lecture_active:
        return {
            "allowed": False,
            "code": "ERR_ACTIVE_LECTURE",
            "reason": "مرفوض تشغيلياً: توجد محاضرة نشطة حالياً في المختبر."
        }
    return {"allowed": True, "code": "OK", "reason": "مطابق لقيود السلامة."}


def build_hardware_protocol_payload(lab_id: str, action_type: str, hvac_policy: dict) -> dict:
    """
    توليد حزم الأوامر الميدانية التي تُرسل للأجهزة الحقيقية عند الربط الفعلي في الجامعة:
    - الحواسيب: Wake-on-LAN (Magic Packet UDP:9) أو SSH/WinRM Sleep
    - المكيفات: أمر MQTT / IR Blaster / BACnet
    - الشاشة الذكية: أمر HDMI-CEC / Smart Relay
    """
    specs = get_lab_specs(lab_id)
    if action_type == "PRE_LECTURE_WAKE":
        return {
            "pcs_protocol": f"Wake-on-LAN (Magic Packet UDP:9) -> إيقاظ {specs['pcs_count']} جهاز",
            "hvac_protocol": f"MQTT/IR -> ضبط {specs['ac_units']} مكيف على {hvac_policy['target_temp']}°C ({hvac_policy['mode']})",
            "tv_protocol": f"LAN/CEC -> تشغيل {specs['smart_tvs']} شاشة ذكية"
        }
    return {
        "pcs_protocol": f"Agent Service (WinRM/SSH) -> وضع السكون الآمن (Graceful Sleep) لـ {specs['pcs_count']} جهاز",
        "hvac_protocol": f"MQTT/IR -> إيقاف {specs['ac_units']} مكيف",
        "tv_protocol": f"LAN/CEC -> وضع الاستعداد للشاشة الذكية"
    }


def append_audit_log(audit_log: list, lab_id: str, action: str, status: str, reason: str, metrics: dict):
    audit_log.append({
        "timestamp": datetime.now().strftime("%H:%M:%S"),
        "lab_id": lab_id,
        "action": action,
        "status": status,
        "reason": reason,
        "metrics": metrics
    })
