import base64
import unittest
from datetime import date

from tpu_schedule import (
    ScheduleUnavailableError,
    infer_course_from_group,
    normalize_group,
    parse_day_html,
    xor_decrypt,
)


def _encrypt(text: str, key: str) -> str:
    encoded = "".join(
        chr(ord(char) ^ ord(key[index % len(key)]))
        for index, char in enumerate(text)
    )
    return base64.b64encode(encoded.encode("utf-8")).decode("ascii")


class TpuScheduleTests(unittest.TestCase):
    def test_normalize_group_uses_site_alphabet(self) -> None:
        self.assertEqual(normalize_group(" 4a52 "), "4А52")
        self.assertEqual(normalize_group("1А52"), "1А52")

    def test_infer_course_from_group_code(self) -> None:
        today = date(2026, 12, 18)
        self.assertEqual(infer_course_from_group("4А52", today), 2)
        self.assertEqual(infer_course_from_group("3А61", today), 1)
        self.assertEqual(infer_course_from_group("4А31", today), 4)
        self.assertEqual(infer_course_from_group("4А50Ш1", today), 2)
        self.assertEqual(infer_course_from_group("З-1Б61", today), 1)
        self.assertEqual(infer_course_from_group("4АМ61", today), 1)
        self.assertIsNone(infer_course_from_group("6СК020", today))
        self.assertIsNone(infer_course_from_group("0741", today))

    def test_xor_decrypt_real_site_sample(self) -> None:
        key = "awTfMVAv48cHOdAm"
        self.assertEqual(
            xor_decrypt("0YHRh9Gj0KZj0anQgdGM0bYW0ZfRttG10KfRvUM=", key),
            "Разр.пркт.докум.",
        )
        self.assertEqual(
            xor_decrypt(
                "0YHRh9Gj0KbRvdGn0b/QtNCO0IhD0bfQj9Ga0bTRl9Cj0YrRqtGfbdGi0b/RjNG30ITRltG10I3RlNCH0ZXRmQ==",
                key,
            ),
            "Разработка проектной документации",
        )

    def test_parse_day_extracts_text_and_room(self) -> None:
        html = """
        <table class="table table-bordered timetable">
          <thead>
            <tr>
              <th>Время</th>
              <th>18.12.26<br>пятница</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td title="08:30 - 10:05">08:30<div class="text-muted">10:05</div></td>
              <td>
                <div><span>Физика</span> (<b>ЛК</b>)</div>
                <div><a href="#">Иванов И. И.</a></div>
                <div>к. <a href="#">3</a>, ауд. <a href="#">215</a></div>
              </td>
            </tr>
            <tr>
              <td title="10:25 - 12:00">10:25<div class="text-muted">12:00</div></td>
              <td></td>
            </tr>
          </tbody>
        </table>
        """
        day = parse_day_html(html, date(2026, 12, 18), None)
        self.assertFalse(day.holiday)
        self.assertEqual(day.pairs[0].time, "08:30\n10:05")
        self.assertEqual(
            day.pairs[0].lesson,
            "Физика (ЛК)\nИванов И. И.\nк. 3, ауд. 215",
        )
        self.assertEqual(day.pairs[1].lesson, "")

    def test_parse_day_handles_rowspan_holiday(self) -> None:
        html = """
        <table class="timetable">
          <thead><tr><th>Время</th><th>01.01.27<br>пятница</th></tr></thead>
          <tbody>
            <tr>
              <td>08:30<div>10:05</div></td>
              <td rowspan="2" class="free-day">Нерабочий праздничный день</td>
            </tr>
            <tr><td>10:25<div>12:00</div></td></tr>
          </tbody>
        </table>
        """
        day = parse_day_html(html, date(2027, 1, 1), None)
        self.assertTrue(day.holiday)
        self.assertEqual(day.holiday_text, "Нерабочий праздничный день")
        self.assertEqual(len(day.pairs), 2)
        self.assertEqual(day.pairs[1].lesson, "Нерабочий праздничный день")

    def test_parse_day_decrypts_subjects(self) -> None:
        key = "test-key-123"
        encrypted = _encrypt("Физика", key)
        html = f"""
        <table class="timetable">
          <thead><tr><th>Время</th><th>18.12.26<br>пятница</th></tr></thead>
          <tbody>
            <tr>
              <td>08:30<div>10:05</div></td>
              <td><div><span class="encrypt" data-encrypt="{encrypted}">x</span></div></td>
            </tr>
          </tbody>
        </table>
        """
        day = parse_day_html(html, date(2026, 12, 18), key)
        self.assertEqual(day.pairs[0].lesson, "Физика")

    def test_parse_day_requires_key_for_encrypted_html(self) -> None:
        html = """
        <table class="timetable">
          <thead><tr><th>Время</th><th>18.12.26</th></tr></thead>
          <tbody>
            <tr>
              <td>08:30</td>
              <td><span class="encrypt" data-encrypt="abc">x</span></td>
            </tr>
          </tbody>
        </table>
        """
        with self.assertRaises(ScheduleUnavailableError):
            parse_day_html(html, date(2026, 12, 18), None)


if __name__ == "__main__":
    unittest.main()
