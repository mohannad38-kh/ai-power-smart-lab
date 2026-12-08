import io
import os
import unittest
from datetime import time
from unittest.mock import patch

from openpyxl import Workbook

from src.config import LAB_IDS, TIME_SLOTS
from src.excel_parser import parse_interval_schedule


class ScheduleImportParserTests(unittest.TestCase):
    def test_csv_import_maps_intervals_to_half_hour_slots(self):
        content = (
            b"day,lab,start,end\n"
            b"Sunday,C1,08:30,09:30\n"
            b"Tuesday,C10,15:30,16:30\n"
        )

        schedule = parse_interval_schedule("schedule.csv", content)

        self.assertEqual(schedule["times"], TIME_SLOTS)
        self.assertEqual(schedule["days"]["Sunday"]["C1"][:3], [1, 1, 0])
        self.assertEqual(schedule["days"]["Tuesday"]["C10"][-2:], [1, 1])
        self.assertEqual(schedule["days"]["Monday"]["C1"], [0] * len(TIME_SLOTS))

    def test_arabic_headers_and_day_names_are_supported(self):
        content = "اليوم,المختبر,بداية المحاضرة,نهاية المحاضرة\nالأحد,C2,09:00,10:00\n".encode()

        schedule = parse_interval_schedule("schedule.csv", content)

        self.assertEqual(schedule["days"]["Sunday"]["C2"][:3], [0, 1, 1])

    def test_xlsx_import_reads_time_cells(self):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["day", "lab", "start", "end"])
        worksheet.append(["Monday", "C3", time(10, 0), time(11, 0)])
        stream = io.BytesIO()
        workbook.save(stream)

        schedule = parse_interval_schedule("schedule.xlsx", stream.getvalue())

        self.assertEqual(schedule["days"]["Monday"]["C3"][3:5], [1, 1])

    def test_overlapping_lectures_are_rejected(self):
        content = (
            b"day,lab,start,end\n"
            b"Sunday,C1,08:30,10:00\n"
            b"Sunday,C1,09:30,10:30\n"
        )

        with self.assertRaisesRegex(ValueError, "يتداخل"):
            parse_interval_schedule("schedule.csv", content)

    def test_invalid_lab_and_unaligned_time_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "رمز المختبر"):
            parse_interval_schedule(
                "schedule.csv",
                b"day,lab,start,end\nSunday,C99,08:30,09:30\n",
            )
        with self.assertRaisesRegex(ValueError, "30 دقيقة"):
            parse_interval_schedule(
                "schedule.csv",
                b"day,lab,start,end\nSunday,C1,08:45,09:30\n",
            )

    def test_missing_columns_and_unsupported_files_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "عنوان عمود"):
            parse_interval_schedule("schedule.csv", b"day,lab\nSunday,C1\n")
        with self.assertRaisesRegex(ValueError, "CSV أو Excel"):
            parse_interval_schedule("schedule.txt", b"")


class ScheduleImportApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["ADMIN_USERNAME"] = "schedule-admin"
        os.environ["ADMIN_PASSWORD"] = "schedule-password"
        os.environ["APP_ENV"] = "development"
        os.environ["SECRET_KEY"] = "schedule-test-secret"
        import app as application

        cls.application = application

    def setUp(self):
        self.application.app.config["TESTING"] = True
        self.client = self.application.app.test_client()

    def _login_headers(self):
        csrf_token = self.client.get("/api/session").get_json()["csrf_token"]
        login = self.client.post(
            "/api/login",
            json={"username": "schedule-admin", "password": "schedule-password"},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(login.status_code, 200)
        csrf_token = self.client.get("/api/session").get_json()["csrf_token"]
        return {"X-CSRF-Token": csrf_token}

    def test_schedule_import_requires_admin_login(self):
        response = self.client.post(
            "/api/schedule/import",
            data={"schedule": (io.BytesIO(b""), "schedule.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 401)

    def test_schedule_import_requires_valid_csrf_token(self):
        self._login_headers()
        content = b"day,lab,start,end\nSunday,C1,08:30,09:00\n"
        with patch.object(self.application, "save_schedule") as save_schedule:
            response = self.client.post(
                "/api/schedule/import",
                data={"schedule": (io.BytesIO(content), "schedule.csv")},
                headers={"X-CSRF-Token": "invalid"},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 403)
        save_schedule.assert_not_called()

    def test_admin_import_saves_a_validated_schedule(self):
        headers = self._login_headers()
        content = b"day,lab,start,end\nSunday,C1,08:30,09:00\n"
        with patch.object(self.application, "save_schedule") as save_schedule:
            response = self.client.post(
                "/api/schedule/import",
                data={"schedule": (io.BytesIO(content), "schedule.csv")},
                headers=headers,
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["imported"])
        imported = save_schedule.call_args.args[0]
        self.assertEqual(imported["days"]["Sunday"]["C1"][0], 1)
        self.assertEqual(imported["days"]["Sunday"]["C1"][1], 0)
        self.assertEqual(len(imported["days"]["Sunday"]), len(LAB_IDS))

    def test_invalid_schedule_is_not_saved(self):
        headers = self._login_headers()
        content = b"day,lab,start,end\nSunday,C99,08:30,09:00\n"
        with patch.object(self.application, "save_schedule") as save_schedule:
            response = self.client.post(
                "/api/schedule/import",
                data={"schedule": (io.BytesIO(content), "schedule.csv")},
                headers=headers,
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 400)
        save_schedule.assert_not_called()


if __name__ == "__main__":
    unittest.main()
