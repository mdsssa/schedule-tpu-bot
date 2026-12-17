"""Нормализация школы и группы ТПУ.

Вынесено в отдельный модуль без тяжёлых зависимостей, чтобы одинаково
сравнивать группы в базе, клиенте сайта и Telegram-боте.
"""

from __future__ import annotations

import re

_LATIN_LOOKALIKES = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def normalize_group(value: str | None) -> str:
    """Приводит группу к виду сайта: верхний регистр, кириллица, без пробелов."""
    text = re.sub(r"\s+", "", str(value or "").strip().upper())
    if any(char.isdigit() for char in text):
        text = text.translate(_LATIN_LOOKALIKES)
    return text


def normalize_school(value: str | None) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = text.replace("«", " ").replace("»", " ").replace('"', " ").replace("'", " ")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return " ".join(text.split())


def group_key(value: str | None) -> str:
    """Ключ для сравнения групп с учётом ведущих нулей (741 == 0741)."""
    normalized = normalize_group(value)
    return normalized.lstrip("0") or normalized
