"""Unit tests for Stage 3 group/private access control (handlers/permissions.py)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import Forbidden, TelegramError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import handlers
import scheduler_service
from academic_calendar import is_even_academic_week, ptb_weekday, week_monday_for
from models import Institute, ParsedLesson, StudyGroup, WeekSchedule
from storage import ScheduleStorage

TZ_IRK = ZoneInfo("Asia/Irkutsk")
MON_EVEN = date(2026, 9, 7)

ANON_BOT_ID = 1087968824
ANON_BOT_USERNAME = "GroupAnonymousBot"

DENY_CMD_TEXT = "⛔ Эта команда в групповом чате доступна только администраторам."
DENY_CB_TEXT = "⛔ Менять расписание и настройки в группе могут только администраторы."

RESTRICTED_COMMANDS = [
    ("add", handlers.cmd_add, "", []),
    ("add", handlers.cmd_add, "ПН 08:15 ЧЕТ Новая пара", ["ПН", "08:15", "ЧЕТ", "Новая", "пара"]),
    ("import", handlers.cmd_import, "", []),
    ("import", handlers.cmd_import, "/import\nВТ 10:00 Новая пара", []),
    ("remove", handlers.cmd_remove, "", []),
    ("remove", handlers.cmd_remove, "1", ["1"]),
    ("setgroup", handlers.cmd_setgroup, "", []),
    ("setgroup", handlers.cmd_setgroup, "АСУб-23-1", ["АСУб-23-1"]),
    ("sync", handlers.cmd_sync, "", []),
    ("sync", handlers.cmd_sync, "now", ["now"]),
    ("ungroup", handlers.cmd_ungroup, "", []),
    ("ungroup", handlers.cmd_ungroup, "extra", ["extra"]),
    ("link", handlers.cmd_link, "", []),
    ("link", handlers.cmd_link, "Матан https://zoom.us/j/999", ["Матан", "https://zoom.us/j/999"]),
    ("unlink", handlers.cmd_unlink, "", []),
    ("unlink", handlers.cmd_unlink, "Матан", ["Матан"]),
    ("override", handlers.cmd_override, "", []),
    ("override", handlers.cmd_override, "Матан always", ["Матан", "always"]),
    ("skip", handlers.cmd_skip, "", []),
    ("skip", handlers.cmd_skip, "1", ["1"]),
    ("pause", handlers.cmd_pause, "", []),
    ("pause", handlers.cmd_pause, "7д", ["7д"]),
    ("resume", handlers.cmd_resume, "", []),
    ("resume", handlers.cmd_resume, "now", ["now"]),
    ("settings", handlers.cmd_settings, "", []),
    ("settings", handlers.cmd_settings, "mode all", ["mode", "all"]),
]

RESTRICTED_CALLBACKS = [
    "rm:open",
    "del:abc",
    "wiz:back",
    "wiz:i:1",
    "wiz:c:1:1",
    "wiz:p:1:1:0",
    "wiz:g:1",
    "sg:1",
    "set:mode",
    "set:lead:15",
    "set:tzmenu",
    "set:tz:1",
    "set:thread",
    "set:thread_clr",
    "set:ovr",
    "set:pause",
    "set:back",
    "ovr:0",
    "ovr:set:0:ignore",
    "skip:add:0",
    "skip:del:0",
    "p:indef",
    "p:7",
    "p:14",
    "p:off",
    "lnk:del:0",
]

NON_ADMIN_STATUSES = [
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.RESTRICTED,
    ChatMemberStatus.LEFT,
]

ADMIN_STATUSES = [
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
]

GROUP_TYPES = [ChatType.GROUP, ChatType.SUPERGROUP]


def _make_storage(tmp_path: Path) -> ScheduleStorage:
    storage = ScheduleStorage(tmp_path / "perm_test.db")
    storage.init_db()
    return storage


def _seed_chat_state(storage: ScheduleStorage, chat_id: int, *, deactivate: bool = False) -> str:
    """Populate group, synced lesson, manual lesson, link, override, skip, pause, and thread."""
    group_id = "grp_orig"
    storage.update_chat_settings(
        chat_id,
        group_id=group_id,
        group_name="ИСТб-23-1",
        notify_mode="online",
        reminder_minutes=[30],
        timezone="Asia/Irkutsk",
        thread_id=77,
        paused_until=(MON_EVEN + timedelta(days=5)).isoformat(),
    )
    lesson = ParsedLesson(
        card_id="c1",
        group_id=group_id,
        lesson_date=MON_EVEN.isoformat(),
        day_of_week=ptb_weekday(MON_EVEN),
        time="10:00",
        parity="even" if is_even_academic_week(MON_EVEN) else "odd",
        is_active_on_date=True,
        subject="Физика",
        lesson_type="лекция",
        teacher="Петров П.П.",
        subgroup="",
        room="Онлайн",
        built_in_url="https://telemost.yandex.ru/j/111",
        is_online=True,
    )
    storage.save_synced_week(
        WeekSchedule(
            group_id=group_id,
            week_monday=week_monday_for(MON_EVEN).isoformat(),
            shown_week_parity="even",
            lessons=[lesson],
        )
    )
    ml = storage.add_manual_lesson(chat_id, ptb_weekday(MON_EVEN), "08:15", "all", "Матан")
    storage.set_subject_link(chat_id, "Матан", "https://example.com/math")
    storage.set_subject_override(chat_id, "Физика", "ignore")
    storage.add_skip(chat_id, "s:c1", MON_EVEN.isoformat(), "10:00 — Физика")
    if deactivate:
        storage.deactivate_chat(chat_id)
    return ml.id


def _snapshot_db(storage: ScheduleStorage, chat_id: int) -> tuple:
    chat = storage.get_chat_settings(chat_id)
    return (
        chat,
        storage.list_manual_lessons(chat_id),
        storage.get_subject_links(chat_id),
        storage.get_subject_overrides(chat_id),
        storage.list_skips(chat_id, from_date="2000-01-01"),
    )


def _make_parser():
    exact_group = StudyGroup(id="1", name="АСУб-23-1", course=1, institute_id="1", url="")

    async def fake_week(group_id: str, target_date: date | None = None):
        monday = week_monday_for(target_date or MON_EVEN)
        return WeekSchedule(
            group_id=group_id,
            week_monday=monday.isoformat(),
            shown_week_parity="even",
            lessons=[],
        )

    return SimpleNamespace(
        search_groups=AsyncMock(return_value=[exact_group]),
        parse_institutes=AsyncMock(return_value=[Institute(id="1", name="ИИТиАД", url="")]),
        parse_groups=AsyncMock(return_value=[exact_group]),
        parse_week_schedule=AsyncMock(side_effect=fake_week),
    )


def _make_context(
    storage: ScheduleStorage,
    *,
    parser=None,
    args: list[str] | None = None,
    member_status=ChatMemberStatus.MEMBER,
    get_chat_member_side_effect=None,
    bot_data: dict | None = None,
):
    parser = parser or _make_parser()
    data: dict = {"storage": storage, "parser": parser}
    if bot_data:
        data.update(bot_data)
    get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status=member_status),
        side_effect=get_chat_member_side_effect,
    )
    bot = SimpleNamespace(get_chat_member=get_chat_member)
    return SimpleNamespace(
        args=list(args or []),
        application=SimpleNamespace(bot_data=data, bot=bot),
        bot=bot,
    )


def _make_cmd_update(
    chat_id: int = -100123,
    *,
    chat_type: str = ChatType.SUPERGROUP,
    text: str = "",
    user=None,
    include_user: bool = True,
    sender_chat=None,
    is_automatic_forward: bool = False,
    message_thread_id: int | None = 55,
):
    if include_user and user is None:
        user = SimpleNamespace(id=501, username="student", first_name="Student")
    message = SimpleNamespace(
        text=text,
        message_thread_id=message_thread_id,
        from_user=user,
        sender_chat=sender_chat,
        is_automatic_forward=is_automatic_forward,
        reply_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=user,
        callback_query=None,
    )


def _make_cb_update(
    data: str,
    chat_id: int = -100123,
    *,
    chat_type: str = ChatType.SUPERGROUP,
    from_user=None,
    include_user: bool = True,
    message_thread_id: int | None = 55,
):
    if include_user and from_user is None:
        from_user = SimpleNamespace(id=501, username="student", first_name="Student")
    message = SimpleNamespace(
        message_thread_id=message_thread_id,
        reply_text=AsyncMock(),
    )
    query = SimpleNamespace(
        data=data,
        from_user=from_user,
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    return SimpleNamespace(
        effective_chat=chat,
        effective_message=message,
        effective_user=from_user,
        callback_query=query,
    )


def _make_fixed_dt(current: datetime):
    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    return FixedDT


def _seed_callback_bot_data(chat_id: int) -> dict:
    return {
        "group_lookup": {chat_id: {"1": "АСУб-23-1"}},
        "ovr_subjects": {chat_id: ["Матан"]},
        "skip_candidates": {chat_id: [("m:x", MON_EVEN.isoformat(), "08:15 — Матан")]},
        "skip_active": {chat_id: [("s:c1", MON_EVEN.isoformat(), "10:00 — Физика")]},
        "link_keys": {chat_id: [("матан", "Матан")]},
    }


def _assert_parser_unused(parser) -> None:
    parser.search_groups.assert_not_awaited()
    parser.parse_institutes.assert_not_awaited()
    parser.parse_groups.assert_not_awaited()
    parser.parse_week_schedule.assert_not_awaited()


# ──────────────────── Non-admin denial tests ────────────────────


@pytest.mark.parametrize("chat_type", GROUP_TYPES)
@pytest.mark.parametrize("status", NON_ADMIN_STATUSES)
def test_non_admin_denied_on_all_restricted_commands(
    tmp_path: Path, chat_type: str, status: str
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100500
    _seed_chat_state(storage, chat_id, deactivate=True)
    before = _snapshot_db(storage, chat_id)
    fixed_dt = _make_fixed_dt(datetime(2026, 9, 7, 8, 0, 0, tzinfo=TZ_IRK))

    with (
        patch.object(handlers, "datetime", fixed_dt),
        patch.object(scheduler_service, "datetime", fixed_dt),
    ):
        for cmd_name, handler, arg_text, args in RESTRICTED_COMMANDS:
            parser = _make_parser()
            ctx = _make_context(storage, parser=parser, args=args, member_status=status)
            text = arg_text if arg_text.startswith("/") else f"/{cmd_name} {arg_text}".strip()
            upd = _make_cmd_update(chat_id, chat_type=chat_type, text=text)

            asyncio.run(handler(upd, ctx))

            ctx.bot.get_chat_member.assert_awaited_once_with(chat_id, 501)
            upd.effective_message.reply_text.assert_awaited_once()
            assert upd.effective_message.reply_text.await_args.args[0] == DENY_CMD_TEXT
            assert _snapshot_db(storage, chat_id) == before
            _assert_parser_unused(parser)

    storage.close()


@pytest.mark.parametrize("chat_type", GROUP_TYPES)
@pytest.mark.parametrize("status", NON_ADMIN_STATUSES)
def test_non_admin_denied_on_all_restricted_callbacks(
    tmp_path: Path, chat_type: str, status: str
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100501
    manual_id = _seed_chat_state(storage, chat_id, deactivate=True)
    before = _snapshot_db(storage, chat_id)
    callbacks = [*RESTRICTED_CALLBACKS, f"del:{manual_id}"]
    fixed_dt = _make_fixed_dt(datetime(2026, 9, 7, 8, 0, 0, tzinfo=TZ_IRK))

    with (
        patch.object(handlers, "datetime", fixed_dt),
        patch.object(scheduler_service, "datetime", fixed_dt),
    ):
        for cb_data in callbacks:
            parser = _make_parser()
            ctx = _make_context(
                storage,
                parser=parser,
                member_status=status,
                bot_data=_seed_callback_bot_data(chat_id),
            )
            upd = _make_cb_update(cb_data, chat_id, chat_type=chat_type)

            asyncio.run(handlers.handle_callback(upd, ctx))

            ctx.bot.get_chat_member.assert_awaited_once_with(chat_id, 501)
            upd.callback_query.answer.assert_awaited_once_with(DENY_CB_TEXT, show_alert=True)
            upd.callback_query.edit_message_text.assert_not_awaited()
            upd.callback_query.message.reply_text.assert_not_awaited()
            assert _snapshot_db(storage, chat_id) == before
            _assert_parser_unused(parser)

    storage.close()


# ──────────────────── Public view commands & noop ────────────────────


@pytest.mark.parametrize("chat_type", GROUP_TYPES)
def test_non_admin_allowed_on_view_commands_and_noop(tmp_path: Path, chat_type: str) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100502
    _seed_chat_state(storage, chat_id)
    fixed_dt = _make_fixed_dt(datetime(2026, 9, 7, 8, 0, 0, tzinfo=TZ_IRK))

    view_cmds = [
        ("/start", handlers.cmd_start),
        ("/help", handlers.cmd_start),
        ("/today", handlers.cmd_today),
        ("/next", handlers.cmd_next),
        ("/schedule", handlers.cmd_schedule),
        ("/links", handlers.cmd_links),
    ]

    with (
        patch.object(handlers, "datetime", fixed_dt),
        patch.object(scheduler_service, "datetime", fixed_dt),
    ):
        for text, handler in view_cmds:
            ctx = _make_context(storage, member_status=ChatMemberStatus.MEMBER)
            upd = _make_cmd_update(chat_id, chat_type=chat_type, text=text)
            asyncio.run(handler(upd, ctx))
            ctx.bot.get_chat_member.assert_not_awaited()
            upd.effective_message.reply_text.assert_awaited()
            reply = upd.effective_message.reply_text.await_args.args[0]
            assert DENY_CMD_TEXT not in reply

        ctx = _make_context(storage, member_status=ChatMemberStatus.MEMBER)
        upd_noop = _make_cb_update("noop", chat_id, chat_type=chat_type)
        asyncio.run(handlers.handle_callback(upd_noop, ctx))
        ctx.bot.get_chat_member.assert_not_awaited()
        upd_noop.callback_query.answer.assert_awaited_once_with()

    storage.close()


# ──────────────────── Admin & owner allowed ────────────────────


@pytest.mark.parametrize("status", ADMIN_STATUSES)
def test_admin_and_owner_allowed_on_all_commands_and_callbacks(
    tmp_path: Path, status: str
) -> None:
    fixed_dt = _make_fixed_dt(datetime(2026, 9, 7, 8, 0, 0, tzinfo=TZ_IRK))

    with (
        patch.object(handlers, "datetime", fixed_dt),
        patch.object(scheduler_service, "datetime", fixed_dt),
        patch.object(scheduler_service.asyncio, "sleep", AsyncMock()),
    ):
        # Test every restricted command
        storage = _make_storage(tmp_path / f"cmd_{status}")
        chat_id = -100600
        for cmd_name, handler, arg_text, args in RESTRICTED_COMMANDS:
            _seed_chat_state(storage, chat_id)
            ctx = _make_context(storage, args=args, member_status=status)
            text = arg_text if arg_text.startswith("/") else f"/{cmd_name} {arg_text}".strip()
            upd = _make_cmd_update(chat_id, chat_type=ChatType.SUPERGROUP, text=text)
            asyncio.run(handler(upd, ctx))
            ctx.bot.get_chat_member.assert_awaited_once_with(chat_id, 501)
            upd.effective_message.reply_text.assert_awaited()
            assert DENY_CMD_TEXT not in upd.effective_message.reply_text.await_args.args[0]
        storage.close()

        # Verify actual state mutation for key commands
        storage_m = _make_storage(tmp_path / f"mut_{status}")
        chat_m = -100601
        ctx_m = _make_context(storage_m, args=["ПН", "09:00", "Матан"], member_status=status)
        asyncio.run(
            handlers.cmd_add(
                _make_cmd_update(chat_m, text="/add ПН 09:00 Матан"), ctx_m
            )
        )
        assert len(storage_m.list_manual_lessons(chat_m)) == 1
        ctx_s = _make_context(storage_m, args=["mode", "all"], member_status=status)
        asyncio.run(
            handlers.cmd_settings(
                _make_cmd_update(chat_m, text="/settings mode all"), ctx_s
            )
        )
        assert storage_m.get_chat_settings(chat_m).notify_mode == "all"
        storage_m.close()

        # Test every callback type
        storage_cb = _make_storage(tmp_path / f"cb_{status}")
        chat_cb = -100602
        for cb_data in RESTRICTED_CALLBACKS:
            _seed_chat_state(storage_cb, chat_cb)
            ctx_cb = _make_context(
                storage_cb,
                member_status=status,
                bot_data=_seed_callback_bot_data(chat_cb),
            )
            upd_cb = _make_cb_update(cb_data, chat_cb, chat_type=ChatType.SUPERGROUP)
            asyncio.run(handlers.handle_callback(upd_cb, ctx_cb))
            ctx_cb.bot.get_chat_member.assert_awaited_once_with(chat_cb, 501)
            for call in upd_cb.callback_query.answer.await_args_list:
                assert DENY_CB_TEXT not in call.args
        storage_cb.close()


# ──────────────────── Anonymous admins ────────────────────


@pytest.mark.parametrize(
    "case_name,sender_chat_id,user",
    [
        ("sender_chat_only", -100700, None),
        (
            "sender_chat_and_anon_bot",
            -100700,
            SimpleNamespace(id=ANON_BOT_ID, username=ANON_BOT_USERNAME),
        ),
        ("from_user_id_only", None, SimpleNamespace(id=ANON_BOT_ID, username="something_else")),
        ("from_user_username_only", None, SimpleNamespace(id=99999, username=ANON_BOT_USERNAME)),
    ],
)
def test_anonymous_admin_commands_allowed_without_get_chat_member(
    tmp_path: Path, case_name: str, sender_chat_id: int | None, user
) -> None:
    storage = _make_storage(tmp_path / case_name)
    chat_id = -100700
    sender_chat = SimpleNamespace(id=sender_chat_id) if sender_chat_id is not None else None
    ctx = _make_context(
        storage,
        args=["ПН", "08:15", "Матан"],
        member_status=ChatMemberStatus.MEMBER,
    )
    upd = _make_cmd_update(
        chat_id,
        chat_type=ChatType.SUPERGROUP,
        text="/add ПН 08:15 Матан",
        user=user,
        include_user=False,
        sender_chat=sender_chat,
    )
    asyncio.run(handlers.cmd_add(upd, ctx))

    ctx.bot.get_chat_member.assert_not_awaited()
    assert len(storage.list_manual_lessons(chat_id)) == 1
    assert DENY_CMD_TEXT not in upd.effective_message.reply_text.await_args.args[0]
    storage.close()


@pytest.mark.parametrize(
    "user",
    [
        SimpleNamespace(id=ANON_BOT_ID, username=ANON_BOT_USERNAME),
        SimpleNamespace(id=ANON_BOT_ID, username="other"),
        SimpleNamespace(id=777, username=ANON_BOT_USERNAME),
    ],
)
def test_anonymous_admin_callbacks_allowed_without_get_chat_member(
    tmp_path: Path, user
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100701
    storage.update_chat_settings(chat_id, notify_mode="online")
    ctx = _make_context(storage, member_status=ChatMemberStatus.MEMBER)
    upd = _make_cb_update("set:mode", chat_id, from_user=user, include_user=False)

    asyncio.run(handlers.handle_callback(upd, ctx))

    ctx.bot.get_chat_member.assert_not_awaited()
    assert storage.get_chat_settings(chat_id).notify_mode == "all"
    storage.close()


# ──────────────────── External channel & automatic forward ────────────────────


@pytest.mark.parametrize(
    "case_name,sender_chat_id,is_auto_forward,user",
    [
        (
            "external_channel",
            -100999999,
            False,
            SimpleNamespace(id=136817688, username="Channel_Bot"),
        ),
        (
            "external_channel_spoofing_anon_user",
            -100999999,
            False,
            SimpleNamespace(id=ANON_BOT_ID, username=ANON_BOT_USERNAME),
        ),
        (
            "auto_forward_same_chat_id",
            -100800,
            True,
            SimpleNamespace(id=ANON_BOT_ID, username=ANON_BOT_USERNAME),
        ),
        (
            "auto_forward_external_channel",
            -100999999,
            True,
            SimpleNamespace(id=777000, username="Telegram"),
        ),
    ],
)
def test_external_channel_and_auto_forward_denied(
    tmp_path: Path, case_name: str, sender_chat_id: int, is_auto_forward: bool, user
) -> None:
    storage = _make_storage(tmp_path / case_name)
    chat_id = -100800
    _seed_chat_state(storage, chat_id, deactivate=True)
    before = _snapshot_db(storage, chat_id)

    ctx = _make_context(
        storage,
        args=["mode", "all"],
        member_status=ChatMemberStatus.ADMINISTRATOR,
    )
    upd = _make_cmd_update(
        chat_id,
        chat_type=ChatType.SUPERGROUP,
        text="/settings mode all",
        user=user,
        include_user=False,
        sender_chat=SimpleNamespace(id=sender_chat_id),
        is_automatic_forward=is_auto_forward,
    )
    asyncio.run(handlers.cmd_settings(upd, ctx))

    ctx.bot.get_chat_member.assert_not_awaited()
    upd.effective_message.reply_text.assert_awaited_once_with(DENY_CMD_TEXT)
    assert _snapshot_db(storage, chat_id) == before
    storage.close()


# ──────────────────── Fail-closed errors & missing metadata ────────────────────


def test_telegram_error_fails_closed_for_command_and_callback(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100850
    _seed_chat_state(storage, chat_id, deactivate=True)
    before = _snapshot_db(storage, chat_id)

    for exc in (TelegramError("network failure"), Forbidden("not enough rights")):
        ctx_cmd = _make_context(storage, args=["mode", "all"], get_chat_member_side_effect=exc)
        upd_cmd = _make_cmd_update(chat_id, text="/settings mode all")
        asyncio.run(handlers.cmd_settings(upd_cmd, ctx_cmd))
        upd_cmd.effective_message.reply_text.assert_awaited_once_with(DENY_CMD_TEXT)
        assert _snapshot_db(storage, chat_id) == before

        ctx_cb = _make_context(storage, get_chat_member_side_effect=exc)
        upd_cb = _make_cb_update("set:mode", chat_id)
        asyncio.run(handlers.handle_callback(upd_cb, ctx_cb))
        upd_cb.callback_query.answer.assert_awaited_once_with(DENY_CB_TEXT, show_alert=True)
        upd_cb.callback_query.edit_message_text.assert_not_awaited()
        assert _snapshot_db(storage, chat_id) == before

    storage.close()


def test_missing_chat_or_user_fails_closed(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    chat_id = -100860
    _seed_chat_state(storage, chat_id, deactivate=True)
    before = _snapshot_db(storage, chat_id)

    # Missing effective_chat
    ctx = _make_context(storage)
    upd_no_chat = SimpleNamespace(
        effective_chat=None,
        effective_message=None,
        effective_user=None,
        callback_query=None,
    )
    assert asyncio.run(handlers.require_admin(upd_no_chat, ctx)) is False
    ctx.bot.get_chat_member.assert_not_awaited()

    # Missing user on command
    upd_cmd_no_user = _make_cmd_update(chat_id, text="/settings mode all", include_user=False)
    asyncio.run(handlers.cmd_settings(upd_cmd_no_user, ctx))
    upd_cmd_no_user.effective_message.reply_text.assert_awaited_once_with(DENY_CMD_TEXT)
    ctx.bot.get_chat_member.assert_not_awaited()
    assert _snapshot_db(storage, chat_id) == before

    # Missing from_user on callback
    upd_cb_no_user = _make_cb_update("set:mode", chat_id, include_user=False)
    asyncio.run(handlers.handle_callback(upd_cb_no_user, ctx))
    upd_cb_no_user.callback_query.answer.assert_awaited_once_with(DENY_CB_TEXT, show_alert=True)
    ctx.bot.get_chat_member.assert_not_awaited()
    assert _snapshot_db(storage, chat_id) == before

    storage.close()


# ──────────────────── Private chat unrestricted ────────────────────


def test_private_chat_allows_all_commands_and_callbacks_without_get_chat_member(
    tmp_path: Path,
) -> None:
    storage = _make_storage(tmp_path)
    chat_id = 123456
    fixed_dt = _make_fixed_dt(datetime(2026, 9, 7, 8, 0, 0, tzinfo=TZ_IRK))

    with (
        patch.object(handlers, "datetime", fixed_dt),
        patch.object(scheduler_service, "datetime", fixed_dt),
        patch.object(scheduler_service.asyncio, "sleep", AsyncMock()),
    ):
        for cmd_name, handler, arg_text, args in RESTRICTED_COMMANDS:
            _seed_chat_state(storage, chat_id)
            ctx = _make_context(storage, args=args, member_status=ChatMemberStatus.MEMBER)
            text = arg_text if arg_text.startswith("/") else f"/{cmd_name} {arg_text}".strip()
            upd = _make_cmd_update(chat_id, chat_type=ChatType.PRIVATE, text=text)
            asyncio.run(handler(upd, ctx))
            ctx.bot.get_chat_member.assert_not_awaited()
            upd.effective_message.reply_text.assert_awaited()
            assert DENY_CMD_TEXT not in upd.effective_message.reply_text.await_args.args[0]

        for cb_data in RESTRICTED_CALLBACKS:
            _seed_chat_state(storage, chat_id)
            ctx_cb = _make_context(
                storage,
                member_status=ChatMemberStatus.MEMBER,
                bot_data=_seed_callback_bot_data(chat_id),
            )
            upd_cb = _make_cb_update(cb_data, chat_id, chat_type=ChatType.PRIVATE)
            asyncio.run(handlers.handle_callback(upd_cb, ctx_cb))
            ctx_cb.bot.get_chat_member.assert_not_awaited()
            for call in upd_cb.callback_query.answer.await_args_list:
                assert DENY_CB_TEXT not in call.args

    storage.close()
