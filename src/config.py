"""
src/config.py
ملف الإعدادات والثوابت الهندسية للمشروع.
تم فصله بالكامل لتسهيل تعديل أي رقم أمام لجنة التحكيم دون المساس بمنطق الوكيل.
"""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXCEL_MATRIX_PATH = os.getenv(
    "SCHEDULE_FILE",
    str(PROJECT_ROOT / "data" / "مصفوفة المختبرات.xlsx")
)

# الفترات الزمنية المعتمدة في جدول الجامعة (كل 30 دقيقة)
TIME_SLOTS = [
    "08:30", "09:00", "09:30", "10:00", "10:30", "11:00", "11:30", "12:00",
    "12:30", "13:00", "13:30", "14:00", "14:30", "15:00", "15:30", "16:00"
]

# المختبرات الـ 21 حسب مصفوفة المختبرات المعتمدة
LAB_IDS = [
    "C1", "C2", "C3", "C4", "C5", "C6", "C7",
    "C10", "C11", "C12", "C14", "C15", "C16", "C17",
    "C18", "C19", "C20", "C21", "C22", "C23", "C24"
]

# المواصفات الافتراضية للمختبر القياسي
DEFAULT_LAB_SPECS = {
    "pcs_count": 30,
    "ac_units": 2,
    "smart_tvs": 1,
    "label": "مختبر حاسوب قياسي"
}

# تخصيص مختبر الامتحانات الكبير (C24)
CUSTOM_LAB_SPECS = {
    "C24": {
        "pcs_count": 130,
        "ac_units": 4,
        "smart_tvs": 2,
        "label": "مختبر الامتحانات الرئيسي (130 جهاز)"
    }
}

# استهلاك القدرة الكهربائية بالكيلوواط (kW)
POWER_KW = {
    "pc_active": 0.18,      # 180 واط للجهاز الواحد أثناء العمل
    "pc_sleep": 0.01,       # 10 واط في وضع السكون الآمن (Graceful Sleep)
    "ac_unit_full": 2.20,   # 2.2 كيلوواط للمكيف الواحد
    "ac_unit_eco": 1.10,    # 1.1 كيلوواط في الوضع الاقتصادي
    "smart_tv": 0.15        # 150 واط للشاشة الذكية
}

# البنية التحتية المحمية 24/7 (خط أحمر برمجي وهندسي)
PROTECTED_INFRASTRUCTURE = {
    "servers_count": 12,
    "servers_power_kw": 18.0,
    "policy": "STRICT_NO_TOUCH_24_7"
}

# ثوابت التعرفة الكهربائية والانبعاثات في الأردن
TARIFF_JOD_PER_KWH = 0.12
CO2_KG_PER_KWH = 0.48
PRE_LECTURE_LEAD_MINUTES = 15


def get_weather_hvac_policy(temp_c: float) -> dict:
    """تحديد استراتيجية تشغيل التكييف قبل المحاضرة بـ 15 دقيقة حسب الطقس."""
    if temp_c >= 29.0:
        return {
            "mode": "PRE_COOLING",
            "mode_ar": "تبريد مسبق (مكيفان)",
            "target_temp": 22,
            "ac_active_ratio": 1.0,
            "reason_ar": f"الجو حار ({temp_c}°C): تشغيل المكيفين قبل 15 دقيقة لتبريد القاعة إلى 22°C."
        }
    elif temp_c <= 15.0:
        return {
            "mode": "PRE_HEATING",
            "mode_ar": "تدفئة مسبقة (مكيفان)",
            "target_temp": 21,
            "ac_active_ratio": 1.0,
            "reason_ar": f"الجو بارد ({temp_c}°C): تشغيل التدفئة المسبقة قبل 15 دقيقة لضبط الحرارة عند 21°C."
        }
    else:
        return {
            "mode": "ECO_VENTILATION",
            "mode_ar": "وضع اقتصادي (مكيف واحد)",
            "target_temp": 24,
            "ac_active_ratio": 0.5,
            "reason_ar": f"الجو معتدل ({temp_c}°C): تشغيل مكيف واحد فقط لتوفير 50% من استهلاك التكييف."
        }
