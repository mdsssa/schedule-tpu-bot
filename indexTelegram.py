"""Telegram-бот расписания ТПУ."""

from __future__ import annotations

import argparse
import datetime
import html
import logging
import os
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
from io import BytesIO
from pathlib import Path
from typing import Any

import dotenv
import qrcode
import requests
import telebot
from telebot import apihelper
from telebot.apihelper import ApiTelegramException
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from dbmanager import (
    DateManager,
    addFriends,
    add_deleted_lectures,
    backup_database,
    checkUserSub,
    clearUsers,
    deleteFriends,
    deleteUser,
    delete_deleted_lecture,
    fixFriendsIds,
    getAllSubscribedUsers,
    getFriend,
    getUserProfile,
    get_graduated_groups,
    get_admin_stats,
    get_broadcast_users,
    get_unique,
    get_users,
    get_usersUse,
    get_users_page,
    getfriends,
    isUserInDb,
    record_event,
    registrate_user,
    updateUserCourse,
    updateUserSub,
    update_users,
)
from indexWeb import sync_all_courses, webside
from schoolsXpathes import entry_art, schools
from tpu_schedule import (
    GroupNotFoundError,
    TpuScheduleError,
    WEEKDAYS_RU,
    get_client,
    normalize_group,
    normalize_school,
)

LOGGER = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "log.txt"
_NETWORK_LOG_LOCK = threading.Lock()
_last_network_log_at = 0.0
_NETWORK_LOG_INTERVAL = 300.0
DONATE_LINK = "https://dalink.to/medisssa"
CHECK_FREQUENCY = 10
WEEKDAYS_RU_MENU = list(WEEKDAYS_RU[:6])
WEEKDAYS_EN = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
WEEK_PHOTO_ERROR = (
    "К сожалению сейчас невозможно получить расписание на всю неделю. "
    "Попробуйте позже или посмотрите расписание на конкретный день.\n"
    "Скорее всего ошибка связанна с замедлением Telegram API в России , "
    "из-за чего бот практически не может отправлять фотографии😰"
)


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        value = ENV.get(name)
    if value is None:
        return default
    value = str(value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value if value else default


ENV = dotenv.dotenv_values(BASE_DIR / ".env")
TOKEN = _env("TOKEN")


def _parse_chat_id(value: str) -> int | str | None:
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return value


def _parse_max_friends(value: str) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 10


def _parse_admins(value: str) -> set[int]:
    return {int(number) for number in re.findall(r"-?\d+", value)}


LOG_GROUP = _parse_chat_id(_env("LOG_GROUP"))
MAX_FRIENDS = _parse_max_friends(_env("MAX_FRIENDS", "10"))
ADMINS = _parse_admins(_env("ADMINSIDS"))

if not TOKEN:
    raise RuntimeError("TOKEN не задан: заполните .env по примеру .env.example")

bot = telebot.TeleBot(TOKEN, threaded=False)
apihelper.WRITE_TIMEOUT = 120
bot.skip_pending = True


def is_admin(user_id: int | str | None) -> bool:
    try:
        return int(user_id) in ADMINS
    except (TypeError, ValueError):
        return False


def _ensure_log_file() -> None:
    if not LOG_PATH.exists():
        LOG_PATH.write_text("LOG", encoding="utf-8")


def save_log(ex: Any, user_id: int | str | None = None) -> None:
    try:
        _ensure_log_file()
        with LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(
                f'{datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n'
                f"{user_id}\n{ex}\n"
            )
    except OSError:
        LOGGER.exception("Не удалось записать лог")


def _is_network_error(exc: Any) -> bool:
    if isinstance(exc, requests.exceptions.RequestException):
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if isinstance(exc, BaseException):
        text = str(exc).lower()
        return any(
            token in text
            for token in (
                "read timed out",
                "connect timeout",
                "connection reset",
                "connection aborted",
                "temporary failure in name resolution",
                "max retries exceeded",
            )
        )
    return False


def send_to_logger(
    ex: Any,
    id: int | str | None = 0,
    isntanexeption: bool = False,
    justInfo: bool = False,
) -> None:
    global _last_network_log_at

    try:
        if _is_network_error(ex):
            now = time.monotonic()
            with _NETWORK_LOG_LOCK:
                if now - _last_network_log_at < _NETWORK_LOG_INTERVAL:
                    return
                _last_network_log_at = now
            message = f"Сетевая ошибка Telegram: {ex}"
            save_log(message, id)
            LOGGER.warning("%s", message)
            return

        if justInfo:
            message = f"{id}\n{ex}" if id else str(ex)
        else:
            message = f"Произошла ошибка :{ex}"
            if id:
                message = f"У пользователя {id} произошла ошибка :  {ex}"
            if not isntanexeption:
                exc_type, _exc_value, exc_traceback = sys.exc_info()
                if exc_type is not None and exc_traceback is not None:
                    tb_list = traceback.extract_tb(exc_traceback)
                    if tb_list:
                        last_frame = tb_list[-1]
                        message += (
                            f"\nОшибка {exc_type.__name__}\n"
                            f"На строке {last_frame.lineno} ,в функции "
                            f"{last_frame.name} файла {last_frame.filename} "
                        )
        save_log(message, id)
        if LOG_GROUP is not None:
            try:
                bot.send_message(LOG_GROUP, str(message))
            except Exception as exc:
                LOGGER.warning(
                    "Не удалось отправить сообщение в лог-группу: %s", exc
                )
    except Exception:
        LOGGER.exception("Ошибка в send_to_logger")


# ----------------------------------------------------------------------
# Вспомогательные функции Telegram
# ----------------------------------------------------------------------
def _safe_delete(chat_id: int | str, message_id: int | None) -> None:
    if message_id is None:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def _safe_answer(call: Any) -> None:
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


def _split_text(text: str, limit: int = 4000) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks or [""]


def _send_text(
    chat_id: int | str,
    text: Any,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> Any:
    text = str(text)
    chunks = _split_text(text)
    message = None
    for index, chunk in enumerate(chunks):
        message = bot.send_message(
            chat_id,
            chunk,
            reply_markup=reply_markup if index == len(chunks) - 1 else None,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
    return message


def _send_document(
    chat_id: int | str,
    path: Path | str,
    reply_markup: InlineKeyboardMarkup | None = None,
    caption: str | None = None,
) -> Any:
    with open(path, "rb") as document:
        return bot.send_document(
            chat_id, document, reply_markup=reply_markup, caption=caption
        )


def _make_markup(
    rows: list[list[tuple[str, str]]],
) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(
            *[InlineKeyboardButton(label, callback_data=data) for label, data in row]
        )
    return markup


def _wait_message(chat_id: int | str) -> Any | None:
    try:
        return bot.send_message(chat_id, "Пожалуйста , подождите...")
    except Exception:
        LOGGER.exception("Не удалось отправить сообщение ожидания")
        return None


def _menu_text() -> str:
    week = get_week_parity()
    parity = "нечетная" if week[0] else "четная"
    bounds = _week_bounds_text()
    return (
        "Вы в главном меню!\n"
        f"Сейчас {parity} учебная неделя(№{week[1]})\n{bounds}"
    )


def _academic_start_monday(year: int) -> datetime.date:
    september_first = datetime.date(year, 9, 1)
    return september_first - datetime.timedelta(days=september_first.weekday())


def get_week_parity(
    input_date: datetime.date | datetime.datetime | None = None,
) -> tuple[bool, int]:
    """Номер и чётность учебной недели. Неделя начинается с понедельника."""
    if input_date is None:
        input_date = datetime.date.today()
    if isinstance(input_date, datetime.datetime):
        input_date = input_date.date()
    candidate = _academic_start_monday(input_date.year)
    if input_date >= candidate:
        start_monday = candidate
    else:
        start_monday = _academic_start_monday(input_date.year - 1)
    week_number = (input_date - start_monday).days // 7 + 1
    return week_number % 2 != 0, week_number


def get_week_bounds(
    input_date: datetime.date | datetime.datetime | None = None,
    next_week: bool = False,
) -> tuple[list[str], list[str]]:
    if input_date is None:
        input_date = datetime.date.today()
    if isinstance(input_date, datetime.datetime):
        input_date = input_date.date()
    monday = input_date - datetime.timedelta(days=input_date.weekday())
    if next_week:
        monday += datetime.timedelta(days=7)
    sunday = monday + datetime.timedelta(days=6)
    return list(str(monday).split("-")), list(str(sunday).split("-"))


def _week_bounds_text(
    input_date: datetime.date | None = None, next_week: bool = False
) -> str:
    start, end = get_week_bounds(input_date, next_week)
    return f"{start[2]}.{start[1]}.{start[0]} - {end[2]}.{end[1]}.{end[0]}"


def _week_prompt(next_week: bool = False) -> str:
    target = datetime.date.today() + datetime.timedelta(days=7 if next_week else 0)
    week = get_week_parity(target)
    parity = "Нечетная" if week[0] else "Четная"
    return (
        f"{parity} учебная неделя(№{week[1]})\n"
        f"{_week_bounds_text(target)}\n"
        "Выберите день недели:"
    )


def _touch(user_id: int) -> None:
    try:
        update_users(user_id)
    except Exception:
        LOGGER.exception("Не удалось записать активность пользователя")


def _check_group(school: str, course: Any, group: str) -> tuple[bool, int, str]:
    try:
        selected_course = int(course)
    except (TypeError, ValueError):
        selected_course = 0
    try:
        info = get_client().resolve_group(school, selected_course, group)
        return True, int(info.course), ""
    except GroupNotFoundError as exc:
        return False, selected_course, str(exc)
    except TpuScheduleError:
        LOGGER.warning("Не удалось проверить группу, пропускаем проверку", exc_info=True)
        return True, selected_course, ""


# ----------------------------------------------------------------------
# Клавиатуры
# ----------------------------------------------------------------------
def generate_menu(user_id: int) -> InlineKeyboardMarkup:
    rows: list[list[tuple[str, str]]] = [
        [("Расписание на сегодня📅", "schedule_today")],
        [("Расписание на завтра📆", "schedule_next_day")],
        [("Профиль👤", "profile"), ("Друзья👥", "friends")],
        [("Расписание📚", "schedule")],
    ]
    if is_admin(user_id):
        rows.append([("Админское меню📦", "adminMenu")])
    rows.extend(
        [
            [("Расписание на всю неделю📄", "schedule_week")],
            [("Расписание на всю следующую неделю📄", "schedule_next_week")],
            [("🔹Больше информации о проекте🔹", "extra_info")],
        ]
    )
    return _make_markup(rows)


def gen_profile_markup(user_id: int) -> InlineKeyboardMarkup:
    if checkUserSub(user_id):
        subscription = [("Отписаться от рассылки❌", "unsub")]
    else:
        subscription = [("Подписаться на рассылку✅", "sub")]
    return _make_markup(
        [
            subscription,
            [("Вернуться в меню", "menu")],
            [("Удалить это сообщение", "None")],
        ]
    )


def gen_course_markup(is_for_friend: bool = False) -> InlineKeyboardMarkup:
    prefix = "Fcourse_" if is_for_friend else "course_"
    rows: list[list[tuple[str, str]]] = []
    row: list[tuple[str, str]] = []
    for course in range(1, 7):
        row.append((f"{course} курс", f"{prefix}{course}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return _make_markup(rows)


def gen_school_markup(is_for_friend: bool = False) -> InlineKeyboardMarkup:
    prefix = "Fschool_" if is_for_friend else "school_"
    rows: list[list[tuple[str, str]]] = []
    row: list[tuple[str, str]] = []
    for index, school in enumerate(schools):
        row.append((school, f"{prefix}{index}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return _make_markup(rows)


def gen_friends_markup(
    user_id: int, is_for_delete: bool = False
) -> InlineKeyboardMarkup:
    friends = getfriends(user_id)
    rows: list[list[tuple[str, str]]] = []
    if is_for_delete:
        for friend in friends:
            label = f"{int(friend[5]) + 1}.{friend[1]} , {friend[4]}"
            rows.append([(label, f"friend_delete_{user_id}_{friend[5]}")])
        rows.append([("Назад", "friends")])
        return _make_markup(rows)

    for friend in friends:
        label = f"{int(friend[5]) + 1}.{friend[1]} , {friend[4]}"
        rows.append([(label, f"friend_{user_id}_{friend[5]}")])
    if friends:
        rows.append([("Удалить друга", "friend_delete")])
    if len(friends) < MAX_FRIENDS:
        rows.append([("Добавить друга", "friend_add")])
    rows.append([("Вернуться в меню", "menu")])
    return _make_markup(rows)


def _friends_text(count: int) -> str:
    if count == 0:
        return (
            f"У вас {count} друзей , но вы всегда можете добавить кого-то :) "
            f"Максимум - {MAX_FRIENDS} друзей."
        )
    return (
        f"Кол-во ваших друзей - {count} , максимум - {MAX_FRIENDS}. "
        f'А вот и {"они" if count > 1 else "он"}:'
    )


def gen_week_markup(
    for_friend: bool = False,
    chat_id: int = 0,
    friend_index: int = 0,
    next_week: bool = False,
) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    now = datetime.datetime.now().weekday()
    for index, weekday in enumerate(WEEKDAYS_RU_MENU):
        label = weekday.capitalize()
        if index == now and not next_week:
            label += " (Сегодня)"
        if for_friend:
            callback = (
                f"nFweekDay_{index}_{chat_id}_{friend_index}"
                if next_week
                else f"FweekDay_{index}_{chat_id}_{friend_index}"
            )
        else:
            callback = f"nweekDay_{index}" if next_week else f"weekDay_{index}"
        markup.add(InlineKeyboardButton(label, callback_data=callback))

    if for_friend:
        if next_week:
            markup.add(
                InlineKeyboardButton(
                    "Эта неделя⬅️",
                    callback_data=f"friend_{chat_id}_{friend_index}",
                )
            )
        else:
            markup.add(
                InlineKeyboardButton(
                    "Следующая неделя➡️",
                    callback_data=f"Fnext_week_{chat_id}_{friend_index}",
                )
            )
    else:
        if next_week:
            markup.add(
                InlineKeyboardButton("Эта неделя⬅️", callback_data="schedule")
            )
        else:
            markup.add(
                InlineKeyboardButton(
                    "Следующая неделя➡️", callback_data="next_week_schedule"
                )
            )
    markup.add(InlineKeyboardButton("Вернуться в меню", callback_data="menu"))
    return markup


def gen_admin_markup() -> InlineKeyboardMarkup:
    return _make_markup(
        [
            [("Обновить", "adminMenu"), ("Пользователи", "admin_users_0")],
            [("Логи", "log"), ("Обновить логи", "updatelog")],
            [("Получить БД", "getdb"), ("Счётчики", "getUsers")],
            [("Тест", "test"), ("Удалить предмет", "delete_pair")],
            [("В главное меню", "menu")],
        ]
    )


def gen_admin_users_markup(page: int, pages: int) -> InlineKeyboardMarkup:
    rows: list[list[tuple[str, str]]] = []
    nav: list[tuple[str, str]] = []
    if page > 0:
        nav.append(("Назад", f"admin_users_{page - 1}"))
    if page < pages - 1:
        nav.append(("Вперёд", f"admin_users_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("Обновить", f"admin_users_{page}")])
    rows.append([("К админ-панели", "adminMenu")])
    rows.append([("В главное меню", "menu")])
    return _make_markup(rows)


def _admin_panel_text() -> str:
    stats = get_admin_stats()
    events = stats["events"]
    return (
        "<b>Админ-панель</b>\n\n"
        f"Пользователей: <b>{stats['total_users']}</b>\n"
        f"С подпиской: <b>{stats['subscribed']}</b>\n"
        f"Друзей: <b>{stats['friends']}</b>\n\n"
        f"<b>Сегодня, {datetime.date.today():%d.%m.%Y}</b>\n"
        f"Активных: {stats['active_today']}\n"
        f"Просмотров расписания: {events.get('schedule', 0)}\n"
        f"Регистраций: {events.get('registration', 0)}\n"
        f"Добавлений друзей: {events.get('friend_add', 0)}\n"
        f"Отправлено рассылок: {events.get('daily_sent', 0)}\n"
        f"Всего действий: {stats['actions_today']}"
    )


def _admin_users_view(page: int, per_page: int = 10) -> tuple[str, int, int]:
    page = max(0, int(page))
    graduated = get_graduated_groups()
    total, users = get_users_page(page, per_page)
    pages = max(1, (total + per_page - 1) // per_page)
    if page >= pages:
        page = pages - 1
        total, users = get_users_page(page, per_page)

    lines = [
        "<b>Пользователи</b>",
        f"Всего: <b>{total}</b> · страница {page + 1}/{pages}",
        "",
    ]
    if not users:
        lines.append("Пока никого.")
    else:
        for number, user in enumerate(users, start=page * per_page + 1):
            username = str(user.get("username") or "").strip()
            first_name = str(user.get("first_name") or "").strip()
            if username and first_name:
                title = f"@{username} ({first_name})"
            elif username:
                title = f"@{username}"
            elif first_name:
                title = first_name
            else:
                title = "без username"
            key = (
                normalize_school(user.get("school")),
                normalize_group(user.get("group")),
            )
            if key in graduated:
                subscribed = "выпускная группа"
            else:
                subscribed = (
                    "подписка вкл" if user.get("sub") else "подписка выкл"
                )
            lines.append(f"{number}. <b>{html.escape(title)}</b>")
            lines.append(
                f"{html.escape(str(user.get('school') or ''))} / "
                f"{html.escape(str(user.get('group') or ''))} "
                f"({html.escape(str(user.get('course') or ''))} курс), "
                f"{subscribed}, "
                f"друзей: {user.get('friends_count', 0)}, "
                f"id: <code>{html.escape(str(user.get('id')))}</code>"
            )
    return "\n".join(lines), pages, page


def _send_menu(chat_id: int) -> None:
    _send_text(chat_id, _menu_text(), reply_markup=generate_menu(chat_id))


def _send_profile(chat_id: int) -> None:
    _send_text(
        chat_id, getUserProfile(chat_id), reply_markup=gen_profile_markup(chat_id)
    )


def _send_friends(chat_id: int) -> None:
    count = len(getfriends(chat_id))
    _send_text(chat_id, _friends_text(count), reply_markup=gen_friends_markup(chat_id))


def _send_admin_panel(chat_id: int) -> None:
    if not is_admin(chat_id):
        _send_menu(chat_id)
        return
    try:
        _send_text(
            chat_id,
            _admin_panel_text(),
            reply_markup=gen_admin_markup(),
            parse_mode="HTML",
        )
    except Exception as exc:
        send_to_logger(exc, chat_id)
        _send_text(
            chat_id,
            "Не удалось собрать статистику админ-панели.",
            reply_markup=gen_admin_markup(),
        )


def _send_admin_users(chat_id: int, page: int) -> None:
    if not is_admin(chat_id):
        _send_menu(chat_id)
        return
    try:
        text, pages, page = _admin_users_view(page)
        _send_text(
            chat_id,
            text,
            reply_markup=gen_admin_users_markup(page, pages),
            parse_mode="HTML",
        )
    except Exception as exc:
        send_to_logger(exc, chat_id)
        _send_text(
            chat_id,
            "Не удалось получить список пользователей.",
            reply_markup=_make_markup([[("К админ-панели", "adminMenu")]]),
        )


def _send_schedule_text(
    chat_id: int,
    reply_markup: InlineKeyboardMarkup | None,
    **kwargs: Any,
) -> bool:
    wait = _wait_message(chat_id)
    try:
        text, ok = webside(**kwargs)
    finally:
        if wait is not None:
            _safe_delete(chat_id, getattr(wait, "message_id", None))
    if ok is True:
        record_event("schedule", chat_id)
    elif ok is False:
        send_to_logger(text, chat_id, isntanexeption=True)
    _send_text(chat_id, text, reply_markup=reply_markup)
    return ok is True


def _send_week_image(
    chat_id: int,
    reply_markup: InlineKeyboardMarkup | None,
    next_week: bool = False,
    **kwargs: Any,
) -> bool:
    wait = _wait_message(chat_id)
    try:
        image, ok = webside(allweek=True, next_week=next_week, **kwargs)
    finally:
        if wait is not None:
            _safe_delete(chat_id, getattr(wait, "message_id", None))
    if ok is not True:
        if ok is False:
            send_to_logger(image, chat_id, isntanexeption=True)
        _send_text(chat_id, image, reply_markup=reply_markup)
        return False
    try:
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        buffer.seek(0)
        buffer.name = "schedule.png"
        bot.send_photo(chat_id, buffer, reply_markup=reply_markup)
        record_event("schedule", chat_id)
        return True
    except Exception as exc:
        send_to_logger(exc, chat_id)
        _send_text(chat_id, WEEK_PHOTO_ERROR, reply_markup=reply_markup)
        return False


def ping_telegram_api() -> tuple[str, str]:
    try:
        start = time.time()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect(("api.telegram.org", 443))
        latency = (time.time() - start) * 1000
        tcp_text = f"TCP подключение: {latency:.2f} мс"
        sock.close()
    except Exception as exc:
        tcp_text = f"TCP ошибка: {exc}"
    try:
        start = time.time()
        requests.get("https://api.telegram.org", timeout=10)
        latency = (time.time() - start) * 1000
        http_text = f"HTTP ответ: {latency:.2f} мс"
    except Exception as exc:
        http_text = f"HTTP ошибка: {exc}"
    return tcp_text, http_text


def find_users_with_the_same_schedule(
    users: list[tuple],
) -> dict[tuple[str, str], list[tuple]]:
    groups: dict[tuple[str, str], list[tuple]] = {}
    for user in users:
        school = normalize_school(user[3])
        group = normalize_group(user[4])
        key = (school, group)
        groups.setdefault(key, []).append(user)
    return groups


# ----------------------------------------------------------------------
# Telegram-обработчики
# ----------------------------------------------------------------------
def telegramSide() -> None:
    user_data: dict[int, dict[str, Any]] = {}
    friend_registration: dict[int, dict[str, Any]] = {}
    users_lects: dict[int, list[str]] = {}

    def _state_from_message(message: Any) -> dict[str, Any]:
        chat_id = message.chat.id
        state = user_data.get(chat_id)
        if state is None:
            state = {
                "username": getattr(message.from_user, "username", "") or "",
                "first_name": getattr(message.from_user, "first_name", "") or "",
            }
            user_data[chat_id] = state
        return state

    def _begin_registration(message: Any) -> None:
        chat_id = message.chat.id
        user_id = message.from_user.id
        try:
            if isUserInDb(user_id):
                deleteUser(user_id)
            user_data[chat_id] = {
                "username": getattr(message.from_user, "username", "") or "",
                "first_name": getattr(message.from_user, "first_name", "") or "",
            }
            _send_text(chat_id, "Выберите ваш курс:", reply_markup=gen_course_markup())
        except Exception as exc:
            send_to_logger(exc, user_id)

    def _start_command(message: Any) -> None:
        chat_id = message.chat.id
        user_id = message.from_user.id
        if isUserInDb(user_id):
            _send_menu(chat_id)
        else:
            _begin_registration(message)

    def _handle_command_during_input(message: Any, chat_id: int) -> None:
        command = (message.text or "").strip().split()[0].lstrip("/").lower()
        bot.clear_step_handler_by_chat_id(chat_id)
        user_data.pop(chat_id, None)
        friend_registration.pop(chat_id, None)
        if command == "start":
            _start_command(message)
        elif command == "registration":
            _begin_registration(message)
        elif command == "menu":
            _send_menu(chat_id)
        elif command == "profile":
            _send_profile(chat_id)
        else:
            _send_text(
                chat_id,
                "Ввод отменён. Используйте /registration для регистрации или /menu для меню.",
            )

    def handle_group_input(
        message: Any, chat_id: int, is_for_friend: bool = False
    ) -> None:
        text = (message.text or "").strip()
        if not text:
            _send_text(chat_id, "Группа не может быть пустой. Введите группу ещё раз:")
            bot.register_next_step_handler_by_chat_id(
                chat_id, handle_group_input, chat_id, is_for_friend
            )
            return

        if text.startswith("/"):
            _handle_command_during_input(message, chat_id)
            return

        group = normalize_group(text)
        if not group:
            _send_text(chat_id, "Не удалось распознать группу. Введите её ещё раз:")
            bot.register_next_step_handler_by_chat_id(
                chat_id, handle_group_input, chat_id, is_for_friend
            )
            return

        if is_for_friend:
            state = friend_registration.get(chat_id)
            if not state or "course" not in state or "school" not in state:
                _send_text(
                    chat_id,
                    "Сессия добавления друга истекла. Откройте «Друзья» ещё раз.",
                )
                return
            valid, actual_course, error = _check_group(
                state["school"], state["course"], group
            )
            if not valid:
                _send_text(
                    chat_id,
                    f"Группа {group} не найдена. Проверьте номер и введите ещё раз.\n{error}",
                )
                bot.register_next_step_handler_by_chat_id(
                    chat_id, handle_group_input, chat_id, True
                )
                return
            state["course"] = actual_course
            state["group"] = group
            _send_text(chat_id, "Хорошо , теперь введи его имя :)")
            bot.register_next_step_handler_by_chat_id(
                chat_id, handle_friend_name, chat_id
            )
            return

        state = user_data.get(chat_id)
        if not state or "course" not in state or "school" not in state:
            _send_text(
                chat_id,
                "Сессия регистрации истекла. Начните заново командой /registration.",
            )
            return
        valid, actual_course, error = _check_group(
            state["school"], state["course"], group
        )
        if not valid:
            _send_text(
                chat_id,
                f"Группа {group} не найдена. Проверьте номер и введите ещё раз.\n{error}",
            )
            bot.register_next_step_handler_by_chat_id(
                chat_id, handle_group_input, chat_id, False
            )
            return

        state["course"] = actual_course
        state["group"] = group
        result = registrate_user(
            chat_id,
            state.get("username") or getattr(message.from_user, "username", "") or "",
            state["course"],
            state["school"],
            group,
            True,
            state.get("first_name")
            or getattr(message.from_user, "first_name", "")
            or None,
        )
        user_data.pop(chat_id, None)
        _send_text(
            chat_id,
            result,
            reply_markup=_make_markup([[("В главное меню", "menu")]]),
        )

    def handle_friend_name(message: Any, chat_id: int) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            _handle_command_during_input(message, chat_id)
            return
        if not text:
            _send_text(chat_id, "Имя не может быть пустым. Введи имя ещё раз:")
            bot.register_next_step_handler_by_chat_id(
                chat_id, handle_friend_name, chat_id
            )
            return

        state = friend_registration.get(chat_id)
        if not state or "group" not in state:
            _send_text(
                chat_id,
                "Сессия добавления друга истекла. Откройте «Друзья» ещё раз.",
            )
            return
        if len(getfriends(chat_id)) >= MAX_FRIENDS:
            friend_registration.pop(chat_id, None)
            _send_text(
                chat_id,
                "У вас максимальное количество друзей!",
                reply_markup=gen_friends_markup(chat_id),
            )
            return

        addFriends(
            id=chat_id,
            course=state["course"],
            school=state["school"],
            group=state["group"],
            name=text[:64],
        )
        friend_registration.pop(chat_id, None)
        _send_text(
            chat_id,
            "Друг добавлен!",
            reply_markup=_make_markup([[("Вернуться в меню", "menu")]]),
        )

    # ------------------------------------------------------------------
    # Команды
    # ------------------------------------------------------------------
    @bot.message_handler(commands=["start"])
    def start_handler(message: Any) -> None:
        try:
            _touch(message.from_user.id)
            bot.clear_step_handler_by_chat_id(message.chat.id)
            _start_command(message)
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["registration"])
    def registration_handler(message: Any) -> None:
        try:
            _touch(message.from_user.id)
            bot.clear_step_handler_by_chat_id(message.chat.id)
            _begin_registration(message)
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["week"])
    def week_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            _touch(message.from_user.id)
            bot.clear_step_handler_by_chat_id(chat_id)
            _send_text(
                chat_id,
                "Выберите день недели:",
                reply_markup=gen_week_markup(),
            )
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["menu"])
    def menu_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            _touch(message.from_user.id)
            bot.clear_step_handler_by_chat_id(chat_id)
            _send_menu(chat_id)
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["profile"])
    def profile_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            _touch(message.from_user.id)
            bot.clear_step_handler_by_chat_id(chat_id)
            _send_profile(chat_id)
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["subscribe", "sub", "подписаться"])
    def subscribe_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            user_id = message.from_user.id
            _touch(user_id)
            if not isUserInDb(user_id):
                _send_text(
                    chat_id,
                    "Сначала пройдите регистрацию командой /registration.",
                )
                return
            if checkUserSub(user_id):
                _send_text(chat_id, "Вы и так были подписанны!")
                return
            updateUserSub(user_id, True)
            _send_text(chat_id, "Вы подписались на рассылку расписания!")
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["unsubscribe", "unsub", "отписаться"])
    def unsubscribe_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            user_id = message.from_user.id
            _touch(user_id)
            if isUserInDb(user_id) and checkUserSub(user_id):
                updateUserSub(user_id, False)
                _send_text(chat_id, "Вы отписались от рассылки расписания!")
            else:
                _send_text(
                    chat_id, "Вы не были подписаны на рассылку расписания."
                )
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["delete"])
    def delete_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            _touch(message.from_user.id)
            deleteUser(message.from_user.id)
            _send_text(chat_id, "Ваш профиль удален")
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["ping"])
    def ping_handler(message: Any) -> None:
        try:
            tcp_text, http_text = ping_telegram_api()
            _send_text(message.chat.id, f"pong!\n{tcp_text}\n{http_text}")
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=["DIS"])
    def dis_handler(message: Any) -> None:
        try:
            if not is_admin(message.from_user.id):
                return
            text = "Бот снова полностью функционирует! Можете пользоваться им снова!"
            for user in getAllSubscribedUsers(only_ids=False):
                user_id = user[0]
                try:
                    bot.send_message(user_id, text)
                except ApiTelegramException as exc:
                    if exc.error_code == 403:
                        deleteUser(user_id)
                    else:
                        send_to_logger(exc, user_id)
                except Exception as exc:
                    send_to_logger(exc, user_id)
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    @bot.message_handler(commands=list(WEEKDAYS_RU) + WEEKDAYS_EN)
    def day_command_handler(message: Any) -> None:
        try:
            chat_id = message.chat.id
            user_id = message.from_user.id
            _touch(user_id)
            bot.clear_step_handler_by_chat_id(chat_id)
            command = (message.text or "").split()[0].lstrip("/").lower()
            if command in WEEKDAYS_RU:
                day_index = WEEKDAYS_RU.index(command)
            elif command in WEEKDAYS_EN:
                day_index = WEEKDAYS_EN.index(command)
            else:
                _send_text(chat_id, "Такого дня нет!")
                return
            _send_schedule_text(
                chat_id,
                None,
                day_index=day_index,
                wId=True,
                id=user_id,
            )
        except Exception as exc:
            send_to_logger(exc, message.from_user.id)

    # ------------------------------------------------------------------
    # Inline-кнопки
    # ------------------------------------------------------------------
    @bot.callback_query_handler(func=lambda call: True)
    def callback_handler(call: Any) -> None:
        chat_id = call.message.chat.id if call.message else call.from_user.id
        data = str(call.data or "")
        _safe_answer(call)
        try:
            _touch(call.from_user.id)
            bot.clear_step_handler_by_chat_id(chat_id)
            if data == "None":
                if call.message:
                    _safe_delete(chat_id, call.message.message_id)
                return
            if call.message:
                _safe_delete(chat_id, call.message.message_id)

            if data == "menu":
                _send_menu(chat_id)
            elif data == "profile":
                _send_profile(chat_id)
            elif data == "unsub":
                updateUserSub(chat_id, False)
                _send_profile(chat_id)
            elif data == "sub":
                updateUserSub(chat_id, True)
                _send_profile(chat_id)
            elif data == "friends":
                _send_friends(chat_id)
            elif data == "friend_add":
                if len(getfriends(chat_id)) >= MAX_FRIENDS:
                    _send_text(
                        chat_id,
                        "У вас максимальное количество друзей!",
                        reply_markup=gen_friends_markup(chat_id),
                    )
                else:
                    friend_registration[chat_id] = {"id": chat_id}
                    _send_text(
                        chat_id,
                        "Какой курс у твоего друга?",
                        reply_markup=gen_course_markup(True),
                    )
            elif data.startswith("Fcourse_"):
                course = data.split("_", 1)[1]
                state = friend_registration.get(chat_id)
                if state is None:
                    _send_text(
                        chat_id,
                        "Сессия добавления друга истекла. Откройте «Друзья» ещё раз.",
                    )
                else:
                    state["course"] = course
                    _send_text(
                        chat_id,
                        "Выберите его школу:",
                        reply_markup=gen_school_markup(True),
                    )
            elif data.startswith("Fschool_"):
                try:
                    school_index = int(data.split("_", 1)[1])
                    school = schools[school_index]
                except (ValueError, IndexError):
                    _send_text(chat_id, "Школа не найдена. Откройте «Друзья» ещё раз.")
                    return
                state = friend_registration.get(chat_id)
                if state is None:
                    _send_text(
                        chat_id,
                        "Сессия добавления друга истекла. Откройте «Друзья» ещё раз.",
                    )
                else:
                    state["school"] = school
                    _send_text(
                        chat_id,
                        "Введите его группу (например, 4А52)\n"
                        "Буквы в номере группы - это кириллица:",
                    )
                    bot.register_next_step_handler_by_chat_id(
                        chat_id, handle_group_input, chat_id, True
                    )
            elif data == "friend_delete":
                _send_text(
                    chat_id,
                    "Выбери друга для удаления:",
                    reply_markup=gen_friends_markup(chat_id, True),
                )
            elif data.startswith("friend_delete_"):
                try:
                    index = int(data.rsplit("_", 1)[1])
                except ValueError:
                    index = -1
                deleteFriends(chat_id, index)
                fixFriendsIds(chat_id)
                _send_friends(chat_id)
            elif data.startswith("Fnext_week_"):
                try:
                    friend_index = int(data.rsplit("_", 1)[1])
                except ValueError:
                    _send_text(chat_id, "Друг не найден.")
                    return
                _send_text(
                    chat_id,
                    "Выберете день недели:",
                    reply_markup=gen_week_markup(
                        True, chat_id, friend_index, next_week=True
                    ),
                )
            elif data.startswith("FweekDay_"):
                _handle_friend_day(call, data, next_week=False)
            elif data.startswith("nFweekDay_"):
                _handle_friend_day(call, data, next_week=True)
            elif data.startswith("friend_"):
                try:
                    friend_index = int(data.rsplit("_", 1)[1])
                except ValueError:
                    _send_text(chat_id, "Друг не найден.")
                    return
                _send_text(
                    chat_id,
                    "Выберете день недели:",
                    reply_markup=gen_week_markup(True, chat_id, friend_index),
                )
            elif data == "schedule":
                _send_text(
                    chat_id,
                    _week_prompt(False),
                    reply_markup=gen_week_markup(),
                )
            elif data == "next_week_schedule":
                _send_text(
                    chat_id,
                    _week_prompt(True),
                    reply_markup=gen_week_markup(next_week=True),
                )
            elif data.startswith("weekDay_"):
                try:
                    day_index = int(data.split("_", 1)[1])
                except ValueError:
                    day_index = 0
                _send_schedule_text(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    day_index=day_index,
                    wId=True,
                    id=chat_id,
                )
            elif data.startswith("nweekDay_"):
                try:
                    day_index = int(data.split("_", 1)[1])
                except ValueError:
                    day_index = 0
                _send_schedule_text(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    day_index=day_index,
                    wId=True,
                    id=chat_id,
                    next_week=True,
                )
            elif data == "schedule_today":
                day_index = datetime.datetime.now().weekday()
                _send_schedule_text(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    day_index=day_index,
                    wId=True,
                    id=chat_id,
                )
            elif data == "schedule_next_day":
                day_index = datetime.datetime.now().weekday() + 1
                _send_schedule_text(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    day_index=day_index,
                    wId=True,
                    id=chat_id,
                )
            elif data == "schedule_week":
                _send_week_image(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    wId=True,
                    id=chat_id,
                )
            elif data == "schedule_next_week":
                _send_week_image(
                    chat_id,
                    _make_markup([[("Вернуться в меню", "menu")]]),
                    next_week=True,
                    wId=True,
                    id=chat_id,
                )
            elif data == "extra_info":
                _send_text(
                    chat_id,
                    "У нас есть канал в телеграме!\n"
                    "Там выкладываются новости бота , а так же там вы можете "
                    "оставлять свои идеи по улучшению проекта👨‍💻\n"
                    "@scheduletpunews",
                    reply_markup=_make_markup(
                        [
                            [("Поддержать проект донатом", "donate_req")],
                            [("Вернуться в меню", "menu")],
                        ]
                    ),
                )
            elif data == "donate_req":
                username = getattr(call.from_user, "username", None)
                first_name = getattr(call.from_user, "first_name", None) or ""
                user_label = (
                    f"@{username}"
                    if username
                    else first_name
                    if first_name
                    else "без имени"
                )
                send_to_logger(
                    f"💰 {user_label} (id: {call.from_user.id}) "
                    "открыл вкладку доната",
                    justInfo=True,
                )
                _send_donate(call, chat_id)
            elif data in ("adminMenu", "admin_stats"):
                _send_admin_panel(chat_id)
            elif data.startswith("admin_users_"):
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                try:
                    page = int(data.rsplit("_", 1)[1])
                except ValueError:
                    page = 0
                _send_admin_users(chat_id, page)
            elif data == "log":
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                _send_log(chat_id, reset=False)
            elif data == "updatelog":
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                _send_log(chat_id, reset=True)
            elif data == "getdb":
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                _send_db(chat_id)
            elif data == "cusers":
                if is_admin(chat_id):
                    _send_text(
                        chat_id,
                        f"users : {len(get_users())} , with sub : "
                        f"{len(getAllSubscribedUsers())}",
                        reply_markup=_make_markup([[("МЕНЮ", "adminMenu")]]),
                    )
            elif data == "getUsers":
                if is_admin(chat_id):
                    _send_text(
                        chat_id,
                        f"Число уникальных юзеров {get_unique()} , "
                        f"использований вообще - {get_usersUse()}",
                        reply_markup=_make_markup([[("МЕНЮ", "adminMenu")]]),
                    )
            elif data == "test":
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                today = datetime.date.today()
                new_year = datetime.date(today.year + 1, 1, 1)
                days_left = (new_year - today).days
                _send_text(
                    chat_id,
                    f"test\nДо нового года осталось {days_left} дней",
                    reply_markup=_make_markup(
                        [
                            [("МЕНЮ", "adminMenu")],
                            [("Удалить предмет", "delete_pair")],
                        ]
                    ),
                )
            elif data == "delete_pair":
                _delete_pair_menu(chat_id)
            elif data.startswith("del_l_"):
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                _delete_lecture(chat_id, data, undo=False)
            elif data.startswith("undel_"):
                if not is_admin(chat_id):
                    _send_menu(chat_id)
                    return
                _delete_lecture(chat_id, data, undo=True)
            elif data.startswith("course_"):
                try:
                    course = int(data.split("_", 1)[1])
                except ValueError:
                    return
                state = user_data.get(chat_id)
                if state is None:
                    state = {
                        "username": getattr(call.from_user, "username", "") or "",
                        "first_name": getattr(call.from_user, "first_name", "") or "",
                    }
                    user_data[chat_id] = state
                state["course"] = course
                _send_text(
                    chat_id,
                    "Выберите вашу школу:",
                    reply_markup=gen_school_markup(),
                )
            elif data.startswith("school_"):
                try:
                    school_index = int(data.split("_", 1)[1])
                    school = schools[school_index]
                except (ValueError, IndexError):
                    _send_text(chat_id, "Школа не найдена. Начните регистрацию заново.")
                    return
                state = user_data.get(chat_id)
                if not state or "course" not in state:
                    _send_text(
                        chat_id,
                        "Сессия регистрации истекла. Начните заново командой /registration.",
                    )
                    return
                state["school"] = school
                _send_text(
                    chat_id,
                    "Введите вашу группу (например, 4А52)\n"
                    "Буквы в номере группы - это кириллица:",
                )
                bot.register_next_step_handler_by_chat_id(
                    chat_id, handle_group_input, chat_id, False
                )
            else:
                _send_menu(chat_id)
        except Exception as exc:
            send_to_logger(exc, chat_id)

    def _handle_friend_day(call: Any, data: str, next_week: bool) -> None:
        chat_id = call.message.chat.id
        parts = data.split("_")
        try:
            day_index = int(parts[1])
            friend_index = int(parts[-1])
        except (ValueError, IndexError):
            _send_text(chat_id, "Друг не найден.")
            return
        friend_rows = getFriend(chat_id, friend_index)
        if not friend_rows:
            _send_text(
                chat_id,
                "Друг не найден. Откройте «Друзья» и выберите его заново.",
                reply_markup=gen_friends_markup(chat_id),
            )
            return
        friend = friend_rows[0]
        _send_schedule_text(
            chat_id,
            _make_markup(
                [
                    [("Друзья", "friends")],
                    [("Вернуться в меню", "menu")],
                ]
            ),
            day_index=day_index,
            course=friend[2],
            group=friend[4],
            school=friend[3],
            forFriend=True,
            next_week=next_week,
            friend_owner_id=chat_id,
            friend_index=friend_index,
        )

    def _send_log(chat_id: int, reset: bool) -> None:
        markup = _make_markup([[("МЕНЮ", "adminMenu")]])
        try:
            _ensure_log_file()
            _send_document(
                chat_id,
                LOG_PATH,
                reply_markup=markup,
                caption="Log was updated! , old log file:" if reset else None,
            )
            if reset:
                LOG_PATH.write_text("LOG", encoding="utf-8")
        except Exception as exc:
            send_to_logger(exc, chat_id)
            _send_text(
                chat_id,
                f"Не удалось отправить лог: {exc}",
                reply_markup=markup,
            )

    def _send_db(chat_id: int) -> None:
        markup = _make_markup([[("МЕНЮ", "adminMenu")]])
        handle = tempfile.NamedTemporaryFile(
            prefix="schedule_tpu_", suffix=".db", delete=False
        )
        path = handle.name
        handle.close()
        try:
            backup_database(path)
            _send_document(chat_id, path, reply_markup=markup)
        except Exception as exc:
            send_to_logger(exc, chat_id)
            _send_text(
                chat_id,
                f"Не удалось получить БД: {exc}",
                reply_markup=markup,
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _send_donate(call: Any, chat_id: int) -> None:
        markup = _make_markup([[("Вернуться в меню", "menu")]])
        try:
            buffer = BytesIO()
            qrcode.make(DONATE_LINK).save(buffer, format="PNG")
            buffer.seek(0)
            buffer.name = "qr.png"
            bot.send_photo(
                chat_id,
                buffer,
                reply_markup=markup,
                caption=(
                    "Вы можете поддержать нас копеечкой по ссылке⬇️ "
                    f"или по QR⬆️\n{DONATE_LINK}"
                ),
            )
        except Exception as exc:
            send_to_logger(exc, chat_id)
            _send_text(
                chat_id,
                f"Вы можете поддержать нас копеечкой по ссылке⬇️\n{DONATE_LINK}",
                reply_markup=markup,
            )

    def _delete_pair_menu(chat_id: int) -> None:
        if not is_admin(chat_id):
            _send_menu(chat_id)
            return
        wait = _wait_message(chat_id)
        try:
            data_rows, ok = webside(raw=True, wId=True, id=chat_id)
        finally:
            if wait is not None:
                _safe_delete(chat_id, getattr(wait, "message_id", None))
        if ok is not True:
            if ok is False:
                send_to_logger(data_rows, chat_id, isntanexeption=True)
            _send_text(
                chat_id,
                data_rows,
                reply_markup=_make_markup([[("МЕНЮ", "adminMenu")]]),
            )
            return

        names: list[str] = []
        for row in data_rows:
            for cell in row[1:]:
                first_line = cell.splitlines()[0].strip() if cell else ""
                if not first_line:
                    continue
                if "нерабоч" in first_line.lower():
                    continue
                if first_line not in names:
                    names.append(first_line)
        users_lects[chat_id] = names

        if not names:
            _send_text(
                chat_id,
                "В текущем расписании нет предметов.",
                reply_markup=_make_markup([[("МЕНЮ", "adminMenu")]]),
            )
            return

        rows: list[list[tuple[str, str]]] = []
        for index, name in enumerate(names):
            label = name if len(name) <= 60 else name[:57] + "..."
            rows.append([(label, f"del_l_{index}")])
        rows.append([("МЕНЮ", "adminMenu")])
        _send_text(
            chat_id,
            "Выберите предмет , который вы не хотите видеть в своем расписании: ",
            reply_markup=_make_markup(rows),
        )

    def _delete_lecture(chat_id: int, data: str, undo: bool) -> None:
        try:
            index = int(data.rsplit("_", 1)[1])
        except ValueError:
            _send_text(chat_id, "Предмет не найден.")
            return
        names = users_lects.get(chat_id) or []
        if index < 0 or index >= len(names):
            _send_text(chat_id, "Предмет не найден. Откройте меню заново.")
            return
        name = names[index]
        if undo:
            delete_deleted_lecture(chat_id, name)
            _send_text(
                chat_id,
                f"Предмет {name} возвращён в расписание.",
                reply_markup=_make_markup([[("МЕНЮ", "adminMenu")]]),
            )
        else:
            add_deleted_lectures(chat_id, name)
            _send_text(
                chat_id,
                f"Предмет {name} удален , он больше не будет появляться "
                "в вашем расписании",
                reply_markup=_make_markup(
                    [
                        [("Отмена", f"undel_{index}")],
                        [("МЕНЮ", "adminMenu")],
                    ]
                ),
            )

    retry_delay = 5
    while True:
        try:
            bot.polling(
                none_stop=True,
                interval=0,
                timeout=30,
                long_polling_timeout=20,
                skip_pending=True,
            )
            retry_delay = 5
        except Exception as exc:
            send_to_logger(exc)
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)


def distributionSide() -> None:
    while True:
        try:
            today = datetime.date.today()
            if DateManager(int(today.strftime("%Y%m%d"))):
                send_to_logger(
                    f"Уникальных юзеров: {get_unique()} , "
                    f"юзеров : {get_usersUse()}",
                    justInfo=True,
                )
                clearUsers()

                if today.weekday() == 6:
                    LOGGER.info("Воскресенье — рассылка пропущена")
                else:
                    users = getAllSubscribedUsers()
                    same_groups = find_users_with_the_same_schedule(users)
                    for (_school_key, _group_key), user_rows in same_groups.items():
                        sample = user_rows[0]
                        school = sample[3]
                        group = sample[4]
                        stored_course = sample[2]
                        try:
                            info = get_client().resolve_group(
                                school, stored_course, group
                            )
                        except TpuScheduleError as exc:
                            send_to_logger(exc, group, isntanexeption=True)
                            continue
                        actual_course = int(info.course)
                        for user in user_rows:
                            if int(user[2]) != actual_course:
                                updateUserCourse(user[0], actual_course)
                        schedule_text, ok = webside(
                            day_index=today.weekday(),
                            group=group,
                            school=school,
                            course=actual_course,
                        )
                        if ok is not True:
                            if ok is False:
                                send_to_logger(
                                    schedule_text, group, isntanexeption=True
                                )
                            continue
                        markup = _make_markup(
                            [
                                [("Отписаться от рассылки", "unsub")],
                                [("Удалить это сообщение", "None")],
                            ]
                        )
                        recipients = [user[0] for user in user_rows]
                        sent_recipients: list[int] = []
                        network_failed = False
                        for user_id in recipients:
                            try:
                                bot.send_message(
                                    user_id,
                                    f"Расписание для {school} , {actual_course} курс , "
                                    f"группа {group}:\n\n{schedule_text}",
                                    reply_markup=markup,
                                )
                                record_event("daily_sent", user_id, today)
                                sent_recipients.append(user_id)
                            except ApiTelegramException as exc:
                                if getattr(exc, "error_code", None) == 403:
                                    deleteUser(user_id)
                                elif _is_network_error(exc):
                                    send_to_logger(exc, user_id)
                                    network_failed = True
                                    break
                                else:
                                    send_to_logger(exc, user_id)
                            except Exception as exc:
                                send_to_logger(exc, user_id)
                                if _is_network_error(exc):
                                    network_failed = True
                                    break
                        send_to_logger(
                            f"Отправленно расписание для {school} , "
                            f"{actual_course} курс , группа {group}: "
                            f"{sent_recipients}"
                            + (" (остановлено из-за сетевой ошибки)" if network_failed else ""),
                            justInfo=True,
                        )
                        if network_failed:
                            LOGGER.warning(
                                "Рассылка остановлена из-за сетевой ошибки"
                            )
                            break
            time.sleep(60 * CHECK_FREQUENCY)
        except Exception as exc:
            send_to_logger(exc)
            time.sleep(60)


def courseSyncSide() -> None:
    last_sync_date: datetime.date | None = None
    while True:
        try:
            today = datetime.date.today()
            if last_sync_date != today:
                try:
                    result = sync_all_courses()
                    LOGGER.info("Синхронизация курсов: %s", result)
                    last_sync_date = today
                except Exception as exc:
                    send_to_logger(exc)
            time.sleep(1800)
        except Exception as exc:
            send_to_logger(exc)
            time.sleep(300)


def _parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Telegram-бот расписания ТПУ"
    )
    parser.add_argument(
        "-m",
        "--m",
        "--message",
        dest="message",
        help="Текст оповещения. Если указан — отправить и выйти",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Отправить всем пользователям, включая отписавшихся",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только посчитать получателей, ничего не отправлять",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.05,
        help="Пауза между сообщениями в секундах (по умолчанию 0.05)",
    )
    return parser.parse_args()


def _broadcast_message(args: argparse.Namespace) -> None:
    message = str(args.message or "").strip()
    if not message:
        print("Пустое сообщение — отправлять нечего.")
        return

    users = get_broadcast_users(include_unsubscribed=bool(args.all))
    mode = "все пользователи" if args.all else "подписчики"
    if not users:
        print(f"Получателей нет ({mode}).")
        return
    if args.dry_run:
        print(f"Получателей ({mode}): {len(users)}. Отправка не выполнялась.")
        return

    sent = 0
    blocked = 0
    failed = 0
    network_failed = False
    delay = max(0.0, float(args.delay))
    total = len(users)
    print(f"Отправка оповещения: {total} получателей ({mode}).")

    for index, user in enumerate(users, start=1):
        user_id = user[0]
        try:
            _send_text(user_id, message)
            sent += 1
        except ApiTelegramException as exc:
            if getattr(exc, "error_code", None) == 403:
                blocked += 1
            elif _is_network_error(exc):
                failed += 1
                send_to_logger(exc, user_id)
                network_failed = True
                break
            else:
                failed += 1
                send_to_logger(exc, user_id)
        except Exception as exc:
            failed += 1
            send_to_logger(exc, user_id)
            if _is_network_error(exc):
                network_failed = True
                break

        if delay:
            time.sleep(delay)
        if index % 25 == 0:
            print(f"Отправлено {index}/{total}...")

    print(
        f"Готово: отправлено {sent}, заблокировали бота {blocked}, "
        f"ошибок {failed}."
        + (" Отправка остановлена из-за сетевой ошибки." if network_failed else "")
    )


def main() -> None:
    args = _parse_cli_args()
    _ensure_log_file()
    if args.message is not None:
        _broadcast_message(args)
        return
    print(entry_art)
    telegram_thread = threading.Thread(
        target=telegramSide, name="telegram", daemon=True
    )
    distribution_thread = threading.Thread(
        target=distributionSide, name="distribution", daemon=True
    )
    course_sync_thread = threading.Thread(
        target=courseSyncSide, name="course-sync", daemon=True
    )
    telegram_thread.start()
    distribution_thread.start()
    course_sync_thread.start()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        LOGGER.info("Остановка бота")


if __name__ == "__main__":
    main()
