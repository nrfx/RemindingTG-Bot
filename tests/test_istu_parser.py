"""Offline unit tests for istu_parser.py."""

from __future__ import annotations

import asyncio
import sys
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from istu_parser import (
    BASE_URL,
    IstuScheduleParser,
    ParserError,
    _is_even_academic_week,
    build_group_url,
    build_institute_url,
    extract_group_id,
    extract_institute_id,
)
from models import DAYS_RU


def _wrap_week_html(
    day_date_dmy: str,
    slots_html: str,
    shown_parity_label: str = "четная",
) -> str:
    return f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head><title>Расписание занятий — ИРНИТУ</title></head>
    <body>
      <nav><a href="/raspisanie/">Институты</a></nav>
      <div class="schedule-info-block">
        <div class="info-block-header">Группа АСУб-26-1</div>
        <span class="info-label">Показана неделя:</span>
        <span class="info-value">{shown_parity_label}</span>
      </div>
      <div class="sch-list-day" data-params="{{'date':'{day_date_dmy}'}}">
        <h2 class="sch-list-day-header" id="date-{day_date_dmy}">Пн, {day_date_dmy}</h2>
        {slots_html}
      </div>
    </body>
    </html>
    """


def test_parse_institutes_html_and_deduplication() -> None:
    html = """
    <html>
      <body>
        <a href="/raspisanie/podrazdelenie/683">Институт информационных технологий и анализа данных</a>
        <a href="/raspisanie/podrazdelenie/683/">Дубликат ИИТиАД</a>
        <a href="https://www.istu.edu/raspisanie/podrazdelenie/684">  Институт   авиамашиностроения  </a>
        <a href="/raspisanie/podrazdelenie/685">   </a>
        <a href="/raspisanie/pamyatka">Памятка</a>
      </body>
    </html>
    """
    institutes = IstuScheduleParser.parse_institutes_html(html)
    assert len(institutes) == 2
    assert institutes[0].id == "683"
    assert institutes[0].name == "Институт информационных технологий и анализа данных"
    assert institutes[0].url == f"{BASE_URL}/raspisanie/podrazdelenie/683"
    assert institutes[1].id == "684"
    assert institutes[1].name == "Институт авиамашиностроения"
    assert institutes[1].url == f"{BASE_URL}/raspisanie/podrazdelenie/684"


def test_parse_groups_html_course_blocks_and_fallback() -> None:
    html = """
    <html>
      <body>
        <div class="schd-kurs-block">
          <div class="schd-kurs-nuber">1 курс</div>
          <div class="schd-kurs-groups">
            <a href="/raspisanie/grup/478021/">АСУб-26-1</a>
            <a href="/raspisanie/grup/478022/">АСУб-26-2</a>
          </div>
        </div>
        <div class="schd-kurs-block">
          <div class="schd-kurs-nuber">3 курс</div>
          <div class="schd-kurs-groups">
            <a href="/raspisanie/grup/478030/">ИБб-24-1</a>
            <a href="/raspisanie/grup/478021/">АСУб-26-1 дубликат</a>
          </div>
        </div>
        <div class="other-groups">
          <a href="/raspisanie/grup/478099/">Внеблочная-1</a>
        </div>
      </body>
    </html>
    """
    groups = IstuScheduleParser.parse_groups_html(html, institute_id="683")
    by_id = {g.id: g for g in groups}
    assert list(by_id.keys()) == ["478021", "478022", "478030", "478099"]
    assert by_id["478021"].course == 1
    assert by_id["478021"].name == "АСУб-26-1"
    assert by_id["478021"].institute_id == "683"
    assert by_id["478021"].url == f"{BASE_URL}/raspisanie/grup/478021/"
    assert by_id["478030"].course == 3
    assert by_id["478099"].course == 0
    assert by_id["478099"].name == "Внеблочная-1"


def test_parse_search_groups_html_merges_span_and_sorts() -> None:
    html = """
    <html>
      <body>
        <a href="/raspisanie/grup/100/"><span class="search-match">АСУб-26</span>-10</a>
        <a href="/raspisanie/grup/101/"><span class="search-match">АСУб-26</span>-1</a>
        <a href="/raspisanie/grup/102/">м<span class="search-match">АСУб-26</span>-1</a>
        <a href="/raspisanie/grup/101/"><span class="search-match">АСУб-26</span>-1</a>
        <a href="/raspisanie/grup/103/">
          <span class="search-match">АСУб-26</span>-1-уд
        </a>
      </body>
    </html>
    """
    raw = IstuScheduleParser.parse_search_groups_html(html)
    assert [g.name for g in raw] == [
        "АСУб-26-10",
        "АСУб-26-1",
        "мАСУб-26-1",
        "АСУб-26-1-уд",
    ]

    sorted_groups = IstuScheduleParser.parse_search_groups_html(html, query="асуб-26-1")
    assert [g.name for g in sorted_groups] == [
        "АСУб-26-1",
        "АСУб-26-1-уд",
        "АСУб-26-10",
        "мАСУб-26-1",
    ]


@pytest.mark.asyncio
async def test_search_groups_posts_zapros_and_handles_empty_query() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            text=(
                '<a href="/raspisanie/grup/200/"><span class="search-match">АСУб-26</span>-12</a>'
                '<a href="/raspisanie/grup/201/"><span class="search-match">АСУб-26</span>-1</a>'
            ),
        )

    async with IstuScheduleParser(transport=httpx.MockTransport(handler)) as parser:
        assert await parser.search_groups("   ") == []
        assert captured == []

        results = await parser.search_groups("АСУб-26-1")

    assert len(captured) == 1
    assert captured[0].method == "POST"
    assert str(captured[0].url) == f"{BASE_URL}/raspisanie/poisk"
    form = parse_qs(captured[0].content.decode("utf-8"))
    assert form == {"zapros": ["АСУб-26-1"]}
    assert [g.name for g in results] == ["АСУб-26-1", "АСУб-26-12"]


def test_academic_week_parity_matches_irnitu_rule() -> None:
    # Sept 1, 2026 is Tuesday -> Monday of that week is Aug 31, 2026 (week 1 = odd).
    assert _is_even_academic_week(date(2026, 8, 31)) is False
    assert _is_even_academic_week(date(2026, 9, 1)) is False
    assert _is_even_academic_week(date(2026, 9, 7)) is True
    # Week 12 (even) starts Nov 16, 2026; Week 13 (odd) starts Nov 23, 2026.
    assert _is_even_academic_week(date(2026, 11, 16)) is True
    assert _is_even_academic_week(date(2026, 11, 23)) is False


def test_parity_inversion_on_even_and_odd_weeks() -> None:
    slots = """
    <div class="sch-list-item" data-params="{'time':'8:15'}">
      <div class="sch-list-item-time"><div class="sch-list-item-time-inner">8:15</div></div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-even">
          <div class="schcls-item" id="sh_top_odd">
            <div class="schcls-item-name">Физика</div>
            <div class="schcls-item-distype">лекция</div>
            <div class="schcls-item-prepod"><a href="/p/1">Иванов И.И.</a></div>
            <div class="schcls-item-aud">А-101</div>
          </div>
        </div>
        <div class="sch-list-item-week week-odd">
          <div class="schcls-item" id="sh_bottom_even">
            <div class="schcls-item-name">Химия</div>
            <div class="schcls-item-distype">практика</div>
            <div class="schcls-item-prepod"><a href="/p/2">Петров П.П.</a></div>
            <div class="schcls-item-aud">Б-202</div>
          </div>
        </div>
      </div>
    </div>
    <div class="sch-list-item" data-params="{'time':'10:00'}">
      <div class="sch-list-item-time"><div class="sch-list-item-time-inner">10:00</div></div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-all">
          <div class="schcls-item" id="sh_all">
            <div class="schcls-item-name">Математика</div>
            <div class="schcls-item-distype">лекция</div>
            <div class="schcls-item-prepod">Сидоров С.С.</div>
            <div class="schcls-item-aud">В-303</div>
          </div>
        </div>
      </div>
    </div>
    """

    # 16.11.2026 is EVEN academic week (week 12): .week-odd (parity="even") & .week-all active.
    html_even = _wrap_week_html("16.11.2026", slots, shown_parity_label="четная")
    active_even = IstuScheduleParser.parse_week_schedule_html(
        html_even, group_id="478021", include_inactive=False
    )
    assert active_even.week_monday == "2026-11-16"
    assert active_even.shown_week_parity == "even"
    assert [l.card_id for l in active_even.lessons] == ["sh_bottom_even", "sh_all"]
    assert all(l.is_active_on_date for l in active_even.lessons)
    assert active_even.lessons[0].parity == "even"
    assert active_even.lessons[0].day_of_week == DAYS_RU["ПН"]
    assert active_even.lessons[0].time == "08:15"
    assert active_even.lessons[1].parity == "all"

    all_even = IstuScheduleParser.parse_week_schedule_html(
        html_even, group_id="478021", include_inactive=True
    )
    even_flags = {l.card_id: (l.parity, l.is_active_on_date) for l in all_even.lessons}
    assert even_flags == {
        "sh_top_odd": ("odd", False),
        "sh_bottom_even": ("even", True),
        "sh_all": ("all", True),
    }

    # 23.11.2026 is ODD academic week (week 13): .week-even (parity="odd") & .week-all active.
    html_odd = _wrap_week_html("23.11.2026", slots, shown_parity_label="нечётная")
    active_odd = IstuScheduleParser.parse_week_schedule_html(
        html_odd, group_id="478021", include_inactive=False
    )
    assert active_odd.week_monday == "2026-11-23"
    assert active_odd.shown_week_parity == "odd"
    assert [l.card_id for l in active_odd.lessons] == ["sh_top_odd", "sh_all"]
    assert active_odd.lessons[0].parity == "odd"
    assert active_odd.lessons[0].is_active_on_date is True
    assert active_odd.lessons[0].time == "08:15"

    all_odd = IstuScheduleParser.parse_week_schedule_html(
        html_odd, group_id="478021", include_inactive=True
    )
    odd_flags = {l.card_id: (l.parity, l.is_active_on_date) for l in all_odd.lessons}
    assert odd_flags == {
        "sh_top_odd": ("odd", True),
        "sh_bottom_even": ("even", False),
        "sh_all": ("all", True),
    }


def test_time_normalization_from_time_inner_and_data_params() -> None:
    slots = """
    <div class="sch-list-item">
      <div class="sch-list-item-time"><div class="sch-list-item-time-inner">8:15</div></div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-all">
          <div class="schcls-item" id="t1"><div class="schcls-item-name">Предмет 1</div></div>
        </div>
      </div>
    </div>
    <div class="sch-list-item" data-params="{'time':'9:50'}">
      <div class="sch-list-item-classes">
        <div class="schcls-item" id="t2"><div class="schcls-item-name">Предмет 2</div></div>
      </div>
    </div>
    """
    sched = IstuScheduleParser.parse_week_schedule_html(
        _wrap_week_html("16.11.2026", slots), group_id="1"
    )
    assert [(l.card_id, l.time, l.parity) for l in sched.lessons] == [
        ("t1", "08:15", "all"),
        ("t2", "09:50", "all"),
    ]


def test_subgroups_and_deterministic_card_id() -> None:
    slots = """
    <div class="sch-list-item" data-params="{'time':'11:45'}">
      <div class="sch-list-item-time-inner">11:45</div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-all">
          <div class="schcls-item">
            <div class="schcls-item-name">Программирование</div>
            <div class="schcls-item-distype">лабораторная работа</div>
            <div class="schcls-item-prepod"><a href="/p/1">А.А. Смирнов</a>, <a href="/p/2">Б.Б. Кузнецов</a></div>
            <div class="schcls-item-group">АСУб-26-1 (подгруппа 1)</div>
            <div class="schcls-item-aud">В-105</div>
          </div>
          <div class="schcls-item">
            <div class="schcls-item-name">Программирование</div>
            <div class="schcls-item-distype">лабораторная работа</div>
            <div class="schcls-item-prepod"><a href="/p/3">В.В. Орлов</a></div>
            <div class="schcls-item-group">АСУб-26-1, Подгруппа 2</div>
            <div class="schcls-item-aud">В-106</div>
          </div>
        </div>
      </div>
    </div>
    """
    html = _wrap_week_html("17.11.2026", slots)
    sched_1 = IstuScheduleParser.parse_week_schedule_html(html, group_id="478021")
    sched_2 = IstuScheduleParser.parse_week_schedule_html(html, group_id="478021")
    assert len(sched_1.lessons) == 2
    first, second = sched_1.lessons
    assert first.day_of_week == DAYS_RU["ВТ"]
    assert first.subgroup == "подгруппа 1"
    assert first.teacher == "А.А. Смирнов, Б.Б. Кузнецов"
    assert second.subgroup == "Подгруппа 2"
    assert second.teacher == "В.В. Орлов"
    assert first.card_id != second.card_id
    assert first.card_id == sched_2.lessons[0].card_id
    assert second.card_id == sched_2.lessons[1].card_id


def test_online_detection_and_link_extraction_without_polluting_subject() -> None:
    slots = """
    <div class="sch-list-item">
      <div class="sch-list-item-time-inner">13:45</div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-all">
          <div class="schcls-item" id="on1">
            <div class="schcls-item-name">Иностранный язык</div>
            <div class="schcls-item-aud">Онлайн</div>
          </div>
          <div class="schcls-item" id="on2">
            <div class="schcls-item-name">История России</div>
            <div class="schcls-item-aud">дистанционно</div>
          </div>
          <div class="schcls-item" id="on3">
            <div class="schcls-item-name">Философия</div>
            <div class="schcls-item-aud">ЭИОС</div>
          </div>
          <div class="schcls-item" id="on4">
            <div class="schcls-item-name">Экономика</div>
            <div class="schcls-item-aud">СДО</div>
          </div>
          <div class="schcls-item" id="on5">
            <div class="schcls-item-name">Правоведение</div>
            <div class="schcls-item-aud">el.istu.edu</div>
          </div>
          <div class="schcls-item" id="on6">
            <div class="schcls-item-name">
              Информатика
              <span class="schcls-item-name-link">
                <a class="schcls-link-site" href="/moodle/course/42">Открыть курс</a>
              </span>
            </div>
            <div class="schcls-item-aud">А-210</div>
          </div>
          <div class="schcls-item" id="off1">
            <div class="schcls-item-name">Черчение</div>
            <div class="schcls-item-aud">Г-301</div>
          </div>
        </div>
      </div>
    </div>
    """
    sched = IstuScheduleParser.parse_week_schedule_html(
        _wrap_week_html("16.11.2026", slots), group_id="478021"
    )
    by_id = {l.card_id: l for l in sched.lessons}
    for key in ("on1", "on2", "on3", "on4", "on5", "on6"):
        assert by_id[key].is_online is True, f"Expected {key} to be online"
    assert by_id["on6"].subject == "Информатика"
    assert by_id["on6"].built_in_url == f"{BASE_URL}/moodle/course/42"
    assert by_id["off1"].is_online is False
    assert by_id["off1"].built_in_url == ""


def test_filters_empty_unactive_and_moved_cards() -> None:
    slots = """
    <div class="sch-list-item">
      <div class="sch-list-item-time-inner">8:15</div>
      <div class="sch-list-item-classes">
        <div class="sch-list-item-week week-all">
          <div class="schcls-item schcls-empty" id="skip_empty">свободно</div>
          <div class="schcls-item card-unactive" id="skip_unactive">
            <div class="schcls-item-name">Отменённая пара</div>
          </div>
          <div class="schcls-item" id="skip_moved">
            <div class="schcls-item-name">Перенесённая пара</div>
            <a class="schcls-link-movefrom" href="#moved">перенесено</a>
          </div>
          <div class="schcls-item" id="skip_free_text">
            <div class="schcls-item-name">Свободно</div>
          </div>
          <div class="schcls-item" id="keep_ok">
            <div class="schcls-item-name">Алгоритмы</div>
            <div class="schcls-item-distype">зачёт</div>
            <div class="schcls-item-aud">А-100</div>
          </div>
        </div>
      </div>
    </div>
    """
    sched = IstuScheduleParser.parse_week_schedule_html(
        _wrap_week_html("16.11.2026", slots),
        group_id="478021",
        include_inactive=True,
    )
    assert [l.card_id for l in sched.lessons] == ["keep_ok"]
    assert sched.lessons[0].lesson_type == "зачёт"


def test_empty_vacation_week_returns_empty_lessons_with_fallback_monday() -> None:
    html = _load_fixture("istu_week_vacation.html")
    sched = IstuScheduleParser.parse_week_schedule_html(
        html,
        group_id="478021",
        fallback_monday=date(2026, 12, 30),  # Wednesday -> Monday 2026-12-28
    )
    assert sched.group_id == "478021"
    assert sched.week_monday == "2026-12-28"
    assert sched.shown_week_parity == "odd"
    assert sched.lessons == []


def test_url_normalization_helpers() -> None:
    assert extract_group_id("478021") == "478021"
    assert extract_group_id("/raspisanie/grup/478021/") == "478021"
    assert extract_group_id("/raspisanie/grup/478021/16.11.2026/") == "478021"
    assert extract_group_id("https://www.istu.edu/raspisanie/grup/478021/") == "478021"
    assert extract_group_id("https://www.istu.edu/schedule/?group=478021&tab=1") == "478021"
    assert extract_group_id("?group=478021") == "478021"

    assert build_group_url("478021") == f"{BASE_URL}/raspisanie/grup/478021/"
    assert (
        build_group_url(
            "https://www.istu.edu/schedule/?group=478021",
            target_date=date(2026, 11, 18),
        )
        == f"{BASE_URL}/raspisanie/grup/478021/16.11.2026/"
    )

    assert extract_institute_id("683") == "683"
    assert extract_institute_id("/raspisanie/podrazdelenie/683/") == "683"
    assert (
        extract_institute_id("https://www.istu.edu/raspisanie/podrazdelenie/683")
        == "683"
    )
    assert extract_institute_id("https://www.istu.edu/schedule/?subdiv=683") == "683"
    assert build_institute_url("683") == f"{BASE_URL}/raspisanie/podrazdelenie/683"

    with pytest.raises(ParserError):
        extract_group_id("https://www.istu.edu/raspisanie/")
    with pytest.raises(ParserError):
        extract_institute_id("")


@pytest.mark.asyncio
async def test_parse_week_schedule_uses_path_date_without_query_param() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, text=_load_fixture("istu_week_vacation.html"))

    async with IstuScheduleParser(transport=httpx.MockTransport(handler)) as parser:
        await parser.parse_week_schedule("478021", target_date=date(2026, 11, 16))
        await parser.parse_week_schedule("/raspisanie/grup/478021/")

    assert requested_urls == [
        f"{BASE_URL}/raspisanie/grup/478021/16.11.2026/",
        f"{BASE_URL}/raspisanie/grup/478021/",
    ]


@pytest.mark.asyncio
async def test_retry_on_503_then_200_and_cookie_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts = 0
    seen_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_cookies.append(request.headers.get("cookie", ""))
        if attempts == 1:
            return httpx.Response(
                503,
                text="Service Unavailable",
                headers={"Set-Cookie": "__ddg1_=abc123; Path=/"},
            )
        return httpx.Response(
            200,
            text='<a href="/raspisanie/podrazdelenie/683">ИИТиАД</a>',
        )

    async with IstuScheduleParser(transport=httpx.MockTransport(handler)) as parser:
        institutes = await parser.parse_institutes()

    assert attempts == 2
    assert sleeps == [1.0]
    assert "__ddg1_=abc123" in seen_cookies[1]
    assert [i.id for i in institutes] == ["683"]


@pytest.mark.asyncio
async def test_transport_error_exhausts_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection reset", request=request)

    async with IstuScheduleParser(transport=httpx.MockTransport(handler)) as parser:
        with pytest.raises(ParserError, match="Network error"):
            await parser.parse_institutes()

    assert attempts == 3
    assert sleeps == [1.0, 2.5]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (403, "<html><head><title>DDoS-Guard</title></head><body>Blocked</body></html>"),
        (429, "Too Many Requests"),
        (
            200,
            '<html><head><title>Checking your browser...</title></head>'
            '<body><script src="https://check.ddos-guard.net/check.js"></script></body></html>',
        ),
        (
            200,
            '<html><head><title>Access</title></head>'
            '<body>Please verify you are human</body></html>',
        ),
    ],
)
async def test_block_and_challenge_pages_raise_parser_error_without_retry(
    status_code: int,
    body: str,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status_code, text=body)

    async with IstuScheduleParser(transport=httpx.MockTransport(handler)) as parser:
        with pytest.raises(ParserError):
            await parser.parse_institutes()

    assert attempts == 1


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def test_parse_real_fixture_populated_week() -> None:
    html = _load_fixture("istu_week_populated.html")
    sched = IstuScheduleParser.parse_week_schedule_html(
        html, group_id="478021", fallback_monday=date(2026, 11, 16)
    )
    assert sched.group_id == "478021"
    assert sched.week_monday == "2026-11-16"
    assert sched.shown_week_parity == "even"
    assert len(sched.lessons) == 17
    assert sched.lessons[0].lesson_date == "2026-11-16"
    assert sched.lessons[0].card_id == "sh13460741"
    assert sched.lessons[0].subject == "Информатика"

    all_sched = IstuScheduleParser.parse_week_schedule_html(
        html,
        group_id="478021",
        fallback_monday=date(2026, 11, 16),
        include_inactive=True,
    )
    assert len(all_sched.lessons) == 28


def test_parse_real_fixture_vacation_week() -> None:
    html = _load_fixture("istu_week_vacation.html")
    sched = IstuScheduleParser.parse_week_schedule_html(
        html, group_id="478021", fallback_monday=date(2027, 1, 4)
    )
    assert sched.group_id == "478021"
    assert sched.week_monday == "2027-01-04"
    assert sched.shown_week_parity == "odd"
    assert sched.lessons == []


def test_parse_invalid_structure_and_fixtures_raise_parser_error() -> None:
    broken_cards_html = _load_fixture("istu_week_populated.html").replace(
        "schcls-item-name", "schcls-renamed-name"
    )
    cases = [
        ("invalid_group_fixture", _load_fixture("istu_invalid_group.html")),
        ("maintenance_200_fixture", _load_fixture("istu_maintenance_200.html")),
        (
            "header_without_days_or_empty_marker",
            """
            <html><body>
              <h1>Группа АСУб-26-1</h1>
              <main class="page-content">
                <div class="schedule-info-block">
                  <div class="info-block-header">Группа АСУб-26-1</div>
                </div>
                <p>Что-то пошло не так</p>
              </main>
            </body></html>
            """,
        ),
        (
            "week_container_without_days",
            """
            <html><body>
              <div class="schedule-info-block">
                <div class="info-block-header">Группа АСУб-26-1</div>
              </div>
              <div class="sch-list-week"><div class="broken-day"></div></div>
            </body></html>
            """,
        ),
        (
            "days_with_invalid_dates",
            """
            <html><body>
              <div class="schedule-info-block">
                <div class="info-block-header">Группа АСУб-26-1</div>
              </div>
              <div class="sch-list-day" data-params="{'date':'bad-date'}">
                <h2 class="sch-list-day-header">Без даты</h2>
              </div>
            </body></html>
            """,
        ),
        (
            "days_without_valid_slots",
            """
            <html><body>
              <div class="schedule-info-block">
                <div class="info-block-header">Группа АСУб-26-1</div>
              </div>
              <div class="sch-list-day" data-params="{'date':'16.11.2026'}">
                <h2 class="sch-list-day-header" id="date-16.11.2026">Пн, 16.11.2026</h2>
              </div>
            </body></html>
            """,
        ),
        (
            "slots_without_cards",
            """
            <html><body>
              <div class="schedule-info-block">
                <div class="info-block-header">Группа АСУб-26-1</div>
              </div>
              <div class="sch-list-day" data-params="{'date':'16.11.2026'}">
                <div class="sch-list-item" data-params="{'time':'8:15'}">
                  <div class="sch-list-item-time-inner">8:15</div>
                </div>
              </div>
            </body></html>
            """,
        ),
        ("broken_card_selectors", broken_cards_html),
        (
            "group_h1_without_schedule_info_block",
            """
            <html><body>
              <h1>Группа АСУб-26-1</h1>
              <main class="page-content">
                <p>Не обнаружено занятий с заданными характеристиками</p>
              </main>
            </body></html>
            """,
        ),
        (
            "info_block_without_group_header_even_with_cards",
            """
            <html><body>
              <h1>Расписание занятий</h1>
              <div class="schedule-info-block">
                <div class="info-block-header">Время действия расписания</div>
              </div>
              <div class="sch-list-day" data-params="{'date':'16.11.2026'}">
                <div class="sch-list-item" data-params="{'time':'8:15'}">
                  <div class="sch-list-item-time-inner">8:15</div>
                  <div class="sch-list-item-week week-all">
                    <div class="schcls-item" id="c1">
                      <div class="schcls-item-name">Физика</div>
                    </div>
                  </div>
                </div>
              </div>
            </body></html>
            """,
        ),
    ]

    for label, html in cases:
        with pytest.raises(ParserError, match="."):
            IstuScheduleParser.parse_week_schedule_html(
                html, group_id="478021", fallback_monday=date(2026, 11, 16)
            )


def test_week_with_only_empty_or_inactive_cards_returns_empty_lessons() -> None:
    html = """
    <html><body>
      <div class="schedule-info-block">
        <div class="info-block-header">Группа АСУб-26-1</div>
      </div>
      <div class="sch-list-day" data-params="{'date':'16.11.2026'}">
        <div class="sch-list-item" data-params="{'time':'8:15'}">
          <div class="sch-list-item-time-inner">8:15</div>
          <div class="sch-list-item-classes">
            <div class="sch-list-item-week week-all">
              <div class="schcls-item schcls-empty">свободно</div>
              <div class="schcls-item card-unactive">
                <div class="schcls-item-name">Отменено</div>
              </div>
              <div class="schcls-item">
                <div class="schcls-item-name">Перенесено</div>
                <a class="schcls-link-movefrom" href="#moved">откуда</a>
              </div>
            </div>
            <div class="sch-list-item-week week-even">
              <div class="schcls-item" id="only_odd">
                <div class="schcls-item-name">Нечётная пара</div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </body></html>
    """
    sched = IstuScheduleParser.parse_week_schedule_html(
        html, group_id="478021", include_inactive=False
    )
    assert sched.week_monday == "2026-11-16"
    assert sched.lessons == []


def test_group_header_accepted_from_h1_when_info_block_present() -> None:
    html = """
    <html><body>
      <h1>  Группа   АСУб-26-1 </h1>
      <main class="page-content">
        <div class="schedule-info-block">
          <div class="info-block-header">Время действия расписания</div>
        </div>
        <p>Не обнаружено занятий с заданными характеристиками</p>
      </main>
    </body></html>
    """
    sched = IstuScheduleParser.parse_week_schedule_html(
        html, group_id="478021", fallback_monday=date(2027, 1, 4)
    )
    assert sched.lessons == []
    assert sched.week_monday == "2027-01-04"

