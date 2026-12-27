"""Unit tests for scheduler_service.py and handlers.py."""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from telegram.error import BadRequest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import handlers
import scheduler_service
from academic_calendar import is_even_academic_week, ptb_weekday, week_monday_for
from istu_parser import ParserError
from models import Institute, ParsedLesson, StudyGroup, WeekSchedule
from storage import ScheduleStorage
TZ_IRK = ZoneInfo("Asia/Irkutsk")
# Monday 2026-09-07 is academic week 2 (even); 2026-09-14 is academic week 3 (odd).
MON_EVEN = date(2026, 9, 7)
TUE_EVEN = date(2026, 9, 8)
MON_ODD = date(2026, 9, 14)


def _make_storage(tmp_path: Path) -> ScheduleStorage:
    storage = ScheduleStorage(tmp_path / "test_bot.db")
    storage.init_db()
    return storage


def _make_parsed_lesson(
    card_id: str,
    group_id: str,
    lesson_date: date,
    lesson_time: str,
    subject: str,
    *,
    parity: str | None = None,
    lesson_type: str = "лекция",
    teacher: str = "Иванов И.И.",
    subgroup: str = "",
    room: str = "Б-202",
    built_in_url: str = "",
    is_online: bool = False,
) -> ParsedLesson:
    return ParsedLesson(
        card_id=card_id,
        group_id=group_id,
        lesson_date=lesson_date.isoformat(),
        day_of_week=ptb_weekday(lesson_date),
        time=lesson_time,
        parity=parity or ("even" if is_even_academic_week(lesson_date) else "odd"),
        is_active_on_date=True,
        subject=subject,
        lesson_type=lesson_type,
        teacher=teacher,
        subgroup=subgroup,
        room=room,
        built_in_url=built_in_url,
        is_online=is_online,
    )


def _collect_callbacks(markup) -> list[str]:
    if not markup:
        return []
    result: list[str] = []
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                result.append(btn.callback_data)
    return result


def _assert_callbacks_valid(markup) -> list[str]:
    callbacks = _collect_callbacks(markup)
    for cb in callbacks:
        raw = cb.encode("utf-8")
        assert 1 <= len(raw) <= 64, f"callback_data out of Telegram bounds: {cb!r} ({len(raw)}B)"
    return callbacks


def _make_update(
    chat_id: int = -100123,
    text: str = "",
    *,
    message_thread_id: int | None = None,
    user_id: int = 42,
):
    reply_text = AsyncMock()
    message = SimpleNamespace(
        text=text,
        message_thread_id=message_thread_id,
        reply_text=reply_text,
    )
    chat = SimpleNamespace(id=chat_id, type="supergroup")
    user = SimpleNamespace(id=user_id, first_name="Student")
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=user,
        callback_query=None,
    )


def _make_callback_update(
    data: str,
    chat_id: int = -100123,
    *,
    message_thread_id: int | None = None,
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
    )
    chat = SimpleNamespace(id=chat_id, type="supergroup")
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=SimpleNamespace(id=99, first_name="Member"),
        callback_query=query,
    )


def _make_context(
    storage: ScheduleStorage,
    parser=None,
    args: list[str] | None = None,
    bot=None,
    bot_data: dict | None = None,
):
    data = {"storage": storage, "parser": parser or AsyncMock()}
    if bot_data:
        data.update(bot_data)
    return SimpleNamespace(
        args=args or [],
        application=SimpleNamespace(bot_data=data, bot=bot or AsyncMock()),
        bot=bot or AsyncMock(),
    )


# ─────────────────────── scheduler_service tests ───────────────────────


def test_get_lessons_modes_overrides_links_and_sorting(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1001
    group_id = "grp1"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="ИСТб-23-1",
        notify_mode="online",
        thread_id=77,
    )
    ws = WeekSchedule(
        group_id=group_id,
        week_monday=week_monday_for(MON_EVEN).isoformat(),
        shown_week_parity="even",
        lessons=[
            _make_parsed_lesson(
                "c_offline",
                group_id,
                MON_EVEN,
                "08:15",
                "Физика",
                room="А-101",
                is_online=False,
            ),
            _make_parsed_lesson(
                "c_online",
                group_id,
                MON_EVEN,
                "10:00",
                "Высшая математика",
                room="Онлайн",
                built_in_url="https://site.istu.edu/builtin",
                is_online=True,
            ),
            _make_parsed_lesson(
                "c_forced",
                group_id,
                MON_EVEN,
                "11:45",
                "Базы данных",
                room="В-303",
                is_online=False,
            ),
        ],
    )
    storage.save_synced_week(ws)
    storage.add_manual_lesson(
        chat_id,
        ptb_weekday(MON_EVEN),
        "08:15",
        "even",
        "Английский клуб",
        url="",
        thread_id=99,
    )
    storage.add_manual_lesson(
        chat_id,
        ptb_weekday(MON_EVEN),
        "13:30",
        "all",
        "Семинар",
        url="https://manual.example/room",
        thread_id=None,
    )

    storage.set_subject_link(chat_id, "Высшая математика", "https://custom.example/math")
    storage.set_subject_link(chat_id, "Английский клуб", "https://custom.example/eng")
    storage.set_subject_link(chat_id, "Семинар", "https://custom.example/should-not-win")
    storage.set_subject_override(chat_id, "Базы данных", "always")

    chat = storage.get_chat_settings(chat_id)
    lessons = scheduler_service.get_lessons_for_chat_date(storage, chat, MON_EVEN)

    assert [(lv.time, lv.source, lv.subject) for lv in lessons] == [
        ("08:15", "synced", "Физика"),
        ("08:15", "manual", "Английский клуб"),
        ("10:00", "synced", "Высшая математика"),
        ("11:45", "synced", "Базы данных"),
        ("13:30", "manual", "Семинар"),
    ]
    by_subj = {lv.subject: lv for lv in lessons}
    assert by_subj["Физика"].should_remind is False
    assert by_subj["Физика"].thread_id == 77
    assert by_subj["Английский клуб"].should_remind is True
    assert by_subj["Английский клуб"].effective_url == "https://custom.example/eng"
    assert by_subj["Английский клуб"].thread_id == 99
    assert by_subj["Высшая математика"].should_remind is True
    assert by_subj["Высшая математика"].effective_url == "https://custom.example/math"
    assert by_subj["Базы данных"].should_remind is True
    assert by_subj["Семинар"].effective_url == "https://manual.example/room"
    assert by_subj["Семинар"].thread_id == 77

    # Switching to 'all' mode enables offline lessons; 'ignore' disables even manual.
    storage.update_chat_settings(chat_id, notify_mode="all")
    storage.set_subject_override(chat_id, "Семинар", "ignore")
    storage.set_subject_override(chat_id, "Высшая математика", "ignore")
    chat = storage.get_chat_settings(chat_id)
    by_subj = {
        lv.subject: lv
        for lv in scheduler_service.get_lessons_for_chat_date(storage, chat, MON_EVEN)
    }
    assert by_subj["Физика"].should_remind is True
    assert by_subj["Высшая математика"].should_remind is False
    assert by_subj["Семинар"].should_remind is False
    storage.close()


def test_vacation_week_silence_and_outage_fallback(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1002
    group_id = "grp2"
    storage.update_chat_settings(
        chat_id, group_id=group_id, group_name="ИСТб-23-2", notify_mode="all"
    )
    # Save synced even week (has lessons) and synced empty odd week (vacation).
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson(
                    "ev1", group_id, MON_EVEN, "09:00", "Алгоритмы", parity="all"
                ),
            ],
        )
    )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_ODD.isoformat(),
            shown_week_parity="odd",
            lessons=[],
        )
    )
    storage.add_manual_lesson(chat_id, ptb_weekday(MON_ODD), "15:00", "all", "Кружок")

    chat = storage.get_chat_settings(chat_id)
    # Synced empty week silences synced lessons, keeps manual.
    odd_lessons = scheduler_service.get_lessons_for_chat_date(storage, chat, MON_ODD)
    assert [lv.subject for lv in odd_lessons] == ["Кружок"]

    # Unsynced future week (two weeks ahead of MON_ODD) falls back to latest template.
    future_mon = MON_EVEN + timedelta(days=14)
    assert not storage.is_week_synced(group_id, future_mon.isoformat())[0]
    fallback_lessons = scheduler_service.get_lessons_for_chat_date(storage, chat, future_mon)
    assert [lv.subject for lv in fallback_lessons] == ["Алгоритмы", "Кружок"]
    storage.close()


def test_is_chat_paused_indefinite_active_expired_and_invalid(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -1003
    today = date(2026, 12, 27)

    chat = storage.update_chat_settings(chat_id, paused_until="indefinite")
    assert scheduler_service.is_chat_paused(storage, chat, today) == (True, "бессрочно")

    chat = storage.update_chat_settings(chat_id, paused_until="2026-12-29")
    assert scheduler_service.is_chat_paused(storage, chat, today) == (True, "29.12.2026")

    chat = storage.update_chat_settings(chat_id, paused_until="2026-12-26")
    assert scheduler_service.is_chat_paused(storage, chat, today) == (False, None)
    assert storage.get_chat_settings(chat_id).paused_until is None

    chat = storage.update_chat_settings(chat_id, paused_until="not-a-date")
    assert scheduler_service.is_chat_paused(storage, chat, today) == (False, None)
    assert storage.get_chat_settings(chat_id).paused_until is None
    storage.close()


def test_format_reminder_message_escapes_and_attaches_button() -> None:
    lv = scheduler_service.LessonView(
        occurrence_key="s:1",
        source="synced",
        lesson_id="1",
        lesson_date="2026-09-07",
        day_of_week=1,
        time="08:15",
        parity="even",
        subject="C++ & <Algorithms>",
        lesson_type="лекция",
        teacher="Петров <П.П.>",
        subgroup="1 подгруппа",
        room="Онлайн",
        is_online=True,
        effective_url="https://telemost.yandex.ru/j/123",
        should_remind=True,
        is_skipped=False,
        thread_id=None,
    )
    text_15, markup_15 = scheduler_service.format_reminder_message(lv, 15)
    assert "Через <b>15 мин</b>" in text_15
    assert "C++ &amp; &lt;Algorithms&gt;" in text_15
    assert "Петров &lt;П.П.&gt;" in text_15
    assert markup_15 is not None
    assert markup_15.inline_keyboard[0][0].url == "https://telemost.yandex.ru/j/123"

    text_0, _ = scheduler_service.format_reminder_message(lv, 0)
    assert "прямо сейчас" in text_0

    lv.effective_url = ""
    _, no_markup = scheduler_service.format_reminder_message(lv, 5)
    assert no_markup is None


def test_dispatch_due_reminders_dual_dedup_pause_skip_and_midnight(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_active = -2001
    chat_paused = -2002
    group_id = "grp_rem"

    storage.update_chat_settings(
        chat_active,
        group_id=group_id,
        group_name="ГРП-1",
        notify_mode="all",
        reminder_minutes=[15, 0],
        timezone="Asia/Irkutsk",
    )
    storage.update_chat_settings(
        chat_paused,
        group_id=group_id,
        group_name="ГРП-1",
        notify_mode="all",
        reminder_minutes=[15, 0],
        paused_until="indefinite",
    )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("r1", group_id, MON_EVEN, "10:00", "Сети", is_online=True),
                _make_parsed_lesson("r_skip", group_id, MON_EVEN, "10:00", "Пропуск"),
                _make_parsed_lesson("r_mid", group_id, TUE_EVEN, "00:05", "Полночь"),
            ],
        )
    )
    storage.set_subject_link(chat_active, "Сети", "https://zoom.us/j/999")
    storage.add_skip(chat_active, "s:r_skip", MON_EVEN.isoformat(), "Пропуск")

    ctx = _make_context(storage)
    send_mock = AsyncMock(side_effect=lambda bot, st, cid, *a, **kw: (True, cid))

    class FixedDateTime(datetime):
        current = datetime(2026, 9, 7, 9, 45, 5, tzinfo=TZ_IRK)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    with (
        patch.object(scheduler_service, "datetime", FixedDateTime),
        patch.object(scheduler_service, "send_message_safe", send_mock),
    ):
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
        # Repeat tick at same time must be deduplicated.
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))

        assert send_mock.await_count == 1
        call = send_mock.await_args
        assert call.args[2] == chat_active
        assert "Сети" in call.args[3]
        assert call.kwargs["reply_markup"].inline_keyboard[0][0].url == "https://zoom.us/j/999"

        # Now at 10:00 -> lead_minutes == 0 fires once.
        FixedDateTime.current = datetime(2026, 9, 7, 10, 0, 10, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
        assert send_mock.await_count == 2
        assert "прямо сейчас" in send_mock.await_args.args[3]

        # Midnight-spanning reminder: 23:50 on MON_EVEN reminds for 00:05 on TUE_EVEN.
        FixedDateTime.current = datetime(2026, 9, 7, 23, 50, 5, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
        assert send_mock.await_count == 3
        assert "Полночь" in send_mock.await_args.args[3]

    storage.close()


def test_sync_all_linked_groups_job_isolates_errors(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    storage.update_chat_settings(-3001, group_id="bad_grp", group_name="BAD")
    storage.update_chat_settings(-3002, group_id="ok_grp", group_name="OK")

    async def fake_parse_week(group_id: str, target_date: date | None = None):
        if group_id == "bad_grp":
            raise ParserError("site down")
        monday = week_monday_for(target_date or date(2026, 9, 7))
        return WeekSchedule(
            group_id=group_id,
            week_monday=monday.isoformat(),
            shown_week_parity="even",
            lessons=[_make_parsed_lesson(f"c_{monday}", group_id, monday, "08:15", "Матан")],
        )

    parser = SimpleNamespace(parse_week_schedule=AsyncMock(side_effect=fake_parse_week))
    ctx = _make_context(storage, parser=parser)

    with (
        patch.object(scheduler_service.asyncio, "sleep", AsyncMock()),
        patch.object(storage, "cleanup_old_records", wraps=storage.cleanup_old_records) as cleanup,
    ):
        asyncio.run(scheduler_service.sync_all_linked_groups_job(ctx))
        cleanup.assert_called_once()

    assert storage.is_week_synced("ok_grp", week_monday_for(datetime.now(TZ_IRK).date()).isoformat())[0]
    storage.close()


# ─────────────────────────── handlers tests ────────────────────────────


def test_cmd_add_import_remove_and_callback_del(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -4001
    storage.update_chat_settings(chat_id, reminder_minutes=[15, 0])
    ctx = _make_context(storage)

    # /add capturing thread_id, parity, normalized time, trailing URL, and midnight warning
    upd_add = _make_update(
        chat_id,
        "/add ПН 0:05 ЧЕТ Матан https://zoom.us/j/123",
        message_thread_id=55,
    )
    ctx.args = ["ПН", "0:05", "ЧЕТ", "Матан", "https://zoom.us/j/123"]
    asyncio.run(handlers.cmd_add(upd_add, ctx))
    reply = upd_add.effective_message.reply_text.await_args.args[0]
    assert "00:05" in reply
    assert "топик" in reply.lower() or "Топик" in reply
    assert "23:50" in reply  # midnight shift warning

    lessons = storage.list_manual_lessons(chat_id)
    assert len(lessons) == 1
    assert lessons[0].thread_id == 55
    assert lessons[0].url == "https://zoom.us/j/123"
    assert lessons[0].parity == "even"

    # /import multi-line with valid + invalid lines
    import_text = (
        "/import@MyBot\n"
        "СР 8:15 Физика https://telemost.yandex.ru/j/abc\n"
        "ПТ 10.00 НЕЧЁТ Химия\n"
        "ОШИБКА строка\n"
        "ПН 99:99 Кривое время\n"
    )
    upd_imp = _make_update(chat_id, import_text, message_thread_id=88)
    ctx.args = []
    asyncio.run(handlers.cmd_import(upd_imp, ctx))
    imp_reply = upd_imp.effective_message.reply_text.await_args.args[0]
    assert "Импортировано пар: <b>2</b>" in imp_reply
    assert "Пропущено строк с ошибками: <b>2</b>" in imp_reply
    all_manual = storage.list_manual_lessons(chat_id)
    assert len(all_manual) == 3

    # /remove without args shows inline del:<id> buttons
    upd_rm = _make_update(chat_id, "/remove")
    ctx.args = []
    asyncio.run(handlers.cmd_remove(upd_rm, ctx))
    markup = upd_rm.effective_message.reply_text.await_args.kwargs["reply_markup"]
    cbs = _assert_callbacks_valid(markup)
    assert cbs[0].startswith("del:")

    # Clicking del:<id> removes the first lesson
    cb_upd = _make_callback_update(cbs[0], chat_id)
    asyncio.run(handlers.handle_callback(cb_upd, ctx))
    assert len(storage.list_manual_lessons(chat_id)) == 2

    # /remove 1 removes sorted #1
    upd_rm1 = _make_update(chat_id, "/remove 1")
    ctx.args = ["1"]
    asyncio.run(handlers.cmd_remove(upd_rm1, ctx))
    assert len(storage.list_manual_lessons(chat_id)) == 1
    storage.close()


def test_cmd_today_next_schedule_and_skip(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -4002
    group_id = "grp_view"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="ИСТб-24-1",
        notify_mode="online",
        timezone="Asia/Irkutsk",
        paused_until="2026-09-10",
    )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[
                _make_parsed_lesson("v1", group_id, MON_EVEN, "09:00", "Очная", is_online=False),
                _make_parsed_lesson(
                    "v2",
                    group_id,
                    MON_EVEN,
                    "11:00",
                    "Онлайн пара",
                    built_in_url="https://telemost.yandex.ru/j/111",
                    is_online=True,
                ),
            ],
        )
    )
    storage.add_manual_lesson(chat_id, ptb_weekday(MON_EVEN), "14:00", "even", "Ручная")

    ctx = _make_context(storage)

    class FixedDT(datetime):
        current = datetime(2026, 9, 7, 8, 30, 0, tzinfo=TZ_IRK)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    with (
        patch.object(handlers, "datetime", FixedDT),
        patch.object(scheduler_service, "datetime", FixedDT),
    ):
        # /today
        upd_today = _make_update(chat_id, "/today")
        asyncio.run(handlers.cmd_today(upd_today, ctx))
        txt_today = upd_today.effective_message.reply_text.await_args.args[0]
        assert "Онлайн пара" in txt_today
        assert "на паузе" in txt_today
        today_markup = upd_today.effective_message.reply_text.await_args.kwargs["reply_markup"]
        assert today_markup.inline_keyboard[0][0].url == "https://telemost.yandex.ru/j/111"

        # /next prefers reminded lesson (11:00) over offline (09:00)
        upd_next = _make_update(chat_id, "/next")
        asyncio.run(handlers.cmd_next(upd_next, ctx))
        txt_next = upd_next.effective_message.reply_text.await_args.args[0]
        assert "Онлайн пара" in txt_next
        assert "через 2 ч 30 мин" in txt_next

        # /schedule includes rm:open button when manual lessons exist
        upd_sch = _make_update(chat_id, "/schedule")
        asyncio.run(handlers.cmd_schedule(upd_sch, ctx))
        sch_markup = upd_sch.effective_message.reply_text.await_args.kwargs["reply_markup"]
        assert "rm:open" in _assert_callbacks_valid(sch_markup)

        # /skip 2 skips Онлайн пара
        upd_skip2 = _make_update(chat_id, "/skip 2")
        ctx.args = ["2"]
        asyncio.run(handlers.cmd_skip(upd_skip2, ctx))
        assert storage.is_skipped(chat_id, "s:v2", MON_EVEN.isoformat())

        # /skip menu lists Ручная for skip:add and Онлайн пара for skip:del
        upd_skip = _make_update(chat_id, "/skip")
        ctx.args = []
        asyncio.run(handlers.cmd_skip(upd_skip, ctx))
        skip_markup = upd_skip.effective_message.reply_text.await_args.kwargs["reply_markup"]
        cbs = _assert_callbacks_valid(skip_markup)
        assert any(cb.startswith("skip:add:") for cb in cbs)
        assert any(cb.startswith("skip:del:") for cb in cbs)

        # Undo skip via callback
        del_cb = next(cb for cb in cbs if cb.startswith("skip:del:"))
        asyncio.run(handlers.handle_callback(_make_callback_update(del_cb, chat_id), ctx))
        assert not storage.is_skipped(chat_id, "s:v2", MON_EVEN.isoformat())

        # /schedule rm:open callback opens manual deletion menu
        cb_rm = _make_callback_update("rm:open", chat_id)
        asyncio.run(handlers.handle_callback(cb_rm, ctx))
        rm_cbs = _assert_callbacks_valid(cb_rm.callback_query.message.reply_text.await_args.kwargs["reply_markup"])
        assert any(cb.startswith("del:") for cb in rm_cbs)

        # After 14:30 on Mon even, /next predicts next even week via template fallback (21.09.2026).
        FixedDT.current = datetime(2026, 9, 7, 14, 30, 0, tzinfo=TZ_IRK)
        upd_next_fb = _make_update(chat_id, "/next")
        asyncio.run(handlers.cmd_next(upd_next_fb, ctx))
        txt_fb = upd_next_fb.effective_message.reply_text.await_args.args[0]
        assert "21.09.2026" in txt_fb
        assert "Онлайн пара" in txt_fb

        # Fresh chat with no lessons -> /next reports none found.
        upd_next_empty = _make_update(-9999, "/next")
        asyncio.run(handlers.cmd_next(upd_next_empty, ctx))
        assert "не найдено" in upd_next_empty.effective_message.reply_text.await_args.args[0]

        # Chat with only an offline lesson in online mode -> /next clearly notes non-reminded lesson.
        storage.add_manual_lesson(-9998, ptb_weekday(MON_EVEN), "16:00", "all", "Очная заглушка")
        storage.set_subject_override(-9998, "Очная заглушка", "ignore")
        upd_next_non = _make_update(-9998, "/next")
        asyncio.run(handlers.cmd_next(upd_next_non, ctx))
        assert "Ближайших пар с напоминанием нет" in upd_next_non.effective_message.reply_text.await_args.args[0]

    # Long /schedule splits safely into multiple <= 4000-char chunks.
    long_chat = -9997
    for i in range(45):
        storage.add_manual_lesson(long_chat, (i % 7), f"{8 + (i % 10):02d}:00", "all", f"Очень длинное название учебного предмета номер {i} " * 2)
    upd_long = _make_update(long_chat, "/schedule")
    asyncio.run(handlers.cmd_schedule(upd_long, ctx))
    assert upd_long.effective_message.reply_text.await_count >= 2
    for call in upd_long.effective_message.reply_text.await_args_list:
        assert len(call.args[0]) <= 4000

    storage.close()


def test_cmd_pause_resume_links_and_override(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -4003
    storage.add_manual_lesson(chat_id, 1, "08:15", "all", "Матан")
    ctx = _make_context(storage)

    # /pause 7д
    upd_p = _make_update(chat_id, "/pause 7д")
    ctx.args = ["7д"]
    asyncio.run(handlers.cmd_pause(upd_p, ctx))
    assert storage.get_chat_settings(chat_id).paused_until is not None

    # /pause menu & p:indef & p:off
    upd_pm = _make_update(chat_id, "/pause")
    ctx.args = []
    asyncio.run(handlers.cmd_pause(upd_pm, ctx))
    p_cbs = _assert_callbacks_valid(upd_pm.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert {"p:indef", "p:7", "p:14", "p:off"}.issubset(set(p_cbs))

    asyncio.run(handlers.handle_callback(_make_callback_update("p:indef", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).paused_until == "indefinite"

    asyncio.run(handlers.handle_callback(_make_callback_update("p:off", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).paused_until is None

    # /pause with DD.MM.YYYY and /resume
    future_date = date.today() + timedelta(days=10)
    upd_pd = _make_update(chat_id, f"/pause {future_date.strftime('%d.%m.%Y')}")
    ctx.args = [future_date.strftime("%d.%m.%Y")]
    asyncio.run(handlers.cmd_pause(upd_pd, ctx))
    assert storage.get_chat_settings(chat_id).paused_until == future_date.isoformat()

    asyncio.run(handlers.cmd_resume(_make_update(chat_id, "/resume"), ctx))
    assert storage.get_chat_settings(chat_id).paused_until is None

    # /link, /links, lnk:del, /unlink
    upd_lnk = _make_update(chat_id, "/link Матан https://telemost.yandex.ru/j/math")
    ctx.args = ["Матан", "https://telemost.yandex.ru/j/math"]
    asyncio.run(handlers.cmd_link(upd_lnk, ctx))
    assert storage.get_link_for_subject(chat_id, "Матан") == "https://telemost.yandex.ru/j/math"

    upd_lnks = _make_update(chat_id, "/links")
    ctx.args = []
    asyncio.run(handlers.cmd_links(upd_lnks, ctx))
    lnk_cbs = _assert_callbacks_valid(upd_lnks.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert lnk_cbs == ["lnk:del:0"]
    asyncio.run(handlers.handle_callback(_make_callback_update("lnk:del:0", chat_id), ctx))
    assert storage.get_subject_links(chat_id) == []

    # Re-add and remove with /unlink
    storage.set_subject_link(chat_id, "Матан", "https://example.com/m")
    upd_ul = _make_update(chat_id, "/unlink Матан")
    ctx.args = ["Матан"]
    asyncio.run(handlers.cmd_unlink(upd_ul, ctx))
    assert storage.get_subject_links(chat_id) == []

    # /override command and callbacks
    upd_ov = _make_update(chat_id, "/override")
    ctx.args = []
    asyncio.run(handlers.cmd_override(upd_ov, ctx))
    ov_cbs = _assert_callbacks_valid(upd_ov.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert "ovr:0" in ov_cbs

    cb_subj = _make_callback_update("ovr:0", chat_id)
    asyncio.run(handlers.handle_callback(cb_subj, ctx))
    subj_cbs = _assert_callbacks_valid(cb_subj.callback_query.edit_message_text.await_args.kwargs["reply_markup"])
    assert "ovr:set:0:ignore" in subj_cbs

    asyncio.run(handlers.handle_callback(_make_callback_update("ovr:set:0:ignore", chat_id), ctx))
    assert storage.get_subject_override(chat_id, "Матан") == "ignore"
    storage.close()


def test_cmd_settings_subcommands_and_callbacks(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -4004
    ctx = _make_context(storage)

    # Dashboard
    upd = _make_update(chat_id, "/settings")
    asyncio.run(handlers.cmd_settings(upd, ctx))
    cbs = _assert_callbacks_valid(upd.effective_message.reply_text.await_args.kwargs["reply_markup"])
    assert "set:mode" in cbs
    assert "set:tzmenu" in cbs
    assert "set:lead:15,0" in cbs

    # Callback toggles
    asyncio.run(handlers.handle_callback(_make_callback_update("set:mode", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).notify_mode == "all"

    asyncio.run(handlers.handle_callback(_make_callback_update("set:lead:15,0", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).reminder_minutes == [15, 0]

    cb_tzm = _make_callback_update("set:tzmenu", chat_id)
    asyncio.run(handlers.handle_callback(cb_tzm, ctx))
    tz_cbs = _assert_callbacks_valid(cb_tzm.callback_query.edit_message_text.await_args.kwargs["reply_markup"])
    assert "set:tz:1" in tz_cbs

    asyncio.run(handlers.handle_callback(_make_callback_update("set:tz:1", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).timezone == "Europe/Moscow"

    asyncio.run(
        handlers.handle_callback(
            _make_callback_update("set:thread", chat_id, message_thread_id=321), ctx
        )
    )
    assert storage.get_chat_settings(chat_id).thread_id == 321

    asyncio.run(handlers.handle_callback(_make_callback_update("set:thread_clr", chat_id), ctx))
    assert storage.get_chat_settings(chat_id).thread_id is None

    # Text subcommands + validation
    upd_bad_tz = _make_update(chat_id, "/settings tz Mars/Phobos")
    ctx.args = ["tz", "Mars/Phobos"]
    asyncio.run(handlers.cmd_settings(upd_bad_tz, ctx))
    assert storage.get_chat_settings(chat_id).timezone == "Europe/Moscow"

    upd_lead = _make_update(chat_id, "/settings lead 5,30")
    ctx.args = ["lead", "5,30"]
    asyncio.run(handlers.cmd_settings(upd_lead, ctx))
    assert storage.get_chat_settings(chat_id).reminder_minutes == [30, 5]

    # BadRequest "message is not modified" must not raise
    cb_same = _make_callback_update("set:back", chat_id)
    cb_same.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    asyncio.run(handlers.handle_callback(cb_same, ctx))
    storage.close()


def test_cmd_setgroup_search_wizard_pagination_sync_and_ungroup(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -4005

    many_groups = [
        StudyGroup(id=str(100 + i), name=f"ИСТб-23-{i}", course=2, institute_id="inst1", url="")
        for i in range(35)
    ]
    exact_group = StudyGroup(id="999", name="АСУб-23-1", course=2, institute_id="inst1", url="")

    async def fake_search(q: str):
        if q.lower() == "асуб-23-1":
            return [exact_group]
        if q.lower() == "асу":
            return [exact_group, StudyGroup(id="998", name="АСУб-23-2", course=2, institute_id="inst1", url="")]
        return []

    async def fake_week(group_id: str, target_date: date | None = None):
        monday = week_monday_for(target_date or date.today())
        return WeekSchedule(
            group_id=group_id,
            week_monday=monday.isoformat(),
            shown_week_parity="even",
            lessons=[_make_parsed_lesson(f"w_{monday}", group_id, monday, "08:15", "Прога")],
        )

    parser = SimpleNamespace(
        search_groups=AsyncMock(side_effect=fake_search),
        parse_institutes=AsyncMock(return_value=[Institute(id="inst1", name="ИИТиАД", url="")]),
        parse_groups=AsyncMock(return_value=many_groups),
        parse_week_schedule=AsyncMock(side_effect=fake_week),
    )
    ctx = _make_context(storage, parser=parser)

    with patch.object(scheduler_service.asyncio, "sleep", AsyncMock()):
        # Exact match binds & syncs immediately
        upd_exact = _make_update(chat_id, "/setgroup АСУб-23-1")
        ctx.args = ["АСУб-23-1"]
        asyncio.run(handlers.cmd_setgroup(upd_exact, ctx))
        chat = storage.get_chat_settings(chat_id)
        assert chat.group_id == "999"
        assert chat.group_name == "АСУб-23-1"
        assert "Только онлайн" in upd_exact.effective_message.reply_text.await_args.args[0]

        # /sync works once, then hits 60s cooldown
        upd_sync1 = _make_update(chat_id, "/sync")
        ctx.args = []
        asyncio.run(handlers.cmd_sync(upd_sync1, ctx))
        assert "синхронизировано" in upd_sync1.effective_message.reply_text.await_args.args[0]

        upd_sync2 = _make_update(chat_id, "/sync")
        asyncio.run(handlers.cmd_sync(upd_sync2, ctx))
        assert "раз в минуту" in upd_sync2.effective_message.reply_text.await_args.args[0]

        # Multiple matches -> inline sg:<id>
        upd_multi = _make_update(chat_id, "/setgroup асу")
        ctx.args = ["асу"]
        asyncio.run(handlers.cmd_setgroup(upd_multi, ctx))
        sg_cbs = _assert_callbacks_valid(upd_multi.effective_message.reply_text.await_args.kwargs["reply_markup"])
        assert "sg:998" in sg_cbs

        # Zero matches
        upd_zero = _make_update(chat_id, "/setgroup несуществующая")
        ctx.args = ["несуществующая"]
        asyncio.run(handlers.cmd_setgroup(upd_zero, ctx))
        assert "не найдена" in upd_zero.effective_message.reply_text.await_args.args[0]

        # 3-step wizard with pagination (>30 groups)
        upd_wiz = _make_update(chat_id, "/setgroup")
        ctx.args = []
        asyncio.run(handlers.cmd_setgroup(upd_wiz, ctx))
        wiz1_cbs = _assert_callbacks_valid(upd_wiz.effective_message.reply_text.await_args.kwargs["reply_markup"])
        assert "wiz:i:inst1" in wiz1_cbs

        cb_i = _make_callback_update("wiz:i:inst1", chat_id)
        asyncio.run(handlers.handle_callback(cb_i, ctx))
        wiz2_cbs = _assert_callbacks_valid(cb_i.callback_query.edit_message_text.await_args.kwargs["reply_markup"])
        assert "wiz:c:inst1:2" in wiz2_cbs

        cb_c = _make_callback_update("wiz:c:inst1:2", chat_id)
        asyncio.run(handlers.handle_callback(cb_c, ctx))
        wiz3_cbs = _assert_callbacks_valid(cb_c.callback_query.edit_message_text.await_args.kwargs["reply_markup"])
        assert "wiz:p:inst1:2:1" in wiz3_cbs
        assert any(cb.startswith("wiz:g:") for cb in wiz3_cbs)

        # Page 2 & bind
        cb_p = _make_callback_update("wiz:p:inst1:2:1", chat_id)
        asyncio.run(handlers.handle_callback(cb_p, ctx))
        wiz3p_cbs = _assert_callbacks_valid(cb_p.callback_query.edit_message_text.await_args.kwargs["reply_markup"])
        pick_cb = next(cb for cb in wiz3p_cbs if cb.startswith("wiz:g:"))
        asyncio.run(handlers.handle_callback(_make_callback_update(pick_cb, chat_id), ctx))
        assert storage.get_chat_settings(chat_id).group_id == pick_cb[6:]

    # /ungroup preserves manual lessons and links
    storage.add_manual_lesson(chat_id, 1, "08:15", "all", "Свой кружок")
    storage.set_subject_link(chat_id, "Свой кружок", "https://example.com/club")
    asyncio.run(handlers.cmd_ungroup(_make_update(chat_id, "/ungroup"), ctx))
    assert storage.get_chat_settings(chat_id).group_id is None
    assert len(storage.list_manual_lessons(chat_id)) == 1
    assert storage.get_link_for_subject(chat_id, "Свой кружок") == "https://example.com/club"
    storage.close()


def test_post_init_register_handlers_and_no_admin_checks() -> None:
    app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=AsyncMock()), add_handler=lambda h: added.append(h))
    added: list = []
    asyncio.run(handlers.post_init(app))
    app.bot.set_my_commands.assert_awaited_once_with(handlers.BOT_COMMANDS)

    handlers.register_handlers(app)
    assert len(added) >= 18

    # Ensure no admin-only permission checks exist anywhere in handlers or scheduler_service.
    for path in (*sorted((REPO_ROOT / "handlers").glob("*.py")), REPO_ROOT / "scheduler_service.py"):
        src = path.read_text(encoding="utf-8")
        for forbidden in ("get_chat_member", "get_chat_administrators", "ADMINISTRATOR", "is_admin"):
            assert forbidden not in src, f"Unexpected admin check {forbidden!r} in {path.relative_to(REPO_ROOT)}"

    # Sanity: BOT_COMMANDS use valid Telegram lowercase names without leading slash.
    for cmd in handlers.BOT_COMMANDS:
        assert not cmd.command.startswith("/")
        assert cmd.command == cmd.command.lower()
        assert len(cmd.description) > 0


# ──────────────────── Stage 1 regression TDD tests ────────────────────


def test_sync_preserves_cache_on_maintenance_and_broken_cards_and_saves_vacation(
    tmp_path: Path,
) -> None:
    import httpx
    from istu_parser import IstuScheduleParser

    fixtures_dir = REPO_ROOT / "tests" / "fixtures"
    populated_html = (fixtures_dir / "istu_week_populated.html").read_text(encoding="utf-8")
    vacation_html = (fixtures_dir / "istu_week_vacation.html").read_text(encoding="utf-8")
    invalid_html = (fixtures_dir / "istu_invalid_group.html").read_text(encoding="utf-8")
    maintenance_html = (fixtures_dir / "istu_maintenance_200.html").read_text(encoding="utf-8")
    broken_cards_html = populated_html.replace("schcls-item-name", "schcls-renamed-name")

    storage = _make_storage(tmp_path)
    storage.update_chat_settings(-5001, group_id="478021", group_name="АСУб-26-1")

    # Seed valid week 2026-11-16 (17 active lessons).
    ws_seed = IstuScheduleParser.parse_week_schedule_html(
        populated_html, group_id="478021", fallback_monday=date(2026, 11, 16)
    )
    storage.save_synced_week(ws_seed)
    assert storage.is_week_synced("478021", "2026-11-16")[:2] == (True, 17)

    async def run_scenario() -> None:
        for bad_body in (maintenance_html, broken_cards_html, invalid_html):
            transport = httpx.MockTransport(
                lambda req, body=bad_body: httpx.Response(200, text=body)
            )
            async with IstuScheduleParser(transport=transport) as parser:
                with (
                    patch.object(scheduler_service.asyncio, "sleep", AsyncMock()),
                    pytest.raises(ParserError),
                ):
                    await scheduler_service.sync_group_schedule(
                        parser, storage, "478021", date(2026, 11, 16)
                    )
            assert storage.is_week_synced("478021", "2026-11-16")[:2] == (True, 17)
            assert len(storage.get_synced_lessons_for_week("478021", "2026-11-16")) == 17

        # sync_all_linked_groups_job isolates ParserError and leaves cache untouched.
        transport_maint = httpx.MockTransport(
            lambda req: httpx.Response(200, text=maintenance_html)
        )
        async with IstuScheduleParser(transport=transport_maint) as parser:
            ctx = _make_context(storage, parser=parser)

            class FixedDT(datetime):
                @classmethod
                def now(cls, tz=None):
                    dt = datetime(2026, 11, 16, 12, 0, 0, tzinfo=TZ_IRK)
                    return dt.astimezone(tz) if tz else dt.replace(tzinfo=None)

            with (
                patch.object(scheduler_service, "datetime", FixedDT),
                patch.object(scheduler_service.asyncio, "sleep", AsyncMock()),
            ):
                await scheduler_service.sync_all_linked_groups_job(ctx)

        assert storage.is_week_synced("478021", "2026-11-16")[:2] == (True, 17)
        assert len(storage.get_synced_lessons_for_week("478021", "2026-11-16")) == 17

        # Real vacation week IS saved as empty (0 lessons).
        transport_vac = httpx.MockTransport(
            lambda req: httpx.Response(200, text=vacation_html)
        )
        async with IstuScheduleParser(transport=transport_vac) as parser:
            with patch.object(scheduler_service.asyncio, "sleep", AsyncMock()):
                cur_c, next_c = await scheduler_service.sync_group_schedule(
                    parser, storage, "478021", date(2027, 1, 4)
                )
        assert (cur_c, next_c) == (0, 0)
        assert storage.is_week_synced("478021", "2027-01-04")[:2] == (True, 0)
        assert storage.get_synced_lessons_for_week("478021", "2027-01-04") == []

    asyncio.run(run_scenario())
    storage.close()


def test_dispatch_due_reminders_retries_transient_errors_and_not_permanent(
    tmp_path: Path,
) -> None:
    from telegram.error import ChatMigrated, Forbidden, NetworkError, RetryAfter, TimedOut

    storage = _make_storage(tmp_path)
    chat_transient = -6001
    chat_permanent = -6002
    chat_badreq = -6003
    chat_exc = -6004
    chat_mig = -6005
    chat_mig_new = -1006005
    group_id = "grp_retry"

    for cid in (chat_transient, chat_permanent, chat_badreq, chat_exc, chat_mig):
        storage.update_chat_settings(
            cid,
            group_id=group_id,
            group_name="RETRY-1",
            notify_mode="all",
            reminder_minutes=[15],
            timezone="Asia/Irkutsk",
        )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[_make_parsed_lesson("r1", group_id, MON_EVEN, "10:00", "Сети")],
        )
    )

    class FixedDT(datetime):
        current = datetime(2026, 9, 7, 9, 45, 5, tzinfo=TZ_IRK)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    attempts: dict[int, int] = {}

    async def fake_send_message(**kwargs):
        cid = kwargs["chat_id"]
        attempts[cid] = attempts.get(cid, 0) + 1
        n = attempts[cid]
        if cid == chat_transient:
            if n == 1:
                raise TimedOut("timeout")
            if n == 2:
                raise NetworkError("connection dropped")
            if n == 3:
                raise RetryAfter(1)
            if n == 4:
                raise RetryAfter(1)
            return None
        if cid == chat_permanent:
            raise Forbidden("blocked")
        if cid == chat_badreq:
            raise BadRequest("Can't parse entities")
        if cid == chat_mig:
            raise ChatMigrated(chat_mig_new)
        if cid == chat_mig_new:
            if n == 1:
                raise NetworkError("dropped after migrate")
            return None
        return None

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send_message))
    ctx = _make_context(storage, bot=bot)

    with (
        patch.object(scheduler_service, "datetime", FixedDT),
        patch("academic_calendar.asyncio.sleep", AsyncMock()),
    ):
        # Tick 1:
        # - chat_transient: TimedOut -> unmarked
        # - chat_permanent: Forbidden -> stays marked & deactivated
        # - chat_badreq: BadRequest (subclass of NetworkError) -> stays marked
        # - chat_mig: migrates to chat_mig_new, then NetworkError -> unmarked under chat_mig_new
        # - chat_exc: succeeds via real bot on tick 1
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))

        assert attempts[chat_transient] == 1
        assert attempts[chat_permanent] == 1
        assert attempts[chat_badreq] == 1
        assert attempts[chat_mig] == 1
        assert attempts[chat_mig_new] == 1
        assert storage.get_chat_settings(chat_permanent).is_active is False

        # Tick 2 (still inside 120s window):
        # - chat_transient: NetworkError -> unmarked
        # - chat_badreq: NOT retried!
        # - chat_mig_new: retried and SUCCEEDS!
        FixedDT.current = datetime(2026, 9, 7, 9, 45, 35, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))

        assert attempts[chat_transient] == 2
        assert attempts[chat_badreq] == 1
        assert attempts[chat_mig_new] == 2

        # Tick 3 (still inside 120s window):
        # - chat_transient: repeated RetryAfter (calls 3 & 4) -> unmarked
        # - chat_mig_new: already succeeded -> deduplicated (still 2)
        FixedDT.current = datetime(2026, 9, 7, 9, 46, 5, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))

        assert attempts[chat_transient] == 4
        assert attempts[chat_mig_new] == 2

        # Tick 4 (still inside 120s window):
        # - chat_transient: call 5 SUCCEEDS!
        FixedDT.current = datetime(2026, 9, 7, 9, 46, 35, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))

        assert attempts[chat_transient] == 5

        # Tick 5: deduplicated after success.
        FixedDT.current = datetime(2026, 9, 7, 9, 46, 55, tzinfo=TZ_IRK)
        asyncio.run(scheduler_service.dispatch_due_reminders_job(ctx))
        assert attempts[chat_transient] == 5

    # Unexpected exceptions raised directly by send_message_safe + concurrent dedup.
    chat_direct = -6006
    direct_storage = _make_storage(tmp_path / "direct")
    direct_storage.update_chat_settings(
        chat_direct,
        group_id=group_id,
        group_name="RETRY-1",
        notify_mode="all",
        reminder_minutes=[15],
        timezone="Asia/Irkutsk",
    )
    direct_storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[_make_parsed_lesson("d1", group_id, MON_EVEN, "10:00", "Сети")],
        )
    )
    direct_ctx = _make_context(direct_storage)
    direct_mock = AsyncMock(
        side_effect=[
            TimedOut("t"),
            NetworkError("n"),
            RetryAfter(1),
            TimeoutError("to"),
            OSError("os"),
            BadRequest("bad"),
        ]
    )
    with (
        patch.object(scheduler_service, "datetime", FixedDT),
        patch.object(scheduler_service, "send_message_safe", direct_mock),
    ):
        for _ in range(7):
            asyncio.run(scheduler_service.dispatch_due_reminders_job(direct_ctx))
        # First 5 are transient -> unmarked; 6th is BadRequest -> stays marked; 7th skipped!
        assert direct_mock.await_count == 6

    # Concurrent duplicate protection while send_message_safe is awaiting.
    conc_storage = _make_storage(tmp_path / "conc")
    conc_chat = -6007
    conc_storage.update_chat_settings(
        conc_chat,
        group_id=group_id,
        group_name="RETRY-1",
        notify_mode="all",
        reminder_minutes=[15],
        timezone="Asia/Irkutsk",
    )
    conc_storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=MON_EVEN.isoformat(),
            shown_week_parity="even",
            lessons=[_make_parsed_lesson("c1", group_id, MON_EVEN, "10:00", "Сети")],
        )
    )
    conc_ctx = _make_context(conc_storage)

    async def test_concurrent() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_send(bot, st, cid, *a, **kw):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return True, cid, False

        with (
            patch.object(scheduler_service, "datetime", FixedDT),
            patch.object(scheduler_service, "send_message_safe", slow_send),
        ):
            t1 = asyncio.create_task(scheduler_service.dispatch_due_reminders_job(conc_ctx))
            await started.wait()
            await scheduler_service.dispatch_due_reminders_job(conc_ctx)
            release.set()
            await t1
        assert calls == 1

    asyncio.run(test_concurrent())

    storage.close()
    direct_storage.close()
    conc_storage.close()

