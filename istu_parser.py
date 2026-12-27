"""Async parser for the IRNITU schedule portal (ScheduleClassList/v2)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup, Tag

from models import (
    Institute,
    ParsedLesson,
    StudyGroup,
    WeekSchedule,
    is_online_location,
    normalize_time_str,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://www.istu.edu"
_INSTITUTES_PATH = "/raspisanie/"
_SEARCH_PATH = "/raspisanie/poisk"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_RETRY_BACKOFFS: tuple[float, ...] = (1.0, 2.5)
_RETRY_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})
_BLOCK_STATUS_CODES: frozenset[int] = frozenset({403, 429})
_IRKUTSK_TZ = ZoneInfo("Asia/Irkutsk")

_INSTITUTE_ID_RE = re.compile(r"/raspisanie/podrazdelenie/(\d+)")
_GROUP_ID_RE = re.compile(r"/raspisanie/grup/(\d+)")
_COURSE_NUM_RE = re.compile(r"(\d+)")
_DATE_IN_ID_RE = re.compile(r"date-(\d{2}\.\d{2}\.\d{4})")
_DATE_DMY_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})")
_SUBGROUP_RE = re.compile(r"(подгруппа\s*\d+)", re.IGNORECASE)
_SHOWN_WEEK_RE = re.compile(r"показана\s+неделя", re.IGNORECASE)
_PARITY_WORD_RE = re.compile(r"(нечет\w*|чет\w*)", re.IGNORECASE)
_PARAMS_KV_RE = re.compile(r"['\"]?(\w+)['\"]?\s*:\s*['\"]([^'\"]*)['\"]")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "ddos guard",
    "checking your browser",
    "just a moment",
    "attention required",
    "captcha",
)
_EMPTY_WEEK_MARKER = "не обнаружено занятий с заданными характеристиками"


class ParserError(Exception):
    """Raised when fetching or validating IRNITU schedule pages fails."""


def _academic_year_monday(year: int) -> date:
    """Return the Monday of the week containing September 1 of ``year``."""
    sept_1 = date(year, 9, 1)
    return sept_1 - timedelta(days=sept_1.weekday())


def _is_even_academic_week(d: date) -> bool:
    """Return True if ``d`` falls in an even IRNITU academic week (week 1 = odd)."""
    target_monday = d - timedelta(days=d.weekday())
    base_monday = _academic_year_monday(d.year)
    if target_monday < base_monday:
        base_monday = _academic_year_monday(d.year - 1)
    week_number = ((target_monday - base_monday).days // 7) + 1
    return week_number % 2 == 0


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _parse_data_params(raw: str | None) -> dict[str, str]:
    """Parse IRNITU ``data-params`` attributes (usually single-quoted dicts)."""
    if not raw:
        return {}
    stripped = raw.strip()
    if not stripped:
        return {}

    for loader in (json.loads, ast.literal_eval):
        try:
            parsed: Any = loader(stripped)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        except (ValueError, SyntaxError, TypeError):
            continue

    return {k: v for k, v in _PARAMS_KV_RE.findall(stripped)}


def _extract_id(
    value: str,
    path_pattern: re.Pattern[str],
    legacy_query_key: str,
    entity_label: str,
) -> str:
    """Extract a numeric ID from a raw ID, relative path, full URL, or legacy query."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ParserError(f"Empty {entity_label} identifier")
    if cleaned.isdigit():
        return cleaned

    match = path_pattern.search(cleaned)
    if match:
        return match.group(1)

    parsed = urlparse(cleaned)
    query_values = parse_qs(parsed.query).get(legacy_query_key)
    if query_values:
        candidate = query_values[0].strip()
        if candidate.isdigit():
            return candidate

    raise ParserError(f"Could not extract {entity_label} ID from {value!r}")


def extract_institute_id(institute_url_or_id: str) -> str:
    """Normalize an institute ID, relative path, or URL to its numeric ID."""
    return _extract_id(institute_url_or_id, _INSTITUTE_ID_RE, "subdiv", "institute")


def build_institute_url(institute_url_or_id: str) -> str:
    """Build the canonical IRNITU institute groups URL."""
    institute_id = extract_institute_id(institute_url_or_id)
    return f"{BASE_URL}/raspisanie/podrazdelenie/{institute_id}"


def extract_group_id(group_url_or_id: str) -> str:
    """Normalize a group ID, relative path, full URL, or legacy ``?group=`` URL."""
    return _extract_id(group_url_or_id, _GROUP_ID_RE, "group", "group")


def build_group_url(group_url_or_id: str, target_date: date | None = None) -> str:
    """Build the canonical IRNITU group schedule URL (with trailing slash)."""
    group_id = extract_group_id(group_url_or_id)
    if target_date is None:
        return f"{BASE_URL}/raspisanie/grup/{group_id}/"
    monday = target_date - timedelta(days=target_date.weekday())
    return f"{BASE_URL}/raspisanie/grup/{group_id}/{monday.strftime('%d.%m.%Y')}/"


def _has_istu_markup(soup: BeautifulSoup) -> bool:
    return bool(
        soup.select_one(
            ".sch-list-day, .schd-kurs-block, .schedule-info-block, "
            ".schcls-card, a[href*='/raspisanie/'], a[href*='/schedule/']"
        )
    )


def _check_challenge_html(
    html: str,
    *,
    soup: BeautifulSoup | None = None,
    url: str = "",
) -> None:
    """Raise ``ParserError`` if ``html`` looks like a DDoS-Guard or bot-check page."""
    if not html:
        return

    if soup is not None:
        title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    else:
        match = _TITLE_RE.search(html)
        title = _collapse_ws(match.group(1)).lower() if match else ""

    location = f" for {url}" if url else ""
    if any(marker in title for marker in _CHALLENGE_TITLE_MARKERS):
        raise ParserError(
            f"Received bot-check/challenge page ({title!r}){location}"
        )

    lower_html = html.lower()
    suspicious_body = (
        ("ddos-guard" in lower_html and any(
            token in lower_html for token in ("check.js", "ddos-guard.net", "__ddg")
        ))
        or "verify you are human" in lower_html
    )
    if suspicious_body:
        parsed_soup = soup if soup is not None else BeautifulSoup(html, "html.parser")
        if not _has_istu_markup(parsed_soup):
            raise ParserError(
                f"Received DDoS-Guard or bot-check challenge page{location}"
            )


def _extract_shown_week_parity(soup: BeautifulSoup) -> str:
    """Extract shown week parity ('odd' / 'even' / '') from the info block."""
    for text_node in soup.find_all(string=_SHOWN_WEEK_RE):
        parent = text_node.parent
        if not isinstance(parent, Tag):
            continue

        # Check sibling element first (common label/value layout).
        sibling = parent.find_next_sibling()
        candidates: list[str] = []
        if sibling is not None:
            candidates.append(sibling.get_text(" ", strip=True))

        # Check text after "Показана неделя" inside the same element.
        parent_text = parent.get_text(" ", strip=True)
        label_match = _SHOWN_WEEK_RE.search(parent_text)
        if label_match:
            candidates.append(parent_text[label_match.end():])

        # Check compact enclosing container text after the label.
        grandparent = parent.parent
        if isinstance(grandparent, Tag):
            gp_text = grandparent.get_text(" ", strip=True)
            gp_match = _SHOWN_WEEK_RE.search(gp_text)
            if gp_match:
                candidates.append(gp_text[gp_match.end(): gp_match.end() + 40])

        for candidate in candidates:
            normalized = candidate.lower().replace("ё", "е")
            parity_match = _PARITY_WORD_RE.search(normalized)
            if parity_match:
                word = parity_match.group(1)
                # Check "нечет" before "чет" because "чет" is a substring of "нечет".
                if "нечет" in word:
                    return "odd"
                if "чет" in word:
                    return "even"
    return ""


def _extract_day_date(day_el: Tag) -> date | None:
    params = _parse_data_params(day_el.get("data-params"))
    raw_date = params.get("date", "")
    if not raw_date:
        header = day_el.select_one("h2.sch-list-day-header, .sch-list-day-header")
        if header is not None:
            header_id = str(header.get("id") or "")
            id_match = _DATE_IN_ID_RE.search(header_id)
            if id_match:
                raw_date = id_match.group(1)
            else:
                text_match = _DATE_DMY_RE.search(header.get_text(" ", strip=True))
                if text_match:
                    raw_date = text_match.group(1)

    if not raw_date:
        return None
    try:
        return datetime.strptime(raw_date.strip(), "%d.%m.%Y").date()
    except ValueError:
        logger.warning("Skipping day container with invalid date %r", raw_date)
        return None


def _extract_slot_time(slot_el: Tag) -> str | None:
    time_inner = slot_el.select_one(".sch-list-item-time-inner")
    candidates: list[str] = []
    if time_inner is not None:
        candidates.append(time_inner.get_text(" ", strip=True))

    params = _parse_data_params(slot_el.get("data-params"))
    if params.get("time"):
        candidates.append(params["time"])

    time_container = slot_el.select_one(".sch-list-item-time")
    if time_container is not None:
        candidates.append(time_container.get_text(" ", strip=True))

    for candidate in candidates:
        if not candidate:
            continue
        try:
            return normalize_time_str(candidate)
        except ValueError:
            continue
    return None


def _should_skip_card(card: Tag) -> bool:
    card_classes = set(card.get("class") or [])
    if "schcls-empty" in card_classes or "card-unactive" in card_classes:
        return True
    if card.select_one(".schcls-link-movefrom") is not None:
        return True
    if "свободно" in card.get_text(" ", strip=True).lower():
        return True
    return False


def _parse_lesson_card(
    card: Tag,
    *,
    group_id: str,
    lesson_date: date,
    time_str: str,
    parity: str,
    is_active_on_date: bool,
) -> ParsedLesson | None:
    if _should_skip_card(card):
        return None

    name_el = card.select_one(".schcls-item-name")
    subject = ""
    built_in_url = ""
    if name_el is not None:
        link_el = name_el.select_one("a.schcls-link-site")
        if link_el is None:
            link_el = card.select_one("a.schcls-link-site")
        if link_el is not None:
            href = str(link_el.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:")):
                built_in_url = urljoin(BASE_URL, href)

        name_copy = BeautifulSoup(str(name_el), "html.parser")
        for link_wrapper in name_copy.select(".schcls-item-name-link"):
            link_wrapper.decompose()
        subject = _collapse_ws(name_copy.get_text(" ", strip=True))

    if not subject:
        return None

    type_el = card.select_one(".schcls-item-distype")
    lesson_type = _collapse_ws(type_el.get_text(" ", strip=True)) if type_el else ""

    teacher = ""
    teacher_el = card.select_one(".schcls-item-prepod")
    if teacher_el is not None:
        teacher_links = [
            _collapse_ws(a.get_text(" ", strip=True))
            for a in teacher_el.select("a")
        ]
        teacher_links = [t for t in teacher_links if t]
        if teacher_links:
            teacher = ", ".join(teacher_links)
        else:
            teacher = _collapse_ws(teacher_el.get_text(" ", strip=True))

    subgroup = ""
    group_el = card.select_one(".schcls-item-group")
    if group_el is not None:
        subgroup_match = _SUBGROUP_RE.search(group_el.get_text(" ", strip=True))
        if subgroup_match:
            subgroup = _collapse_ws(subgroup_match.group(1))

    aud_el = card.select_one(".schcls-item-aud")
    room = _collapse_ws(aud_el.get_text(" ", strip=True)) if aud_el else ""

    lesson_date_iso = lesson_date.isoformat()
    # models.py DAYS_RU uses Sunday=0, Monday=1, ..., Saturday=6.
    day_of_week = (lesson_date.weekday() + 1) % 7

    raw_card_id = str(card.get("id") or "").strip()
    if raw_card_id:
        card_id = raw_card_id
    else:
        digest_input = "|".join(
            (group_id, lesson_date_iso, time_str, subject, subgroup, room)
        )
        card_id = hashlib.sha1(digest_input.encode("utf-8")).hexdigest()[:16]

    return ParsedLesson(
        card_id=card_id,
        group_id=group_id,
        lesson_date=lesson_date_iso,
        day_of_week=day_of_week,
        time=time_str,
        parity=parity,
        is_active_on_date=is_active_on_date,
        subject=subject,
        lesson_type=lesson_type,
        teacher=teacher,
        subgroup=subgroup,
        room=room,
        built_in_url=built_in_url,
        is_online=is_online_location(room, subject, built_in_url),
    )


def _sort_search_groups(groups: list[StudyGroup], query: str) -> list[StudyGroup]:
    q_norm = _collapse_ws(query).lower().replace("ё", "е")
    return sorted(
        groups,
        key=lambda g: (
            0
            if g.name.lower().replace("ё", "е") == q_norm
            else 1
            if g.name.lower().replace("ё", "е").startswith(q_norm)
            else 2,
            g.name.lower(),
            g.id,
        ),
    )


def _parse_group_link(link: Tag, *, course: int, institute_id: str) -> StudyGroup | None:
    href = str(link.get("href") or "").strip()
    id_match = _GROUP_ID_RE.search(href)
    if not id_match:
        return None
    name = _collapse_ws(link.get_text())
    if not name:
        return None
    return StudyGroup(
        id=id_match.group(1),
        name=name,
        course=course,
        institute_id=institute_id,
        url=urljoin(BASE_URL, href),
    )


def _has_group_schedule_header(soup: BeautifulSoup) -> bool:
    """Return True if the page contains .schedule-info-block and a 'Группа ...' header."""
    info_blocks = soup.select(".schedule-info-block")
    if not info_blocks:
        return False

    for block in info_blocks:
        for hdr in block.select(".info-block-header"):
            if _collapse_ws(hdr.get_text(" ", strip=True)).lower().startswith("группа "):
                return True

    for h1 in soup.select("h1"):
        if _collapse_ws(h1.get_text(" ", strip=True)).lower().startswith("группа "):
            return True

    return False


class IstuScheduleParser:
    """Async HTTP client and HTML parser for ``https://www.istu.edu/raspisanie/``."""

    def __init__(
        self,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                },
                follow_redirects=True,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> IstuScheduleParser:
        self._get_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def _fetch(
        self,
        method: str,
        url: str,
        data: dict[str, str] | None = None,
    ) -> str:
        client = self._get_client()
        for attempt in range(len(_RETRY_BACKOFFS) + 1):
            try:
                response = await client.request(method, url, data=data)
            except httpx.TransportError as exc:
                if attempt < len(_RETRY_BACKOFFS):
                    delay = _RETRY_BACKOFFS[attempt]
                    logger.warning(
                        "Transport error fetching %s (attempt %d/%d): %s; retrying in %.1fs",
                        url,
                        attempt + 1,
                        len(_RETRY_BACKOFFS) + 1,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise ParserError(f"Network error fetching {url}: {exc}") from exc

            status = response.status_code
            if status in _RETRY_STATUS_CODES:
                if attempt < len(_RETRY_BACKOFFS):
                    delay = _RETRY_BACKOFFS[attempt]
                    logger.warning(
                        "HTTP %d fetching %s (attempt %d/%d); retrying in %.1fs",
                        status,
                        url,
                        attempt + 1,
                        len(_RETRY_BACKOFFS) + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise ParserError(f"Server error HTTP {status} fetching {url}")

            if status in _BLOCK_STATUS_CODES:
                raise ParserError(
                    f"Access blocked with HTTP {status} (possible DDoS-Guard or rate limit) "
                    f"fetching {url}"
                )

            if status != 200:
                raise ParserError(f"Unexpected HTTP {status} fetching {url}")

            html = response.text
            _check_challenge_html(html, url=str(response.url))
            return html

        raise ParserError(f"Failed fetching {url}")

    @staticmethod
    def parse_institutes_html(html: str) -> list[Institute]:
        """Parse institutes from ``/raspisanie/`` HTML, deduplicated by ID."""
        soup = BeautifulSoup(html, "html.parser")
        _check_challenge_html(html, soup=soup)

        institutes: list[Institute] = []
        seen_ids: set[str] = set()
        for link in soup.select('a[href*="/raspisanie/podrazdelenie/"]'):
            href = str(link.get("href") or "").strip()
            id_match = _INSTITUTE_ID_RE.search(href)
            if not id_match:
                continue
            inst_id = id_match.group(1)
            if inst_id in seen_ids:
                continue
            name = _collapse_ws(link.get_text(" ", strip=True))
            if not name:
                continue
            seen_ids.add(inst_id)
            institutes.append(
                Institute(id=inst_id, name=name, url=urljoin(BASE_URL, href))
            )
        return institutes

    async def parse_institutes(self) -> list[Institute]:
        html = await self._fetch("GET", f"{BASE_URL}{_INSTITUTES_PATH}")
        return self.parse_institutes_html(html)

    @staticmethod
    def parse_groups_html(html: str, institute_id: str = "") -> list[StudyGroup]:
        """Parse study groups from an institute page HTML, deduplicated by ID."""
        soup = BeautifulSoup(html, "html.parser")
        _check_challenge_html(html, soup=soup)

        groups: list[StudyGroup] = []
        seen_ids: set[str] = set()

        for block in soup.select(".schd-kurs-block"):
            course = 0
            course_el = block.select_one(".schd-kurs-nuber, .schd-kurs-number")
            if course_el is not None:
                num_match = _COURSE_NUM_RE.search(course_el.get_text(" ", strip=True))
                if num_match:
                    course = int(num_match.group(1))

            link_container = block.select_one(".schd-kurs-groups") or block
            for link in link_container.select('a[href*="/raspisanie/grup/"]'):
                group = _parse_group_link(link, course=course, institute_id=institute_id)
                if group is None or group.id in seen_ids:
                    continue
                seen_ids.add(group.id)
                groups.append(group)

        # Fallback for any group links rendered outside .schd-kurs-block.
        for link in soup.select('a[href*="/raspisanie/grup/"]'):
            group = _parse_group_link(link, course=0, institute_id=institute_id)
            if group is None or group.id in seen_ids:
                continue
            seen_ids.add(group.id)
            groups.append(group)

        return groups

    async def parse_groups(self, institute_url_or_id: str) -> list[StudyGroup]:
        institute_id = extract_institute_id(institute_url_or_id)
        url = build_institute_url(institute_id)
        html = await self._fetch("GET", url)
        return self.parse_groups_html(html, institute_id=institute_id)

    @staticmethod
    def parse_search_groups_html(
        html: str,
        query: str | None = None,
    ) -> list[StudyGroup]:
        """Parse group search results HTML, merging ``<span class="search-match">``."""
        soup = BeautifulSoup(html, "html.parser")
        _check_challenge_html(html, soup=soup)

        groups: list[StudyGroup] = []
        seen_ids: set[str] = set()
        for link in soup.select('a[href*="/raspisanie/grup/"]'):
            group = _parse_group_link(link, course=0, institute_id="")
            if group is None or group.id in seen_ids:
                continue
            seen_ids.add(group.id)
            groups.append(group)

        if query and query.strip():
            return _sort_search_groups(groups, query)
        return groups

    async def search_groups(self, query: str) -> list[StudyGroup]:
        cleaned = (query or "").strip()
        if not cleaned:
            return []
        html = await self._fetch(
            "POST",
            f"{BASE_URL}{_SEARCH_PATH}",
            data={"zapros": cleaned},
        )
        groups = self.parse_search_groups_html(html)
        return _sort_search_groups(groups, cleaned)

    @staticmethod
    def parse_week_schedule_html(
        html: str,
        group_id: str,
        fallback_monday: date | None = None,
        include_inactive: bool = False,
    ) -> WeekSchedule:
        """Parse one week of ``ScheduleClassList/v2`` HTML for ``group_id``."""
        soup = BeautifulSoup(html, "html.parser")
        _check_challenge_html(html, soup=soup)

        # Rule A: reject maintenance pages, non-group pages, broken layout, and invalid group IDs.
        if not _has_group_schedule_header(soup):
            raise ParserError("Missing IRNITU group schedule header structure")

        shown_week_parity = _extract_shown_week_parity(soup)
        day_els = soup.select(".sch-list-day")
        week_containers = soup.select(".sch-list-week")

        # Rule B: distinguish genuine empty/vacation week from broken or missing schedule markup.
        if not day_els and not week_containers:
            content_root = soup.select_one("main.page-content") or soup.body or soup
            normalized_text = _collapse_ws(content_root.get_text(" ", strip=True)).lower()
            if _EMPTY_WEEK_MARKER not in normalized_text:
                raise ParserError(
                    "Page has neither schedule days nor the empty-week marker"
                )
            week_monday_date = (
                fallback_monday - timedelta(days=fallback_monday.weekday())
                if fallback_monday is not None
                else None
            )
            if not shown_week_parity and week_monday_date is not None:
                shown_week_parity = (
                    "even" if _is_even_academic_week(week_monday_date) else "odd"
                )
            return WeekSchedule(
                group_id=group_id,
                week_monday=week_monday_date.isoformat() if week_monday_date else "",
                shown_week_parity=shown_week_parity,
                lessons=[],
            )

        if week_containers and not day_els:
            raise ParserError(
                "Schedule week container found without any day containers"
            )

        lessons: list[ParsedLesson] = []
        parsed_dates: list[date] = []
        total_valid_slots = 0
        total_raw_cards = 0
        candidate_cards = 0

        for day_el in day_els:
            lesson_date = _extract_day_date(day_el)
            if lesson_date is None:
                continue
            parsed_dates.append(lesson_date)
            date_is_even = _is_even_academic_week(lesson_date)

            for slot_el in day_el.select(".sch-list-item"):
                time_str = _extract_slot_time(slot_el)
                if not time_str:
                    logger.warning(
                        "Skipping time slot without valid time on %s",
                        lesson_date.isoformat(),
                    )
                    continue
                total_valid_slots += 1

                seen_cards: set[int] = set()
                week_blocks = slot_el.select(".sch-list-item-week")
                for week_el in week_blocks:
                    week_classes = set(week_el.get("class") or [])
                    # CRITICAL IRNITU ScheduleClassList/v2 parity inversion:
                    # .week-even (top row) = odd academic week ("нечётная")
                    # .week-odd (bottom row) = even academic week ("чётная")
                    if "week-even" in week_classes:
                        parity = "odd"
                        is_active = not date_is_even
                    elif "week-odd" in week_classes:
                        parity = "even"
                        is_active = date_is_even
                    else:
                        parity = "all"
                        is_active = True

                    for card in week_el.select(".schcls-item"):
                        seen_cards.add(id(card))
                        total_raw_cards += 1
                        if not include_inactive and not is_active:
                            continue
                        if not _should_skip_card(card):
                            candidate_cards += 1
                        lesson = _parse_lesson_card(
                            card,
                            group_id=group_id,
                            lesson_date=lesson_date,
                            time_str=time_str,
                            parity=parity,
                            is_active_on_date=is_active,
                        )
                        if lesson is not None:
                            lessons.append(lesson)

                # Direct fallback for cards inside .sch-list-item-classes outside week blocks.
                fallback_containers = slot_el.select(".sch-list-item-classes") or [slot_el]
                for container in fallback_containers:
                    for card in container.select(".schcls-item"):
                        if id(card) in seen_cards:
                            continue
                        seen_cards.add(id(card))
                        total_raw_cards += 1
                        if not _should_skip_card(card):
                            candidate_cards += 1
                        lesson = _parse_lesson_card(
                            card,
                            group_id=group_id,
                            lesson_date=lesson_date,
                            time_str=time_str,
                            parity="all",
                            is_active_on_date=True,
                        )
                        if lesson is not None:
                            lessons.append(lesson)

        if not parsed_dates:
            raise ParserError("Schedule day containers found without any valid dates")
        if total_valid_slots == 0:
            raise ParserError("Schedule days found without any valid time slots")
        if total_raw_cards == 0:
            raise ParserError("Schedule slots found without any lesson cards")
        if candidate_cards > 0 and not lessons:
            raise ParserError(
                f"Found {candidate_cards} active schedule card(s) but could not parse any lesson"
            )

        earliest = min(parsed_dates)
        week_monday_date = earliest - timedelta(days=earliest.weekday())

        if not shown_week_parity:
            shown_week_parity = (
                "even" if _is_even_academic_week(week_monday_date) else "odd"
            )

        return WeekSchedule(
            group_id=group_id,
            week_monday=week_monday_date.isoformat(),
            shown_week_parity=shown_week_parity,
            lessons=lessons,
        )

    async def parse_week_schedule(
        self,
        group_url_or_id: str,
        target_date: date | None = None,
        include_inactive: bool = False,
    ) -> WeekSchedule:
        group_id = extract_group_id(group_url_or_id)
        if target_date is not None:
            fallback_monday = target_date - timedelta(days=target_date.weekday())
        else:
            today = datetime.now(_IRKUTSK_TZ).date()
            fallback_monday = today - timedelta(days=today.weekday())

        url = build_group_url(group_id, target_date=target_date)
        html = await self._fetch("GET", url)
        return self.parse_week_schedule_html(
            html,
            group_id=group_id,
            fallback_monday=fallback_monday,
            include_inactive=include_inactive,
        )
