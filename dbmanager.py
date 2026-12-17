"""Работа с SQLite-базой бота.

Все запросы параметризованы, соединения короткоживущие, запись защищена
RLock. Схема создаётся и мигрирует сама при импорте.
"""

from __future__ import annotations

import datetime
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from tpu_norm import normalize_group, normalize_school

LOGGER = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
_ENV_DB_PATH = os.getenv("TPU_DB_PATH", "").strip()
DB_PATH = (
    Path(_ENV_DB_PATH).expanduser()
    if _ENV_DB_PATH
    else BASE_DIR / "db" / "info.db"
)
DB_DIR = DB_PATH.parent
stPatch = str(DB_PATH)  # старое имя для совместимости

_LOCK = threading.RLock()

_TABLES = {
    "date": "(date integer)",
    "users": (
        "(id integer, username string, course integer, school string, "
        "'group' string, sub integer, first_name string)"
    ),
    "Friends": (
        "(id integer, friendName string, friendcourse integer, "
        "friendschool string, friendgroup string, Friendid integer)"
    ),
    "todayUsers": "(uses integer, isUnuque integer)",
    "lectures_deleted": "(id integer, lecture_name string)",
    "events": "(day string, chat_id integer, kind string)",
    "graduated_groups": (
        "(school string, 'group' string, marked_at string, "
        "PRIMARY KEY (school, 'group'))"
    ),
}

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_users_id ON users (id)",
    'CREATE INDEX IF NOT EXISTS idx_friends_owner ON Friends (id, Friendid)',
    "CREATE INDEX IF NOT EXISTS idx_deleted_owner ON lectures_deleted (id)",
    "CREATE INDEX IF NOT EXISTS idx_today_uses ON todayUsers (uses)",
    "CREATE INDEX IF NOT EXISTS idx_events_day_kind ON events (day, kind)",
)


def _today() -> datetime.date:
    return datetime.date.today()


def _day_str(day: datetime.date | None = None) -> str:
    return (day or _today()).isoformat()


@contextmanager
def _db(write: bool = False):
    DB_DIR.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        connection = sqlite3.connect(DB_PATH, timeout=30.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            yield connection
            if write:
                connection.commit()
        except Exception:
            if write:
                connection.rollback()
            raise
        finally:
            connection.close()


def makeDb() -> None:
    """Создаёт таблицы и добавляет новые колонки в существующую базу."""
    with _db(write=True) as connection:
        try:
            connection.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            LOGGER.warning("Не удалось включить WAL", exc_info=True)

        for table, columns in _TABLES.items():
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {table} {columns}"
            )

        user_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(users)")
        }
        if "first_name" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN first_name string")

        for statement in _INDEXES:
            connection.execute(statement)


def _insert_event(
    connection: sqlite3.Connection,
    kind: str,
    chat_id: int | str | None = None,
    day: datetime.date | None = None,
) -> None:
    connection.execute(
        "INSERT INTO events (day, chat_id, kind) VALUES (?, ?, ?)",
        (_day_str(day), chat_id, kind),
    )


def record_event(
    kind: str,
    chat_id: int | str | None = None,
    day: datetime.date | None = None,
) -> None:
    with _db(write=True) as connection:
        _insert_event(connection, kind, chat_id, day)


def _graduated_set(connection: sqlite3.Connection) -> set[tuple[str, str]]:
    rows = connection.execute(
        'SELECT school, "group" FROM graduated_groups'
    ).fetchall()
    return {(str(row["school"]), str(row["group"])) for row in rows}


def mark_graduated_group(school: str, group: str) -> None:
    """Помечает группу как выпускную: её пропускают синхронизация и рассылка."""
    school_norm = normalize_school(school)
    group_norm = normalize_group(group)
    if not school_norm or not group_norm:
        return
    try:
        with _db(write=True) as connection:
            connection.execute(
                """
                INSERT INTO graduated_groups (school, "group", marked_at)
                VALUES (?, ?, ?)
                ON CONFLICT (school, "group") DO UPDATE SET marked_at = excluded.marked_at
                """,
                (
                    school_norm,
                    group_norm,
                    datetime.datetime.now().isoformat(timespec="seconds"),
                ),
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось пометить группу как выпускную: %s", exc)


def unmark_graduated_group(school: str, group: str) -> None:
    school_norm = normalize_school(school)
    group_norm = normalize_group(group)
    try:
        with _db(write=True) as connection:
            connection.execute(
                'DELETE FROM graduated_groups WHERE school = ? AND "group" = ?',
                (school_norm, group_norm),
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось снять отметку выпускной группы: %s", exc)


def get_graduated_groups() -> set[tuple[str, str]]:
    try:
        with _db() as connection:
            return _graduated_set(connection)
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить выпускные группы: %s", exc)
        return set()


def is_graduated_group(school: str, group: str) -> bool:
    key = (normalize_school(school), normalize_group(group))
    return key in get_graduated_groups()


# ----------------------------------------------------------------------
# Удалённые предметы (админская функция)
# ----------------------------------------------------------------------
def get_deleted_lectures(id: int) -> list[tuple]:
    try:
        with _db() as connection:
            rows = connection.execute(
                "SELECT lecture_name FROM lectures_deleted WHERE id = ?", (id,)
            ).fetchall()
        return [tuple(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить удалённые предметы: %s", exc)
        return []


def add_deleted_lectures(id: int, lecture_name: str) -> None:
    try:
        with _db(write=True) as connection:
            exists = connection.execute(
                "SELECT 1 FROM lectures_deleted WHERE id = ? AND lecture_name = ? LIMIT 1",
                (id, lecture_name),
            ).fetchone()
            if exists is None:
                connection.execute(
                    "INSERT INTO lectures_deleted (id, lecture_name) VALUES (?, ?)",
                    (id, lecture_name),
                )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось добавить удалённый предмет: %s", exc)


def delete_deleted_lecture(id: int, lecture_name: str) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                "DELETE FROM lectures_deleted WHERE id = ? AND lecture_name = ?",
                (id, lecture_name),
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось вернуть удалённый предмет: %s", exc)


def clearDeletedLectures(id: int) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                "DELETE FROM lectures_deleted WHERE id = ?", (id,)
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось очистить удалённые предметы: %s", exc)


# ----------------------------------------------------------------------
# Счётчики использования
# ----------------------------------------------------------------------
def update_users(id: int) -> None:
    try:
        day = _today().isoformat()
        with _db(write=True) as connection:
            exists = connection.execute(
                "SELECT 1 FROM todayUsers WHERE uses = ? LIMIT 1", (id,)
            ).fetchone()
            connection.execute(
                "INSERT INTO todayUsers (uses, isUnuque) VALUES (?, ?)",
                (id, 1 if exists is None else 0),
            )
            connection.execute(
                """
                INSERT INTO events (day, chat_id, kind)
                SELECT ?, ?, 'active'
                WHERE NOT EXISTS (
                    SELECT 1 FROM events
                    WHERE day = ? AND chat_id = ? AND kind = 'active'
                )
                """,
                (day, id, day, id),
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось обновить статистику пользователя: %s", exc)


def get_unique() -> int:
    try:
        with _db() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM todayUsers WHERE isUnuque = 1"
                ).fetchone()[0]
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить число уникальных пользователей: %s", exc)
        return 0


def get_usersUse() -> int:
    try:
        with _db() as connection:
            return int(
                connection.execute("SELECT COUNT(*) FROM todayUsers").fetchone()[0]
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить число использований: %s", exc)
        return 0


def clearUsers() -> None:
    try:
        with _db(write=True) as connection:
            connection.execute("DELETE FROM todayUsers")
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось очистить todayUsers: %s", exc)


def DateManager(datenow: int = 0) -> bool:
    """Возвращает True, если наступил новый день (и запоминает его)."""
    try:
        with _db(write=True) as connection:
            row = connection.execute("SELECT date FROM date LIMIT 1").fetchone()
            if row is not None and row["date"] == datenow:
                return False
            connection.execute("DELETE FROM date")
            connection.execute("INSERT INTO date (date) VALUES (?)", (datenow,))
        LOGGER.info("Дата рассылки обновлена на %s", datenow)
        return True
    except sqlite3.DatabaseError as exc:
        LOGGER.error("При обновлении даты произошла ошибка: %s", exc)
        return False


# ----------------------------------------------------------------------
# Пользователи
# ----------------------------------------------------------------------
_USER_COLUMNS = 'id, username, course, school, "group", sub'


def _user_tuple(row: sqlite3.Row) -> tuple:
    return (
        row["id"],
        row["username"],
        row["course"],
        row["school"],
        row["group"],
        row["sub"],
    )


def getUserInfo(id: int) -> tuple | None:
    try:
        with _db() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? LIMIT 1", (id,)
            ).fetchone()
        return _user_tuple(row) if row is not None else None
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить пользователя %s: %s", id, exc)
        return None


def getAllSubscribedUsers(only_ids: bool = False) -> list[tuple]:
    try:
        with _db() as connection:
            rows = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE sub = 1"
            ).fetchall()
            graduated = _graduated_set(connection)
        result: list[tuple] = []
        for row in rows:
            key = (
                normalize_school(row["school"]),
                normalize_group(row["group"]),
            )
            if key in graduated:
                continue
            result.append((row["id"],) if only_ids else tuple(row))
        return result
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить подписанных пользователей: %s", exc)
        return []


def get_broadcast_users(include_unsubscribed: bool = False) -> list[tuple]:
    """Получатели оповещения: без выпускных групп, по умолчанию подписчики."""
    try:
        with _db() as connection:
            query = f"SELECT {_USER_COLUMNS} FROM users"
            if not include_unsubscribed:
                query += " WHERE sub = 1"
            rows = connection.execute(query).fetchall()
            graduated = _graduated_set(connection)
        result: list[tuple] = []
        for row in rows:
            key = (
                normalize_school(row["school"]),
                normalize_group(row["group"]),
            )
            if key in graduated:
                continue
            result.append(tuple(row))
        return result
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить получателей оповещения: %s", exc)
        return []


def registrate_user(
    id: int,
    username: str,
    course: int,
    school: str,
    group: str,
    sub: bool = True,
    first_name: str | None = None,
) -> str:
    try:
        if isUserInDb(id):
            return "Вы уже есть в датабазе!"
        with _db(write=True) as connection:
            connection.execute(
                """
                INSERT INTO users
                    (id, username, course, school, "group", sub, first_name)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id,
                    (username or "").strip(),
                    int(course),
                    str(school).strip().upper(),
                    str(group).strip().upper(),
                    int(bool(sub)),
                    (first_name or "").strip() or None,
                ),
            )
            _insert_event(connection, "registration", id)
        return (
            "Вы зарегистрированны , ваши данные : \n"
            f"Курс - {course} \nШкола - {school} \nГруппа - {group}"
        )
    except (sqlite3.DatabaseError, ValueError) as exc:
        LOGGER.error("При регистрации пользователя произошла ошибка: %s", exc)
        return f"При регистрации пользователя произошла ошибка: {exc}"


def updateUserName(id: int, username: str, first_name: str | None = None) -> None:
    try:
        with _db(write=True) as connection:
            if first_name is None:
                connection.execute(
                    "UPDATE users SET username = ? WHERE id = ?", (username, id)
                )
            else:
                connection.execute(
                    "UPDATE users SET username = ?, first_name = ? WHERE id = ?",
                    (username, first_name, id),
                )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось обновить имя пользователя: %s", exc)


def updateUserSub(id: int, sub: bool) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                "UPDATE users SET sub = ? WHERE id = ?", (int(bool(sub)), id)
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось обновить подписку пользователя: %s", exc)


def updateUserCourse(id: int, course: int) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                "UPDATE users SET course = ? WHERE id = ?", (int(course), id)
            )
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        LOGGER.error("Не удалось обновить курс пользователя %s: %s", id, exc)


def isUserInDb(id: int) -> bool:
    try:
        with _db() as connection:
            row = connection.execute(
                "SELECT 1 FROM users WHERE id = ? LIMIT 1", (id,)
            ).fetchone()
        return row is not None
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось проверить пользователя %s: %s", id, exc)
        return False


def checkUserSub(id: int) -> bool:
    try:
        with _db() as connection:
            row = connection.execute(
                "SELECT sub FROM users WHERE id = ? LIMIT 1", (id,)
            ).fetchone()
        return bool(row and row["sub"])
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось проверить подписку пользователя: %s", exc)
        return False


def get_users() -> list[tuple]:
    try:
        with _db() as connection:
            rows = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users"
            ).fetchall()
        return [tuple(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить пользователей: %s", exc)
        return []


def deleteUser(id: int) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute("DELETE FROM users WHERE id = ?", (id,))
            connection.execute("DELETE FROM Friends WHERE id = ?", (id,))
            connection.execute(
                "DELETE FROM lectures_deleted WHERE id = ?", (id,)
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось удалить профиль пользователя %s: %s", id, exc)


def getUserProfile(
    id: int, username: str | None = None, firstname: str | None = None
) -> str:
    try:
        with _db() as connection:
            row = connection.execute(
                'SELECT course, school, "group", sub FROM users WHERE id = ? LIMIT 1',
                (id,),
            ).fetchone()
        if row is None:
            return "У вас нет профиля , пройдите регистрацию коммандой /registration."
        subscription = (
            "Вы подписаны на рассылку📬"
            if bool(row["sub"])
            else "Вы не подписаны на рассылку📭"
        )
        return (
            f"{subscription}\n"
            f"Курс - {row['course']}\n"
            f"Школа - {row['school']}\n"
            f"Группа - {row['group']}"
        )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить профиль пользователя %s: %s", id, exc)
        return f"Произошла ошибка при получении профиля: {exc}"


# ----------------------------------------------------------------------
# Друзья
# ----------------------------------------------------------------------
def getfriends(id: int) -> list[tuple]:
    try:
        with _db() as connection:
            rows = connection.execute(
                """
                SELECT id, friendName, friendcourse, friendschool,
                       friendgroup, Friendid
                FROM Friends WHERE id = ? ORDER BY Friendid
                """,
                (id,),
            ).fetchall()
        return [tuple(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить друзей: %s", exc)
        return []


def get_all_friends() -> list[tuple]:
    try:
        with _db() as connection:
            rows = connection.execute(
                """
                SELECT id, friendName, friendcourse, friendschool,
                       friendgroup, Friendid
                FROM Friends ORDER BY id, Friendid
                """
            ).fetchall()
        return [tuple(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить всех друзей: %s", exc)
        return []


def addFriends(id: int, course: int, school: str, group: str, name: str) -> None:
    try:
        with _db(write=True) as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(Friendid), -1) + 1 FROM Friends WHERE id = ?",
                (id,),
            ).fetchone()
            next_index = int(row[0])
            connection.execute(
                """
                INSERT INTO Friends
                    (id, friendName, friendcourse, friendschool, friendgroup, Friendid)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    id,
                    str(name).strip(),
                    int(course),
                    str(school).strip().upper(),
                    str(group).strip().upper(),
                    next_index,
                ),
            )
            _insert_event(connection, "friend_add", id)
    except (sqlite3.DatabaseError, ValueError) as exc:
        LOGGER.error("Не удалось добавить друга: %s", exc)


def updateFriendCourse(id: int, index: int, course: int) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                """
                UPDATE Friends SET friendcourse = ?
                WHERE id = ? AND Friendid = ?
                """,
                (int(course), id, index),
            )
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        LOGGER.error("Не удалось обновить курс друга: %s", exc)


def deleteFriends(id: int, index: int) -> None:
    try:
        with _db(write=True) as connection:
            connection.execute(
                "DELETE FROM Friends WHERE id = ? AND Friendid = ?", (id, index)
            )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось удалить друга: %s", exc)


def getFriend(id: int, index: int | None = None) -> list[tuple]:
    try:
        with _db() as connection:
            if index is None:
                rows = connection.execute(
                    """
                    SELECT id, friendName, friendcourse, friendschool,
                           friendgroup, Friendid
                    FROM Friends WHERE id = ? ORDER BY Friendid
                    """,
                    (id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT id, friendName, friendcourse, friendschool,
                           friendgroup, Friendid
                    FROM Friends WHERE id = ? AND Friendid = ? LIMIT 1
                    """,
                    (id, index),
                ).fetchall()
        return [tuple(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить друга: %s", exc)
        return []


def fixFriendsIds(id: int) -> None:
    try:
        with _db(write=True) as connection:
            rows = connection.execute(
                """
                SELECT id, friendName, friendcourse, friendschool, friendgroup
                FROM Friends WHERE id = ? ORDER BY Friendid, rowid
                """,
                (id,),
            ).fetchall()
            connection.execute("DELETE FROM Friends WHERE id = ?", (id,))
            for index, row in enumerate(rows):
                connection.execute(
                    """
                    INSERT INTO Friends
                        (id, friendName, friendcourse, friendschool,
                         friendgroup, Friendid)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"],
                        row["friendName"],
                        row["friendcourse"],
                        row["friendschool"],
                        row["friendgroup"],
                        index,
                    ),
                )
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось перенумеровать друзей: %s", exc)


# ----------------------------------------------------------------------
# Админ-статистика
# ----------------------------------------------------------------------
def get_admin_stats(day: datetime.date | None = None) -> dict:
    day_str = _day_str(day)
    try:
        with _db() as connection:
            total_users = int(
                connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            )
            graduated = _graduated_set(connection)
            subscribed_rows = connection.execute(
                'SELECT school, "group" FROM users WHERE sub = 1'
            ).fetchall()
            subscribed = sum(
                1
                for row in subscribed_rows
                if (
                    normalize_school(row["school"]),
                    normalize_group(row["group"]),
                )
                not in graduated
            )
            friends = int(
                connection.execute("SELECT COUNT(*) FROM Friends").fetchone()[0]
            )
            active_today = int(
                connection.execute(
                    """
                    SELECT COUNT(DISTINCT chat_id) FROM events
                    WHERE day = ? AND kind = 'active'
                    """,
                    (day_str,),
                ).fetchone()[0]
            )
            rows = connection.execute(
                """
                SELECT kind, COUNT(*) AS count FROM events
                WHERE day = ? GROUP BY kind
                """,
                (day_str,),
            ).fetchall()
        events = {str(row["kind"]): int(row["count"]) for row in rows}
        return {
            "total_users": total_users,
            "subscribed": subscribed,
            "friends": friends,
            "active_today": active_today,
            "events": events,
            "actions_today": sum(events.values()),
        }
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить админ-статистику: %s", exc)
        return {
            "total_users": 0,
            "subscribed": 0,
            "friends": 0,
            "active_today": 0,
            "events": {},
            "actions_today": 0,
        }


def get_users_page(page: int, per_page: int = 10) -> tuple[int, list[dict]]:
    per_page = max(1, int(per_page))
    offset = max(0, int(page)) * per_page
    try:
        with _db() as connection:
            total = int(
                connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            )
            rows = connection.execute(
                """
                SELECT u.id, u.username, u.course, u.school, u."group",
                       u.sub, u.first_name,
                       (SELECT COUNT(*) FROM Friends f WHERE f.id = u.id)
                           AS friends_count
                FROM users u
                ORDER BY u.rowid DESC
                LIMIT ? OFFSET ?
                """,
                (per_page, offset),
            ).fetchall()
        return total, [dict(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        LOGGER.error("Не удалось получить страницу пользователей: %s", exc)
        return 0, []


def backup_database(destination: str | Path) -> str:
    """Создаёт консистентную копию SQLite (учитывая WAL)."""
    destination = str(destination)
    with _db() as source:
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
    return destination


makeDb()


__all__ = [
    "DB_PATH",
    "DateManager",
    "addFriends",
    "add_deleted_lectures",
    "backup_database",
    "checkUserSub",
    "clearDeletedLectures",
    "clearUsers",
    "deleteFriends",
    "deleteUser",
    "delete_deleted_lecture",
    "fixFriendsIds",
    "getAllSubscribedUsers",
    "getFriend",
    "getUserInfo",
    "get_all_friends",
    "getUserProfile",
    "get_admin_stats",
    "get_broadcast_users",
    "get_deleted_lectures",
    "get_graduated_groups",
    "get_unique",
    "get_users",
    "get_usersUse",
    "get_users_page",
    "getfriends",
    "isUserInDb",
    "is_graduated_group",
    "mark_graduated_group",
    "makeDb",
    "record_event",
    "registrate_user",
    "updateFriendCourse",
    "updateUserName",
    "updateUserCourse",
    "updateUserSub",
    "unmark_graduated_group",
    "update_users",
]
