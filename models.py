"""Shared domain constants, helper functions, and dataclasses for RemindingTG-Bot."""

from __future__ import annotations

import re
from dataclasses import dataclass

DAYS_RU: dict[str, int] = {
    "ВС": 0,
    "ПН": 1,
    "ВТ": 2,
    "СР": 3,
    "ЧТ": 4,
    "ПТ": 5,
    "СБ": 6,
}

DAYS_SHORT_BY_NUM: dict[int, str] = {v: k for k, v in DAYS_RU.items()}

DAYS_RU_FULL: dict[int, str] = {
    0: "Воскресенье",
    1: "Понедельник",
    2: "Вторник",
    3: "Среда",
    4: "Четверг",
    5: "Пятница",
    6: "Суббота",
}

ONLINE_KEYWORDS: tuple[str, ...] = (
    "онлайн",
    "он-лайн",
    "online",
    "дистанц",
    "эиос",
    "сдо",
    "el.istu",
    "вебинар",
    "zoom",
    "толк",
    "bbb",
    "мтс линк",
    "телемост",
)

_TIME_RANGE_SPLIT_RE = re.compile(r"[-–—]")
_SUBJECT_ONLINE_MARKERS: tuple[str, ...] = (
    "[онлайн]",
    "(онлайн)",
    "[online]",
    "(online)",
    "[дистант]",
    "(дистант)",
    "[дистанционно]",
    "(дистанционно)",
)


def normalize_time_str(raw: str) -> str:
    """Parse a time or time range string (e.g. '8:15', '08.15', '8:15-9:45') into 'HH:MM'."""
    if raw is None:
        raise ValueError("Time value cannot be None")

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Time value cannot be empty")

    start_part = _TIME_RANGE_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip()
    sep = ":" if ":" in start_part else "." if "." in start_part else None
    if sep is None:
        raise ValueError(f"Invalid time format: {raw!r}")

    parts = start_part.split(sep, maxsplit=1)
    hour = int(parts[0].strip())
    minute = int(parts[1].strip())
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: {raw!r}")

    return f"{hour:02d}:{minute:02d}"


def normalize_subject(name: str) -> str:
    """Normalize a subject title for case-insensitive matching (collapsing whitespace, ё -> е)."""
    return " ".join(name.strip().lower().replace("ё", "е").split())


def is_online_location(room: str, subject: str = "", built_in_url: str = "") -> bool:
    """Return True if the lesson is conducted online based on URL, room, or explicit subject marker."""
    if built_in_url and built_in_url.strip():
        return True

    room_lower = (room or "").lower().replace("ё", "е")
    if any(keyword in room_lower for keyword in ONLINE_KEYWORDS):
        return True

    subject_lower = (subject or "").lower().replace("ё", "е")
    if any(marker in subject_lower for marker in _SUBJECT_ONLINE_MARKERS):
        return True

    return False


def extract_subgroup_number(subgroup: str) -> str | None:
    """Extract normalized positive subgroup number (e.g. 'подгруппа 1' -> '1')."""
    match = re.search(r"(\d+)", subgroup or "")
    if not match:
        return None
    num = int(match.group(1))
    return str(num) if num > 0 else None


@dataclass(slots=True)
class Institute:
    id: str
    name: str
    url: str


@dataclass(slots=True)
class StudyGroup:
    id: str
    name: str
    course: int
    institute_id: str
    url: str


@dataclass(slots=True)
class ParsedLesson:
    card_id: str
    group_id: str
    lesson_date: str
    day_of_week: int
    time: str
    parity: str
    is_active_on_date: bool
    subject: str
    lesson_type: str
    teacher: str
    subgroup: str
    room: str
    built_in_url: str
    is_online: bool


@dataclass(slots=True)
class WeekSchedule:
    group_id: str
    week_monday: str
    shown_week_parity: str
    lessons: list[ParsedLesson]


@dataclass(slots=True)
class ChatSettings:
    chat_id: int
    timezone: str
    reminder_minutes: list[int]
    notify_mode: str
    group_id: str | None
    group_name: str | None
    thread_id: int | None
    paused_until: str | None
    is_active: bool
    subgroup_filter: str = "all"


@dataclass(slots=True)
class ManualLesson:
    id: str
    chat_id: int
    day: int
    time: str
    parity: str
    name: str
    url: str
    thread_id: int | None


@dataclass(slots=True)
class SyncedLesson:
    card_id: str
    group_id: str
    lesson_date: str
    day_of_week: int
    time: str
    parity: str
    subject: str
    lesson_type: str
    teacher: str
    subgroup: str
    room: str
    built_in_url: str
    is_online: bool
