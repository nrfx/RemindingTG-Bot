"""Unit tests for bot scheduling configuration and sync rate-limit pauses."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bot
import scheduler_service
from models import ParsedLesson, WeekSchedule
from storage import ScheduleStorage


def _make_week_schedule(group_id: str, monday: date, count: int) -> WeekSchedule:
    lessons = [
        ParsedLesson(
            card_id=f"{group_id}-{monday.isoformat()}-{idx}",
            group_id=group_id,
            lesson_date=monday.isoformat(),
            day_of_week=1,
            time="08:15",
            parity="even",
            is_active_on_date=True,
            subject=f"Предмет {idx}",
            lesson_type="Лекция",
            teacher="Преподаватель",
            subgroup="",
            room="онлайн",
            built_in_url="",
            is_online=True,
        )
        for idx in range(count)
    ]
    return WeekSchedule(
        group_id=group_id,
        week_monday=monday.isoformat(),
        shown_week_parity="even",
        lessons=lessons,
    )


def test_sync_interval_and_pause_constants() -> None:
    assert scheduler_service.AUTO_SYNC_INTERVAL_SECONDS == 3 * 3600
    assert scheduler_service.AUTO_SYNC_INTERVAL_SECONDS == 10800
    assert scheduler_service._WEEK_SYNC_PAUSE_SECONDS == 0.4
    assert scheduler_service._GROUP_SYNC_PAUSE_SECONDS == 1.5


def test_bot_main_registers_sync_job_with_three_hour_interval(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "schedule.db"))
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)

    fake_app = MagicMock()
    fake_app.bot_data = {}
    fake_app.job_queue = MagicMock()

    fake_builder = MagicMock()
    fake_builder.token.return_value = fake_builder
    fake_builder.post_init.return_value = fake_builder
    fake_builder.post_shutdown.return_value = fake_builder
    fake_builder.build.return_value = fake_app

    try:
        with (
            patch.object(bot, "load_dotenv"),
            patch.object(bot, "register_handlers") as mock_register,
            patch.object(bot, "IstuScheduleParser") as mock_parser_cls,
            patch.object(bot.Application, "builder", return_value=fake_builder),
        ):
            bot.main()
    finally:
        storage = fake_app.bot_data.get("storage")
        if storage is not None:
            storage.close()

    mock_register.assert_called_once_with(fake_app)
    mock_parser_cls.assert_called_once()
    fake_app.run_polling.assert_called_once()

    sync_calls = [
        call
        for call in fake_app.job_queue.run_repeating.call_args_list
        if call.kwargs.get("name") == "sync_linked_groups"
    ]
    assert len(sync_calls) == 1
    assert sync_calls[0].args[0] is bot.sync_all_linked_groups_job
    assert sync_calls[0].kwargs["interval"] == 3 * 3600


def test_sync_group_schedule_pauses_between_weeks(tmp_path: Path) -> None:
    storage = ScheduleStorage(tmp_path / "test.db")
    storage.init_db()
    try:
        events: list[tuple[str, object]] = []
        ref_date = date(2026, 9, 9)  # Wednesday of week starting 2026-09-07
        monday_cur = date(2026, 9, 7)
        monday_next = monday_cur + timedelta(days=7)

        class FakeParser:
            async def parse_week_schedule(
                self, group_id: str, monday: date
            ) -> WeekSchedule:
                events.append(("parse", monday))
                return _make_week_schedule(
                    group_id, monday, 1 if monday == monday_cur else 2
                )

        async def fake_sleep(seconds: float) -> None:
            events.append(("sleep", seconds))

        with patch.object(scheduler_service.asyncio, "sleep", side_effect=fake_sleep):
            result = asyncio.run(
                scheduler_service.sync_group_schedule(
                    FakeParser(), storage, "g1", ref_date
                )
            )

        assert result == (1, 2)
        assert events == [
            ("parse", monday_cur),
            ("sleep", scheduler_service._WEEK_SYNC_PAUSE_SECONDS),
            ("parse", monday_next),
        ]
    finally:
        storage.close()


def test_sync_all_linked_groups_job_pauses_between_groups(tmp_path: Path) -> None:
    storage = ScheduleStorage(tmp_path / "test.db")
    storage.init_db()
    try:
        storage.update_chat_settings(-1001, group_id="g1", group_name="Группа-1")
        storage.update_chat_settings(-1002, group_id="g2", group_name="Группа-2")
        # Third chat sharing g1 should not cause a duplicate sync or extra pause.
        storage.update_chat_settings(-1003, group_id="g1", group_name="Группа-1")

        events: list[tuple[str, object]] = []

        async def fake_sync_group(parser, st, group_id: str, ref_date: date):
            events.append(("sync", group_id))
            return 1, 1

        async def fake_sleep(seconds: float) -> None:
            events.append(("sleep", seconds))

        ctx = SimpleNamespace(
            application=SimpleNamespace(bot_data={"storage": storage, "parser": object()})
        )

        with (
            patch.object(
                scheduler_service, "sync_group_schedule", side_effect=fake_sync_group
            ),
            patch.object(scheduler_service.asyncio, "sleep", side_effect=fake_sleep),
        ):
            asyncio.run(scheduler_service.sync_all_linked_groups_job(ctx))

        assert len(events) == 3
        assert events[0][0] == "sync"
        assert events[1] == ("sleep", scheduler_service._GROUP_SYNC_PAUSE_SECONDS)
        assert events[2][0] == "sync"
        assert {events[0][1], events[2][1]} == {"g1", "g2"}
    finally:
        storage.close()
