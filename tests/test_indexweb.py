import atexit
import datetime
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

# Не даём тестам трогать рабочую базу: dbmanager читает путь до импорта.
_IMPORT_TMP = tempfile.TemporaryDirectory(prefix="schedule_tpu_test_")
atexit.register(_IMPORT_TMP.cleanup)
os.environ["TPU_DB_PATH"] = str(Path(_IMPORT_TMP.name) / "info.db")

import dbmanager
from tpu_schedule import DaySchedule, Pair, WeekSchedule


class IndexWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._old_path = dbmanager.DB_PATH
        cls._old_dir = dbmanager.DB_DIR
        cls._tmp = tempfile.TemporaryDirectory()
        dbmanager.DB_PATH = Path(cls._tmp.name) / "info.db"
        dbmanager.DB_DIR = Path(cls._tmp.name)
        dbmanager.makeDb()

        global indexWeb
        import indexWeb

        cls.indexWeb = indexWeb

    @classmethod
    def tearDownClass(cls) -> None:
        dbmanager.DB_PATH = cls._old_path
        dbmanager.DB_DIR = cls._old_dir
        cls._tmp.cleanup()

    def test_format_day_marks_window_between_pairs(self) -> None:
        day = DaySchedule(
            date=date(2026, 12, 18),
            pairs=[
                Pair("08:30\n10:05", ""),
                Pair("10:25\n12:00", "Физика (ЛК)\nИванов И. И."),
                Pair("12:40\n14:15", ""),
                Pair("14:35\n16:10", "Математика (ПР)"),
            ],
        )
        text = self.indexWeb.format_day(day, "15.03.01 Машиностроение")
        self.assertIn("2. 10:25-12:00 - Физика (ЛК)", text)
        self.assertIn("3.12:40-14:15 - Окно", text)
        self.assertNotIn("1.08:30-10:05 - Окно", text)

    def test_format_day_applies_deleted_lecture(self) -> None:
        day = DaySchedule(
            date=date(2026, 12, 18),
            pairs=[Pair("08:30\n10:05", "Физика (ЛК)\nИванов И. И.")],
        )
        text = self.indexWeb.format_day(
            day, "15.03.01 Машиностроение", {"Физика (ЛК)"}
        )
        self.assertIn("Вы удалили данный предмет.", text)

    def test_format_day_shows_holiday(self) -> None:
        day = DaySchedule(
            date=date(2027, 1, 1),
            pairs=[Pair("08:30\n10:05", "Нерабочий праздничный день")],
            holiday=True,
            holiday_text="Нерабочий праздничный день",
        )
        text = self.indexWeb.format_day(day, "15.03.01 Машиностроение")
        self.assertIn("Нерабочий праздничный день!", text)
        self.assertIn("Отдыхай😴", text)

    def test_week_to_rows_does_not_repeat_holiday(self) -> None:
        days = []
        for offset in range(6):
            current = date(2026, 12, 14) + datetime.timedelta(days=offset)
            if offset == 0:
                pairs = [
                    Pair("08:30\n10:05", "Нерабочий праздничный день"),
                    Pair("10:25\n12:00", "Нерабочий праздничный день"),
                ]
                days.append(
                    DaySchedule(
                        current,
                        pairs,
                        holiday=True,
                        holiday_text="Нерабочий праздничный день",
                    )
                )
            else:
                days.append(
                    DaySchedule(
                        current,
                        [Pair("08:30\n10:05", ""), Pair("10:25\n12:00", "Физика")],
                    )
                )
        week = WeekSchedule(date(2026, 12, 14), days)
        rows = self.indexWeb.week_to_rows(week)
        self.assertEqual(rows[0][1], "Нерабочий праздничный день")
        self.assertEqual(rows[1][1], "")
        self.assertEqual(rows[1][2], "Физика")

    def test_week_image_has_design_size(self) -> None:
        week = WeekSchedule(
            date(2026, 12, 14),
            [
                DaySchedule(
                    date(2026, 12, 14) + datetime.timedelta(days=offset),
                    [Pair("08:30\n10:05", "Физика (ЛК)")],
                )
                for offset in range(6)
            ],
        )
        image = self.indexWeb.get_schedule_week(
            week.title, self.indexWeb.week_to_image_rows(week)
        )
        self.assertEqual(image.size[0], 2400)
        self.assertGreaterEqual(image.size[1], 1500)

    def test_graduated_group_is_excluded_from_subscription(self) -> None:
        user_id = 900000001
        dbmanager.deleteUser(user_id)
        dbmanager.unmark_graduated_group("ИШНПТ", "4А22")
        try:
            dbmanager.registrate_user(
                user_id, "test", 5, "ИШНПТ", "4А22"
            )
            self.assertIn(
                user_id, [user[0] for user in dbmanager.getAllSubscribedUsers()]
            )
            self.assertIn(
                user_id, [user[0] for user in dbmanager.get_broadcast_users()]
            )

            dbmanager.mark_graduated_group("ИШНПТ", "4А22")
            self.assertTrue(dbmanager.is_graduated_group("ИШНПТ", "4А22"))
            self.assertNotIn(
                user_id, [user[0] for user in dbmanager.getAllSubscribedUsers()]
            )
            self.assertNotIn(
                user_id,
                [
                    user[0]
                    for user in dbmanager.get_broadcast_users(
                        include_unsubscribed=True
                    )
                ],
            )
            self.assertEqual(dbmanager.get_admin_stats()["subscribed"], 0)

            text, ok = self.indexWeb.webside(
                day_index=0, group="4А22", school="ИШНПТ", course=5
            )
            self.assertIsNone(ok)
            self.assertIn("выпускная", text)
        finally:
            dbmanager.unmark_graduated_group("ИШНПТ", "4А22")
            dbmanager.deleteUser(user_id)


if __name__ == "__main__":
    unittest.main()
