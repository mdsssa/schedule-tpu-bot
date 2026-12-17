"""Форматирование расписания и отрисовка недельной картинки."""

from __future__ import annotations

import datetime
import logging
import os
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont

from dbmanager import (
    get_all_friends,
    get_deleted_lectures,
    get_graduated_groups,
    getUserInfo,
    get_users,
    is_graduated_group,
    updateFriendCourse,
    updateUserCourse,
)
from tpu_schedule import (
    GroupNotFoundError,
    Pair,
    ScheduleUnavailableError,
    TpuScheduleError,
    WEEKDAYS_RU_TITLE,
    get_client,
    normalize_group,
    normalize_school,
)

LOGGER = logging.getLogger(__name__)

DAYS_OF_WEEK = list(WEEKDAYS_RU_TITLE[:6])
SHORT_DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб")
WATERMARK = "©TELEGRAM @schedule_tpu_bot "

UNAVAILABLE_MESSAGE = (
    "К сожалению , сейчас невозможно получить информацию с сайта ТПУ😰\n"
    "Эта ошибка обычно единичная и больше не повторяется , "
    "попробуйте еще раз!"
)
INVALID_USER_MESSAGE = (
    "Вы ввели неправильные данные при регистрации. "
    "Свои данные вы можете просмотреть командой /profile , "
    "или пройти повторную регистрацию командой /registration"
)
INVALID_FRIEND_MESSAGE = (
    "Вы ввели неправильные данные при регистрации друга!\n"
    "Попробуйте добавить его заново во вкладке «Друзья»"
)
NO_PROFILE_MESSAGE = (
    "У вас нет профиля , пройдите регистрацию коммандой /registration."
)
GRADUATED_GROUP_MESSAGE = (
    "Эта группа отмечена как выпускная. Расписание для неё больше не "
    "формируется, профиль и данные сохранены."
)


def _deleted_names(user_id: int) -> set[str]:
    rows = get_deleted_lectures(user_id) or []
    return {str(row[0]) for row in rows if row and row[0]}


def _lesson_name(lesson: str) -> str:
    return lesson.splitlines()[0].strip() if lesson else ""


def _apply_deleted(lesson: str, deleted: set[str]) -> str:
    if not lesson or not deleted:
        return lesson
    name = _lesson_name(lesson)
    for removed in deleted:
        if name == removed or name in removed or removed in name:
            return "Вы удалили данный предмет."
    return lesson


def _has_lesson(pairs: list[Pair], start: int, end: int) -> bool:
    start = max(0, start)
    end = min(len(pairs), end)
    return any(pair.lesson for pair in pairs[start:end])


def format_day(
    day,
    speciality: str,
    deleted_names: Iterable[str] | None = None,
) -> str:
    """Текст расписания на день в прежнем формате бота."""
    weekday = WEEKDAYS_RU_TITLE[day.date.weekday()]
    header = f"Специальность : {speciality}."

    if day.holiday:
        holiday = (day.holiday_text or "Нерабочий день").strip()
        if not holiday.endswith("!"):
            holiday += "!"
        return f"{header}\n{weekday}\n{holiday}\nОтдыхай😴"

    deleted = set(deleted_names or ())
    pairs = [
        Pair(pair.time, _apply_deleted(pair.lesson, deleted))
        for pair in day.pairs
    ]
    result = [header, weekday]

    for index, pair in enumerate(pairs):
        number = index + 1
        time_text = pair.time.replace("\n", "-")
        lesson = pair.lesson

        if not lesson and _has_lesson(pairs, index - 6, index) and _has_lesson(
            pairs, index + 1, index + 7
        ):
            result.append(f"{number}.{time_text} - Окно")
        elif lesson:
            result.append(f"{number}. {time_text} - {lesson}")
        else:
            result.append("")
        result.append("")

    return "\n".join(result)


def week_to_rows(week) -> list[list[str]]:
    """Сырые строки недели: время + шесть дней (для админских функций)."""
    max_rows = max((len(day.pairs) for day in week.days), default=0)
    rows: list[list[str]] = []
    for row_index in range(max_rows):
        time_text = ""
        for day in week.days:
            if row_index < len(day.pairs) and day.pairs[row_index].time:
                time_text = day.pairs[row_index].time
                break

        row = [time_text]
        for day in week.days:
            lesson = day.pairs[row_index].lesson if row_index < len(day.pairs) else ""
            if day.holiday and row_index > 0 and day.holiday_text in lesson:
                lesson = ""
            row.append(lesson)
        rows.append(row)
    return rows


def week_to_image_rows(week) -> list[list[str]]:
    """Строки недели с заголовком дней для картинки."""
    header = ["Время"] + [
        f"{SHORT_DAYS[index]}\n{day.date:%d.%m}"
        for index, day in enumerate(week.days)
    ]
    return [header] + week_to_rows(week)


def _font_candidates() -> tuple[str, ...]:
    return (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Arial.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "DejaVuSans.ttf",
        "arial.ttf",
    )


def _find_font(size: int, draw: ImageDraw.ImageDraw) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _font_candidates():
        if not os.path.exists(path):
            continue
        try:
            font = ImageFont.truetype(path, size)
            if draw.textlength("Тест", font=font) > 10:
                return font
        except OSError:
            continue
    LOGGER.warning("Не найден шрифт с кириллицей, используется встроенный")
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _wrap_text(
    text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: float
) -> list[str]:
    """Переносит текст по ширине ячейки, сохраняя исходные переводы строк."""
    text = str(text or "")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        raw_line = raw_line.rstrip()
        if not raw_line:
            lines.append("")
            continue
        # textwrap считает символы, а нам нужны пиксели, поэтому переносим вручную.
        words = raw_line.split(" ")
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            try:
                too_wide = font.getlength(candidate) > max_width
            except AttributeError:
                too_wide = len(candidate) * 10 > max_width
            if current and too_wide:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines or [""]


def get_schedule_week(title: str, schedule_data: list[list[str]]) -> Image.Image:
    """Рисует недельное расписание в прежнем чёрно-белом стиле."""
    width = 2400
    min_height = 1500
    margin = 140
    table_top = 220
    bottom_space = 170
    background = (0, 0, 0)
    text_color = (255, 255, 255)
    grid_color = (90, 90, 90)
    cell_font_size = 18
    min_row_height = 90
    padding = 22

    rows = [
        [str(cell or "") for cell in row] for row in (schedule_data or [])
    ]
    if not rows:
        rows = [[""]]
    columns = max(len(row) for row in rows)
    for row in rows:
        row.extend([""] * (columns - len(row)))

    probe = Image.new("RGB", (1, 1), background)
    probe_draw = ImageDraw.Draw(probe)

    title_size = 68
    title_font = _find_font(title_size, probe_draw)
    title_width = probe_draw.textlength(title, font=title_font)
    while title_width > width - 2 * margin and title_size > 24:
        title_size -= 2
        title_font = _find_font(title_size, probe_draw)
        title_width = probe_draw.textlength(title, font=title_font)

    cell_font = _find_font(cell_font_size, probe_draw)
    watermark_font = _find_font(30, probe_draw)

    table_width = width - 2 * margin
    cell_width = table_width // columns
    text_limit = cell_width - 2 * padding

    wrapped_rows: list[list[list[str]]] = []
    row_heights: list[int] = []
    line_height = (
        probe_draw.textbbox((0, 0), "А", font=cell_font)[3]
        - probe_draw.textbbox((0, 0), "А", font=cell_font)[1]
        + 5
    )

    for row in rows:
        wrapped_cells = [
            _wrap_text(cell.strip(), cell_font, text_limit) for cell in row
        ]
        wrapped_rows.append(wrapped_cells)
        max_lines = max((len(lines) for lines in wrapped_cells), default=1)
        row_heights.append(
            max(min_row_height, max_lines * line_height + 2 * padding)
        )

    height = max(min_height, table_top + sum(row_heights) + bottom_space)
    image = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(image)

    draw.text(
        ((width - title_width) // 2, 80),
        title,
        font=title_font,
        fill=text_color,
    )

    y = table_top
    for row_index, row_height in enumerate(row_heights):
        wrapped_cells = wrapped_rows[row_index]
        for column in range(columns):
            x1 = margin + column * cell_width
            y1 = y
            x2 = x1 + cell_width
            y2 = y + row_height
            draw.rectangle(
                [x1, y1, x2, y2], outline=grid_color, width=1
            )
            lines = wrapped_cells[column]
            total_height = len(lines) * line_height
            start_y = y1 + (row_height - total_height) // 2
            for line in lines:
                line_width = draw.textlength(line, font=cell_font)
                draw.text(
                    (x1 + (cell_width - line_width) // 2, start_y),
                    line,
                    font=cell_font,
                    fill=text_color,
                )
                start_y += line_height
        y += row_height

    watermark_width = draw.textlength(WATERMARK, font=watermark_font)
    watermark_height = (
        draw.textbbox((0, 0), WATERMARK, font=watermark_font)[3]
        - draw.textbbox((0, 0), WATERMARK, font=watermark_font)[1]
    )
    draw.text(
        (width - watermark_width - 50, height - watermark_height - 40),
        WATERMARK,
        font=watermark_font,
        fill=(140, 140, 140),
    )
    return image


def _target_date(day_index: int, next_week: bool) -> datetime.date:
    # Старый интерфейс передавал день недели числом. 6 — воскресенье,
    # 7 — понедельник следующей недели (так работает кнопка «Завтра»).
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday())
    return monday + datetime.timedelta(
        days=int(day_index) + (7 if next_week else 0)
    )


def sync_all_courses() -> dict[str, int]:
    """Сверяет курсы всех пользователей и друзей с актуальными списками сайта."""
    client = get_client()
    graduated = get_graduated_groups()
    users_by_key: dict[tuple[str, str], dict] = {}
    friends_by_key: dict[tuple[str, str], dict] = {}

    for user in get_users():
        user_id, _username, course, school, group, _sub = user
        key = (normalize_school(school), normalize_group(group))
        if key in graduated:
            continue
        entry = users_by_key.setdefault(
            key, {"school": school, "group": group, "course": course, "users": []}
        )
        entry["users"].append((user_id, course))

    for friend in get_all_friends():
        owner_id, _name, course, school, group, friend_index = friend
        key = (normalize_school(school), normalize_group(group))
        if key in graduated:
            continue
        entry = friends_by_key.setdefault(
            key, {"school": school, "group": group, "course": course, "friends": []}
        )
        entry["friends"].append((owner_id, friend_index, course))

    updated_users = 0
    updated_friends = 0
    failed = 0
    for key in set(users_by_key) | set(friends_by_key):
        sample = users_by_key.get(key) or friends_by_key.get(key)
        try:
            info = client.resolve_group(
                sample["school"], sample["course"], sample["group"]
            )
        except TpuScheduleError as exc:
            LOGGER.warning(
                "Не удалось определить курс для %s / %s: %s",
                sample["school"],
                sample["group"],
                exc,
            )
            failed += 1
            continue

        for user_id, course in users_by_key.get(key, {}).get("users", []):
            if int(course) != info.course:
                updateUserCourse(user_id, info.course)
                updated_users += 1

        for owner_id, friend_index, course in friends_by_key.get(key, {}).get(
            "friends", []
        ):
            if int(course) != info.course:
                updateFriendCourse(owner_id, friend_index, info.course)
                updated_friends += 1

    return {
        "groups": len(set(users_by_key) | set(friends_by_key)),
        "failed": failed,
        "users": updated_users,
        "friends": updated_friends,
    }


def webside(
    day_index=5,
    group="4А52",
    school="ИШНПТ",
    course=1,
    wId=False,
    id=None,
    forFriend=False,
    optionsOn=None,
    allweek=False,
    raw=False,
    next_week=False,
    friend_owner_id=None,
    friend_index=None,
):
    """Совместимый вход для Telegram-бота.

    Возвращает ``(результат, успех)``. Для ``allweek`` результатом является
    PIL-картинка, для ``raw`` — список строк недели, иначе текст расписания.
    ``успех = None`` означает информационное сообщение (например, выпускная
    группа): его нужно показать, но не логировать как ошибку.
    """
    try:
        if wId:
            if id is None:
                return NO_PROFILE_MESSAGE, False
            user = getUserInfo(id)
            if not user:
                return NO_PROFILE_MESSAGE, False
            _, _username, course, school, group, _sub = user

        course = int(course)
        if is_graduated_group(school, group):
            return GRADUATED_GROUP_MESSAGE, None
        client = get_client()
        info = client.resolve_group(school, course, group)
        if wId and id is not None and course != info.course:
            try:
                updateUserCourse(id, info.course)
            except Exception:
                LOGGER.warning("Не удалось сохранить актуальный курс", exc_info=True)
            course = info.course
        if (
            friend_owner_id is not None
            and friend_index is not None
            and course != info.course
        ):
            try:
                updateFriendCourse(friend_owner_id, friend_index, info.course)
            except Exception:
                LOGGER.warning("Не удалось сохранить курс друга", exc_info=True)
            course = info.course

        today = datetime.date.today()
        monday = today - datetime.timedelta(days=today.weekday())
        week_monday = monday + datetime.timedelta(days=7 if next_week else 0)

        if raw:
            week = client.get_week(info.group_id, week_monday)
            return week_to_rows(week), True

        if allweek:
            week = client.get_week(info.group_id, week_monday)
            return (
                get_schedule_week(week.title, week_to_image_rows(week)),
                True,
            )

        target = _target_date(day_index, next_week)
        day = client.get_day(info.group_id, target)
        deleted = _deleted_names(id) if wId and id is not None else None
        text = format_day(day, info.speciality or info.group, deleted)
        return text, True

    except GroupNotFoundError as exc:
        LOGGER.warning("Группа не найдена: %s", exc)
        return (INVALID_FRIEND_MESSAGE if forFriend else INVALID_USER_MESSAGE), False
    except ScheduleUnavailableError as exc:
        LOGGER.warning("Сайт расписания недоступен: %s", exc)
        return UNAVAILABLE_MESSAGE, False
    except TpuScheduleError as exc:
        LOGGER.warning("Ошибка расписания ТПУ: %s", exc)
        return UNAVAILABLE_MESSAGE, False
    except Exception as exc:  # noqa: BLE001 - бот не должен падать от одного запроса
        LOGGER.exception("Непредвиденная ошибка получения расписания")
        return (
            "Скорее всего произошла независящая от вас ошибка , "
            f"вы можете написать автору и уточнить это. (Ошибка - {exc})",
            False,
        )


__all__ = [
    "DAYS_OF_WEEK",
    "GRADUATED_GROUP_MESSAGE",
    "format_day",
    "get_schedule_week",
    "sync_all_courses",
    "week_to_rows",
    "webside",
]
