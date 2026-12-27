"""Unit tests for storage.py and academic_calendar.py."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from academic_calendar import (
    academic_week_number,
    calc_reminder_time_and_day,
    format_week_header,
    is_even_academic_week,
    ptb_weekday,
    resolve_timezone,
    send_message_safe,
    week_monday_for,
)
from models import Institute, ParsedLesson, StudyGroup, WeekSchedule
from storage import ScheduleStorage


@pytest.fixture()
def storage(tmp_path: Path) -> ScheduleStorage:
    store = ScheduleStorage(
        tmp_path / "test_schedule.db",
        default_timezone="Asia/Irkutsk",
        default_reminder_minutes=[15],
    )
    yield store
    store.close()


# ──────────────────── Academic calendar tests ────────────────────


def test_irnitu_academic_weeks_and_parity() -> None:
    # 2026-09-01 is Tuesday; Monday of that week is 2026-08-31 -> week 1 (odd).
    assert academic_week_number(date(2026, 8, 31)) == 1
    assert is_even_academic_week(date(2026, 8, 31)) is False
    assert academic_week_number(date(2026, 9, 1)) == 1
    assert is_even_academic_week(date(2026, 9, 1)) is False
    assert academic_week_number(date(2026, 9, 6)) == 1

    # Sunday 2026-08-30 still belongs to the 2025/26 academic year.
    assert academic_week_number(date(2026, 8, 30)) == 52
    assert is_even_academic_week(date(2026, 8, 30)) is True

    # Nov 16, 2026 is week 12 (even); Nov 23, 2026 is week 13 (odd).
    assert academic_week_number(date(2026, 11, 16)) == 12
    assert is_even_academic_week(date(2026, 11, 16)) is True
    assert academic_week_number(date(2026, 11, 23)) == 13
    assert is_even_academic_week(date(2026, 11, 23)) is False

    assert format_week_header(date(2026, 11, 16)) == (
        "📆 <b>12-я учебная неделя</b> — чётная"
    )
    assert format_week_header(date(2026, 11, 23)) == (
        "📆 <b>13-я учебная неделя</b> — нечётная"
    )


def test_weekday_monday_and_timezone_helpers() -> None:
    assert ptb_weekday(date(2026, 11, 15)) == 0  # Sunday
    assert ptb_weekday(date(2026, 11, 16)) == 1  # Monday
    assert ptb_weekday(datetime(2026, 11, 21, 10, 0)) == 6  # Saturday
    assert week_monday_for(date(2026, 11, 18)) == date(2026, 11, 16)
    assert week_monday_for(date(2026, 11, 22)) == date(2026, 11, 16)

    assert resolve_timezone("Europe/Moscow").key == "Europe/Moscow"
    assert resolve_timezone("Invalid/Timezone_Name").key == "Asia/Irkutsk"
    assert resolve_timezone("").key == "Asia/Irkutsk"


def test_calc_reminder_time_and_day_cross_midnight() -> None:
    tz = ZoneInfo("Asia/Irkutsk")

    # Monday 00:00 - 15 min -> Sunday 23:45
    rem_day, rem_time, rem_str = calc_reminder_time_and_day(1, "00:00", 15, tz)
    assert rem_day == 0
    assert rem_time == time(23, 45, tzinfo=tz)
    assert rem_str == "23:45"

    # Sunday 00:10 - 30 min -> Saturday 23:40
    rem_day, rem_time, rem_str = calc_reminder_time_and_day(0, "00:10", 30, tz)
    assert rem_day == 6
    assert rem_time == time(23, 40, tzinfo=tz)
    assert rem_str == "23:40"

    # Exact lesson start (lead=0) with range input
    rem_day, rem_time, rem_str = calc_reminder_time_and_day(3, "8:15-9:45", 0, tz)
    assert rem_day == 3
    assert rem_time == time(8, 15, tzinfo=tz)
    assert rem_str == "08:15"


# ──────────────────── JSON migration tests ────────────────────


def test_migrate_valid_json_and_idempotency(
    storage: ScheduleStorage, tmp_path: Path
) -> None:
    json_file = tmp_path / "schedule.json"
    payload = [
        {
            "chat_id": 1001,
            "lectures": [
                {"day": 1, "time": "8:15", "parity": "even", "name": "Алгебра"},
                {
                    "id": "customid1234",
                    "day": 2,
                    "time": "10:00-11:30",
                    "parity": "all",
                    "name": "Физика",
                },
                # Malformed entry should be skipped without failing migration.
                {"day": 99, "time": "12:00", "name": "Битая запись"},
            ],
        },
        {"chat_id": 1002, "lectures": "not-a-list"},
        "bad-entry",
    ]
    json_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    imported = storage.migrate_from_json_if_needed(json_file)
    assert imported == 2
    assert not json_file.exists()
    assert (tmp_path / "schedule.json.migrated.bak").exists()

    settings = storage.get_chat_settings(1001)
    assert settings.notify_mode == "online"
    assert settings.reminder_minutes == [15]
    lessons = storage.list_manual_lessons(1001)
    assert len(lessons) == 2
    assert lessons[0].time == "08:15"
    assert len(lessons[0].id) == 12
    assert lessons[1].id == "customid1234"
    assert lessons[1].time == "10:00"

    # Second call is a no-op even if a new schedule.json appears.
    json_file.write_text(
        json.dumps([{"chat_id": 9999, "lectures": [{"day": 1, "time": "09:00", "name": "X"}]}]),
        encoding="utf-8",
    )
    assert storage.migrate_from_json_if_needed(json_file) == 0
    assert storage.list_manual_lessons(9999) == []


def test_migrate_corrupt_json_backs_up_without_losing_data(
    storage: ScheduleStorage, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    json_file = tmp_path / "schedule.json"
    corrupt_content = "{broken json!!!"
    json_file.write_text(corrupt_content, encoding="utf-8")

    with caplog.at_level(logging.CRITICAL):
        imported = storage.migrate_from_json_if_needed(json_file)

    assert imported == 0
    assert not json_file.exists()
    backups = list(tmp_path.glob("schedule.json.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == corrupt_content
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)
    assert not (tmp_path / "schedule.json.migrated.bak").exists()

    # Migration flag must NOT have been set, so a repaired file still migrates.
    json_file.write_text(
        json.dumps([{"chat_id": 2001, "lectures": [{"day": 1, "time": "09:00", "name": "Восстановленная"}]}]),
        encoding="utf-8",
    )
    assert storage.migrate_from_json_if_needed(json_file) == 1


def test_migrate_non_list_root_json_treated_as_corrupt(
    storage: ScheduleStorage, tmp_path: Path
) -> None:
    json_file = tmp_path / "schedule.json"
    json_file.write_text('{"chat_id": 1}', encoding="utf-8")

    assert storage.migrate_from_json_if_needed(json_file) == 0
    assert len(list(tmp_path.glob("schedule.json.corrupt.*.bak"))) == 1


# ──────────────────── Chat settings & migration tests ────────────────────


def test_chat_settings_validation_and_linked_groups(storage: ScheduleStorage) -> None:
    s = storage.update_chat_settings(
        10,
        timezone="Europe/Moscow",
        reminder_minutes=[5, 30, 5, 0],
        notify_mode="all",
        group_id="g1",
        group_name="ИСТб-23-1",
        thread_id=42,
    )
    assert s.timezone == "Europe/Moscow"
    assert s.reminder_minutes == [30, 5, 0]
    assert s.notify_mode == "all"
    assert s.thread_id == 42

    storage.update_chat_settings(11, group_id="g1", group_name="")
    storage.update_chat_settings(12, group_id="g2", group_name="ИСТб-23-2")
    storage.deactivate_chat(12)

    assert storage.get_linked_groups() == [("g1", "ИСТб-23-1")]
    assert [c.chat_id for c in storage.get_all_active_chats()] == [10, 11]

    storage.reactivate_chat(12)
    assert [c.chat_id for c in storage.get_all_active_chats()] == [10, 11, 12]

    cleared = storage.clear_group_for_chat(10)
    assert cleared.group_id is None
    assert cleared.group_name is None

    with pytest.raises(ValueError):
        storage.update_chat_settings(10, notify_mode="invalid")
    with pytest.raises(ValueError):
        storage.update_chat_settings(10, reminder_minutes=[])
    with pytest.raises(ValueError):
        storage.update_chat_settings(10, reminder_minutes=[60, 30, 15, 0])
    with pytest.raises(ValueError):
        storage.update_chat_settings(10, reminder_minutes=[1441])
    with pytest.raises(ValueError):
        storage.update_chat_settings(10, reminder_minutes=[-1])
    with pytest.raises(ValueError):
        storage.update_chat_settings(10, unknown_field="x")


def test_migrate_chat_id_merges_conflicts_atomically(storage: ScheduleStorage) -> None:
    old_id, new_id = -100, -1001234567890

    storage.update_chat_settings(
        old_id,
        timezone="Asia/Irkutsk",
        reminder_minutes=[15],
        group_id="g1",
        group_name="ИСТб-23-1",
        paused_until="2026-12-31",
    )
    storage.add_manual_lesson(old_id, 1, "09:00", "all", "Старая пара", lesson_id="lec_old")
    storage.set_subject_link(old_id, "Математика", "https://old.example/math")
    storage.set_subject_link(old_id, "Физика", "https://old.example/phys")
    storage.set_subject_override(old_id, "Математика", "always")
    storage.set_subject_override(old_id, "История", "ignore")
    storage.add_skip(old_id, "occ1", "2026-11-16", "Skip 1")
    storage.add_skip(old_id, "occ2", "2026-11-17", "Skip 2")
    storage.mark_reminder_sent(old_id, "occ1", "2026-11-16", 15)
    storage.mark_reminder_sent(old_id, "occ2", "2026-11-17", 15)

    # Create conflicting rows under new_chat_id.
    storage.update_chat_settings(new_id, timezone="Europe/Moscow", reminder_minutes=[30, 5])
    storage.add_manual_lesson(new_id, 2, "10:00", "all", "Новая пара", lesson_id="lec_new")
    storage.set_subject_link(new_id, "Математика", "https://new.example/math")
    storage.set_subject_override(new_id, "Математика", "ignore")
    storage.add_skip(new_id, "occ1", "2026-11-16", "New skip")
    storage.mark_reminder_sent(new_id, "occ1", "2026-11-16", 15)

    storage.migrate_chat_id(old_id, new_id)

    # Old chat rows are gone.
    assert [c.chat_id for c in storage.get_all_active_chats()] == [new_id]
    assert storage.list_manual_lessons(old_id) == []
    assert storage.get_subject_links(old_id) == []
    assert storage.get_subject_overrides(old_id) == []
    assert storage.list_skips(old_id) == []

    # Merged chat preserves new settings and inherits missing group_id/paused_until.
    merged = storage.get_chat_settings(new_id)
    assert merged.timezone == "Europe/Moscow"
    assert merged.reminder_minutes == [30, 5]
    assert merged.group_id == "g1"
    assert merged.group_name == "ИСТб-23-1"
    assert merged.paused_until == "2026-12-31"

    assert {l.id for l in storage.list_manual_lessons(new_id)} == {"lec_old", "lec_new"}
    assert storage.get_link_for_subject(new_id, "Математика") == "https://new.example/math"
    assert storage.get_link_for_subject(new_id, "Физика") == "https://old.example/phys"
    assert storage.get_subject_override(new_id, "Математика") == "ignore"
    assert storage.get_subject_override(new_id, "История") == "ignore"
    assert storage.is_skipped(new_id, "occ1", "2026-11-16") is True
    assert storage.is_skipped(new_id, "occ2", "2026-11-17") is True
    assert dict((k, lbl) for k, _, lbl in storage.list_skips(new_id))["occ1"] == "New skip"
    # Reminder already sent for occ2 should remain deduplicated under new_id.
    assert storage.mark_reminder_sent(new_id, "occ2", "2026-11-17", 15) is False


# ──────────────────── Manual lessons tests ────────────────────


def test_list_manual_lessons_deterministic_sorting(storage: ScheduleStorage) -> None:
    storage.add_manual_lesson(5, 2, "09:00", "all", "Физика", lesson_id="id_b")
    storage.add_manual_lesson(5, 1, "10:00", "all", "Алгебра", lesson_id="id_z")
    storage.add_manual_lesson(5, 1, "8:15", "all", "Базы данных", lesson_id="id_2")
    storage.add_manual_lesson(5, 1, "08:15", "all", "Базы данных", lesson_id="id_1")
    storage.add_manual_lesson(5, 1, "08:15", "all", "Алгоритмы", lesson_id="id_a")

    ordered = storage.list_manual_lessons(5)
    assert [(l.day, l.time, l.name, l.id) for l in ordered] == [
        (1, "08:15", "Алгоритмы", "id_a"),
        (1, "08:15", "Базы данных", "id_1"),
        (1, "08:15", "Базы данных", "id_2"),
        (1, "10:00", "Алгебра", "id_z"),
        (2, "09:00", "Физика", "id_b"),
    ]

    assert storage.get_manual_lesson_by_id(5, "id_1") is not None
    removed = storage.remove_manual_lesson_by_id(5, "id_1")
    assert removed is not None and removed.id == "id_1"
    assert storage.remove_manual_lesson_by_id(5, "id_1") is None

    bulk = storage.bulk_add_manual_lessons(
        5,
        [
            {"day": 3, "time": "14:00", "name": "Сети", "parity": "odd"},
            {"day": 4, "time": "16:00", "name": "ОС", "url": "https://zoom.us/j/1"},
        ],
    )
    assert len(bulk) == 2


# ──────────────────── Synced weeks & template tests ────────────────────


def test_synced_weeks_empty_vacation_and_template_fallback(
    storage: ScheduleStorage,
) -> None:
    even_lesson = ParsedLesson(
        card_id="c1",
        group_id="g1",
        lesson_date="2026-11-16",
        day_of_week=1,
        time="08:15",
        parity="even",
        is_active_on_date=True,
        subject="Программирование",
        lesson_type="Лекция",
        teacher="Иванов И.И.",
        subgroup="",
        room="ЭИОС",
        built_in_url="https://el.istu.edu/room/1",
        is_online=True,
    )
    inactive_lesson = ParsedLesson(
        card_id="c_inactive",
        group_id="g1",
        lesson_date="2026-11-16",
        day_of_week=1,
        time="10:00",
        parity="odd",
        is_active_on_date=False,
        subject="Неактивная пара",
        lesson_type="Лекция",
        teacher="Петров П.П.",
        subgroup="",
        room="А-100",
        built_in_url="",
        is_online=False,
    )
    shared_even = ParsedLesson(
        card_id="c_shared_e",
        group_id="g1",
        lesson_date="2026-11-17",
        day_of_week=2,
        time="10:00",
        parity="all",
        is_active_on_date=True,
        subject="Математика",
        lesson_type="Практика",
        teacher="Сидорова А.А.",
        subgroup="",
        room="Б-201",
        built_in_url="",
        is_online=False,
    )
    shared_odd = ParsedLesson(
        card_id="c_shared_o",
        group_id="g1",
        lesson_date="2026-11-24",
        day_of_week=2,
        time="10:00",
        parity="all",
        is_active_on_date=True,
        subject="Математика",
        lesson_type="Практика",
        teacher="Сидорова А.А.",
        subgroup="",
        room="Б-201",
        built_in_url="",
        is_online=False,
    )
    odd_lesson = ParsedLesson(
        card_id="c2",
        group_id="g1",
        lesson_date="2026-11-23",
        day_of_week=1,
        time="11:45",
        parity="odd",
        is_active_on_date=True,
        subject="Физика",
        lesson_type="Лаб",
        teacher="Кузнецов В.В.",
        subgroup="1",
        room="В-305",
        built_in_url="",
        is_online=False,
    )

    storage.save_synced_week(
        WeekSchedule("g1", "2026-11-16", "even", [even_lesson, inactive_lesson, shared_even])
    )
    storage.save_synced_week(
        WeekSchedule("g1", "2026-11-23", "odd", [odd_lesson, shared_odd])
    )
    # Empty vacation week (even week 14: 2026-11-30) should be recorded with count=0
    # and must NOT displace 2026-11-16 as the template even week.
    storage.save_synced_week(WeekSchedule("g1", "2026-11-30", "even", []))

    assert storage.is_week_synced("g1", "2026-11-16")[:2] == (True, 2)
    assert storage.is_week_synced("g1", "2026-11-30")[:2] == (True, 0)
    assert storage.is_week_synced("g1", "2026-12-07") == (False, 0, None)
    assert len(storage.get_synced_lessons_for_date("g1", "2026-11-16")) == 1
    assert len(storage.get_synced_lessons_for_week("g1", "2026-11-16")) == 2
    assert storage.get_synced_lessons_for_week("g1", "2026-11-30") == []

    templates = storage.get_latest_synced_template_lessons("g1")
    assert [(t.day_of_week, t.time, t.subject) for t in templates] == [
        (1, "08:15", "Программирование"),
        (1, "11:45", "Физика"),
        (2, "10:00", "Математика"),
    ]


def test_caches_links_overrides_skips_dedup_and_cleanup(
    storage: ScheduleStorage,
) -> None:
    storage.save_institutes_cache(
        [Institute(id="i1", name="ИИТиАД", url="https://istu.edu/i1")]
    )
    assert len(storage.get_institutes_cache(max_age_hours=168)) == 1
    storage.save_groups_cache(
        [StudyGroup(id="g1", name="ИСТб-23-1", course=3, institute_id="i1", url="https://istu.edu/g1")],
        institute_id="i1",
    )
    assert len(storage.get_groups_cache("i1", max_age_hours=72)) == 1

    # Subject links & overrides (including ё -> е normalization)
    storage.update_chat_settings(77, group_id="g1", group_name="ИСТб-23-1")
    storage.add_manual_lesson(77, 1, "09:00", "all", "Сетевые технологии")
    storage.set_subject_link(77, "Вёрстка интерфейсов", "https://example.com/ui")
    assert storage.get_link_for_subject(77, "верстка   интерфейсов") == "https://example.com/ui"
    assert storage.get_subject_links(77) == [
        ("верстка интерфейсов", "Вёрстка интерфейсов", "https://example.com/ui")
    ]

    storage.set_subject_override(77, "Сетевые технологии", "always")
    assert storage.get_subject_override(77, "сетевые технологии") == "always"
    assert len(storage.get_subject_overrides(77)) == 1
    storage.set_subject_override(77, "Сетевые технологии", "default")
    assert storage.get_subject_override(77, "Сетевые технологии") is None

    assert storage.list_known_subjects(77) == ["Вёрстка интерфейсов", "Сетевые технологии"]
    assert storage.remove_subject_link(77, "верстка интерфейсов") is True
    assert storage.remove_subject_link(77, "missing") is False

    # Skips & idempotent sent_reminders
    storage.add_skip(77, "k_old", "2026-10-01", "Старый пропуск")
    storage.add_skip(77, "k_new", "2026-12-01", "Новый пропуск")
    assert storage.is_skipped(77, "k_new", "2026-12-01") is True
    assert len(storage.list_skips(77, from_date="2026-11-01")) == 1
    assert storage.remove_skip(77, "k_new", "2026-12-01") is True
    assert storage.is_skipped(77, "k_new", "2026-12-01") is False

    assert storage.mark_reminder_sent(77, "r_old", "2026-10-01", 15) is True
    assert storage.mark_reminder_sent(77, "r_old", "2026-10-01", 15) is False
    assert storage.mark_reminder_sent(77, "r_new", "2026-12-01", 15) is True

    # Cleanup removes old skips/sent_reminders while keeping newer ones.
    storage.cleanup_old_records("2026-11-01")
    assert storage.is_skipped(77, "k_old", "2026-10-01") is False
    assert storage.mark_reminder_sent(77, "r_old", "2026-10-01", 15) is True
    assert storage.mark_reminder_sent(77, "r_new", "2026-12-01", 15) is False


# ──────────────────── send_message_safe tests ────────────────────


def test_send_message_safe_chat_migrated(storage: ScheduleStorage) -> None:
    storage.update_chat_settings(-50, group_id="g1", group_name="ИСТб-23-1")
    storage.add_manual_lesson(-50, 1, "09:00", "all", "Математика")

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[ChatMigrated(-100999), None])
    )
    ok, effective_id = asyncio.run(send_message_safe(bot, storage, -50, "Привет"))

    assert ok is True
    assert effective_id == -100999
    assert bot.send_message.await_count == 2
    assert storage.get_chat_settings(-100999).group_id == "g1"
    assert len(storage.list_manual_lessons(-100999)) == 1
    assert storage.list_manual_lessons(-50) == []


def test_send_message_safe_forbidden_deactivates(storage: ScheduleStorage) -> None:
    storage.update_chat_settings(55, group_id="g1", group_name="ИСТб-23-1")
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=Forbidden("Forbidden: bot was blocked by the user"))
    )

    ok, effective_id = asyncio.run(send_message_safe(bot, storage, 55, "Тест"))
    assert ok is False
    assert effective_id == 55
    assert storage.get_chat_settings(55).is_active is False


def test_send_message_safe_missing_forum_topic_clears_and_retries(
    storage: ScheduleStorage,
) -> None:
    storage.update_chat_settings(-100555, thread_id=777)
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[BadRequest("Message thread not found"), None])
    )

    ok, effective_id = asyncio.run(
        send_message_safe(bot, storage, -100555, "Тест", message_thread_id=777)
    )
    assert ok is True
    assert effective_id == -100555
    assert storage.get_chat_settings(-100555).thread_id is None
    assert "message_thread_id" not in bot.send_message.await_args_list[1].kwargs


def test_send_message_safe_retry_after_and_other_error(storage: ScheduleStorage) -> None:
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[RetryAfter(45), None]))
    sleep_mock = AsyncMock()
    with patch("academic_calendar.asyncio.sleep", sleep_mock):
        ok, effective_id = asyncio.run(send_message_safe(bot, storage, 88, "Привет"))

    assert ok is True
    assert effective_id == 88
    sleep_mock.assert_awaited_once_with(30.0)
    assert bot.send_message.await_count == 2

    bot_err = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramError("network")))
    ok2, cid2 = asyncio.run(send_message_safe(bot_err, storage, 88, "Привет"))
    assert ok2 is False
    assert cid2 == 88


def test_send_message_safe_unrelated_bad_request_and_repeated_retry_after(
    storage: ScheduleStorage,
) -> None:
    storage.update_chat_settings(-100888, thread_id=123)
    bot_bad = SimpleNamespace(
        send_message=AsyncMock(side_effect=BadRequest("Can't parse entities"))
    )
    ok, _ = asyncio.run(
        send_message_safe(bot_bad, storage, -100888, "<b>bad", message_thread_id=123)
    )
    assert ok is False
    assert bot_bad.send_message.await_count == 1
    assert storage.get_chat_settings(-100888).thread_id == 123

    bot_flood = SimpleNamespace(
        send_message=AsyncMock(side_effect=[RetryAfter(1), RetryAfter(1)])
    )
    sleep_mock = AsyncMock()
    with patch("academic_calendar.asyncio.sleep", sleep_mock):
        ok2, _ = asyncio.run(send_message_safe(bot_flood, storage, -100888, "spam"))
    assert ok2 is False
    assert bot_flood.send_message.await_count == 2
    sleep_mock.assert_awaited_once_with(1.0)


def test_cleanup_preserves_latest_template_weeks_and_expires_stale_cache(
    storage: ScheduleStorage,
) -> None:
    # Insert an older even week (week 10: 2026-11-02) and newer even week (week 12: 2026-11-16).
    storage.save_synced_week(
        WeekSchedule(
            "g2",
            "2026-11-02",
            "even",
            [
                ParsedLesson(
                    "old_c", "g2", "2026-11-02", 1, "08:15", "even", True,
                    "Старый предмет", "Лекция", "", "", "А-1", "", False,
                )
            ],
        )
    )
    storage.save_synced_week(
        WeekSchedule(
            "g2",
            "2026-11-16",
            "even",
            [
                ParsedLesson(
                    "new_c", "g2", "2026-11-16", 1, "08:15", "even", True,
                    "Актуальный предмет", "Лекция", "", "", "А-2", "", False,
                )
            ],
        )
    )
    storage.cleanup_old_records("2026-12-01")
    assert storage.is_week_synced("g2", "2026-11-02") == (False, 0, None)
    assert storage.is_week_synced("g2", "2026-11-16")[:2] == (True, 1)

    # Verify stale cache entries are filtered out.
    storage.save_institutes_cache([Institute("i1", "ИИТиАД", "https://istu.edu/i1")])
    storage.save_groups_cache(
        [StudyGroup("g1", "ИСТб-23-1", 3, "i1", "https://istu.edu/g1")],
        "i1",
    )
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat(timespec="seconds")
    with storage._lock:
        conn = storage._require_conn()
        with conn:
            conn.execute("UPDATE institutes_cache SET cached_at = ?", (old_ts,))
            conn.execute("UPDATE groups_cache SET cached_at = ?", (old_ts,))
    assert storage.get_institutes_cache(max_age_hours=168) == []
    assert storage.get_groups_cache("i1", max_age_hours=72) == []


def test_unmark_reminder_sent(storage: ScheduleStorage) -> None:
    assert storage.mark_reminder_sent(101, "s:c1", "2026-11-16", 15) is True
    assert storage.mark_reminder_sent(101, "s:c1", "2026-11-16", 0) is True
    assert storage.mark_reminder_sent(101, "s:c1", "2026-11-16", 15) is False

    assert storage.unmark_reminder_sent(101, "s:c1", "2026-11-16", 15) is True
    assert storage.unmark_reminder_sent(101, "s:c1", "2026-11-16", 15) is False

    # Re-marking works for the unmarked lead_minutes, while other entry stays deduplicated.
    assert storage.mark_reminder_sent(101, "s:c1", "2026-11-16", 15) is True
    assert storage.mark_reminder_sent(101, "s:c1", "2026-11-16", 0) is False


def test_send_message_safe_return_retryable_classification(
    storage: ScheduleStorage,
) -> None:
    import httpx
    from telegram.error import (
        Conflict,
        EndPointNotFound,
        InvalidToken,
        NetworkError,
        PassportDecryptionError,
        TimedOut,
    )

    # Success returns (True, chat_id, False).
    bot_ok = SimpleNamespace(send_message=AsyncMock(return_value=None))
    assert asyncio.run(
        send_message_safe(bot_ok, storage, 10, "ok", return_retryable=True)
    ) == (True, 10, False)

    # Default return_retryable=False keeps 2-tuple even for transient errors.
    bot_net_compat = SimpleNamespace(
        send_message=AsyncMock(side_effect=NetworkError("conn reset"))
    )
    assert asyncio.run(send_message_safe(bot_net_compat, storage, 10, "x")) == (
        False,
        10,
    )

    # Transient errors -> is_transient=True.
    transient_excs = [
        TimedOut("timeout"),
        NetworkError("connection reset"),
        httpx.ConnectError("connect failed"),
        TimeoutError("socket timeout"),
        OSError("network unreachable"),
    ]
    for exc in transient_excs:
        bot_t = SimpleNamespace(send_message=AsyncMock(side_effect=exc))
        assert asyncio.run(
            send_message_safe(bot_t, storage, 11, "msg", return_retryable=True)
        ) == (False, 11, True), f"Expected transient=True for {exc!r}"

    # Repeated RetryAfter after bounded sleep -> transient.
    bot_flood = SimpleNamespace(
        send_message=AsyncMock(side_effect=[RetryAfter(1), RetryAfter(1)])
    )
    with patch("academic_calendar.asyncio.sleep", AsyncMock()):
        assert asyncio.run(
            send_message_safe(bot_flood, storage, 12, "msg", return_retryable=True)
        ) == (False, 12, True)

    # Permanent errors -> is_transient=False (BadRequest MUST NOT be treated as NetworkError).
    permanent_excs = [
        BadRequest("Can't parse entities"),
        InvalidToken("bad token"),
        Conflict("conflict"),
        EndPointNotFound("not found"),
        PassportDecryptionError("bad passport"),
        TelegramError("other telegram error"),
    ]
    for exc in permanent_excs:
        bot_p = SimpleNamespace(send_message=AsyncMock(side_effect=exc))
        assert asyncio.run(
            send_message_safe(bot_p, storage, 13, "msg", return_retryable=True)
        ) == (False, 13, False), f"Expected transient=False for {exc!r}"

    # Forbidden is permanent and deactivates chat.
    storage.update_chat_settings(14, group_id="g1")
    bot_forb = SimpleNamespace(
        send_message=AsyncMock(side_effect=Forbidden("blocked"))
    )
    assert asyncio.run(
        send_message_safe(bot_forb, storage, 14, "msg", return_retryable=True)
    ) == (False, 14, False)
    assert storage.get_chat_settings(14).is_active is False

    # ChatMigrated with repeated migration is permanent.
    bot_mig_rep = SimpleNamespace(
        send_message=AsyncMock(side_effect=[ChatMigrated(-100701), ChatMigrated(-100702)])
    )
    assert asyncio.run(
        send_message_safe(bot_mig_rep, storage, -700, "msg", return_retryable=True)
    ) == (False, -100701, False)

    # ChatMigrated followed by NetworkError returns new chat id and transient=True.
    storage.update_chat_settings(-800, group_id="g1")
    bot_mig_net = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=[ChatMigrated(-100801), NetworkError("dropped")]
        )
    )
    assert asyncio.run(
        send_message_safe(bot_mig_net, storage, -800, "msg", return_retryable=True)
    ) == (False, -100801, True)
    assert storage.get_chat_settings(-100801).group_id == "g1"

    # BadRequest topic error followed by TimedOut clears topic and returns transient=True.
    storage.update_chat_settings(-900, thread_id=321)
    bot_topic_timeout = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=[BadRequest("Message thread not found"), TimedOut("slow")]
        )
    )
    assert asyncio.run(
        send_message_safe(
            bot_topic_timeout,
            storage,
            -900,
            "msg",
            message_thread_id=321,
            return_retryable=True,
        )
    ) == (False, -900, True)
    assert storage.get_chat_settings(-900).thread_id is None

