"""Thread-safe SQLite storage layer for RemindingTG-Bot."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from academic_calendar import is_even_academic_week
from models import (
    ChatSettings,
    Institute,
    ManualLesson,
    StudyGroup,
    SyncedLesson,
    WeekSchedule,
    extract_subgroup_number,
    normalize_subject,
    normalize_time_str,
)

logger = logging.getLogger(__name__)

_VALID_NOTIFY_MODES = ("online", "all")
_VALID_PARITIES = ("all", "even", "odd")
_VALID_OVERRIDE_MODES = ("always", "ignore")
_ALL_SUBGROUP_TOKENS = frozenset({"all", "все", "всё"})
_DEFAULT_SUBGROUP_TOKENS = frozenset({"default", "reset", "сброс", "авто"})
_DIGITS_RE = re.compile(r"^[0-9]+$")
_UPDATABLE_CHAT_FIELDS = frozenset(
    {
        "timezone",
        "reminder_minutes",
        "notify_mode",
        "group_id",
        "group_name",
        "thread_id",
        "paused_until",
        "is_active",
        "subgroup_filter",
    }
)


def _normalize_subgroup_num(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid subgroup number: {value!r}")
    cleaned = str(value).strip()
    if not _DIGITS_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid subgroup number: {value!r}")
    num = int(cleaned)
    if num <= 0:
        raise ValueError(f"Subgroup number must be positive: {value!r}")
    return str(num)


def _normalize_subgroup_filter(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid subgroup_filter: {value!r}")
    cleaned = str(value).strip().lower()
    if cleaned == "all":
        return "all"
    return _normalize_subgroup_num(cleaned)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_reminder_minutes(value: list[int] | tuple[int, ...] | str) -> list[int]:
    """Parse and validate 1..3 unique reminder offsets in minutes (0..1440), sorted descending."""
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if not parts:
            raise ValueError("reminder_minutes cannot be empty")
        raw_items: list[Any] = parts
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
        if not raw_items:
            raise ValueError("reminder_minutes cannot be empty")
    else:
        raise ValueError(f"Unsupported reminder_minutes type: {type(value).__name__}")

    unique_minutes: set[int] = set()
    for item in raw_items:
        if isinstance(item, bool):
            raise ValueError(f"Invalid reminder minute value: {item!r}")
        if isinstance(item, int):
            minute = item
        elif isinstance(item, str):
            minute = int(item.strip())
        else:
            raise ValueError(f"Invalid reminder minute value: {item!r}")
        if not (0 <= minute <= 1440):
            raise ValueError(f"Reminder minute out of range (0..1440): {minute}")
        unique_minutes.add(minute)

    if not unique_minutes or len(unique_minutes) > 3:
        raise ValueError("reminder_minutes must contain between 1 and 3 unique values")

    return sorted(unique_minutes, reverse=True)


def _format_reminder_minutes(minutes: list[int]) -> str:
    return ",".join(str(m) for m in minutes)


def _validate_iso_date(value: str) -> str:
    return date.fromisoformat(value).isoformat()


def _validate_day(day: Any) -> int:
    if isinstance(day, bool):
        raise ValueError(f"Invalid day value: {day!r}")
    day_int = int(day)
    if not (0 <= day_int <= 6):
        raise ValueError(f"day must be between 0 and 6, got {day!r}")
    return day_int


def _validate_parity(parity: str) -> str:
    cleaned = (parity or "all").strip().lower()
    if cleaned not in _VALID_PARITIES:
        raise ValueError(f"Invalid parity {parity!r}; expected one of {_VALID_PARITIES}")
    return cleaned


def _row_to_chat_settings(
    row: sqlite3.Row,
    default_minutes: list[int],
) -> ChatSettings:
    raw_minutes = row["reminder_minutes"]
    try:
        minutes = _normalize_reminder_minutes(raw_minutes)
    except (ValueError, TypeError):
        logger.warning(
            "Invalid stored reminder_minutes %r for chat %s; using default %s",
            raw_minutes,
            row["chat_id"],
            default_minutes,
        )
        minutes = list(default_minutes)

    notify_mode = row["notify_mode"] if row["notify_mode"] in _VALID_NOTIFY_MODES else "online"
    raw_sub = row["subgroup_filter"]
    try:
        subgroup_filter = _normalize_subgroup_filter(raw_sub) if raw_sub is not None else "all"
    except (ValueError, TypeError):
        logger.warning(
            "Invalid stored subgroup_filter %r for chat %s; using 'all'",
            raw_sub,
            row["chat_id"],
        )
        subgroup_filter = "all"
    return ChatSettings(
        chat_id=int(row["chat_id"]),
        timezone=str(row["timezone"]),
        reminder_minutes=minutes,
        notify_mode=notify_mode,
        group_id=row["group_id"],
        group_name=row["group_name"],
        thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
        paused_until=row["paused_until"],
        is_active=bool(row["is_active"]),
        subgroup_filter=subgroup_filter,
    )


def _row_to_manual_lesson(row: sqlite3.Row) -> ManualLesson:
    return ManualLesson(
        id=str(row["id"]),
        chat_id=int(row["chat_id"]),
        day=int(row["day"]),
        time=str(row["time"]),
        parity=str(row["parity"]),
        name=str(row["name"]),
        url=str(row["url"] or ""),
        thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
    )


def _row_to_synced_lesson(row: sqlite3.Row) -> SyncedLesson:
    return SyncedLesson(
        card_id=str(row["card_id"]),
        group_id=str(row["group_id"]),
        lesson_date=str(row["lesson_date"]),
        day_of_week=int(row["day_of_week"]),
        time=str(row["time"]),
        parity=str(row["parity"]),
        subject=str(row["subject"]),
        lesson_type=str(row["lesson_type"] or ""),
        teacher=str(row["teacher"] or ""),
        subgroup=str(row["subgroup"] or ""),
        room=str(row["room"] or ""),
        built_in_url=str(row["built_in_url"] or ""),
        is_online=bool(row["is_online"]),
    )


class ScheduleStorage:
    """Thread-safe SQLite persistence layer for bot settings, schedules, caches, and delivery state."""

    def __init__(
        self,
        db_path: Path | str,
        default_timezone: str = "Asia/Irkutsk",
        default_reminder_minutes: list[int] | None = None,
    ) -> None:
        self.db_path = db_path
        self.default_timezone = default_timezone
        self.default_reminder_minutes = _normalize_reminder_minutes(
            [15] if default_reminder_minutes is None else default_reminder_minutes
        )
        self._lock = threading.RLock()

        path_str = str(db_path)
        if path_str != ":memory:" and not path_str.startswith("file:"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn: sqlite3.Connection | None = sqlite3.connect(
            path_str,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
        self.init_db()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("ScheduleStorage connection is closed")
        return self._conn

    def _ensure_chat_row(self, conn: sqlite3.Connection, chat_id: int) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO chats (
                chat_id, timezone, reminder_minutes, notify_mode, is_active, updated_at
            ) VALUES (?, ?, ?, 'online', 1, ?)
            """,
            (
                int(chat_id),
                self.default_timezone,
                _format_reminder_minutes(self.default_reminder_minutes),
                _utc_now_iso(),
            ),
        )

    def init_db(self) -> None:
        """Create database tables and indexes if they do not exist."""
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS chats (
                        chat_id INTEGER PRIMARY KEY,
                        timezone TEXT NOT NULL,
                        reminder_minutes TEXT NOT NULL,
                        notify_mode TEXT NOT NULL DEFAULT 'online',
                        group_id TEXT,
                        group_name TEXT,
                        thread_id INTEGER,
                        paused_until TEXT,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT,
                        subgroup_filter TEXT NOT NULL DEFAULT 'all'
                    );

                    CREATE TABLE IF NOT EXISTS manual_lessons (
                        id TEXT PRIMARY KEY,
                        chat_id INTEGER NOT NULL,
                        day INTEGER NOT NULL,
                        time TEXT NOT NULL,
                        parity TEXT NOT NULL DEFAULT 'all',
                        name TEXT NOT NULL,
                        url TEXT NOT NULL DEFAULT '',
                        thread_id INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS synced_lessons (
                        group_id TEXT NOT NULL,
                        lesson_date TEXT NOT NULL,
                        card_id TEXT NOT NULL,
                        day_of_week INTEGER NOT NULL,
                        time TEXT NOT NULL,
                        parity TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        lesson_type TEXT NOT NULL DEFAULT '',
                        teacher TEXT NOT NULL DEFAULT '',
                        subgroup TEXT NOT NULL DEFAULT '',
                        room TEXT NOT NULL DEFAULT '',
                        built_in_url TEXT NOT NULL DEFAULT '',
                        is_online INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (group_id, lesson_date, card_id)
                    );

                    CREATE TABLE IF NOT EXISTS synced_weeks (
                        group_id TEXT NOT NULL,
                        week_monday TEXT NOT NULL,
                        lessons_count INTEGER NOT NULL,
                        synced_at TEXT NOT NULL,
                        PRIMARY KEY (group_id, week_monday)
                    );

                    CREATE TABLE IF NOT EXISTS subject_links (
                        chat_id INTEGER NOT NULL,
                        subject_key TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        url TEXT NOT NULL,
                        PRIMARY KEY (chat_id, subject_key)
                    );

                    CREATE TABLE IF NOT EXISTS subject_overrides (
                        chat_id INTEGER NOT NULL,
                        subject_key TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        mode TEXT NOT NULL CHECK (mode IN ('always', 'ignore')),
                        PRIMARY KEY (chat_id, subject_key)
                    );

                    CREATE TABLE IF NOT EXISTS subject_subgroups (
                        chat_id INTEGER NOT NULL,
                        subject_key TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        subgroup TEXT NOT NULL,
                        PRIMARY KEY (chat_id, subject_key)
                    );

                    CREATE TABLE IF NOT EXISTS subgroup_topics (
                        chat_id INTEGER NOT NULL,
                        subgroup_num TEXT NOT NULL,
                        thread_id INTEGER NOT NULL,
                        PRIMARY KEY (chat_id, subgroup_num)
                    );

                    CREATE TABLE IF NOT EXISTS skipped_occurrences (
                        chat_id INTEGER NOT NULL,
                        occurrence_key TEXT NOT NULL,
                        skip_date TEXT NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (chat_id, occurrence_key, skip_date)
                    );

                    CREATE TABLE IF NOT EXISTS sent_reminders (
                        chat_id INTEGER NOT NULL,
                        occurrence_key TEXT NOT NULL,
                        remind_date TEXT NOT NULL,
                        lead_minutes INTEGER NOT NULL,
                        sent_at TEXT NOT NULL,
                        PRIMARY KEY (chat_id, occurrence_key, remind_date, lead_minutes)
                    );

                    CREATE TABLE IF NOT EXISTS institutes_cache (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        url TEXT NOT NULL,
                        cached_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS groups_cache (
                        id TEXT PRIMARY KEY,
                        institute_id TEXT NOT NULL,
                        course INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        url TEXT NOT NULL,
                        cached_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_manual_lessons_chat
                        ON manual_lessons(chat_id);
                    CREATE INDEX IF NOT EXISTS idx_synced_lessons_group_date
                        ON synced_lessons(group_id, lesson_date);
                    CREATE INDEX IF NOT EXISTS idx_groups_cache_institute
                        ON groups_cache(institute_id);
                    CREATE INDEX IF NOT EXISTS idx_chats_active_group
                        ON chats(is_active, group_id);
                    """
                )
            with conn:
                chat_cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(chats)").fetchall()
                }
                if "subgroup_filter" not in chat_cols:
                    conn.execute(
                        "ALTER TABLE chats ADD COLUMN subgroup_filter TEXT NOT NULL DEFAULT 'all'"
                    )

    def close(self) -> None:
        """Close the SQLite connection (idempotent)."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _next_available_backup_path(self, base_path: Path) -> Path:
        if not base_path.exists():
            return base_path
        counter = 1
        while True:
            candidate = base_path.with_name(f"{base_path.name}.{counter}")
            if not candidate.exists():
                return candidate
            counter += 1

    def migrate_from_json_if_needed(self, json_path: Path | str) -> int:
        """Import legacy schedule.json into SQLite once.

        On corrupt or structurally invalid JSON, backs up the file to
        `<parent>/schedule.json.corrupt.<YYYYMMDD_HHMMSS>.bak` without losing data
        or marking migration complete.
        """
        path = Path(json_path)
        with self._lock:
            conn = self._require_conn()
            already = conn.execute(
                "SELECT value FROM meta WHERE key = 'json_migrated'"
            ).fetchone()
            if already is not None:
                return 0
            if not path.exists():
                return 0

            try:
                raw_text = path.read_text(encoding="utf-8")
                data = json.loads(raw_text)
                if not isinstance(data, list):
                    raise ValueError("Root of schedule.json must be a JSON list")
            except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                backup_path = self._next_available_backup_path(
                    path.parent / f"schedule.json.corrupt.{timestamp}.bak"
                )
                path.rename(backup_path)
                logger.critical(
                    "Corrupt legacy schedule file %s moved to %s without migration: %s",
                    path,
                    backup_path,
                    exc,
                )
                return 0

            imported_count = 0
            now_iso = _utc_now_iso()
            default_minutes_str = _format_reminder_minutes(self.default_reminder_minutes)

            with conn:
                for entry_idx, entry in enumerate(data):
                    if not isinstance(entry, dict) or "chat_id" not in entry:
                        logger.warning(
                            "Skipping malformed schedule.json entry at index %d: %r",
                            entry_idx,
                            entry,
                        )
                        continue
                    try:
                        raw_chat_id = entry["chat_id"]
                        if isinstance(raw_chat_id, bool):
                            raise ValueError("chat_id cannot be bool")
                        chat_id = int(raw_chat_id)
                    except (ValueError, TypeError):
                        logger.warning(
                            "Skipping schedule.json entry at index %d with invalid chat_id: %r",
                            entry_idx,
                            entry.get("chat_id"),
                        )
                        continue

                    conn.execute(
                        """
                        INSERT OR IGNORE INTO chats (
                            chat_id, timezone, reminder_minutes, notify_mode, is_active, updated_at
                        ) VALUES (?, ?, ?, 'online', 1, ?)
                        """,
                        (chat_id, self.default_timezone, default_minutes_str, now_iso),
                    )

                    lectures = entry.get("lectures", [])
                    if not isinstance(lectures, list):
                        logger.warning(
                            "Skipping lectures for chat %s in schedule.json: expected list, got %r",
                            chat_id,
                            type(lectures).__name__,
                        )
                        continue

                    for lec_idx, lec in enumerate(lectures):
                        if not isinstance(lec, dict):
                            logger.warning(
                                "Skipping malformed lecture #%d for chat %s: %r",
                                lec_idx,
                                chat_id,
                                lec,
                            )
                            continue
                        try:
                            day = _validate_day(lec["day"])
                            time_str = normalize_time_str(str(lec["time"]))
                            name = str(lec["name"]).strip()
                            if not name:
                                raise ValueError("Lecture name cannot be empty")
                            raw_parity = str(lec.get("parity", "all") or "all").strip().lower()
                            if raw_parity not in _VALID_PARITIES:
                                logger.warning(
                                    "Invalid parity %r for chat %s lecture #%d; defaulting to 'all'",
                                    raw_parity,
                                    chat_id,
                                    lec_idx,
                                )
                                parity = "all"
                            else:
                                parity = raw_parity
                            raw_id = lec.get("id")
                            lesson_id = (
                                raw_id.strip()
                                if isinstance(raw_id, str) and raw_id.strip()
                                else uuid4().hex[:12]
                            )
                            url = str(lec.get("url", "") or "").strip()
                            raw_thread_id = lec.get("thread_id")
                            if raw_thread_id is None or raw_thread_id == "":
                                thread_id = None
                            elif isinstance(raw_thread_id, bool):
                                raise ValueError("thread_id cannot be bool")
                            else:
                                thread_id = int(raw_thread_id)
                        except (KeyError, ValueError, TypeError) as exc:
                            logger.warning(
                                "Skipping malformed lecture #%d for chat %s: %s (%r)",
                                lec_idx,
                                chat_id,
                                exc,
                                lec,
                            )
                            continue

                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO manual_lessons (
                                id, chat_id, day, time, parity, name, url, thread_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (lesson_id, chat_id, day, time_str, parity, name, url, thread_id),
                        )
                        if cur.rowcount > 0:
                            imported_count += 1

                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('json_migrated', '1')"
                )

            migrated_path = path.parent / "schedule.json.migrated.bak"
            path.replace(migrated_path)
            logger.info(
                "Migrated %d manual lessons from %s to SQLite; backup at %s",
                imported_count,
                path,
                migrated_path,
            )
            return imported_count

    def migrate_chat_id(self, old_chat_id: int, new_chat_id: int) -> None:
        """Atomically migrate/merge all per-chat rows from old_chat_id to new_chat_id."""
        old_id = int(old_chat_id)
        new_id = int(new_chat_id)
        if old_id == new_id:
            return

        with self._lock:
            conn = self._require_conn()
            now_iso = _utc_now_iso()
            with conn:
                old_row = conn.execute(
                    "SELECT * FROM chats WHERE chat_id = ?", (old_id,)
                ).fetchone()
                new_row = conn.execute(
                    "SELECT * FROM chats WHERE chat_id = ?", (new_id,)
                ).fetchone()

                if old_row is not None and new_row is None:
                    conn.execute(
                        "UPDATE chats SET chat_id = ?, updated_at = ? WHERE chat_id = ?",
                        (new_id, now_iso, old_id),
                    )
                elif old_row is not None and new_row is not None:
                    merged_group_id = (
                        new_row["group_id"]
                        if new_row["group_id"] is not None
                        else old_row["group_id"]
                    )
                    merged_group_name = (
                        new_row["group_name"]
                        if new_row["group_id"] is not None
                        else old_row["group_name"]
                    )
                    merged_thread_id = (
                        new_row["thread_id"]
                        if new_row["thread_id"] is not None
                        else old_row["thread_id"]
                    )
                    merged_paused_until = (
                        new_row["paused_until"]
                        if new_row["paused_until"] is not None
                        else old_row["paused_until"]
                    )
                    merged_active = 1 if (new_row["is_active"] or old_row["is_active"]) else 0
                    merged_subgroup_filter = (
                        new_row["subgroup_filter"]
                        if (new_row["subgroup_filter"] != "all" or new_row["group_id"] is not None)
                        else old_row["subgroup_filter"]
                    )

                    conn.execute(
                        """
                        UPDATE chats
                        SET group_id = ?, group_name = ?, thread_id = ?,
                            paused_until = ?, is_active = ?, subgroup_filter = ?, updated_at = ?
                        WHERE chat_id = ?
                        """,
                        (
                            merged_group_id,
                            merged_group_name,
                            merged_thread_id,
                            merged_paused_until,
                            merged_active,
                            merged_subgroup_filter,
                            now_iso,
                            new_id,
                        ),
                    )
                    conn.execute("DELETE FROM chats WHERE chat_id = ?", (old_id,))

                conn.execute(
                    "UPDATE manual_lessons SET chat_id = ? WHERE chat_id = ?",
                    (new_id, old_id),
                )

                conn.execute(
                    """
                    INSERT OR IGNORE INTO subject_links (chat_id, subject_key, display_name, url)
                    SELECT ?, subject_key, display_name, url
                    FROM subject_links WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM subject_links WHERE chat_id = ?", (old_id,))

                conn.execute(
                    """
                    INSERT OR IGNORE INTO subject_overrides (chat_id, subject_key, display_name, mode)
                    SELECT ?, subject_key, display_name, mode
                    FROM subject_overrides WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM subject_overrides WHERE chat_id = ?", (old_id,))

                conn.execute(
                    """
                    INSERT OR IGNORE INTO subject_subgroups (chat_id, subject_key, display_name, subgroup)
                    SELECT ?, subject_key, display_name, subgroup
                    FROM subject_subgroups WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM subject_subgroups WHERE chat_id = ?", (old_id,))

                conn.execute(
                    """
                    INSERT OR IGNORE INTO subgroup_topics (chat_id, subgroup_num, thread_id)
                    SELECT ?, subgroup_num, thread_id
                    FROM subgroup_topics WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM subgroup_topics WHERE chat_id = ?", (old_id,))

                conn.execute(
                    """
                    INSERT OR IGNORE INTO skipped_occurrences (chat_id, occurrence_key, skip_date, label)
                    SELECT ?, occurrence_key, skip_date, label
                    FROM skipped_occurrences WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM skipped_occurrences WHERE chat_id = ?", (old_id,))

                conn.execute(
                    """
                    INSERT OR IGNORE INTO sent_reminders (chat_id, occurrence_key, remind_date, lead_minutes, sent_at)
                    SELECT ?, occurrence_key, remind_date, lead_minutes, sent_at
                    FROM sent_reminders WHERE chat_id = ?
                    """,
                    (new_id, old_id),
                )
                conn.execute("DELETE FROM sent_reminders WHERE chat_id = ?", (old_id,))

    # ───────────────────────── Chats ─────────────────────────

    def get_chat_settings(self, chat_id: int) -> ChatSettings:
        """Return settings for chat_id, or defaults if not yet persisted."""
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM chats WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
            if row is None:
                return ChatSettings(
                    chat_id=int(chat_id),
                    timezone=self.default_timezone,
                    reminder_minutes=list(self.default_reminder_minutes),
                    notify_mode="online",
                    group_id=None,
                    group_name=None,
                    thread_id=None,
                    paused_until=None,
                    is_active=True,
                    subgroup_filter="all",
                )
            return _row_to_chat_settings(row, self.default_reminder_minutes)

    def update_chat_settings(self, chat_id: int, **kwargs) -> ChatSettings:
        """Update selected settings fields for chat_id and return the saved ChatSettings."""
        unknown = set(kwargs) - _UPDATABLE_CHAT_FIELDS
        if unknown:
            raise ValueError(f"Unsupported chat setting(s): {', '.join(sorted(unknown))}")

        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                if kwargs:
                    updates: dict[str, Any] = {}
                    if "timezone" in kwargs:
                        tz = str(kwargs["timezone"]).strip()
                        if not tz:
                            raise ValueError("timezone cannot be empty")
                        updates["timezone"] = tz
                    if "reminder_minutes" in kwargs:
                        validated_mins = _normalize_reminder_minutes(kwargs["reminder_minutes"])
                        updates["reminder_minutes"] = _format_reminder_minutes(validated_mins)
                    if "notify_mode" in kwargs:
                        mode = str(kwargs["notify_mode"]).strip().lower()
                        if mode not in _VALID_NOTIFY_MODES:
                            raise ValueError(
                                f"Invalid notify_mode {kwargs['notify_mode']!r}; expected one of {_VALID_NOTIFY_MODES}"
                            )
                        updates["notify_mode"] = mode
                    if "group_id" in kwargs:
                        gid = kwargs["group_id"]
                        updates["group_id"] = str(gid).strip() if gid is not None else None
                    if "group_name" in kwargs:
                        gname = kwargs["group_name"]
                        updates["group_name"] = str(gname).strip() if gname is not None else None
                    if "thread_id" in kwargs:
                        tid = kwargs["thread_id"]
                        if tid is None:
                            updates["thread_id"] = None
                        elif isinstance(tid, bool):
                            raise ValueError("thread_id cannot be bool")
                        else:
                            updates["thread_id"] = int(tid)
                    if "paused_until" in kwargs:
                        pu = kwargs["paused_until"]
                        updates["paused_until"] = str(pu).strip() if pu is not None else None
                    if "is_active" in kwargs:
                        updates["is_active"] = 1 if bool(kwargs["is_active"]) else 0
                    if "subgroup_filter" in kwargs:
                        updates["subgroup_filter"] = _normalize_subgroup_filter(
                            kwargs["subgroup_filter"]
                        )

                    updates["updated_at"] = _utc_now_iso()
                    assignments = ", ".join(f"{col} = ?" for col in updates)
                    conn.execute(
                        f"UPDATE chats SET {assignments} WHERE chat_id = ?",
                        (*updates.values(), cid),
                    )

            row = conn.execute("SELECT * FROM chats WHERE chat_id = ?", (cid,)).fetchone()
            assert row is not None
            return _row_to_chat_settings(row, self.default_reminder_minutes)

    def get_all_active_chats(self) -> list[ChatSettings]:
        """Return all active chat settings ordered by chat_id."""
        with self._lock:
            rows = self._require_conn().execute(
                "SELECT * FROM chats WHERE is_active = 1 ORDER BY chat_id ASC"
            ).fetchall()
            return [_row_to_chat_settings(row, self.default_reminder_minutes) for row in rows]

    def get_linked_groups(self) -> list[tuple[str, str]]:
        """Return distinct (group_id, group_name) pairs across active chats."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT
                    group_id,
                    COALESCE(
                        MAX(CASE WHEN group_name IS NOT NULL AND TRIM(group_name) != '' THEN group_name END),
                        group_id
                    ) AS group_name
                FROM chats
                WHERE is_active = 1
                  AND group_id IS NOT NULL
                  AND TRIM(group_id) != ''
                GROUP BY group_id
                ORDER BY group_id ASC
                """
            ).fetchall()
            return [(str(row["group_id"]), str(row["group_name"])) for row in rows]

    def deactivate_chat(self, chat_id: int) -> None:
        """Mark chat_id as inactive (e.g. bot blocked or kicked)."""
        self.update_chat_settings(chat_id, is_active=False)

    def reactivate_chat(self, chat_id: int) -> None:
        """Mark chat_id as active."""
        self.update_chat_settings(chat_id, is_active=True)

    def clear_group_for_chat(self, chat_id: int) -> ChatSettings:
        """Unlink any IRNITU group from chat_id and reset subgroup settings."""
        with self._lock:
            self.reset_subgroup_settings(chat_id)
            return self.update_chat_settings(chat_id, group_id=None, group_name=None)

    # ───────────────────── Manual lessons ────────────────────

    def add_manual_lesson(
        self,
        chat_id: int,
        day: int,
        time_str: str,
        parity: str,
        name: str,
        url: str = "",
        thread_id: int | None = None,
        lesson_id: str | None = None,
    ) -> ManualLesson:
        """Add a single manual lesson for chat_id and return the created record."""
        cid = int(chat_id)
        day_val = _validate_day(day)
        norm_time = normalize_time_str(time_str)
        parity_val = _validate_parity(parity)
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Lesson name cannot be empty")
        clean_url = (url or "").strip()
        lid = lesson_id.strip() if lesson_id else uuid4().hex[:12]
        if thread_id is not None and isinstance(thread_id, bool):
            raise ValueError("thread_id cannot be bool")
        tid = int(thread_id) if thread_id is not None else None

        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                conn.execute(
                    """
                    INSERT INTO manual_lessons (id, chat_id, day, time, parity, name, url, thread_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (lid, cid, day_val, norm_time, parity_val, clean_name, clean_url, tid),
                )

        return ManualLesson(
            id=lid,
            chat_id=cid,
            day=day_val,
            time=norm_time,
            parity=parity_val,
            name=clean_name,
            url=clean_url,
            thread_id=tid,
        )

    def bulk_add_manual_lessons(self, chat_id: int, items: list[dict]) -> list[ManualLesson]:
        """Atomically insert multiple manual lessons for chat_id."""
        cid = int(chat_id)
        prepared: list[ManualLesson] = []
        for item in items:
            day_val = _validate_day(item["day"])
            raw_time = item["time"] if "time" in item else item["time_str"]
            norm_time = normalize_time_str(str(raw_time))
            parity_val = _validate_parity(str(item.get("parity", "all")))
            clean_name = str(item["name"]).strip()
            if not clean_name:
                raise ValueError("Lesson name cannot be empty")
            clean_url = str(item.get("url", "") or "").strip()
            raw_tid = item.get("thread_id")
            if raw_tid is not None and isinstance(raw_tid, bool):
                raise ValueError("thread_id cannot be bool")
            tid = int(raw_tid) if raw_tid is not None else None
            raw_id = item.get("lesson_id") or item.get("id")
            lid = (
                str(raw_id).strip()
                if isinstance(raw_id, str) and raw_id.strip()
                else uuid4().hex[:12]
            )
            prepared.append(
                ManualLesson(
                    id=lid,
                    chat_id=cid,
                    day=day_val,
                    time=norm_time,
                    parity=parity_val,
                    name=clean_name,
                    url=clean_url,
                    thread_id=tid,
                )
            )

        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                conn.executemany(
                    """
                    INSERT INTO manual_lessons (id, chat_id, day, time, parity, name, url, thread_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            lesson.id,
                            lesson.chat_id,
                            lesson.day,
                            lesson.time,
                            lesson.parity,
                            lesson.name,
                            lesson.url,
                            lesson.thread_id,
                        )
                        for lesson in prepared
                    ],
                )
        return prepared

    def list_manual_lessons(self, chat_id: int) -> list[ManualLesson]:
        """List manual lessons for chat_id sorted deterministically by (day, time, name, id)."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT * FROM manual_lessons
                WHERE chat_id = ?
                ORDER BY day ASC, time ASC, name ASC, id ASC
                """,
                (int(chat_id),),
            ).fetchall()
            return [_row_to_manual_lesson(row) for row in rows]

    def get_manual_lesson_by_id(self, chat_id: int, lesson_id: str) -> ManualLesson | None:
        """Return a manual lesson by chat_id and lesson_id, or None."""
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM manual_lessons WHERE chat_id = ? AND id = ?",
                (int(chat_id), str(lesson_id)),
            ).fetchone()
            return _row_to_manual_lesson(row) if row is not None else None

    def remove_manual_lesson_by_id(self, chat_id: int, lesson_id: str) -> ManualLesson | None:
        """Delete a manual lesson by chat_id and lesson_id, returning it if it existed."""
        with self._lock:
            conn = self._require_conn()
            with conn:
                row = conn.execute(
                    "SELECT * FROM manual_lessons WHERE chat_id = ? AND id = ?",
                    (int(chat_id), str(lesson_id)),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "DELETE FROM manual_lessons WHERE chat_id = ? AND id = ?",
                    (int(chat_id), str(lesson_id)),
                )
            return _row_to_manual_lesson(row)

    # ───────────────────── Synced lessons ────────────────────

    def save_synced_week(self, schedule: WeekSchedule) -> None:
        """Replace all synced lessons for a group's week and record sync metadata."""
        monday = date.fromisoformat(schedule.week_monday)
        sunday = monday + timedelta(days=6)
        monday_str = monday.isoformat()
        sunday_str = sunday.isoformat()
        group_id = str(schedule.group_id)
        now_iso = _utc_now_iso()

        active_rows = []
        for lesson in schedule.lessons:
            if not lesson.is_active_on_date:
                continue
            lesson_date = _validate_iso_date(lesson.lesson_date)
            norm_time = normalize_time_str(lesson.time)
            active_rows.append(
                (
                    group_id,
                    lesson_date,
                    str(lesson.card_id),
                    int(lesson.day_of_week),
                    norm_time,
                    str(lesson.parity),
                    str(lesson.subject),
                    str(lesson.lesson_type or ""),
                    str(lesson.teacher or ""),
                    str(lesson.subgroup or ""),
                    str(lesson.room or ""),
                    str(lesson.built_in_url or ""),
                    1 if lesson.is_online else 0,
                )
            )

        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute(
                    """
                    DELETE FROM synced_lessons
                    WHERE group_id = ? AND lesson_date BETWEEN ? AND ?
                    """,
                    (group_id, monday_str, sunday_str),
                )
                if active_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO synced_lessons (
                            group_id, lesson_date, card_id, day_of_week, time, parity,
                            subject, lesson_type, teacher, subgroup, room, built_in_url, is_online
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        active_rows,
                    )
                stored_count = conn.execute(
                    """
                    SELECT COUNT(*) FROM synced_lessons
                    WHERE group_id = ? AND lesson_date BETWEEN ? AND ?
                    """,
                    (group_id, monday_str, sunday_str),
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO synced_weeks (group_id, week_monday, lessons_count, synced_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (group_id, monday_str, int(stored_count), now_iso),
                )

    def is_week_synced(self, group_id: str, week_monday: str) -> tuple[bool, int, str | None]:
        """Return (is_synced, lessons_count, synced_at) for the given group and week Monday."""
        monday_str = _validate_iso_date(week_monday)
        with self._lock:
            row = self._require_conn().execute(
                """
                SELECT lessons_count, synced_at FROM synced_weeks
                WHERE group_id = ? AND week_monday = ?
                """,
                (str(group_id), monday_str),
            ).fetchone()
            if row is None:
                return False, 0, None
            return True, int(row["lessons_count"]), str(row["synced_at"])

    def get_synced_lessons_for_date(self, group_id: str, lesson_date: str) -> list[SyncedLesson]:
        """Return synced lessons for group_id on a single YYYY-MM-DD date."""
        date_str = _validate_iso_date(lesson_date)
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT * FROM synced_lessons
                WHERE group_id = ? AND lesson_date = ?
                ORDER BY time ASC, subject ASC, subgroup ASC, card_id ASC
                """,
                (str(group_id), date_str),
            ).fetchall()
            return [_row_to_synced_lesson(row) for row in rows]

    def get_synced_lessons_for_week(self, group_id: str, week_monday: str) -> list[SyncedLesson]:
        """Return synced lessons for group_id covering monday..monday+6."""
        monday = date.fromisoformat(week_monday)
        sunday = monday + timedelta(days=6)
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT * FROM synced_lessons
                WHERE group_id = ? AND lesson_date BETWEEN ? AND ?
                ORDER BY lesson_date ASC, time ASC, subject ASC, subgroup ASC, card_id ASC
                """,
                (str(group_id), monday.isoformat(), sunday.isoformat()),
            ).fetchall()
            return [_row_to_synced_lesson(row) for row in rows]

    def get_latest_synced_template_lessons(self, group_id: str) -> list[SyncedLesson]:
        """Return deduplicated lessons from the latest non-empty even and odd synced weeks."""
        with self._lock:
            week_rows = self._require_conn().execute(
                """
                SELECT week_monday FROM synced_weeks
                WHERE group_id = ? AND lessons_count > 0
                ORDER BY week_monday DESC
                """,
                (str(group_id),),
            ).fetchall()

            latest_even_monday: str | None = None
            latest_odd_monday: str | None = None
            for row in week_rows:
                wm_str = str(row["week_monday"])
                wm_date = date.fromisoformat(wm_str)
                if is_even_academic_week(wm_date):
                    if latest_even_monday is None:
                        latest_even_monday = wm_str
                else:
                    if latest_odd_monday is None:
                        latest_odd_monday = wm_str
                if latest_even_monday is not None and latest_odd_monday is not None:
                    break

            collected: list[SyncedLesson] = []
            for wm in (latest_even_monday, latest_odd_monday):
                if wm is not None:
                    collected.extend(self.get_synced_lessons_for_week(group_id, wm))

            seen: set[tuple] = set()
            deduped: list[SyncedLesson] = []
            for lesson in collected:
                key = (
                    lesson.day_of_week,
                    lesson.time,
                    lesson.parity,
                    normalize_subject(lesson.subject),
                    lesson.lesson_type,
                    lesson.teacher,
                    lesson.subgroup,
                    lesson.room,
                    lesson.built_in_url,
                    lesson.is_online,
                )
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(lesson)

            deduped.sort(
                key=lambda item: (
                    item.day_of_week,
                    item.time,
                    item.subject,
                    item.subgroup,
                    item.card_id,
                )
            )
            return deduped

    # ────────────────── Institutes & Groups cache ────────────

    def save_institutes_cache(self, institutes: list[Institute]) -> None:
        """Replace cached institutes with a fresh timestamp."""
        now_iso = _utc_now_iso()
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute("DELETE FROM institutes_cache")
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO institutes_cache (id, name, url, cached_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(inst.id, inst.name, inst.url, now_iso) for inst in institutes],
                )

    def get_institutes_cache(self, max_age_hours: int = 168) -> list[Institute]:
        """Return fresh cached institutes within max_age_hours."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        with self._lock:
            rows = self._require_conn().execute(
                "SELECT id, name, url, cached_at FROM institutes_cache ORDER BY name ASC"
            ).fetchall()
        result: list[Institute] = []
        for row in rows:
            try:
                if _parse_iso_utc(row["cached_at"]) >= cutoff:
                    result.append(
                        Institute(id=str(row["id"]), name=str(row["name"]), url=str(row["url"]))
                    )
            except (ValueError, TypeError):
                continue
        return result

    def save_groups_cache(self, groups: list[StudyGroup], institute_id: str) -> None:
        """Replace cached study groups for institute_id with a fresh timestamp."""
        inst_id = str(institute_id)
        now_iso = _utc_now_iso()
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute("DELETE FROM groups_cache WHERE institute_id = ?", (inst_id,))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO groups_cache (id, institute_id, course, name, url, cached_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (grp.id, inst_id, int(grp.course), grp.name, grp.url, now_iso)
                        for grp in groups
                    ],
                )

    def get_groups_cache(self, institute_id: str, max_age_hours: int = 72) -> list[StudyGroup]:
        """Return fresh cached study groups for institute_id within max_age_hours."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT id, institute_id, course, name, url, cached_at
                FROM groups_cache
                WHERE institute_id = ?
                ORDER BY course ASC, name ASC
                """,
                (str(institute_id),),
            ).fetchall()
        result: list[StudyGroup] = []
        for row in rows:
            try:
                if _parse_iso_utc(row["cached_at"]) >= cutoff:
                    result.append(
                        StudyGroup(
                            id=str(row["id"]),
                            name=str(row["name"]),
                            course=int(row["course"]),
                            institute_id=str(row["institute_id"]),
                            url=str(row["url"]),
                        )
                    )
            except (ValueError, TypeError):
                continue
        return result

    # ─────────────── Subject links & overrides ───────────────

    def set_subject_link(self, chat_id: int, subject_name: str, url: str) -> None:
        """Save or update a URL attached to a subject for chat_id."""
        display_name = " ".join(subject_name.strip().split())
        subject_key = normalize_subject(display_name)
        clean_url = url.strip()
        if not subject_key:
            raise ValueError("subject_name cannot be empty")
        if not clean_url:
            raise ValueError("url cannot be empty")

        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO subject_links (chat_id, subject_key, display_name, url)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cid, subject_key, display_name, clean_url),
                )

    def get_subject_links(self, chat_id: int) -> list[tuple[str, str, str]]:
        """Return [(subject_key, display_name, url), ...] for chat_id."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT subject_key, display_name, url
                FROM subject_links
                WHERE chat_id = ?
                ORDER BY display_name ASC, subject_key ASC
                """,
                (int(chat_id),),
            ).fetchall()
            return [(str(r["subject_key"]), str(r["display_name"]), str(r["url"])) for r in rows]

    def get_link_for_subject(self, chat_id: int, subject_name: str) -> str | None:
        """Return the configured URL for subject_name in chat_id, or None."""
        subject_key = normalize_subject(subject_name)
        with self._lock:
            row = self._require_conn().execute(
                "SELECT url FROM subject_links WHERE chat_id = ? AND subject_key = ?",
                (int(chat_id), subject_key),
            ).fetchone()
            return str(row["url"]) if row is not None else None

    def remove_subject_link(self, chat_id: int, subject_name_or_key: str) -> bool:
        """Delete a subject link matching subject_name_or_key. Returns True if removed."""
        norm_key = normalize_subject(subject_name_or_key)
        with self._lock:
            conn = self._require_conn()
            with conn:
                cur = conn.execute(
                    """
                    DELETE FROM subject_links
                    WHERE chat_id = ? AND (subject_key = ? OR subject_key = ?)
                    """,
                    (int(chat_id), subject_name_or_key, norm_key),
                )
            return cur.rowcount > 0

    def set_subject_override(self, chat_id: int, subject_name: str, mode: str) -> None:
        """Set a per-subject reminder override ('always', 'ignore', or 'default' to clear)."""
        display_name = " ".join(subject_name.strip().split())
        subject_key = normalize_subject(display_name)
        if not subject_key:
            raise ValueError("subject_name cannot be empty")
        cleaned_mode = mode.strip().lower()
        if cleaned_mode not in (*_VALID_OVERRIDE_MODES, "default"):
            raise ValueError(
                f"Invalid override mode {mode!r}; expected 'always', 'ignore', or 'default'"
            )

        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                if cleaned_mode == "default":
                    conn.execute(
                        "DELETE FROM subject_overrides WHERE chat_id = ? AND subject_key = ?",
                        (cid, subject_key),
                    )
                else:
                    self._ensure_chat_row(conn, cid)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO subject_overrides (chat_id, subject_key, display_name, mode)
                        VALUES (?, ?, ?, ?)
                        """,
                        (cid, subject_key, display_name, cleaned_mode),
                    )

    def get_subject_overrides(self, chat_id: int) -> list[tuple[str, str, str]]:
        """Return [(subject_key, display_name, mode), ...] for chat_id."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT subject_key, display_name, mode
                FROM subject_overrides
                WHERE chat_id = ?
                ORDER BY display_name ASC, subject_key ASC
                """,
                (int(chat_id),),
            ).fetchall()
            return [(str(r["subject_key"]), str(r["display_name"]), str(r["mode"])) for r in rows]

    def get_subject_override(self, chat_id: int, subject_name: str) -> str | None:
        """Return the override mode ('always' or 'ignore') for subject_name, or None."""
        subject_key = normalize_subject(subject_name)
        with self._lock:
            row = self._require_conn().execute(
                "SELECT mode FROM subject_overrides WHERE chat_id = ? AND subject_key = ?",
                (int(chat_id), subject_key),
            ).fetchone()
            return str(row["mode"]) if row is not None else None

    def list_known_subjects(self, chat_id: int) -> list[str]:
        """Return deduplicated sorted subject names known to chat_id."""
        cid = int(chat_id)
        by_key: dict[str, str] = {}

        def _record(raw_name: str) -> None:
            display = " ".join(str(raw_name).strip().split())
            key = normalize_subject(display)
            if key and key not in by_key:
                by_key[key] = display

        with self._lock:
            conn = self._require_conn()
            chat_row = conn.execute(
                "SELECT group_id FROM chats WHERE chat_id = ?", (cid,)
            ).fetchone()
            group_id = str(chat_row["group_id"]) if chat_row and chat_row["group_id"] else None

            if group_id:
                for row in conn.execute(
                    "SELECT DISTINCT subject FROM synced_lessons WHERE group_id = ?",
                    (group_id,),
                ).fetchall():
                    _record(row["subject"])

            for row in conn.execute(
                "SELECT DISTINCT name FROM manual_lessons WHERE chat_id = ?",
                (cid,),
            ).fetchall():
                _record(row["name"])

            for row in conn.execute(
                "SELECT display_name FROM subject_links WHERE chat_id = ?",
                (cid,),
            ).fetchall():
                _record(row["display_name"])

            for row in conn.execute(
                "SELECT display_name FROM subject_overrides WHERE chat_id = ?",
                (cid,),
            ).fetchall():
                _record(row["display_name"])

            for row in conn.execute(
                "SELECT display_name FROM subject_subgroups WHERE chat_id = ?",
                (cid,),
            ).fetchall():
                _record(row["display_name"])

        return [by_key[k] for k in sorted(by_key)]

    # ─────────────── Subgroups & subgroup topics ──────────────

    def list_group_subgroups(self, group_id: str | None) -> list[str]:
        """Return sorted unique positive subgroup numbers found in synced_lessons for group_id."""
        if not group_id:
            return []
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT DISTINCT subgroup FROM synced_lessons
                WHERE group_id = ? AND TRIM(subgroup) != ''
                """,
                (str(group_id),),
            ).fetchall()
        nums: set[str] = set()
        for row in rows:
            extracted = extract_subgroup_number(str(row["subgroup"] or ""))
            if extracted is not None:
                nums.add(extracted)
        return sorted(nums, key=int)

    def set_subject_subgroup(
        self,
        chat_id: int,
        subject_name: str,
        subgroup: str | None,
    ) -> None:
        """Set a per-subject subgroup override ('all', positive number, or None/default to clear)."""
        display_name = " ".join(subject_name.strip().split())
        subject_key = normalize_subject(display_name)
        if not subject_key:
            raise ValueError("subject_name cannot be empty")

        normalized: str | None
        if subgroup is None:
            normalized = None
        elif isinstance(subgroup, bool):
            raise ValueError(f"Invalid subgroup value: {subgroup!r}")
        else:
            cleaned = str(subgroup).strip().lower()
            if cleaned in _DEFAULT_SUBGROUP_TOKENS:
                normalized = None
            elif cleaned in _ALL_SUBGROUP_TOKENS:
                normalized = "all"
            else:
                normalized = _normalize_subgroup_num(cleaned)

        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                if normalized is None:
                    conn.execute(
                        "DELETE FROM subject_subgroups WHERE chat_id = ? AND subject_key = ?",
                        (cid, subject_key),
                    )
                else:
                    self._ensure_chat_row(conn, cid)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO subject_subgroups (chat_id, subject_key, display_name, subgroup)
                        VALUES (?, ?, ?, ?)
                        """,
                        (cid, subject_key, display_name, normalized),
                    )

    def get_subject_subgroup(self, chat_id: int, subject_name: str) -> str | None:
        """Return the per-subject subgroup override ('all' or number), or None."""
        subject_key = normalize_subject(subject_name)
        with self._lock:
            row = self._require_conn().execute(
                "SELECT subgroup FROM subject_subgroups WHERE chat_id = ? AND subject_key = ?",
                (int(chat_id), subject_key),
            ).fetchone()
            return str(row["subgroup"]) if row is not None else None

    def get_subject_subgroups(self, chat_id: int) -> list[tuple[str, str, str]]:
        """Return [(subject_key, display_name, subgroup), ...] for chat_id."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT subject_key, display_name, subgroup
                FROM subject_subgroups
                WHERE chat_id = ?
                ORDER BY display_name ASC, subject_key ASC
                """,
                (int(chat_id),),
            ).fetchall()
            return [
                (str(r["subject_key"]), str(r["display_name"]), str(r["subgroup"]))
                for r in rows
            ]

    def set_subgroup_topic(
        self,
        chat_id: int,
        subgroup_num: str,
        thread_id: int | None,
    ) -> None:
        """Bind a forum topic thread_id to a subgroup number, or remove the binding if None."""
        norm_num = _normalize_subgroup_num(subgroup_num)
        if thread_id is not None and isinstance(thread_id, bool):
            raise ValueError("thread_id cannot be bool")

        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                if thread_id is None:
                    conn.execute(
                        "DELETE FROM subgroup_topics WHERE chat_id = ? AND subgroup_num = ?",
                        (cid, norm_num),
                    )
                else:
                    self._ensure_chat_row(conn, cid)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO subgroup_topics (chat_id, subgroup_num, thread_id)
                        VALUES (?, ?, ?)
                        """,
                        (cid, norm_num, int(thread_id)),
                    )

    def get_subgroup_topic(self, chat_id: int, subgroup_num: str) -> int | None:
        """Return the bound forum topic thread_id for subgroup_num, or None."""
        try:
            norm_num = _normalize_subgroup_num(subgroup_num)
        except ValueError:
            return None
        with self._lock:
            row = self._require_conn().execute(
                "SELECT thread_id FROM subgroup_topics WHERE chat_id = ? AND subgroup_num = ?",
                (int(chat_id), norm_num),
            ).fetchone()
            return int(row["thread_id"]) if row is not None else None

    def get_subgroup_topics(self, chat_id: int) -> dict[str, int]:
        """Return {subgroup_num: thread_id} sorted numerically by subgroup number."""
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT subgroup_num, thread_id
                FROM subgroup_topics
                WHERE chat_id = ?
                """,
                (int(chat_id),),
            ).fetchall()
        pairs: list[tuple[str, int]] = []
        for row in rows:
            pairs.append((str(row["subgroup_num"]), int(row["thread_id"])))
        pairs.sort(key=lambda item: int(item[0]) if _DIGITS_RE.fullmatch(item[0]) else 0)
        return dict(pairs)

    def remove_subgroup_topics_for_thread(self, chat_id: int, thread_id: int) -> int:
        """Delete all subgroup_topics bindings pointing to thread_id and return deleted count."""
        if isinstance(thread_id, bool):
            raise ValueError("thread_id cannot be bool")
        with self._lock:
            conn = self._require_conn()
            with conn:
                cur = conn.execute(
                    "DELETE FROM subgroup_topics WHERE chat_id = ? AND thread_id = ?",
                    (int(chat_id), int(thread_id)),
                )
            return int(cur.rowcount)

    def reset_subgroup_settings(self, chat_id: int) -> None:
        """Reset subgroup filter, per-subject subgroup overrides, and subgroup topic bindings."""
        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                conn.execute(
                    "UPDATE chats SET subgroup_filter = 'all', updated_at = ? WHERE chat_id = ?",
                    (_utc_now_iso(), cid),
                )
                conn.execute("DELETE FROM subject_subgroups WHERE chat_id = ?", (cid,))
                conn.execute("DELETE FROM subgroup_topics WHERE chat_id = ?", (cid,))

    # ──────────── Skips, sent reminders & cleanup ────────────

    def add_skip(
        self,
        chat_id: int,
        occurrence_key: str,
        skip_date: str,
        label: str = "",
    ) -> None:
        """Record a skipped occurrence on a specific YYYY-MM-DD date."""
        date_str = _validate_iso_date(skip_date)
        cid = int(chat_id)
        with self._lock:
            conn = self._require_conn()
            with conn:
                self._ensure_chat_row(conn, cid)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO skipped_occurrences (chat_id, occurrence_key, skip_date, label)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cid, str(occurrence_key), date_str, str(label or "")),
                )

    def remove_skip(self, chat_id: int, occurrence_key: str, skip_date: str) -> bool:
        """Remove a skipped occurrence. Returns True if a row was deleted."""
        date_str = _validate_iso_date(skip_date)
        with self._lock:
            conn = self._require_conn()
            with conn:
                cur = conn.execute(
                    """
                    DELETE FROM skipped_occurrences
                    WHERE chat_id = ? AND occurrence_key = ? AND skip_date = ?
                    """,
                    (int(chat_id), str(occurrence_key), date_str),
                )
            return cur.rowcount > 0

    def list_skips(
        self,
        chat_id: int,
        from_date: str | None = None,
    ) -> list[tuple[str, str, str]]:
        """Return [(occurrence_key, skip_date, label), ...] for chat_id."""
        with self._lock:
            if from_date is not None:
                date_str = _validate_iso_date(from_date)
                rows = self._require_conn().execute(
                    """
                    SELECT occurrence_key, skip_date, label
                    FROM skipped_occurrences
                    WHERE chat_id = ? AND skip_date >= ?
                    ORDER BY skip_date ASC, occurrence_key ASC
                    """,
                    (int(chat_id), date_str),
                ).fetchall()
            else:
                rows = self._require_conn().execute(
                    """
                    SELECT occurrence_key, skip_date, label
                    FROM skipped_occurrences
                    WHERE chat_id = ?
                    ORDER BY skip_date ASC, occurrence_key ASC
                    """,
                    (int(chat_id),),
                ).fetchall()
            return [
                (str(r["occurrence_key"]), str(r["skip_date"]), str(r["label"]))
                for r in rows
            ]

    def is_skipped(self, chat_id: int, occurrence_key: str, skip_date: str) -> bool:
        """Return True if occurrence_key is skipped on skip_date for chat_id."""
        date_str = _validate_iso_date(skip_date)
        with self._lock:
            row = self._require_conn().execute(
                """
                SELECT 1 FROM skipped_occurrences
                WHERE chat_id = ? AND occurrence_key = ? AND skip_date = ?
                """,
                (int(chat_id), str(occurrence_key), date_str),
            ).fetchone()
            return row is not None

    def mark_reminder_sent(
        self,
        chat_id: int,
        occurrence_key: str,
        remind_date: str,
        lead_minutes: int,
    ) -> bool:
        """Idempotently record that a reminder was sent. Returns True only on first insert."""
        date_str = _validate_iso_date(remind_date)
        now_iso = _utc_now_iso()
        with self._lock:
            conn = self._require_conn()
            with conn:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO sent_reminders (
                        chat_id, occurrence_key, remind_date, lead_minutes, sent_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (int(chat_id), str(occurrence_key), date_str, int(lead_minutes), now_iso),
                )
            return cur.rowcount > 0

    def unmark_reminder_sent(
        self,
        chat_id: int,
        occurrence_key: str,
        remind_date: str,
        lead_minutes: int,
    ) -> bool:
        """Delete a sent_reminders row so a transient delivery failure can be retried."""
        date_str = _validate_iso_date(remind_date)
        with self._lock:
            conn = self._require_conn()
            with conn:
                cur = conn.execute(
                    """
                    DELETE FROM sent_reminders
                    WHERE chat_id = ? AND occurrence_key = ? AND remind_date = ? AND lead_minutes = ?
                    """,
                    (int(chat_id), str(occurrence_key), date_str, int(lead_minutes)),
                )
            return cur.rowcount > 0

    def cleanup_old_records(self, before_date: str) -> None:
        """Delete delivery logs, skips, and superseded synced weeks strictly before before_date."""
        cutoff_str = _validate_iso_date(before_date)
        cutoff_date = date.fromisoformat(cutoff_str)
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute(
                    "DELETE FROM sent_reminders WHERE remind_date < ?",
                    (cutoff_str,),
                )
                conn.execute(
                    "DELETE FROM skipped_occurrences WHERE skip_date < ?",
                    (cutoff_str,),
                )

                # Keep the latest non-empty even and odd week per group for template fallback.
                group_rows = conn.execute(
                    "SELECT DISTINCT group_id FROM synced_weeks"
                ).fetchall()
                for g_row in group_rows:
                    group_id = str(g_row["group_id"])
                    week_rows = conn.execute(
                        """
                        SELECT week_monday, lessons_count FROM synced_weeks
                        WHERE group_id = ?
                        ORDER BY week_monday DESC
                        """,
                        (group_id,),
                    ).fetchall()
                    keep_mondays: set[str] = set()
                    kept_even = False
                    kept_odd = False
                    for w_row in week_rows:
                        wm_str = str(w_row["week_monday"])
                        wm_date = date.fromisoformat(wm_str)
                        if int(w_row["lessons_count"]) > 0:
                            if is_even_academic_week(wm_date) and not kept_even:
                                keep_mondays.add(wm_str)
                                kept_even = True
                                continue
                            if not is_even_academic_week(wm_date) and not kept_odd:
                                keep_mondays.add(wm_str)
                                kept_odd = True
                                continue

                    for w_row in week_rows:
                        wm_str = str(w_row["week_monday"])
                        if wm_str in keep_mondays:
                            continue
                        wm_date = date.fromisoformat(wm_str)
                        sunday_date = wm_date + timedelta(days=6)
                        if sunday_date < cutoff_date:
                            conn.execute(
                                """
                                DELETE FROM synced_lessons
                                WHERE group_id = ? AND lesson_date BETWEEN ? AND ?
                                """,
                                (group_id, wm_str, sunday_date.isoformat()),
                            )
                            conn.execute(
                                """
                                DELETE FROM synced_weeks
                                WHERE group_id = ? AND week_monday = ?
                                """,
                                (group_id, wm_str),
                            )
