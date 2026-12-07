"""
src/excel_parser.py
وحدة استخلاص البيانات من ملف (مصفوفة المختبرات.xlsx).
تقرأ أنماط تلوين الخلايا (XML Cell Fill Styles) بدقة وتتحقق من سلامة البيانات:
- اللون الغامق (Style IDs 2,3,4,5) => 1 (محاضرة)
- اللون الفاتح => 0 (فراغ)
"""

import os
import zipfile
import xml.etree.ElementTree as ET
import openpyxl
from src.config import EXCEL_MATRIX_PATH, TIME_SLOTS

DARK_STYLE_IDS = {"2", "3", "4", "5"}
COLS = ["B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q"]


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
