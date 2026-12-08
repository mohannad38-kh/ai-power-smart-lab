"""
src/excel_parser.py
وحدة استخلاص البيانات من ملف (مصفوفة المختبرات.xlsx).
تقرأ أنماط تلوين الخلايا (XML Cell Fill Styles) بدقة وتتحقق من سلامة البيانات:
- اللون الغامق (Style IDs 2,3,4,5) => 1 (محاضرة)
- اللون الفاتح => 0 (فراغ)
"""

import csv
import io
import os
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, time

import openpyxl
from src.config import EXCEL_MATRIX_PATH, TIME_SLOTS
from src.config import LAB_IDS

DARK_STYLE_IDS = {"2", "3", "4", "5"}
COLS = ["B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q"]
SCHEDULE_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday")
DAY_NAMES = {
    "sunday": "Sunday",
    "monday": "Monday",
    "tuesday": "Tuesday",
    "tuseday": "Tuesday",
    "wednesday": "Wednesday",
    "الأحد": "Sunday",
    "الاحد": "Sunday",
    "الإثنين": "Monday",
    "الاثنين": "Monday",
    "الثلاثاء": "Tuesday",
    "الأربعاء": "Wednesday",
    "الاربعاء": "Wednesday",
}
HEADER_NAMES = {
    "day": {"day", "اليوم"},
    "lab_id": {"lab", "lab_id", "laboratory", "المختبر", "رقم المختبر"},
    "start": {"start", "start_time", "lecture_start", "بداية المحاضرة", "البداية"},
    "end": {"end", "end_time", "lecture_end", "نهاية المحاضرة", "النهاية"},
}
SLOT_MINUTES = 30
FIRST_SLOT_MINUTE = 8 * 60 + 30
LAST_SLOT_END_MINUTE = FIRST_SLOT_MINUTE + len(TIME_SLOTS) * SLOT_MINUTES


def load_schedule_from_excel(filepath: str = EXCEL_MATRIX_PATH) -> dict:
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"ملف المصفوفة غير موجود في المسار: {filepath}")

    wb = openpyxl.load_workbook(filepath, data_only=True)
    schedule = {"times": TIME_SLOTS, "days": {}}

    with zipfile.ZipFile(filepath, "r") as z:
        for idx, sheet_name in enumerate(wb.sheetnames, start=1):
            clean_day = "Tuesday" if sheet_name.lower() in ("tuseday", "tuesday") else sheet_name
            ws = wb[sheet_name]

            ws_xml = z.read(f"xl/worksheets/sheet{idx}.xml")
            root = ET.fromstring(ws_xml)
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

            cell_styles = {}
            for c_el in root.findall(".//m:c", ns):
                cell_styles[c_el.attrib.get("r")] = c_el.attrib.get("s", "0")

            day_labs = {}
            for row_idx in range(3, 24):
                lab_name = ws.cell(row_idx, 1).value
                if not lab_name:
                    continue
                slots = [
                    1 if cell_styles.get(f"{col}{row_idx}", "0") in DARK_STYLE_IDS else 0
                    for col in COLS
                ]
                day_labs[str(lab_name).strip()] = slots

            schedule["days"][clean_day] = day_labs

    return schedule


def parse_interval_schedule(filename: str, content: bytes) -> dict:
    """Parse an uploaded CSV/XLSX with day, lab, lecture start, and lecture end."""
    extension = os.path.splitext(filename.lower())[1]
    if extension == ".csv":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ValueError("ملف CSV يجب أن يكون بترميز UTF-8.") from error
        rows = list(csv.reader(io.StringIO(text)))
    elif extension == ".xlsx":
        try:
            workbook = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        except (openpyxl.utils.exceptions.InvalidFileException, zipfile.BadZipFile, OSError) as error:
            raise ValueError("ملف Excel غير صالح أو تالف.") from error
        try:
            rows = list(workbook.active.iter_rows(values_only=True))
        finally:
            workbook.close()
    else:
        raise ValueError("ارفع ملف CSV أو Excel بامتداد .csv أو .xlsx.")

    if not rows:
        raise ValueError("الملف فارغ.")

    header_indexes = _get_header_indexes(rows[0])
    schedule = {
        "times": TIME_SLOTS,
        "days": {
            day: {lab_id: [0] * len(TIME_SLOTS) for lab_id in LAB_IDS}
            for day in SCHEDULE_DAYS
        },
    }
    intervals = {}
    imported_count = 0

    for row_number, row in enumerate(rows[1:], start=2):
        if not row or all(value is None or str(value).strip() == "" for value in row):
            continue
        values = {name: row[index] if index < len(row) else None for name, index in header_indexes.items()}
        day = _parse_day(values["day"], row_number)
        lab_id = str(values["lab_id"]).strip().upper()
        if lab_id not in LAB_IDS:
            raise ValueError(f"السطر {row_number}: رمز المختبر غير معروف ({lab_id}).")
        start = _parse_time(values["start"], row_number, "بداية المحاضرة")
        end = _parse_time(values["end"], row_number, "نهاية المحاضرة")
        if start < FIRST_SLOT_MINUTE or end > LAST_SLOT_END_MINUTE:
            raise ValueError(
                f"السطر {row_number}: الوقت يجب أن يكون بين "
                f"{TIME_SLOTS[0]} و{_format_time(LAST_SLOT_END_MINUTE)}."
            )
        if start >= end:
            raise ValueError(f"السطر {row_number}: نهاية المحاضرة يجب أن تكون بعد بدايتها.")
        if (start - FIRST_SLOT_MINUTE) % SLOT_MINUTES or (end - FIRST_SLOT_MINUTE) % SLOT_MINUTES:
            raise ValueError(f"السطر {row_number}: الأوقات يجب أن تطابق فواصل 30 دقيقة.")

        key = (day, lab_id)
        for previous_start, previous_end in intervals.get(key, []):
            if start < previous_end and end > previous_start:
                raise ValueError(f"السطر {row_number}: يتداخل مع محاضرة أخرى في المختبر نفسه.")
        intervals.setdefault(key, []).append((start, end))

        start_index = (start - FIRST_SLOT_MINUTE) // SLOT_MINUTES
        end_index = (end - FIRST_SLOT_MINUTE) // SLOT_MINUTES
        schedule["days"][day][lab_id][start_index:end_index] = [1] * (end_index - start_index)
        imported_count += 1

    if not imported_count:
        raise ValueError("لم يتم العثور على أي محاضرات صالحة في الملف.")
    return schedule


def _get_header_indexes(header_row) -> dict:
    normalized = {
        str(value).strip().lower(): index
        for index, value in enumerate(header_row)
        if value is not None
    }
    indexes = {}
    for field, names in HEADER_NAMES.items():
        matching = next((normalized[name] for name in names if name in normalized), None)
        if matching is None:
            expected = "، ".join(sorted(names))
            raise ValueError(f"عنوان عمود {field} مفقود. العناوين المقبولة: {expected}.")
        indexes[field] = matching
    return indexes


def _parse_day(value, row_number: int) -> str:
    day = DAY_NAMES.get(str(value).strip().lower())
    if day is None:
        raise ValueError(f"السطر {row_number}: اليوم غير مدعوم.")
    return day


def _parse_time(value, row_number: int, field: str) -> int:
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    try:
        parsed = datetime.strptime(str(value).strip(), "%H:%M").time()
    except ValueError as error:
        raise ValueError(f"السطر {row_number}: {field} يجب أن يكون بصيغة HH:MM.") from error
    return parsed.hour * 60 + parsed.minute


def _format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
