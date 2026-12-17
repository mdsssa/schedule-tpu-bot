"""Клиент расписания ТПУ (ro-rasp.tpu.ru).

Модуль полностью заменяет Selenium: сайт отдаёт обычный HTML, а имена
предметов в таблице зашифрованы простым XOR + base64. Ключ можно получить
у самого сайта через POST /data/encrypt/decrypt.html. Здесь же есть
разбор таблицы, кеширование и понятные исключения.
"""

from __future__ import annotations

import base64
import html as html_lib
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Final
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from schoolsXpathes import school_departments
from tpu_norm import group_key as _group_key
from tpu_norm import normalize_group, normalize_school

LOGGER = logging.getLogger(__name__)

BASE_URL: Final = "https://ro-rasp.tpu.ru"
DEFAULT_TIMEOUT: Final = (10, 30)
AJAX_HEADERS: Final = {
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}

WEEKDAYS_RU: Final = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
WEEKDAYS_RU_TITLE: Final = tuple(day.capitalize() for day in WEEKDAYS_RU)
MONTHS_GENITIVE: Final = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

_MONTHS_SHORT = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "мая": 5,
    "май": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "сент": 9,
    "окт": 10,
    "ноя": 11,
    "нояб": 11,
    "дек": 12,
}
_SEARCH_SCHOOL_ALIASES = {
    "бизнес-школа": {"бш", "бизнес школа", "бизнес-школа"},
    "ишинэс": {"ишинэс"},
    "ишитр": {"ишитр"},
    "ишнкб": {"ишнкб"},
    "ишнпт": {"ишнпт"},
    "ишпр": {"ишпр"},
    "ишэ": {"ишэ"},
    "иятш": {"иятш"},
    "ишфвп": {"ишфвп"},
    "ишхбмт": {"ишхбмт"},
    "ун": {"ун"},
    "уод": {"уод"},
    "шон": {"шон"},
}


class TpuScheduleError(RuntimeError):
    """Базовая ошибка получения расписания."""


class ScheduleUnavailableError(TpuScheduleError):
    """Сайт недоступен или вернул неожиданный ответ."""


class GroupNotFoundError(TpuScheduleError):
    """Школа/курс/группа не найдены на сайте."""


@dataclass(frozen=True)
class GroupInfo:
    group: str
    course: int
    school: str
    group_id: int
    speciality: str = ""


@dataclass(frozen=True)
class Pair:
    time: str
    lesson: str


@dataclass
class DaySchedule:
    date: date
    pairs: list[Pair]
    holiday: bool = False
    holiday_text: str = ""

    @property
    def weekday(self) -> int:
        return self.date.weekday()

    @property
    def is_empty(self) -> bool:
        return not any(pair.lesson for pair in self.pairs)

    def lesson_names(self) -> list[str]:
        result: list[str] = []
        for pair in self.pairs:
            name = pair.lesson.splitlines()[0].strip() if pair.lesson else ""
            if name and name not in result:
                result.append(name)
        return result


@dataclass
class WeekSchedule:
    monday: date
    days: list[DaySchedule]

    @property
    def title(self) -> str:
        return format_week_title(self.monday)


def _academic_start_monday(year: int) -> date:
    september_first = date(year, 9, 1)
    return september_first - timedelta(days=september_first.weekday())


def infer_course_from_group(
    group: str | None, today: date | None = None
) -> int | None:
    """Пытается определить курс по коду группы.

    В кодах ТПУ после буквы идёт цифра года поступления: 4А52 -> 2025,
    3А61 -> 2026. Курс считается от текущего учебного года. Это только
    подсказка для выбора вкладки сайта, окончательный ответ даёт сам сайт.
    """
    normalized = normalize_group(group)
    match = re.search(r"[А-ЯЁ]+(\d)", normalized)
    if not match:
        return None
    admission_digit = int(match.group(1))
    today = today or date.today()
    start_year = (
        today.year
        if today >= _academic_start_monday(today.year)
        else today.year - 1
    )
    # Последний год не позже текущего, оканчивающийся на ту же цифру.
    admission_year = start_year - ((start_year - admission_digit) % 10)
    course = start_year - admission_year + 1
    return course if 1 <= course <= 6 else None


def format_week_title(monday: date) -> str:
    monday = monday - timedelta(days=monday.weekday())
    saturday = monday + timedelta(days=5)
    return (
        f"{WEEKDAYS_RU[monday.weekday()]}, {monday.day} "
        f"{MONTHS_GENITIVE[monday.month - 1]} {monday.year} г. - "
        f"{WEEKDAYS_RU[saturday.weekday()]}, {saturday.day} "
        f"{MONTHS_GENITIVE[saturday.month - 1]} {saturday.year} г."
    )


def xor_decrypt(encoded: str, key: str) -> str:
    """Расшифровывает строку сайта: base64 -> UTF-8 -> XOR по символам."""
    if not key:
        raise ValueError("Пустой ключ расшифровки")
    raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
    text = raw.decode("utf-8")
    return "".join(
        chr(ord(char) ^ ord(key[index % len(key)]))
        for index, char in enumerate(text)
    )


def decrypt_soup(soup: BeautifulSoup, key: str) -> None:
    """Подменяет зашифрованные подписи и title на открытый текст."""
    for tag in soup.select("[data-encrypt], [data-title]"):
        encrypted = tag.get("data-encrypt")
        if encrypted:
            try:
                tag.string = xor_decrypt(str(encrypted), key)
            except Exception:
                LOGGER.warning("Не удалось расшифровать data-encrypt", exc_info=True)
            else:
                tag.attrs.pop("data-encrypt", None)
                classes = tag.get("class")
                if classes and "encrypt" in classes:
                    classes.remove("encrypt")
                    if classes:
                        tag["class"] = classes
                    else:
                        tag.attrs.pop("class", None)

        title = tag.get("data-title")
        if title:
            try:
                tag["title"] = xor_decrypt(str(title), key)
            except Exception:
                LOGGER.warning("Не удалось расшифровать data-title", exc_info=True)
            else:
                tag.attrs.pop("data-title", None)


_BLOCK_TAGS = {
    "div",
    "p",
    "li",
    "tr",
    "td",
    "th",
    "section",
    "article",
    "header",
    "footer",
    "table",
    "tbody",
    "thead",
}


def _render_node(node: Any) -> str:
    """Текст узла: br/hr дают перенос, блочные теги — границу строки."""
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag):
        return ""
    name = str(node.name or "").lower()
    if name in ("br", "hr"):
        return "\n"
    inner = "".join(_render_node(child) for child in node.children)
    if name in _BLOCK_TAGS:
        return "\n" + inner + "\n"
    return inner


def _cell_text(cell: Any) -> str:
    lines: list[str] = []
    for line in _render_node(cell).splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _plain_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _parse_header_date(text: str) -> date | None:
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", text)
    if not match:
        return None
    day_num, month_num, year_num = map(int, match.groups())
    if year_num < 100:
        year_num += 2000
    try:
        return date(year_num, month_num, day_num)
    except ValueError:
        return None


def _parse_table_rows(
    table: Any, ncols: int
) -> list[list[str]]:
    """Строит сетку таблицы, корректно разворачивая rowspan/colspan."""
    tbody = table.find("tbody") or table
    rows: list[list[str]] = []
    rowspan_map: dict[int, tuple[int, str]] = {}

    for tr in tbody.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        if not cells:
            continue

        row: list[str | None] = [None] * ncols

        for column in list(rowspan_map):
            remaining, value = rowspan_map[column]
            if column < ncols:
                row[column] = value
            remaining -= 1
            if remaining <= 0:
                del rowspan_map[column]
            else:
                rowspan_map[column] = (remaining, value)

        column = 0
        for cell in cells:
            while column < ncols and row[column] is not None:
                column += 1
            if column >= ncols:
                break

            value = _cell_text(cell)
            try:
                rowspan = int(cell.get("rowspan", 1) or 1)
            except (TypeError, ValueError):
                rowspan = 1
            try:
                colspan = int(cell.get("colspan", 1) or 1)
            except (TypeError, ValueError):
                colspan = 1

            for shift in range(colspan):
                if column + shift < ncols:
                    row[column + shift] = value
                    if rowspan > 1:
                        rowspan_map[column + shift] = (rowspan - 1, value)
            column += colspan

        rows.append([value or "" for value in row])

    return rows


def parse_day_html(
    html_text: str, target_date: date, key: str | None
) -> DaySchedule:
    """Разбирает HTML-фрагмент расписания на один день."""
    soup = BeautifulSoup(html_text or "", "html.parser")

    if key:
        decrypt_soup(soup, key)
    elif soup.select_one("[data-encrypt]"):
        raise ScheduleUnavailableError(
            "Сайт вернул зашифрованное расписание без ключа"
        )

    table = (
        soup.select_one("table.timetable")
        or soup.select_one("#raspisanie-table table")
        or soup.find("table")
    )
    if table is None:
        raise ScheduleUnavailableError("В ответе сайта нет таблицы расписания")

    header_cells = table.select("thead th")
    ncols = len(header_cells)
    selected_column: int | None = None

    if ncols == 0:
        ncols = 2
        selected_column = 1
    elif ncols == 1:
        selected_column = 0
    else:
        day_columns = list(range(1, ncols))
        if len(day_columns) == 1:
            selected_column = day_columns[0]
        else:
            for column in day_columns:
                parsed = _parse_header_date(
                    _plain_text(header_cells[column].get_text(" ", strip=True))
                )
                if parsed == target_date:
                    selected_column = column
                    break
            if selected_column is None:
                selected_column = day_columns[0]

    raw_rows = _parse_table_rows(table, ncols)
    pairs: list[Pair] = []
    holiday = False
    holiday_text = ""

    for row in raw_rows:
        time_text = row[0] if row else ""
        lesson_text = (
            row[selected_column]
            if selected_column is not None and selected_column < len(row)
            else ""
        )
        if not time_text and not lesson_text:
            continue

        combined = f"{time_text}\n{lesson_text}".lower()
        if "нерабоч" in combined:
            holiday = True
            if not holiday_text:
                for line in lesson_text.splitlines():
                    if "нерабоч" in line.lower():
                        holiday_text = line.strip()
                        break
                if not holiday_text:
                    holiday_text = "Нерабочий день"

        pairs.append(Pair(time=time_text, lesson=lesson_text))

    if holiday and not holiday_text:
        holiday_text = "Нерабочий день"

    return DaySchedule(
        date=target_date,
        pairs=pairs,
        holiday=holiday,
        holiday_text=holiday_text,
    )


def _extract_speciality(html_text: str) -> str:
    soup = BeautifulSoup(html_text or "", "html.parser")
    for link in soup.select('a[title="Посмотреть учебный план"]'):
        text = _plain_text(link.get_text(" ", strip=True))
        if text:
            return text
    for link in soup.find_all("a", href=True):
        if "up.tpu.ru/view/detali" in str(link.get("href")):
            text = _plain_text(link.get_text(" ", strip=True))
            if text:
                return text
    return ""


def _extract_csrf(html_text: str) -> str | None:
    patterns = (
        r'<meta\s+name="csrf-token"\s+content="([^"]+)"',
        r'<meta\s+content="([^"]+)"\s+name="csrf-token"',
        r'name="_csrf"\s+value="([^"]+)"',
    )
    for pattern in patterns:
        match = re.search(pattern, html_text or "")
        if match:
            return html_lib.unescape(match.group(1))
    return None


class TpuScheduleClient:
    """HTTP-клиент с сессией, CSRF, кешем и потоко-безопасным доступом."""

    def __init__(
        self,
        *,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        day_cache_ttl: float = 300.0,
        group_cache_ttl: float = 1800.0,
        department_cache_ttl: float = 3600.0,
        department_page_cache_ttl: float = 900.0,
    ) -> None:
        self.timeout = timeout
        self.day_cache_ttl = day_cache_ttl
        self.group_cache_ttl = group_cache_ttl
        self.department_cache_ttl = department_cache_ttl
        self.department_page_cache_ttl = department_page_cache_ttl

        self._lock = threading.RLock()
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/139.0 Safari/537.36"
                ),
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "*/*;q=0.8"
                ),
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            }
        )
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=2,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

        self._csrf: str | None = None
        self._departments: dict[str, int] = {}
        self._departments_loaded_at = 0.0
        self._group_cache: dict[tuple[str, str], tuple[float, GroupInfo]] = {}
        self._group_misses: dict[tuple[str, str], tuple[float, str]] = {}
        self._department_pages: dict[tuple[int, int], tuple[float, str]] = {}
        self._day_cache: dict[tuple[int, date], tuple[float, DaySchedule]] = {}

    # ------------------------------------------------------------------
    # HTTP и расшифровка
    # ------------------------------------------------------------------
    def _bootstrap(self) -> None:
        with self._lock:
            response = self._session.get(BASE_URL, timeout=self.timeout)
            response.raise_for_status()
            csrf = _extract_csrf(response.text)
            if not csrf:
                raise ScheduleUnavailableError(
                    "Не удалось получить CSRF-токен сайта расписания"
                )
            self._csrf = csrf

    def _ensure_csrf(self) -> str:
        with self._lock:
            if not self._csrf:
                self._bootstrap()
            assert self._csrf
            return self._csrf

    def _decrypt_token(self, token: str) -> str:
        if not token:
            raise ScheduleUnavailableError("Сайт не вернул токен шифрования")
        for attempt in range(2):
            with self._lock:
                try:
                    csrf = self._ensure_csrf()
                    response = self._session.post(
                        f"{BASE_URL}/data/encrypt/decrypt.html",
                        data={"content": token, "token": "token"},
                        headers={
                            **AJAX_HEADERS,
                            "X-CSRF-Token": csrf,
                            "Referer": f"{BASE_URL}/",
                        },
                        timeout=self.timeout,
                    )
                except requests.RequestException as exc:
                    raise ScheduleUnavailableError(
                        f"Не удалось получить ключ расшифровки: {exc}"
                    ) from exc
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise ScheduleUnavailableError(
                        "Сайт вернул некорректный JSON при расшифровке"
                    ) from exc
                key = payload.get("content")
                if not key:
                    raise ScheduleUnavailableError(
                        "Сайт не вернул ключ расшифровки расписания"
                    )
                return str(key)
            if response.status_code in (400, 403) and attempt == 0:
                with self._lock:
                    self._csrf = None
                continue
            raise ScheduleUnavailableError(
                f"Сайт отклонил запрос расшифровки (HTTP {response.status_code})"
            )
        raise ScheduleUnavailableError("Не удалось расшифровать расписание")

    def _load_departments(self) -> None:
        with self._lock:
            now = time.monotonic()
            if (
                self._departments
                and now - self._departments_loaded_at < self.department_cache_ttl
            ):
                return
            try:
                response = self._session.get(BASE_URL, timeout=self.timeout)
                response.raise_for_status()
            except requests.RequestException as exc:
                LOGGER.warning("Не удалось загрузить список школ: %s", exc)
                return

            if not self._csrf:
                self._csrf = _extract_csrf(response.text)

            soup = BeautifulSoup(response.text, "html.parser")
            mapping: dict[str, int] = {}
            for link in soup.select(".departments-list__item"):
                href = str(link.get("href") or "")
                dept_id = parse_qs(urlparse(href).query).get("id", [None])[0]
                title = _plain_text(link.get_text(" ", strip=True))
                if dept_id and dept_id.isdigit() and title:
                    mapping[normalize_school(title)] = int(dept_id)
            if mapping:
                self._departments = mapping
                self._departments_loaded_at = now

    def _resolve_department_id(self, school: str) -> int:
        school_norm = normalize_school(school)
        if not school_norm:
            raise GroupNotFoundError("Не указана школа")

        self._load_departments()

        with self._lock:
            dept_id = self._departments.get(school_norm)
            if dept_id:
                return dept_id
            for title, value in self._departments.items():
                if school_norm in title or title in school_norm:
                    return value

        for short_name, (fallback_id, full_name) in school_departments.items():
            if school_norm in {
                normalize_school(short_name),
                normalize_school(full_name),
            }:
                with self._lock:
                    dept_id = self._departments.get(normalize_school(full_name))
                if dept_id:
                    return dept_id
                return fallback_id

        for short_name, (_, full_name) in school_departments.items():
            if normalize_school(short_name) in school_norm:
                with self._lock:
                    dept_id = self._departments.get(normalize_school(full_name))
                if dept_id:
                    return dept_id

        raise GroupNotFoundError(f"Школа {school!r} не найдена на сайте")

    def _fetch_department_html(self, dept_id: int, course: int) -> str:
        cache_key = (int(dept_id), int(course))
        now = time.monotonic()
        with self._lock:
            cached = self._department_pages.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]
        with self._lock:
            response = self._session.get(
                f"{BASE_URL}/site/department.html",
                params={"id": dept_id, "cource": course},
                timeout=self.timeout,
            )
        if response.status_code != 200:
            raise ScheduleUnavailableError(
                f"Страница школы вернула HTTP {response.status_code}"
            )
        with self._lock:
            self._department_pages[cache_key] = (
                now + self.department_page_cache_ttl,
                response.text,
            )
        return response.text

    def _find_group(
        self, html_text: str, group_norm: str, school: str, course: int
    ) -> GroupInfo | None:
        soup = BeautifulSoup(html_text, "html.parser")
        exact: list[GroupInfo] = []
        loose: list[GroupInfo] = []
        target_key = _group_key(group_norm)
        for link in soup.select("a.group-catalog__list-link"):
            text = _plain_text(link.get_text(" ", strip=True))
            normalized = normalize_group(text)
            if normalized != group_norm and _group_key(normalized) != target_key:
                continue
            href = urljoin(BASE_URL, str(link.get("href") or ""))
            match = re.search(r"/gruppa_(\d+)/", href)
            if not match:
                continue
            info = GroupInfo(
                group=text,
                course=course,
                school=school,
                group_id=int(match.group(1)),
                speciality=_plain_text(str(link.get("title") or "")),
            )
            if normalized == group_norm:
                exact.append(info)
            else:
                loose.append(info)
        if exact:
            return exact[0]
        if len(loose) == 1:
            return loose[0]
        return None

    def _school_search_tokens(self, school: str) -> set[str]:
        tokens = set(_SEARCH_SCHOOL_ALIASES.get(normalize_school(school), set()))
        for short_name, (_, full_name) in school_departments.items():
            if normalize_school(school) in {
                normalize_school(short_name),
                normalize_school(full_name),
            }:
                tokens.add(normalize_school(short_name))
                tokens.add(normalize_school(full_name))
        return {token for token in tokens if token}

    def _search_group(
        self, group_norm: str, school: str, course: int
    ) -> GroupInfo | None:
        with self._lock:
            response = self._session.get(
                f"{BASE_URL}/select/search/main.html",
                params={"q": group_norm},
                headers=AJAX_HEADERS,
                timeout=self.timeout,
            )
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None

        exact: list[tuple[int, dict[str, Any]]] = []
        loose: list[tuple[int, dict[str, Any]]] = []
        school_tokens = self._school_search_tokens(school)
        target_key = _group_key(group_norm)
        for item in payload.get("result") or []:
            if not isinstance(item, dict):
                continue
            text_norm = normalize_group(str(item.get("text") or ""))
            if text_norm != group_norm and _group_key(text_norm) != target_key:
                continue
            result_html = normalize_school(
                re.sub(r"<[^>]+>", " ", str(item.get("html") or ""))
            )
            score = 1 if any(token in result_html for token in school_tokens) else 0
            if text_norm == group_norm:
                exact.append((score, item))
            else:
                loose.append((score, item))

        candidates = exact or loose
        if not candidates:
            return None
        best_score = max(score for score, _ in candidates)
        best = [item for score, item in candidates if score == best_score]
        if best_score == 0 and len(best) > 1:
            LOGGER.info("Найдено несколько групп %s, не удалось выбрать школу", group_norm)
            return None
        item = best[0]
        raw_url = str(item.get("url") or "").strip()
        if not raw_url:
            return None
        url = urljoin(BASE_URL, raw_url)

        with self._lock:
            redirect = self._session.get(url, allow_redirects=False, timeout=self.timeout)
        location = redirect.headers.get("Location") or ""
        match = re.search(r"/gruppa_(\d+)/", location)
        if not match:
            return None

        speciality = ""
        page_url = urljoin(BASE_URL, location)
        if page_url:
            try:
                with self._lock:
                    page = self._session.get(page_url, timeout=self.timeout)
                if page.status_code == 200:
                    speciality = _extract_speciality(page.text)
            except requests.RequestException:
                LOGGER.warning("Не удалось получить специальность группы", exc_info=True)

        return GroupInfo(
            group=group_norm,
            course=course,
            school=school,
            group_id=int(match.group(1)),
            speciality=speciality,
        )

    def resolve_group(self, school: str, course: int | str, group: str) -> GroupInfo:
        group_norm = normalize_group(group)
        if not group_norm:
            raise GroupNotFoundError("Не указана группа")
        try:
            preferred_course = int(course) if course not in (None, "") else 0
        except (TypeError, ValueError):
            preferred_course = 0

        school_norm = normalize_school(school)
        cache_key = (school_norm, group_norm)
        now = time.monotonic()
        with self._lock:
            cached = self._group_cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]
            missed = self._group_misses.get(cache_key)
            if missed and missed[0] > now:
                raise GroupNotFoundError(missed[1])

        dept_id = self._resolve_department_id(school)
        inferred_course = infer_course_from_group(group_norm)
        first_candidates: list[int] = []
        for candidate in (inferred_course, preferred_course):
            if (
                candidate
                and 1 <= candidate <= 6
                and candidate not in first_candidates
            ):
                first_candidates.append(candidate)
        rest_candidates = [
            value for value in range(1, 7) if value not in first_candidates
        ]

        info: GroupInfo | None = None
        fetched_any = False
        last_error: ScheduleUnavailableError | None = None

        def try_courses(candidates: list[int]) -> GroupInfo | None:
            nonlocal fetched_any, last_error
            for candidate in candidates:
                try:
                    html_text = self._fetch_department_html(dept_id, candidate)
                except ScheduleUnavailableError as exc:
                    last_error = exc
                    LOGGER.debug(
                        "Не удалось открыть %s курс %s: %s",
                        school,
                        candidate,
                        exc,
                    )
                    continue
                fetched_any = True
                found = self._find_group(
                    html_text, group_norm, school, candidate
                )
                if found is not None:
                    return found
            return None

        if first_candidates:
            info = try_courses(first_candidates)

        fallback_course = (
            inferred_course
            if inferred_course
            else preferred_course
            if 1 <= preferred_course <= 6
            else 1
        )
        if info is None:
            search_info = self._search_group(group_norm, school, fallback_course)
            info = try_courses(rest_candidates) or search_info
            if info is None:
                if not fetched_any and last_error is not None:
                    raise last_error
                message = (
                    f"Группа {group_norm} не найдена в {school} ни на одном курсе"
                )
                with self._lock:
                    self._group_misses[cache_key] = (now + 300.0, message)
                raise GroupNotFoundError(message)

        with self._lock:
            self._group_cache[cache_key] = (now + self.group_cache_ttl, info)
            self._group_misses.pop(cache_key, None)
        return info

    # ------------------------------------------------------------------
    # Расписание
    # ------------------------------------------------------------------
    def get_day(self, group_id: int, target_date: date) -> DaySchedule:
        group_id = int(group_id)
        cache_key = (group_id, target_date)
        now = time.monotonic()
        with self._lock:
            cached = self._day_cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]

        with self._lock:
            response = self._session.get(
                f"{BASE_URL}/data/rasp/gruppa_{group_id}/view.html",
                params={"date": target_date.strftime("%d.%m.%Y")},
                headers=AJAX_HEADERS,
                timeout=self.timeout,
            )
        if response.status_code != 200:
            raise ScheduleUnavailableError(
                f"Сайт вернул HTTP {response.status_code} для {target_date:%d.%m.%Y}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ScheduleUnavailableError(
                "Сайт вернул некорректный ответ расписания"
            ) from exc

        html_fragment = str(payload.get("html") or "")
        token = payload.get("encrypt")
        key = self._decrypt_token(str(token)) if token else None
        day = parse_day_html(html_fragment, target_date, key)

        with self._lock:
            self._day_cache[cache_key] = (now + self.day_cache_ttl, day)
        return day

    def get_week(self, group_id: int, monday: date) -> WeekSchedule:
        monday = monday - timedelta(days=monday.weekday())
        days = [
            self.get_day(group_id, monday + timedelta(days=offset))
            for offset in range(6)
        ]
        return WeekSchedule(monday=monday, days=days)


_client: TpuScheduleClient | None = None
_client_lock = threading.Lock()


def get_client() -> TpuScheduleClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = TpuScheduleClient()
        return _client


__all__ = [
    "BASE_URL",
    "WEEKDAYS_RU",
    "WEEKDAYS_RU_TITLE",
    "DaySchedule",
    "GroupInfo",
    "GroupNotFoundError",
    "Pair",
    "ScheduleUnavailableError",
    "TpuScheduleClient",
    "TpuScheduleError",
    "WeekSchedule",
    "decrypt_soup",
    "format_week_title",
    "get_client",
    "infer_course_from_group",
    "normalize_group",
    "normalize_school",
    "parse_day_html",
    "xor_decrypt",
]
