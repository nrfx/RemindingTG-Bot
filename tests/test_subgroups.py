"""Comprehensive tests for Stage 4: subgroups, subject overrides, subgroup topics, and combined reminders."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import handlers
import scheduler_service
from academic_calendar import is_even_academic_week, ptb_weekday, send_message_safe, week_monday_for
from models import ChatSettings, ParsedLesson, StudyGroup, WeekSchedule, extract_subgroup_number
from storage import ScheduleStorage

TZ_IRK = ZoneInfo("Asia/Irkutsk")
MON_EVEN = date(2026, 9, 7)


def _make_storage(tmp_path: Path, name: str = "subgroups.db") -> ScheduleStorage:
    return ScheduleStorage(tmp_path / name)


def _make_parsed_lesson(
    card_id: str,
    group_id: str,
    lesson_date: date,
    lesson_time: str,
    subject: str,
    *,
    subgroup: str = "",
    lesson_type: str = "практика",
    teacher: str = "Петров П.П.",
    room: str = "А-101",
    built_in_url: str = "",
    is_online: bool = False,
) -> ParsedLesson:
    return ParsedLesson(
        card_id=card_id,
        group_id=group_id,
        lesson_date=lesson_date.isoformat(),
        day_of_week=ptb_weekday(lesson_date),
        time=lesson_time,
        parity="even" if is_even_academic_week(lesson_date) else "odd",
        is_active_on_date=True,
        subject=subject,
        lesson_type=lesson_type,
        teacher=teacher,
        subgroup=subgroup,
        room=room,
        built_in_url=built_in_url,
        is_online=is_online,
    )


def _make_update(
    chat_id: int,
    text: str = "",
    *,
    chat_type: str = ChatType.PRIVATE,
    message_thread_id: int | None = None,
    user_id: int = 10,
):
    reply_text = AsyncMock()
    message = SimpleNamespace(
        text=text,
        message_thread_id=message_thread_id,
        reply_text=reply_text,
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    user = SimpleNamespace(id=user_id, first_name="User")
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=user,
        callback_query=None,
    )


def _make_cb_update(
    data: str,
    chat_id: int,
    *,
    chat_type: str = ChatType.SUPERGROUP,
    message_thread_id: int | None = None,
    user_id: int = 20,
):
    edit_message_text = AsyncMock()
    reply_text = AsyncMock()
    answer = AsyncMock()
    message = SimpleNamespace(
        message_thread_id=message_thread_id,
        reply_text=reply_text,
    )
    query = SimpleNamespace(
        data=data,
        message=message,
        answer=answer,
        edit_message_text=edit_message_text,
        from_user=SimpleNamespace(id=user_id, first_name="User"),
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=SimpleNamespace(id=user_id, first_name="User"),
        callback_query=query,
    )


def _make_context(
    storage: ScheduleStorage,
    *,
    args: list[str] | None = None,
    parser=None,
    member_status: str = ChatMemberStatus.ADMINISTRATOR,
):
    bot = AsyncMock()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=member_status))
    bot_data = {"storage": storage, "parser": parser or AsyncMock()}
    return SimpleNamespace(
        args=args or [],
        application=SimpleNamespace(bot_data=bot_data, bot=bot),
        bot=bot,
    )


def _assert_callbacks_valid(markup) -> list[str]:
    callbacks: list[str] = []
    if not markup:
        return callbacks
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                raw = btn.callback_data.encode("utf-8")
                assert 1 <= len(raw) <= 64, (
                    f"callback_data out of bounds: {btn.callback_data!r} ({len(raw)} bytes)"
                )
                callbacks.append(btn.callback_data)
    return callbacks


class _FixedDateTime(datetime):
    current = datetime(2026, 9, 7, 11, 30, 5, tzinfo=TZ_IRK)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


# ─────────────── Unit & migration tests ───────────────


def test_extract_subgroup_number_and_chat_settings_default() -> None:
    assert extract_subgroup_number("подгруппа 1") == "1"
    assert extract_subgroup_number("Подгруппа 2") == "2"
    assert extract_subgroup_number("01") == "1"
    assert extract_subgroup_number("3") == "3"
    assert extract_subgroup_number("подгруппа 0") is None
    assert extract_subgroup_number("0") is None
    assert extract_subgroup_number("") is None
    assert extract_subgroup_number("общая пара") is None

    cs = ChatSettings(
        chat_id=1,
        timezone="Asia/Irkutsk",
        reminder_minutes=[15],
        notify_mode="online",
        group_id=None,
        group_name=None,
        thread_id=None,
        paused_until=None,
        is_active=True,
    )
    assert cs.subgroup_filter == "all"


def test_storage_subgroup_validation_and_crud(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = 1001

    assert storage.get_chat_settings(chat_id).subgroup_filter == "all"
    assert storage.update_chat_settings(chat_id, subgroup_filter=" 02 ").subgroup_filter == "2"
    assert storage.update_chat_settings(chat_id, subgroup_filter="ALL").subgroup_filter == "all"

    for bad in (None, True, False, "0", "-1", "abc", "1.5", "²", ""):
        with pytest.raises(ValueError):
            storage.update_chat_settings(chat_id, subgroup_filter=bad)

    storage.set_subject_subgroup(chat_id, "Иностранный язык", "02")
    assert storage.get_subject_subgroup(chat_id, "иностранный язык") == "2"
    storage.set_subject_subgroup(chat_id, "Программирование", "все")
    assert storage.get_subject_subgroup(chat_id, "Программирование") == "all"
    assert "Иностранный язык" in storage.list_known_subjects(chat_id)
    assert "Программирование" in storage.list_known_subjects(chat_id)

    listed = storage.get_subject_subgroups(chat_id)
    assert [(disp, sub) for _, disp, sub in listed] == [
        ("Иностранный язык", "2"),
        ("Программирование", "all"),
    ]

    for reset_tok in ("default", "reset", "сброс", "авто"):
        storage.set_subject_subgroup(chat_id, "Тест", "1")
        assert storage.get_subject_subgroup(chat_id, "Тест") == "1"
        storage.set_subject_subgroup(chat_id, "Тест", reset_tok)
        assert storage.get_subject_subgroup(chat_id, "Тест") is None

    storage.set_subject_subgroup(chat_id, "Программирование", None)
    assert storage.get_subject_subgroup(chat_id, "Программирование") is None

    for bad_sub in (True, "0", "-2", "xyz", ""):
        with pytest.raises(ValueError):
            storage.set_subject_subgroup(chat_id, "Физика", bad_sub)

    storage.set_subgroup_topic(chat_id, "10", 300)
    storage.set_subgroup_topic(chat_id, "2", 202)
    storage.set_subgroup_topic(chat_id, "01", 201)
    assert storage.get_subgroup_topic(chat_id, "1") == 201
    assert storage.get_subgroup_topic(chat_id, "invalid") is None
    assert list(storage.get_subgroup_topics(chat_id).items()) == [
        ("1", 201),
        ("2", 202),
        ("10", 300),
    ]
    with pytest.raises(ValueError):
        storage.set_subgroup_topic(chat_id, "1", True)
    with pytest.raises(ValueError):
        storage.set_subgroup_topic(chat_id, "0", 200)

    assert storage.remove_subgroup_topics_for_thread(chat_id, 202) == 1
    assert storage.get_subgroup_topic(chat_id, "2") is None
    assert storage.get_subgroup_topic(chat_id, "1") == 201
    storage.close()


def test_idempotent_migration_from_legacy_sqlite_db(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(
        """
        CREATE TABLE chats (
            chat_id INTEGER PRIMARY KEY,
            timezone TEXT NOT NULL,
            reminder_minutes TEXT NOT NULL,
            notify_mode TEXT NOT NULL DEFAULT 'online',
            group_id TEXT,
            group_name TEXT,
            thread_id INTEGER,
            paused_until TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT
        );
        CREATE TABLE manual_lessons (
            id TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            day INTEGER NOT NULL,
            time TEXT NOT NULL,
            parity TEXT NOT NULL DEFAULT 'all',
            name TEXT NOT NULL,
            url TEXT NOT NULL DEFAULT '',
            thread_id INTEGER
        );
        CREATE TABLE subject_links (
            chat_id INTEGER NOT NULL,
            subject_key TEXT NOT NULL,
            display_name TEXT NOT NULL,
            url TEXT NOT NULL,
            PRIMARY KEY (chat_id, subject_key)
        );
        INSERT INTO chats (chat_id, timezone, reminder_minutes, notify_mode, group_id, group_name, thread_id, is_active)
        VALUES (-10077, 'Asia/Irkutsk', '15', 'all', 'grp_old', 'АСУб-23-1', 100, 1);
        INSERT INTO manual_lessons (id, chat_id, day, time, parity, name, url, thread_id)
        VALUES ('m1', -10077, 1, '09:00', 'all', 'Консультация', 'https://example.com/m1', NULL);
        INSERT INTO subject_links (chat_id, subject_key, display_name, url)
        VALUES (-10077, 'физика', 'Физика', 'https://example.com/phys');
        """
    )
    raw_conn.commit()
    raw_conn.close()

    storage = ScheduleStorage(db_path)
    chat = storage.get_chat_settings(-10077)
    assert chat.subgroup_filter == "all"
    assert chat.group_id == "grp_old"
    assert chat.thread_id == 100
    assert chat.notify_mode == "all"
    assert len(storage.list_manual_lessons(-10077)) == 1
    assert storage.get_link_for_subject(-10077, "Физика") == "https://example.com/phys"

    storage.update_chat_settings(-10077, subgroup_filter="2")
    storage.set_subject_subgroup(-10077, "Информатика", "1")
    storage.set_subgroup_topic(-10077, "2", 202)
    storage.close()

    # Re-opening and calling init_db() again must be idempotent and keep all data.
    storage2 = ScheduleStorage(db_path)
    storage2.init_db()
    assert storage2.get_chat_settings(-10077).subgroup_filter == "2"
    assert storage2.get_subject_subgroup(-10077, "Информатика") == "1"
    assert storage2.get_subgroup_topic(-10077, "2") == 202
    assert len(storage2.list_manual_lessons(-10077)) == 1
    assert storage2.get_link_for_subject(-10077, "Физика") == "https://example.com/phys"
    storage2.close()


def test_dynamic_subgroup_numbers_three_and_zero_subgroups(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    assert storage.list_group_subgroups(None) == []

    chat_three = 5001
    storage.update_chat_settings(chat_three, group_id="g3", group_name="ГРП-3")
    storage.save_synced_week(
        WeekSchedule(
            group_id="g3",
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("a1", "g3", MON_EVEN, "10:00", "Лаба", subgroup="01"),
                _make_parsed_lesson("a2", "g3", MON_EVEN, "10:00", "Лаба", subgroup="подгруппа 2"),
                _make_parsed_lesson("a3", "g3", MON_EVEN, "10:00", "Лаба", subgroup="Подгруппа 3"),
            ],
        )
    )
    assert storage.list_group_subgroups("g3") == ["1", "2", "3"]

    ctx = _make_context(storage)
    upd_menu = _make_update(chat_three, "/subgroup", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_menu, ctx))
    cbs = _assert_callbacks_valid(upd_menu.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert {"sub:set:all", "sub:set:1", "sub:set:2", "sub:set:3"}.issubset(cbs)
    assert "sub:set:4" not in cbs

    for num in ("1", "2", "3", "all"):
        ctx.args = [num]
        upd = _make_update(chat_three, f"/subgroup {num}", chat_type=ChatType.PRIVATE)
        asyncio.run(handlers.cmd_subgroup(upd, ctx))
        assert storage.get_chat_settings(chat_three).subgroup_filter == num

    ctx.args = ["4"]
    upd_bad = _make_update(chat_three, "/subgroup 4", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_bad, ctx))
    assert storage.get_chat_settings(chat_three).subgroup_filter == "all"
    assert "1" in upd_bad.effective_message.reply_text.await_args.args[0]
    assert "3" in upd_bad.effective_message.reply_text.await_args.args[0]

    # Group without subgroups must not offer 1 or 2.
    chat_none = 5002
    storage.update_chat_settings(chat_none, group_id="g0", group_name="ГРП-0")
    storage.save_synced_week(
        WeekSchedule(
            group_id="g0",
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("z1", "g0", MON_EVEN, "10:00", "Лекция", subgroup=""),
            ],
        )
    )
    assert storage.list_group_subgroups("g0") == []
    ctx.args = []
    upd_zero_menu = _make_update(chat_none, "/subgroup", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_zero_menu, ctx))
    zero_text = upd_zero_menu.effective_message.reply_text.await_args.args[0]
    zero_cbs = _assert_callbacks_valid(
        upd_zero_menu.effective_message.reply_text.await_args.kwargs["reply_markup"]
    )
    assert "нет деления на подгруппы" in zero_text
    assert "sub:set:1" not in zero_cbs
    assert "sub:set:2" not in zero_cbs

    ctx.args = ["1"]
    upd_zero_set = _make_update(chat_none, "/subgroup 1", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_zero_set, ctx))
    assert storage.get_chat_settings(chat_none).subgroup_filter == "all"
    storage.close()


# ─────────────── Private chat tests ───────────────


def test_private_chat_filtering_overrides_and_views(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = 777001
    group_id = "grp_priv"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="АСУб-26-1",
        notify_mode="all",
        reminder_minutes=[15],
    )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("p_gen", group_id, MON_EVEN, "08:15", "Математика"),
                _make_parsed_lesson("p_s1", group_id, MON_EVEN, "10:00", "Физика", subgroup="подгруппа 1"),
                _make_parsed_lesson("p_s2", group_id, MON_EVEN, "10:00", "Химия", subgroup="подгруппа 2"),
                _make_parsed_lesson(
                    "p_eng1", group_id, MON_EVEN, "11:45", "Иностранный язык", subgroup="подгруппа 1"
                ),
                _make_parsed_lesson(
                    "p_eng2", group_id, MON_EVEN, "11:45", "Иностранный язык", subgroup="подгруппа 2"
                ),
                _make_parsed_lesson(
                    "p_prog1", group_id, MON_EVEN, "13:30", "Программирование", subgroup="подгруппа 1"
                ),
                _make_parsed_lesson(
                    "p_prog2", group_id, MON_EVEN, "13:30", "Программирование", subgroup="подгруппа 2"
                ),
            ],
        )
    )
    storage.add_manual_lesson(chat_id, ptb_weekday(MON_EVEN), "15:15", "all", "Свой факультатив")

    ctx = _make_context(storage)

    # /subgroup 1 in private chat must NOT call get_chat_member.
    ctx.args = ["1"]
    upd_set1 = _make_update(chat_id, "/subgroup 1", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_set1, ctx))
    ctx.bot.get_chat_member.assert_not_awaited()
    assert storage.get_chat_settings(chat_id).subgroup_filter == "1"

    # Subject overrides: English -> 2, Programming -> all.
    ctx.args = ["Иностранный", "язык", "2"]
    asyncio.run(
        handlers.cmd_subgroup(
            _make_update(chat_id, "/subgroup Иностранный язык 2", chat_type=ChatType.PRIVATE),
            ctx,
        )
    )
    ctx.args = ["Программирование", "all"]
    asyncio.run(
        handlers.cmd_subgroup(
            _make_update(chat_id, "/subgroup Программирование all", chat_type=ChatType.PRIVATE),
            ctx,
        )
    )
    ctx.bot.get_chat_member.assert_not_awaited()

    # Private menu hides topic binding buttons; /subgroup topic explains restriction.
    ctx.args = []
    upd_menu = _make_update(chat_id, "/subgroup", chat_type=ChatType.PRIVATE)
    asyncio.run(handlers.cmd_subgroup(upd_menu, ctx))
    menu_cbs = _assert_callbacks_valid(upd_menu.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert not any(cb.startswith("sub:top:") for cb in menu_cbs)

    ctx.args = ["topic", "1"]
    upd_top = _make_update(chat_id, "/subgroup topic 1", chat_type=ChatType.PRIVATE, message_thread_id=55)
    asyncio.run(handlers.cmd_subgroup(upd_top, ctx))
    assert "супергрупп" in upd_top.effective_message.reply_text.await_args.args[0]

    chat = storage.get_chat_settings(chat_id)
    lessons = scheduler_service.get_lessons_for_chat_date(storage, chat, MON_EVEN)
    assert [(lv.subject, lv.subgroup) for lv in lessons] == [
        ("Математика", ""),
        ("Физика", "подгруппа 1"),
        ("Иностранный язык", "подгруппа 2"),
        ("Программирование", "подгруппа 1"),
        ("Программирование", "подгруппа 2"),
        ("Свой факультатив", ""),
    ]

    with (
        patch.object(handlers, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "datetime", _FixedDateTime),
    ):
        _FixedDateTime.current = datetime(2026, 9, 7, 9, 45, 5, tzinfo=TZ_IRK)

        # /today
        upd_today = _make_update(chat_id, "/today", chat_type=ChatType.PRIVATE)
        asyncio.run(handlers.cmd_today(upd_today, ctx))
        txt_today = upd_today.effective_message.reply_text.await_args.args[0]
        assert "подгруппа 1" in txt_today
        assert "Математика" in txt_today
        assert "Физика" in txt_today
        assert "Химия" not in txt_today
        assert "Свой факультатив" in txt_today

        # /next at 09:45 shows Физика (not Химия) in clean single-lesson format.
        upd_next = _make_update(chat_id, "/next", chat_type=ChatType.PRIVATE)
        asyncio.run(handlers.cmd_next(upd_next, ctx))
        txt_next = upd_next.effective_message.reply_text.await_args.args[0]
        assert "Ближайшая пара" in txt_next
        assert "Физика" in txt_next
        assert "Химия" not in txt_next

        # /schedule
        upd_sch = _make_update(chat_id, "/schedule", chat_type=ChatType.PRIVATE)
        asyncio.run(handlers.cmd_schedule(upd_sch, ctx))
        txt_sch = upd_sch.effective_message.reply_text.await_args.args[0]
        assert "подгруппа 1" in txt_sch
        assert "Физика" in txt_sch
        assert "Химия" not in txt_sch
        assert "Иностранный язык" in txt_sch
        assert "Свой факультатив" in txt_sch

        # Reminders: at 09:45 only Физика fires; at 13:15 Programming (overridden to all) merges!
        send_mock = AsyncMock(side_effect=lambda bot, st, cid, *a, **kw: (True, cid, False))
        with patch.object(scheduler_service, "send_message_safe", send_mock):
            asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
            assert send_mock.await_count == 1
            assert "Физика" in send_mock.await_args.args[3]

            _FixedDateTime.current = datetime(2026, 9, 7, 13, 15, 5, tzinfo=TZ_IRK)
            asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
            assert send_mock.await_count == 2
            prog_text = send_mock.await_args.args[3]
            assert "подгруппа 1" in prog_text and "подгруппа 2" in prog_text

    # Resetting English override restores chat filter (subgroup 1).
    ctx.args = ["Иностранный", "язык", "default"]
    asyncio.run(
        handlers.cmd_subgroup(
            _make_update(chat_id, "/subgroup Иностранный язык default", chat_type=ChatType.PRIVATE),
            ctx,
        )
    )
    assert storage.get_subject_subgroup(chat_id, "Иностранный язык") is None
    lessons_after = scheduler_service.get_lessons_for_chat_date(
        storage, storage.get_chat_settings(chat_id), MON_EVEN
    )
    eng_after = [lv.subgroup for lv in lessons_after if lv.subject == "Иностранный язык"]
    assert eng_after == ["подгруппа 1"]
    storage.close()


# ─────────────── Supergroup without topics ───────────────


def test_supergroup_without_topics_permissions_combined_reminders_and_retry(
    tmp_path: Path,
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1003001
    group_id = "grp_sg"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="ИСТб-23-1",
        notify_mode="all",
        reminder_minutes=[15],
        thread_id=None,
    )
    same_url = "https://telemost.yandex.ru/j/shared-room"
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson(
                    "sg1",
                    group_id,
                    MON_EVEN,
                    "11:45",
                    "Программирование",
                    subgroup="подгруппа 1",
                    built_in_url=same_url,
                    is_online=True,
                ),
                _make_parsed_lesson(
                    "sg2",
                    group_id,
                    MON_EVEN,
                    "11:45",
                    "Программирование",
                    subgroup="подгруппа 2",
                    built_in_url=same_url,
                    is_online=True,
                ),
            ],
        )
    )

    # Regular member is denied on /subgroup and sub:* / set:sub callbacks.
    member_ctx = _make_context(storage, args=["1"], member_status=ChatMemberStatus.MEMBER)
    upd_deny = _make_update(chat_id, "/subgroup 1", chat_type=ChatType.SUPERGROUP, user_id=999)
    asyncio.run(handlers.cmd_subgroup(upd_deny, member_ctx))
    assert "администратор" in upd_deny.effective_message.reply_text.await_args.args[0]
    assert storage.get_chat_settings(chat_id).subgroup_filter == "all"

    for cb_data in ("set:sub", "sub:set:1", "sub:subj_list", "sub:s:0", "sub:sset:0:1", "sub:top:1", "sub:top_clr:1"):
        cb_upd = _make_cb_update(cb_data, chat_id, chat_type=ChatType.SUPERGROUP, user_id=999)
        asyncio.run(handlers.handle_callback(cb_upd, member_ctx))
        cb_upd.callback_query.answer.assert_awaited_once()
        assert cb_upd.callback_query.answer.await_args.kwargs.get("show_alert") is True
        assert storage.get_chat_settings(chat_id).subgroup_filter == "all"

    # Admin passes and sees menu.
    admin_ctx = _make_context(storage, member_status=ChatMemberStatus.ADMINISTRATOR)
    upd_ok = _make_update(chat_id, "/subgroup", chat_type=ChatType.SUPERGROUP, user_id=1)
    asyncio.run(handlers.cmd_subgroup(upd_ok, admin_ctx))
    assert "Подгруппы" in upd_ok.effective_message.reply_text.await_args.args[0]

    # Combined reminder with same URL keeps TWO separate URL buttons labeled with subgroup.
    # Transient failure unmarks BOTH lessons so next tick retries as ONE combined reminder.
    responses = [
        (False, chat_id, True),
        (True, chat_id, False),
    ]
    send_mock = AsyncMock(side_effect=responses)
    _FixedDateTime.current = datetime(2026, 9, 7, 11, 30, 5, tzinfo=TZ_IRK)

    with (
        patch.object(scheduler_service, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "send_message_safe", send_mock),
    ):
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))
        assert send_mock.await_count == 1
        sent_rows = storage._require_conn().execute(
            "SELECT occurrence_key FROM sent_reminders WHERE chat_id = ?", (chat_id,)
        ).fetchall()
        assert sent_rows == []

        # Retry tick succeeds with ONE combined message containing both blocks and both buttons.
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))
        assert send_mock.await_count == 2
        call = send_mock.await_args
        assert call.kwargs["message_thread_id"] is None
        text = call.args[3]
        assert "подгруппа 1" in text and "подгруппа 2" in text
        kb = call.kwargs["reply_markup"].inline_keyboard
        assert len(kb) == 2
        assert kb[0][0].url == same_url and "подгруппа 1" in kb[0][0].text
        assert kb[1][0].url == same_url and "подгруппа 2" in kb[1][0].text

        sent_keys = {
            row["occurrence_key"]
            for row in storage._require_conn().execute(
                "SELECT occurrence_key FROM sent_reminders WHERE chat_id = ?", (chat_id,)
            ).fetchall()
        }
        assert sent_keys == {"s:sg1", "s:sg2"}

        # Duplicate tick sends nothing.
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))
        assert send_mock.await_count == 2

    # Permanent failure leaves both occurrence keys marked (no retry).
    storage._require_conn().execute("DELETE FROM sent_reminders WHERE chat_id = ?", (chat_id,))
    storage._require_conn().commit()
    perm_mock = AsyncMock(return_value=(False, chat_id, False))
    with (
        patch.object(scheduler_service, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "send_message_safe", perm_mock),
    ):
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))
        assert perm_mock.await_count == 1

    # /next at all with two lessons at same time displays both and both buttons.
    _FixedDateTime.current = datetime(2026, 9, 7, 11, 0, 0, tzinfo=TZ_IRK)
    with (
        patch.object(handlers, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "datetime", _FixedDateTime),
    ):
        upd_next = _make_update(chat_id, "/next", chat_type=ChatType.SUPERGROUP)
        asyncio.run(handlers.cmd_next(upd_next, admin_ctx))
        next_text = upd_next.effective_message.reply_text.await_args.args[0]
        next_kb = upd_next.effective_message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        assert "Ближайшие пары" in next_text
        assert "подгруппа 1" in next_text and "подгруппа 2" in next_text
        assert len(next_kb) == 2
        assert "подгруппа 1" in next_kb[0][0].text
        assert "подгруппа 2" in next_kb[1][0].text
        assert next_kb[0][0].url == same_url and next_kb[1][0].url == same_url

    # Single-lesson fallback & lead_minutes=0 formatting check.
    lessons = scheduler_service.get_lessons_for_chat_date(
        storage, storage.get_chat_settings(chat_id), MON_EVEN
    )
    single_txt, _ = scheduler_service.format_combined_reminder_message([lessons[0]], 0)
    assert "Пара начинается прямо сейчас!" in single_txt
    multi_zero_txt, _ = scheduler_service.format_combined_reminder_message(lessons, 0)
    assert "Пары начинаются прямо сейчас!" in multi_zero_txt
    storage.close()


# ─────────────── Supergroup with subgroup topics ───────────────


def test_supergroup_with_subgroup_topics_and_deleted_topic_fallback(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1004001
    group_id = "grp_topics"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="ИСТб-24-1",
        notify_mode="all",
        reminder_minutes=[15],
        thread_id=100,
        subgroup_filter="all",
    )
    storage.set_subgroup_topic(chat_id, "1", 201)
    storage.set_subgroup_topic(chat_id, "2", 202)
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("t_s1", group_id, MON_EVEN, "11:45", "Операционные системы", subgroup="подгруппа 1"),
                _make_parsed_lesson("t_s2", group_id, MON_EVEN, "11:45", "Базы данных", subgroup="подгруппа 2"),
                _make_parsed_lesson("t_gen", group_id, MON_EVEN, "11:45", "Философия", subgroup=""),
            ],
        )
    )

    admin_ctx = _make_context(storage)
    _FixedDateTime.current = datetime(2026, 9, 7, 11, 30, 5, tzinfo=TZ_IRK)
    send_mock = AsyncMock(side_effect=lambda bot, st, cid, *a, **kw: (True, cid, False))

    with (
        patch.object(scheduler_service, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "send_message_safe", send_mock),
    ):
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))

    assert send_mock.await_count == 3
    by_thread = {
        call.kwargs["message_thread_id"]: call.args[3]
        for call in send_mock.await_args_list
    }
    assert "Операционные системы" in by_thread[201]
    assert "Базы данных" in by_thread[202]
    assert "Философия" in by_thread[100]

    # When subgroup 2 topic is unbound, subgroup 2 goes to main topic 100 and merges with general lesson at 11:45!
    storage.set_subgroup_topic(chat_id, "2", None)
    storage._require_conn().execute("DELETE FROM sent_reminders WHERE chat_id = ?", (chat_id,))
    storage._require_conn().commit()
    send_mock.reset_mock()

    with (
        patch.object(scheduler_service, "datetime", _FixedDateTime),
        patch.object(scheduler_service, "send_message_safe", send_mock),
    ):
        asyncio.run(scheduler_service.dispatch_due_reminders_job(admin_ctx))

    assert send_mock.await_count == 2
    by_thread2 = {
        call.kwargs["message_thread_id"]: call.args[3]
        for call in send_mock.await_args_list
    }
    assert "Операционные системы" in by_thread2[201]
    assert "Базы данных" in by_thread2[100]
    assert "Философия" in by_thread2[100]
    assert "общая пара" in by_thread2[100]

    # Deleted subgroup topic 201 falls back to MAIN topic 100 (NOT None) and removes only binding 201.
    storage.set_subgroup_topic(chat_id, "2", 202)
    attempted_threads: list[int | None] = []

    async def fake_send_deleted_sub(**kwargs):
        tid = kwargs.get("message_thread_id")
        attempted_threads.append(tid)
        if tid == 201:
            raise BadRequest("Message thread not found")
        return SimpleNamespace(message_id=1)

    bot = AsyncMock()
    bot.send_message = AsyncMock(side_effect=fake_send_deleted_sub)
    ok, eff_id = asyncio.run(send_message_safe(bot, storage, chat_id, "Тест подгруппы 1", message_thread_id=201))
    assert ok is True
    assert eff_id == chat_id
    assert attempted_threads == [201, 100]
    assert storage.get_subgroup_topic(chat_id, "1") is None
    assert storage.get_subgroup_topic(chat_id, "2") == 202
    assert storage.get_chat_settings(chat_id).thread_id == 100

    # If BOTH subgroup topic 202 and main topic 100 are deleted -> falls back 202 -> 100 -> None.
    attempted_threads.clear()

    async def fake_send_both_deleted(**kwargs):
        tid = kwargs.get("message_thread_id")
        attempted_threads.append(tid)
        if tid in (202, 100):
            raise BadRequest("Message thread not found")
        return SimpleNamespace(message_id=2)

    bot.send_message = AsyncMock(side_effect=fake_send_both_deleted)
    ok2, _ = asyncio.run(send_message_safe(bot, storage, chat_id, "Тест подгруппы 2", message_thread_id=202))
    assert ok2 is True
    assert attempted_threads == [202, 100, None]
    assert storage.get_subgroup_topic(chat_id, "2") is None
    assert storage.get_chat_settings(chat_id).thread_id is None
    storage.close()


# ─────────────── Group switch, ungroup, migration, callbacks ───────────────


def test_group_switch_and_ungroup_reset_subgroups_preserving_thread_manual_links(
    tmp_path: Path,
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1005001
    storage.update_chat_settings(
        chat_id,
        group_id="g_old",
        group_name="OLD-1",
        thread_id=100,
        subgroup_filter="2",
    )
    storage.set_subject_subgroup(chat_id, "Физика", "1")
    storage.set_subgroup_topic(chat_id, "2", 202)
    storage.add_manual_lesson(chat_id, 1, "09:00", "all", "Ручная пара")
    storage.set_subject_link(chat_id, "Физика", "https://example.com/phys")

    parser = AsyncMock()
    parser.search_groups = AsyncMock(
        return_value=[StudyGroup(id="g_old", name="OLD-1", course=1, institute_id="i1", url="u")]
    )
    parser.parse_week_schedule = AsyncMock(
        side_effect=lambda gid, mon: WeekSchedule(gid, mon.isoformat(), "even", [])
    )
    ctx = _make_context(storage, parser=parser)

    # Re-binding the SAME group does NOT reset subgroup settings.
    ctx.args = ["OLD-1"]
    asyncio.run(handlers.cmd_setgroup(_make_update(chat_id, "/setgroup OLD-1", chat_type=ChatType.SUPERGROUP), ctx))
    assert storage.get_chat_settings(chat_id).subgroup_filter == "2"
    assert storage.get_subject_subgroup(chat_id, "Физика") == "1"
    assert storage.get_subgroup_topic(chat_id, "2") == 202

    # Switching to a DIFFERENT group resets subgroup settings while keeping thread/manual/links.
    parser.search_groups = AsyncMock(
        return_value=[StudyGroup(id="g_new", name="NEW-2", course=2, institute_id="i1", url="u2")]
    )
    ctx.args = ["NEW-2"]
    upd_sw = _make_update(chat_id, "/setgroup NEW-2", chat_type=ChatType.SUPERGROUP)
    asyncio.run(handlers.cmd_setgroup(upd_sw, ctx))
    assert "сброшены" in upd_sw.effective_message.reply_text.await_args.args[0]
    st = storage.get_chat_settings(chat_id)
    assert st.group_id == "g_new"
    assert st.subgroup_filter == "all"
    assert st.thread_id == 100
    assert storage.get_subject_subgroups(chat_id) == []
    assert storage.get_subgroup_topics(chat_id) == {}
    assert len(storage.list_manual_lessons(chat_id)) == 1
    assert storage.get_link_for_subject(chat_id, "Физика") == "https://example.com/phys"

    # Set again and verify /ungroup resets too.
    storage.update_chat_settings(chat_id, subgroup_filter="1")
    storage.set_subject_subgroup(chat_id, "Химия", "2")
    storage.set_subgroup_topic(chat_id, "1", 201)
    ctx.args = []
    asyncio.run(handlers.cmd_ungroup(_make_update(chat_id, "/ungroup", chat_type=ChatType.SUPERGROUP), ctx))
    st2 = storage.get_chat_settings(chat_id)
    assert st2.group_id is None
    assert st2.subgroup_filter == "all"
    assert st2.thread_id == 100
    assert storage.get_subject_subgroups(chat_id) == []
    assert storage.get_subgroup_topics(chat_id) == {}
    assert len(storage.list_manual_lessons(chat_id)) == 1
    assert storage.get_link_for_subject(chat_id, "Физика") == "https://example.com/phys"
    storage.close()


def test_migrate_chat_id_preserves_and_merges_subgroup_data(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)

    # Case 1: new_chat_id has no row yet.
    storage.update_chat_settings(-10, group_id="g1", group_name="G1", subgroup_filter="2")
    storage.set_subject_subgroup(-10, "Физика", "1")
    storage.set_subgroup_topic(-10, "2", 202)
    storage.migrate_chat_id(-10, -10010)
    assert storage.get_chat_settings(-10010).subgroup_filter == "2"
    assert storage.get_subject_subgroup(-10010, "Физика") == "1"
    assert storage.get_subgroup_topic(-10010, "2") == 202
    assert storage.get_subject_subgroups(-10) == []
    assert storage.get_subgroup_topics(-10) == {}

    # Case 2: both rows exist; new row wins on conflicts, old fills gaps.
    storage.update_chat_settings(-20, group_id="g2", group_name="G2", subgroup_filter="1")
    storage.set_subject_subgroup(-20, "Матан", "2")
    storage.set_subject_subgroup(-20, "Физика", "1")
    storage.set_subgroup_topic(-20, "1", 301)
    storage.set_subgroup_topic(-20, "2", 302)

    storage.update_chat_settings(-10020, subgroup_filter="all")
    storage.set_subject_subgroup(-10020, "Физика", "all")
    storage.set_subgroup_topic(-10020, "1", 401)

    storage.migrate_chat_id(-20, -10020)
    assert storage.get_chat_settings(-10020).subgroup_filter == "1"
    assert storage.get_subject_subgroup(-10020, "Физика") == "all"
    assert storage.get_subject_subgroup(-10020, "Матан") == "2"
    assert storage.get_subgroup_topic(-10020, "1") == 401
    assert storage.get_subgroup_topic(-10020, "2") == 302
    storage.close()


def test_settings_integration_callbacks_and_bot_commands(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1006001
    storage.update_chat_settings(chat_id, group_id="g_cb", group_name="АСУб-26-1")
    storage.save_synced_week(
        WeekSchedule(
            group_id="g_cb",
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("cb1", "g_cb", MON_EVEN, "10:00", "Алгоритмы и структуры данных", subgroup="подгруппа 1"),
                _make_parsed_lesson("cb2", "g_cb", MON_EVEN, "10:00", "Алгоритмы и структуры данных", subgroup="подгруппа 2"),
            ],
        )
    )
    ctx = _make_context(storage)

    # /settings includes subgroup line and set:sub button.
    upd_set = _make_update(chat_id, "/settings", chat_type=ChatType.SUPERGROUP)
    asyncio.run(handlers.cmd_settings(upd_set, ctx))
    set_text = upd_set.effective_message.reply_text.await_args.args[0]
    set_cbs = _assert_callbacks_valid(upd_set.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert "Подгруппа:" in set_text
    assert "все подгруппы" in set_text
    assert "set:sub" in set_cbs

    # Full callback flow.
    for cb_data, tid in (
        ("set:sub", 201),
        ("sub:set:2", 201),
        ("sub:top:1", 201),
        ("sub:subj_list", 201),
        ("sub:s:0", 201),
        ("sub:sset:0:all", 201),
        ("sub:sset:0:default", 201),
        ("sub:menu", 201),
        ("sub:top_clr:1", 201),
        ("set:back", 201),
    ):
        upd = _make_cb_update(cb_data, chat_id, chat_type=ChatType.SUPERGROUP, message_thread_id=tid)
        asyncio.run(handlers.handle_callback(upd, ctx))
        markup = upd.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        _assert_callbacks_valid(markup)
        if cb_data == "sub:set:2":
            assert storage.get_chat_settings(chat_id).subgroup_filter == "2"
        elif cb_data == "sub:top:1":
            assert storage.get_subgroup_topic(chat_id, "1") == 201
        elif cb_data == "sub:sset:0:all":
            assert storage.get_subject_subgroup(chat_id, "Алгоритмы и структуры данных") == "all"
        elif cb_data == "sub:sset:0:default":
            assert storage.get_subject_subgroup(chat_id, "Алгоритмы и структуры данных") is None
        elif cb_data == "sub:top_clr:1":
            assert storage.get_subgroup_topic(chat_id, "1") is None

    # /subgroup topic command error cases & valid bind/clear.
    ctx.args = ["topic", "1"]
    upd_no_tid = _make_update(chat_id, "/subgroup topic 1", chat_type=ChatType.SUPERGROUP, message_thread_id=None)
    asyncio.run(handlers.cmd_subgroup(upd_no_tid, ctx))
    assert storage.get_subgroup_topic(chat_id, "1") is None

    upd_tid = _make_update(chat_id, "/subgroup topic 1", chat_type=ChatType.SUPERGROUP, message_thread_id=555)
    asyncio.run(handlers.cmd_subgroup(upd_tid, ctx))
    assert storage.get_subgroup_topic(chat_id, "1") == 555

    ctx.args = ["cleartopic", "1"]
    asyncio.run(handlers.cmd_subgroup(_make_update(chat_id, "/subgroup cleartopic 1", chat_type=ChatType.SUPERGROUP), ctx))
    assert storage.get_subgroup_topic(chat_id, "1") is None

    # BOT_COMMANDS includes subgroup.
    assert any(cmd.command == "subgroup" for cmd in handlers.BOT_COMMANDS)
    storage.close()
