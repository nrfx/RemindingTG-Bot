"""Telegram command and inline-callback handlers for RemindingTG-Bot."""

from __future__ import annotations

import html
import logging
import re
import time as monotonic_time
from datetime import date, datetime, time, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from academic_calendar import (
    format_week_header,
    ptb_weekday,
    resolve_timezone,
    week_monday_for,
)
from istu_parser import IstuScheduleParser, ParserError
from models import (
    DAYS_RU,
    DAYS_RU_FULL,
    DAYS_SHORT_BY_NUM,
    ChatSettings,
    ManualLesson,
    StudyGroup,
    normalize_time_str,
)
from scheduler_service import (
    LessonView,
    get_lessons_for_chat_date,
    is_chat_paused,
    sync_group_schedule,
)
from storage import ScheduleStorage

logger = logging.getLogger(__name__)

_TELEGRAM_CHUNK_LIMIT = 4000
_SYNC_COOLDOWN_SECONDS = 60.0
_MAX_SEARCH_RESULTS = 15
_WIZARD_GROUP_PAGE_SIZE = 24
_WIZARD_PAGINATE_THRESHOLD = 30
_LOOKAHEAD_DAYS = 14
_MAX_INVALID_IMPORT_LINES = 10
_MAX_CALLBACK_BYTES = 64

PRESET_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("Asia/Irkutsk", "Иркутск (UTC+8)"),
    ("Europe/Moscow", "Москва (UTC+3)"),
    ("Asia/Krasnoyarsk", "Красноярск (UTC+7)"),
    ("Asia/Novosibirsk", "Новосибирск (UTC+7)"),
    ("Asia/Yekaterinburg", "Екатеринбург (UTC+5)"),
    ("Asia/Vladivostok", "Владивосток (UTC+10)"),
    ("Europe/Samara", "Самара (UTC+4)"),
    ("Europe/Kaliningrad", "Калининград (UTC+2)"),
)

PRESET_LEADS: tuple[tuple[str, str], ...] = (
    ("15", "за 15 мин"),
    ("15,0", "15 и 0 мин"),
    ("30,5", "30 и 5 мин"),
    ("10", "за 10 мин"),
    ("5", "за 5 мин"),
    ("0", "в начале"),
)

_PARITY_ALIASES: dict[str, str] = {
    "ЧЕТ": "even",
    "ЧЁТ": "even",
    "ЧЕТНАЯ": "even",
    "ЧЁТНАЯ": "even",
    "ЧЕТН": "even",
    "ЧЁТН": "even",
    "EVEN": "even",
    "НЕЧЕТ": "odd",
    "НЕЧЁТ": "odd",
    "НЕЧЕТНАЯ": "odd",
    "НЕЧЁТНАЯ": "odd",
    "НЕЧЕТН": "odd",
    "НЕЧЁТН": "odd",
    "ODD": "odd",
    "ВСЕ": "all",
    "КАЖДАЯ": "all",
    "КАЖДУЮ": "all",
    "ALL": "all",
}

_PARITY_LABELS: dict[str, str] = {
    "even": "чётная",
    "odd": "нечётная",
    "all": "все",
}

_OVERRIDE_MODES: dict[str, str] = {
    "always": "always",
    "всегда": "always",
    "ignore": "ignore",
    "игнор": "ignore",
    "default": "default",
    "авто": "default",
    "auto": "default",
}

_OVERRIDE_BADGES: dict[str, str] = {
    "always": "🔔",
    "ignore": "🔕",
    "default": "⚙️",
}

_OVERRIDE_LABELS: dict[str, str] = {
    "always": "🔔 Всегда",
    "ignore": "🔕 Игнор",
    "default": "⚙️ Авто",
}

_DURATION_RE = re.compile(r"^(\d+)\s*[дd]?$", re.IGNORECASE)
_FIRST_CMD_RE = re.compile(r"^/import(?:@\w+)?(?:\s+|$)", re.IGNORECASE)

BOT_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Начало работы и справка"),
    BotCommand("help", "Список всех команд"),
    BotCommand("today", "Пары на сегодня"),
    BotCommand("next", "Ближайшая пара"),
    BotCommand("schedule", "Расписание на текущую неделю"),
    BotCommand("setgroup", "Привязать группу ИРНИТУ"),
    BotCommand("sync", "Обновить расписание сейчас"),
    BotCommand("ungroup", "Отвязать группу"),
    BotCommand("add", "Добавить пару вручную"),
    BotCommand("import", "Импортировать список пар"),
    BotCommand("remove", "Удалить ручную пару"),
    BotCommand("link", "Добавить ссылку к предмету"),
    BotCommand("links", "Список ссылок на предметы"),
    BotCommand("unlink", "Удалить ссылку предмета"),
    BotCommand("override", "Исключения уведомлений по предметам"),
    BotCommand("skip", "Пропустить пару один раз"),
    BotCommand("pause", "Поставить напоминания на паузу"),
    BotCommand("resume", "Возобновить напоминания"),
    BotCommand("settings", "Настройки бота"),
]


# ─────────────────────────── Helpers ────────────────────────────


def _escape_html(value: str) -> str:
    return html.escape(value or "", quote=True)


def _is_valid_http_url(value: str) -> bool:
    if not value:
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _get_storage(context: ContextTypes.DEFAULT_TYPE) -> ScheduleStorage:
    return context.application.bot_data["storage"]


def _get_parser(context: ContextTypes.DEFAULT_TYPE) -> IstuScheduleParser:
    return context.application.bot_data["parser"]


def _today_local(chat: ChatSettings) -> date:
    return datetime.now(resolve_timezone(chat.timezone)).date()


def _format_mode_badge(mode: str) -> str:
    return "🌐 Только онлайн" if mode == "online" else "📚 Все пары"


def _format_lead_minutes(leads: list[int]) -> str:
    if not leads:
        return "не заданы"
    parts = ["в начале" if m == 0 else f"за {m} мин" for m in leads]
    return ", ".join(parts)


def _format_countdown(delta: timedelta) -> str:
    total_minutes = max(0, int(delta.total_seconds() // 60))
    if total_minutes == 0:
        return "меньше минуты"
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч")
    if minutes and days == 0:
        parts.append(f"{minutes} мин")
    return "через " + " ".join(parts)


def _truncate(text: str, limit: int = 48) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _split_text_chunks(text: str, limit: int = _TELEGRAM_CHUNK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if current_lines and current_len + line_len > limit:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0
        if len(line) > limit:
            # Extremely long single line: split safely into pieces.
            for start in range(0, len(line), limit):
                chunks.append(line[start : start + limit])
            continue
        current_lines.append(line)
        current_len += line_len
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks or [text]


async def _send_chunks(
    message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    chunks = _split_text_chunks(text)
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == len(chunks) - 1 else None
        await message.reply_text(
            chunk,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )


async def _safe_edit_message(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


def _fit_cb(data: str, context: ContextTypes.DEFAULT_TYPE, prefix: str, value: str) -> str:
    """Return callback data directly if <= 64 UTF-8 bytes, else store indirect key."""
    if len(data.encode("utf-8")) <= _MAX_CALLBACK_BYTES:
        return data
    cb_map: dict[str, str] = context.application.bot_data.setdefault("cb_map", {})
    key = str(len(cb_map))
    if value not in cb_map.values():
        cb_map[key] = value
    else:
        for existing_k, existing_v in cb_map.items():
            if existing_v == value:
                key = existing_k
                break
    return f"{prefix}~{key}"


def _resolve_cb_val(context: ContextTypes.DEFAULT_TYPE, raw: str) -> str:
    if raw.startswith("~"):
        cb_map: dict[str, str] = context.application.bot_data.get("cb_map", {})
        return cb_map.get(raw[1:], raw)
    return raw


def _extract_args_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    if context.args:
        return " ".join(context.args).strip()
    msg_text = (update.effective_message.text or "").strip()
    parts = msg_text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _parse_manual_lesson_line(raw_line: str, thread_id: int | None) -> dict:
    """Parse 'ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]' into storage dict."""
    parts = raw_line.strip().split()
    if len(parts) < 3:
        raise ValueError("ожидается: ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [ссылка]")

    day_key = parts[0].upper()
    if day_key not in DAYS_RU:
        raise ValueError(f"неизвестный день «{parts[0]}» (нужно ПН..ВС)")
    day = DAYS_RU[day_key]

    try:
        time_str = normalize_time_str(parts[1])
    except ValueError as exc:
        raise ValueError(f"некорректное время «{parts[1]}»") from exc

    idx = 2
    parity = "all"
    if idx < len(parts) and parts[idx].upper() in _PARITY_ALIASES:
        parity = _PARITY_ALIASES[parts[idx].upper()]
        idx += 1

    rest = parts[idx:]
    if not rest:
        raise ValueError("не указано название пары")

    url = ""
    if rest[-1].lower().startswith(("http://", "https://")):
        candidate = rest.pop()
        if not _is_valid_http_url(candidate):
            raise ValueError("некорректная ссылка")
        url = candidate

    if not rest:
        raise ValueError("не указано название пары")

    name = " ".join(rest).strip()
    return {
        "day": day,
        "time": time_str,
        "parity": parity,
        "name": name,
        "url": url,
        "thread_id": thread_id,
    }


def _parse_lead_minutes_csv(raw: str) -> list[int]:
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not (1 <= len(tokens) <= 3):
        raise ValueError("Укажите от 1 до 3 значений через запятую (например: 15,0).")
    values: list[int] = []
    for tok in tokens:
        try:
            val = int(tok)
        except ValueError as exc:
            raise ValueError(f"«{tok}» не является целым числом.") from exc
        if not (0 <= val <= 1440):
            raise ValueError("Каждое значение должно быть от 0 до 1440 минут.")
        if val not in values:
            values.append(val)
    values.sort(reverse=True)
    return values


def _midnight_shift_warnings(time_str: str, leads: list[int]) -> list[str]:
    t = time.fromisoformat(time_str)
    lesson_mins = t.hour * 60 + t.minute
    warnings: list[str] = []
    for lead in leads:
        if lead > lesson_mins:
            rem_mins = (lesson_mins - lead) % 1440
            rh, rm = divmod(rem_mins, 60)
            warnings.append(
                f"напоминание за {lead} мин придёт накануне в {rh:02d}:{rm:02d}"
            )
    return warnings


def _format_location_badge(lv: LessonView) -> str:
    if lv.room:
        prefix = "🌐" if lv.is_online else "🚪"
        return f"{prefix} {_escape_html(lv.room)}"
    if lv.is_online:
        return "🌐 Онлайн"
    return "🏫 Очно"


def _format_lesson_entry(lv: LessonView, index: int | None = None) -> str:
    prefix = f"{index}. " if index is not None else "• "
    bell = "⏭" if lv.is_skipped else ("🔔" if lv.should_remind else "🔕")
    src_tag = " <i>[ручн.]</i>" if lv.source == "manual" else ""
    type_tag = f" ({_escape_html(lv.lesson_type)})" if lv.lesson_type else ""
    head = (
        f"{prefix}<b>{_escape_html(lv.time)}</b> {bell} "
        f"<b>{_escape_html(lv.subject)}</b>{type_tag}{src_tag}"
    )
    meta: list[str] = [_format_location_badge(lv)]
    if lv.subgroup:
        meta.append(f"👥 {_escape_html(lv.subgroup)}")
    if lv.teacher:
        meta.append(f"👤 {_escape_html(lv.teacher)}")
    if lv.is_skipped:
        meta.append("<i>пропущено</i>")
    return head + "\n   " + " · ".join(meta)


def _unique_url_buttons(lessons: list[LessonView]) -> InlineKeyboardMarkup | None:
    seen: set[str] = set()
    rows: list[list[InlineKeyboardButton]] = []
    for lv in lessons:
        url = lv.effective_url.strip()
        if not _is_valid_http_url(url) or url in seen:
            continue
        seen.add(url)
        label = f"🔗 {_truncate(lv.subject, 36)}"
        rows.append([InlineKeyboardButton(label, url=url)])
    return InlineKeyboardMarkup(rows) if rows else None


def _group_lookup(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> dict[str, str]:
    return context.application.bot_data.setdefault("group_lookup", {}).setdefault(chat_id, {})


def _render_sync_result_message(
    group_name: str,
    cur_count: int,
    next_count: int,
    prefix_note: str = "",
) -> str:
    lines: list[str] = []
    if prefix_note:
        lines.append(prefix_note)
    lines.append(
        f"✅ Расписание группы <b>{_escape_html(group_name)}</b> синхронизировано!\n"
        f"• Текущая неделя: <b>{cur_count}</b> пар\n"
        f"• Следующая неделя: <b>{next_count}</b> пар"
    )
    if cur_count == 0 or next_count == 0:
        lines.append("ℹ️ Пустая неделя сохранена как каникулы/выходные (лишних уведомлений не будет).")
    lines.append(
        "\nПо умолчанию включён режим <b>🌐 Только онлайн</b> — "
        "изменить можно в /settings."
    )
    return "\n".join(lines)


def _get_manual_remove_view(
    storage: ScheduleStorage,
    chat_id: int,
) -> tuple[str, InlineKeyboardMarkup | None]:
    lessons = storage.list_manual_lessons(chat_id)
    if not lessons:
        return "📭 Ручных пар нет.", None
    rows: list[list[InlineKeyboardButton]] = []
    for i, ml in enumerate(lessons, start=1):
        day_short = DAYS_SHORT_BY_NUM.get(ml.day, "?")
        label = _truncate(f"🗑 {i}. {day_short} {ml.time} — {ml.name}", 58)
        rows.append([InlineKeyboardButton(label, callback_data=f"del:{ml.id}")])
    text = (
        "🗑 <b>Удаление ручной пары</b>\n\n"
        "Нажмите на пару, которую хотите удалить:"
    )
    return text, InlineKeyboardMarkup(rows)


def _build_settings_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup]:
    paused, pause_label = is_chat_paused(storage, chat, _today_local(chat))
    group_line = _escape_html(chat.group_name) if chat.group_name else "не привязана (/setgroup)"
    thread_line = f"привязан (ID {chat.thread_id})" if chat.thread_id is not None else "общий чат"
    pause_line = f"активна ({pause_label})" if paused else "выкл"

    text = (
        "⚙️ <b>Настройки чата</b>\n\n"
        f"👥 <b>Группа:</b> {group_line}\n"
        f"🔔 <b>Режим:</b> {_format_mode_badge(chat.notify_mode)}\n"
        f"⏰ <b>Напоминания:</b> {_format_lead_minutes(chat.reminder_minutes)}\n"
        f"🕐 <b>Часовой пояс:</b> <code>{_escape_html(chat.timezone)}</code>\n"
        f"📌 <b>Топик:</b> {thread_line}\n"
        f"⏸ <b>Пауза:</b> {pause_line}"
    )

    mode_btn = InlineKeyboardButton(
        f"Режим: {_format_mode_badge(chat.notify_mode)}",
        callback_data="set:mode",
    )

    current_csv = ",".join(str(m) for m in chat.reminder_minutes)
    lead_rows: list[list[InlineKeyboardButton]] = []
    for row_start in range(0, len(PRESET_LEADS), 3):
        row: list[InlineKeyboardButton] = []
        for csv_val, label in PRESET_LEADS[row_start : row_start + 3]:
            prefix = "✅ " if csv_val == current_csv else ""
            row.append(
                InlineKeyboardButton(
                    f"{prefix}{label}",
                    callback_data=f"set:lead:{csv_val}",
                )
            )
        lead_rows.append(row)

    topic_row = [InlineKeyboardButton("📌 Привязать топик", callback_data="set:thread")]
    if chat.thread_id is not None:
        topic_row.append(InlineKeyboardButton("✖ Сбросить топик", callback_data="set:thread_clr"))

    keyboard = [
        [mode_btn],
        *lead_rows,
        [
            InlineKeyboardButton("🕐 Часовой пояс", callback_data="set:tzmenu"),
            InlineKeyboardButton("🎯 Исключения", callback_data="set:ovr"),
        ],
        [InlineKeyboardButton("⏸ Пауза", callback_data="set:pause")],
        topic_row,
    ]
    return text, InlineKeyboardMarkup(keyboard)


def _build_tz_menu(current_tz: str) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    for start in range(0, len(PRESET_TIMEZONES), 2):
        row: list[InlineKeyboardButton] = []
        for idx in range(start, min(start + 2, len(PRESET_TIMEZONES))):
            tz_name, tz_label = PRESET_TIMEZONES[idx]
            prefix = "✅ " if tz_name == current_tz else ""
            row.append(
                InlineKeyboardButton(f"{prefix}{tz_label}", callback_data=f"set:tz:{idx}")
            )
        rows.append(row)
    rows.append([InlineKeyboardButton("← Назад", callback_data="set:back")])
    text = (
        "🕐 <b>Выберите часовой пояс</b>\n\n"
        f"Текущий: <code>{_escape_html(current_tz)}</code>\n"
        "Любой другой пояс IANA можно задать командой:\n"
        "<code>/settings tz Europe/Berlin</code>"
    )
    return text, InlineKeyboardMarkup(rows)


def _get_override_subjects(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> list[str]:
    subjects: list[str] = list(storage.list_known_subjects(chat_id))
    seen_lower = {s.lower() for s in subjects}
    for _, display, _ in storage.get_subject_overrides(chat_id):
        if display.lower() not in seen_lower:
            subjects.append(display)
            seen_lower.add(display.lower())
    context.application.bot_data.setdefault("ovr_subjects", {})[chat_id] = subjects
    return subjects


def _build_override_list_view(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
    subjects = _get_override_subjects(storage, context, chat_id)
    if not subjects:
        text = (
            "🎯 <b>Исключения уведомлений</b>\n\n"
            "Пока нет известных предметов. Привяжите группу (/setgroup) "
            "или добавьте ручную пару (/add)."
        )
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("← К настройкам", callback_data="set:back")]]
        )
        return text, markup

    rows: list[list[InlineKeyboardButton]] = []
    for idx, subj in enumerate(subjects[:40]):
        mode = storage.get_subject_override(chat_id, subj) or "default"
        badge = _OVERRIDE_BADGES.get(mode, "⚙️")
        label = _truncate(f"{badge} {subj}", 52)
        rows.append([InlineKeyboardButton(label, callback_data=f"ovr:{idx}")])
    rows.append([InlineKeyboardButton("← К настройкам", callback_data="set:back")])
    text = (
        "🎯 <b>Исключения уведомлений по предметам</b>\n\n"
        "🔔 Всегда — напоминать даже в режиме «Только онлайн»\n"
        "🔕 Игнор — не напоминать никогда\n"
        "⚙️ Авто — по общему режиму чата\n\n"
        "Выберите предмет:"
    )
    return text, InlineKeyboardMarkup(rows)


def _build_override_subject_view(
    storage: ScheduleStorage,
    chat_id: int,
    idx: int,
    subject: str,
) -> tuple[str, InlineKeyboardMarkup]:
    current_mode = storage.get_subject_override(chat_id, subject) or "default"
    text = (
        f"🎯 <b>{_escape_html(subject)}</b>\n\n"
        f"Текущий режим: <b>{_OVERRIDE_LABELS.get(current_mode, '⚙️ Авто')}</b>"
    )
    buttons = []
    for mode_key in ("always", "ignore", "default"):
        prefix = "✅ " if mode_key == current_mode else ""
        buttons.append(
            InlineKeyboardButton(
                f"{prefix}{_OVERRIDE_LABELS[mode_key]}",
                callback_data=f"ovr:set:{idx}:{mode_key}",
            )
        )
    markup = InlineKeyboardMarkup(
        [
            buttons,
            [InlineKeyboardButton("← К списку предметов", callback_data="set:ovr")],
        ]
    )
    return text, markup


def _build_pause_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup]:
    paused, label = is_chat_paused(storage, chat, _today_local(chat))
    if paused:
        status = f"⏸ Напоминания <b>на паузе</b> ({label})."
    else:
        status = "▶️ Напоминания сейчас <b>активны</b>."

    text = (
        f"{status}\n\n"
        "Выберите действие или укажите дату:\n"
        "<code>/pause 15.01.2027</code> · <code>/pause 7д</code> · <code>/resume</code>"
    )
    rows = [
        [
            InlineKeyboardButton("⏸ Бессрочно", callback_data="p:indef"),
            InlineKeyboardButton("⏸ На 7 дней", callback_data="p:7"),
        ],
        [InlineKeyboardButton("⏸ На 14 дней", callback_data="p:14")],
    ]
    if paused:
        rows.append([InlineKeyboardButton("▶️ Возобновить", callback_data="p:off")])
    rows.append([InlineKeyboardButton("← К настройкам", callback_data="set:back")])
    return text, InlineKeyboardMarkup(rows)


def _compute_skip_candidates(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> list[tuple[str, str, str]]:
    today = _today_local(chat)
    candidates: list[tuple[str, str, str]] = []
    for offset in range(_LOOKAHEAD_DAYS + 1):
        target_date = today + timedelta(days=offset)
        lessons = [
            lv
            for lv in get_lessons_for_chat_date(storage, chat, target_date)
            if lv.should_remind and not lv.is_skipped
        ]
        if lessons:
            for lv in lessons:
                label = f"{lv.time} — {lv.subject}"
                candidates.append((lv.occurrence_key, target_date.isoformat(), label))
            break
    return candidates


def _build_skip_view(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup | None]:
    today = _today_local(chat)
    candidates = _compute_skip_candidates(storage, chat)
    active_skips = storage.list_skips(chat.chat_id, from_date=today.isoformat())

    context.application.bot_data.setdefault("skip_candidates", {})[chat.chat_id] = candidates
    context.application.bot_data.setdefault("skip_active", {})[chat.chat_id] = active_skips

    rows: list[list[InlineKeyboardButton]] = []
    for idx, (_, date_iso, label) in enumerate(candidates[:20]):
        ddmm = date.fromisoformat(date_iso).strftime("%d.%m")
        btn_label = _truncate(f"⏭ {ddmm} {label}", 56)
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"skip:add:{idx}")])

    for idx, (_, date_iso, label) in enumerate(active_skips[:20]):
        ddmm = date.fromisoformat(date_iso).strftime("%d.%m")
        disp = label or "пара"
        btn_label = _truncate(f"↩️ Вернуть: {ddmm} {disp}", 56)
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"skip:del:{idx}")])

    lines = ["⏭ <b>Разовый пропуск пары</b>"]
    if candidates:
        cand_date = date.fromisoformat(candidates[0][1]).strftime("%d.%m.%Y")
        lines.append(f"\nНажмите, чтобы пропустить пару ({cand_date}):")
    else:
        lines.append("\nНет ближайших напоминаний для пропуска.")
    if active_skips:
        lines.append(f"Активных пропусков: <b>{len(active_skips)}</b> (можно вернуть ниже).")
    return "\n".join(lines), InlineKeyboardMarkup(rows) if rows else None


def _build_links_view(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> tuple[str, InlineKeyboardMarkup | None]:
    links = storage.get_subject_links(chat_id)
    context.application.bot_data.setdefault("link_keys", {})[chat_id] = [
        (key, display) for key, display, _ in links
    ]
    if not links:
        return (
            "🔗 Сохранённых ссылок пока нет.\n"
            "Добавить: <code>/link Предмет https://...</code>",
            None,
        )

    lines = ["🔗 <b>Ссылки на предметы</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []
    for idx, (_, display, url) in enumerate(links):
        lines.append(f"{idx + 1}. <b>{_escape_html(display)}</b>\n   {_escape_html(url)}")
        rows.append(
            [
                InlineKeyboardButton(
                    _truncate(f"🗑 {display}", 52),
                    callback_data=f"lnk:del:{idx}",
                )
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _load_wizard_institutes(
    storage: ScheduleStorage,
    parser: IstuScheduleParser,
):
    institutes = storage.get_institutes_cache(max_age_hours=168)
    if not institutes:
        institutes = await parser.parse_institutes()
        if institutes:
            storage.save_institutes_cache(institutes)
    return institutes


async def _load_wizard_groups(
    storage: ScheduleStorage,
    parser: IstuScheduleParser,
    inst_id: str,
) -> list[StudyGroup]:
    groups = storage.get_groups_cache(inst_id, max_age_hours=72)
    if not groups:
        groups = await parser.parse_groups(inst_id)
        if groups:
            storage.save_groups_cache(groups, inst_id)
    return groups


def _build_wizard_institutes_markup(
    institutes,
    context: ContextTypes.DEFAULT_TYPE,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for inst in institutes:
        cb = _fit_cb(f"wiz:i:{inst.id}", context, "wiz:i:", inst.id)
        rows.append([InlineKeyboardButton(_truncate(inst.name, 54), callback_data=cb)])
    return InlineKeyboardMarkup(rows)


def _build_wizard_courses_markup(
    inst_id: str,
    groups: list[StudyGroup],
    context: ContextTypes.DEFAULT_TYPE,
) -> InlineKeyboardMarkup:
    courses = sorted({g.course for g in groups})
    rows: list[list[InlineKeyboardButton]] = []
    for start in range(0, len(courses), 3):
        row: list[InlineKeyboardButton] = []
        for course in courses[start : start + 3]:
            raw_cb = f"wiz:c:{inst_id}:{course}"
            cb = _fit_cb(raw_cb, context, f"wiz:c:", f"{inst_id}:{course}")
            row.append(InlineKeyboardButton(f"{course} курс", callback_data=cb))
        rows.append(row)
    rows.append([InlineKeyboardButton("← Институты", callback_data="wiz:back")])
    return InlineKeyboardMarkup(rows)


def _build_wizard_groups_markup(
    inst_id: str,
    course: int,
    groups: list[StudyGroup],
    page: int,
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[str, InlineKeyboardMarkup]:
    filtered = sorted(
        (g for g in groups if g.course == course),
        key=lambda g: g.name,
    )
    lookup = _group_lookup(context, chat_id)
    for g in filtered:
        lookup[g.id] = g.name

    paginate = len(filtered) > _WIZARD_PAGINATE_THRESHOLD
    if paginate:
        total_pages = (len(filtered) + _WIZARD_GROUP_PAGE_SIZE - 1) // _WIZARD_GROUP_PAGE_SIZE
        page = max(0, min(page, total_pages - 1))
        start_idx = page * _WIZARD_GROUP_PAGE_SIZE
        shown = filtered[start_idx : start_idx + _WIZARD_GROUP_PAGE_SIZE]
    else:
        total_pages = 1
        page = 0
        shown = filtered

    rows: list[list[InlineKeyboardButton]] = []
    for start in range(0, len(shown), 2):
        row: list[InlineKeyboardButton] = []
        for g in shown[start : start + 2]:
            cb = _fit_cb(f"wiz:g:{g.id}", context, "wiz:g:", g.id)
            row.append(InlineKeyboardButton(_truncate(g.name, 26), callback_data=cb))
        rows.append(row)

    if paginate and total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            prev_cb = _fit_cb(
                f"wiz:p:{inst_id}:{course}:{page - 1}",
                context,
                "wiz:p:",
                f"{inst_id}:{course}:{page - 1}",
            )
            nav_row.append(InlineKeyboardButton("◀️", callback_data=prev_cb))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page + 1 < total_pages:
            next_cb = _fit_cb(
                f"wiz:p:{inst_id}:{course}:{page + 1}",
                context,
                "wiz:p:",
                f"{inst_id}:{course}:{page + 1}",
            )
            nav_row.append(InlineKeyboardButton("▶️", callback_data=next_cb))
        rows.append(nav_row)

    back_cb = _fit_cb(f"wiz:i:{inst_id}", context, "wiz:i:", inst_id)
    rows.append([InlineKeyboardButton("← Курсы", callback_data=back_cb)])

    header = f"👥 <b>Шаг 3 из 3: выберите группу ({course} курс)</b>"
    if paginate and total_pages > 1:
        header += f"\nСтраница {page + 1} из {total_pages}"
    return header, InlineKeyboardMarkup(rows)


async def _bind_and_sync_group(
    storage: ScheduleStorage,
    parser: IstuScheduleParser,
    chat: ChatSettings,
    group_id: str,
    group_name: str,
) -> str:
    storage.update_chat_settings(chat.chat_id, group_id=group_id, group_name=group_name)
    today = _today_local(chat)
    try:
        cur_count, next_count = await sync_group_schedule(parser, storage, group_id, today)
    except ParserError as exc:
        logger.warning("Initial sync failed for group %s: %s", group_id, exc)
        return (
            f"✅ Группа <b>{_escape_html(group_name)}</b> привязана, "
            "но не удалось сразу загрузить расписание.\n"
            f"Причина: {_escape_html(str(exc))}\n"
            "Попробуйте позже командой /sync."
        )
    return _render_sync_result_message(group_name, cur_count, next_count)


# ─────────────────────────── Commands ───────────────────────────


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    storage.reactivate_chat(update.effective_chat.id)

    text = (
        "👋 <b>Привет! Я бот-напоминалка о парах ИРНИТУ.</b>\n\n"
        "🔄 <b>Автосинхронизация с сайтом:</b>\n"
        "• /setgroup [группа] — привязать группу ИРНИТУ\n"
        "• /sync — обновить расписание сейчас\n"
        "• /ungroup — отвязать группу\n\n"
        "✍️ <b>Ручное расписание:</b>\n"
        "• /add ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [ссылка]\n"
        "• /import — добавить несколько пар сразу\n"
        "• /remove [номер] — удалить ручную пару\n\n"
        "📅 <b>Просмотр:</b>\n"
        "• /today — пары на сегодня\n"
        "• /next — ближайшая пара\n"
        "• /schedule — расписание на текущую неделю\n\n"
        "⚙️ <b>Настройки и ссылки:</b>\n"
        "• /settings — режим (онлайн/все), таймзона, топик, за сколько минут\n"
        "• /link Предмет https://... — привязать ссылку к предмету\n"
        "• /links · /unlink Предмет — управление ссылками\n"
        "• /override — исключения уведомлений по предметам\n\n"
        "⏸ <b>Пропуски и пауза:</b>\n"
        "• /skip [номер] — пропустить пару один раз\n"
        "• /pause [ДД.ММ.ГГГГ | 7д | off] · /resume — пауза напоминаний"
    )
    await update.effective_message.reply_text(
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    today = _today_local(chat)

    paused, pause_label = is_chat_paused(storage, chat, today)
    day_full = DAYS_RU_FULL.get(ptb_weekday(today), "")
    lines = [
        f"📅 <b>{_escape_html(format_week_header(today))}</b>",
        f"<b>{_escape_html(day_full)}, {today.strftime('%d.%m.%Y')}</b>",
    ]
    if paused:
        lines.append(f"⏸ <i>Напоминания на паузе ({_escape_html(pause_label or '')}).</i>")

    if chat.group_id:
        synced, count, _ = storage.is_week_synced(
            chat.group_id, week_monday_for(today).isoformat()
        )
        if synced and count == 0:
            sync_note = "каникулы / пустая неделя"
        elif synced:
            sync_note = "синхронизировано"
        else:
            sync_note = "резерв из кэша"
        lines.append(
            f"👥 {_escape_html(chat.group_name or chat.group_id)} · "
            f"{_format_mode_badge(chat.notify_mode)} · <i>{sync_note}</i>"
        )
    else:
        lines.append(f"{_format_mode_badge(chat.notify_mode)} · <i>группа не привязана (/setgroup)</i>")

    lessons = get_lessons_for_chat_date(storage, chat, today)
    lines.append("")
    if not lessons:
        lines.append("🎉 Сегодня пар нет!")
        await _send_chunks(update.effective_message, "\n".join(lines))
        return

    for idx, lv in enumerate(lessons, start=1):
        lines.append(_format_lesson_entry(lv, idx))

    markup = _unique_url_buttons(lessons)
    await _send_chunks(update.effective_message, "\n".join(lines), reply_markup=markup)


async def cmd_next(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    tz = resolve_timezone(chat.timezone)
    now_local = datetime.now(tz)
    today = now_local.date()
    paused, pause_label = is_chat_paused(storage, chat, today)

    next_reminded: tuple[LessonView, date, datetime] | None = None
    next_any: tuple[LessonView, date, datetime] | None = None

    for offset in range(_LOOKAHEAD_DAYS + 1):
        target_date = today + timedelta(days=offset)
        for lv in get_lessons_for_chat_date(storage, chat, target_date):
            try:
                lesson_t = time.fromisoformat(lv.time)
            except ValueError:
                continue
            lesson_dt = datetime.combine(target_date, lesson_t, tzinfo=tz)
            if lesson_dt <= now_local:
                continue
            if lv.is_skipped:
                continue
            if next_any is None:
                next_any = (lv, target_date, lesson_dt)
            if lv.should_remind:
                next_reminded = (lv, target_date, lesson_dt)
                break
        if next_reminded is not None:
            break

    header_lines: list[str] = []
    if paused:
        header_lines.append(f"⏸ <i>Напоминания на паузе ({_escape_html(pause_label or '')}).</i>\n")

    chosen = next_reminded or next_any
    if chosen is None:
        header_lines.append(f"📭 В ближайшие {_LOOKAHEAD_DAYS} дней пар не найдено.")
        if not chat.group_id:
            header_lines.append("Можно привязать группу командой /setgroup или добавить пару через /add.")
        await update.effective_message.reply_text(
            "\n".join(header_lines),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    lv, target_date, lesson_dt = chosen
    day_name = DAYS_RU_FULL.get(ptb_weekday(target_date), "")
    delta_days = (target_date - today).days
    if delta_days == 0:
        when_label = f"сегодня ({target_date.strftime('%d.%m')})"
    elif delta_days == 1:
        when_label = f"завтра ({target_date.strftime('%d.%m')})"
    else:
        when_label = f"{day_name}, {target_date.strftime('%d.%m.%Y')}"

    countdown = _format_countdown(lesson_dt - now_local)
    lines = list(header_lines)
    if next_reminded is None:
        lines.append(
            "🔕 <b>Ближайших пар с напоминанием нет</b> "
            "(ниже ближайшая пара без уведомления):\n"
        )
    else:
        lines.append("⏭ <b>Ближайшая пара</b>\n")

    lines.append(f"📅 {_escape_html(when_label)} в <b>{_escape_html(lv.time)}</b> ({countdown})")
    type_tag = f" ({_escape_html(lv.lesson_type)})" if lv.lesson_type else ""
    lines.append(f"📘 <b>{_escape_html(lv.subject)}</b>{type_tag}")
    lines.append(_format_location_badge(lv))
    if lv.subgroup:
        lines.append(f"👥 {_escape_html(lv.subgroup)}")
    if lv.teacher:
        lines.append(f"👤 {_escape_html(lv.teacher)}")

    markup: InlineKeyboardMarkup | None = None
    if _is_valid_http_url(lv.effective_url):
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔗 Подключиться", url=lv.effective_url.strip())]]
        )

    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    today = _today_local(chat)
    monday = week_monday_for(today)
    paused, pause_label = is_chat_paused(storage, chat, today)

    lines = [f"🗓 <b>{_escape_html(format_week_header(today))}</b>"]
    if paused:
        lines.append(f"⏸ <i>Напоминания на паузе ({_escape_html(pause_label or '')}).</i>")

    if chat.group_id:
        synced, count, _ = storage.is_week_synced(chat.group_id, monday.isoformat())
        if synced and count == 0:
            sync_note = "каникулы / пустая неделя"
        elif synced:
            sync_note = f"синхронизировано ({count} пар)"
        else:
            sync_note = "резерв из кэша"
        lines.append(
            f"👥 {_escape_html(chat.group_name or chat.group_id)} · "
            f"{_format_mode_badge(chat.notify_mode)} · <i>{sync_note}</i>"
        )
    else:
        lines.append(f"{_format_mode_badge(chat.notify_mode)} · <i>группа не привязана (/setgroup)</i>")

    has_any = False
    for offset in range(7):
        day_date = monday + timedelta(days=offset)
        lessons = get_lessons_for_chat_date(storage, chat, day_date)
        if not lessons:
            continue
        has_any = True
        day_full = DAYS_RU_FULL.get(ptb_weekday(day_date), "")
        lines.append(f"\n<b>— {day_full}, {day_date.strftime('%d.%m')} —</b>")
        for lv in lessons:
            lines.append(_format_lesson_entry(lv))

    if not has_any:
        lines.append("\n🎉 На этой неделе пар нет!")

    manual_lessons = storage.list_manual_lessons(chat_id)
    markup = (
        InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑 Удалить ручную пару", callback_data="rm:open")]]
        )
        if manual_lessons
        else None
    )
    await _send_chunks(update.effective_message, "\n".join(lines), reply_markup=markup)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    raw = _extract_args_text(update, context)
    if not raw:
        await update.effective_message.reply_text(
            "Использование:\n"
            "<code>/add ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]</code>\n\n"
            "Пример:\n"
            "<code>/add ПН 08:15 ЧЕТ Высшая математика https://telemost.yandex.ru/...</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    thread_id = getattr(update.effective_message, "message_thread_id", None)
    try:
        parsed = _parse_manual_lesson_line(raw, thread_id)
    except ValueError as exc:
        await update.effective_message.reply_text(
            f"❌ Ошибка: {_escape_html(str(exc))}\n\n"
            "Формат: <code>/add ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    ml = storage.add_manual_lesson(
        chat_id=chat_id,
        day=parsed["day"],
        time_str=parsed["time"],
        parity=parsed["parity"],
        name=parsed["name"],
        url=parsed["url"],
        thread_id=parsed["thread_id"],
    )
    day_short = DAYS_SHORT_BY_NUM.get(ml.day, "?")
    parity_label = _PARITY_LABELS.get(ml.parity, ml.parity)
    lines = [
        "✅ <b>Пара добавлена!</b>\n",
        f"• <b>{day_short} {_escape_html(ml.time)}</b> ({parity_label}) — "
        f"{_escape_html(ml.name)}",
    ]
    if ml.url:
        lines.append(f"• Ссылка: {_escape_html(ml.url)}")
    if ml.thread_id is not None:
        lines.append(f"• Топик: ID {ml.thread_id}")
    warnings = _midnight_shift_warnings(ml.time, chat.reminder_minutes)
    for w in warnings:
        lines.append(f"⚠️ {_escape_html(w)}")

    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def cmd_import(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    text = update.effective_message.text or ""
    raw_lines = text.splitlines()
    candidate_lines: list[tuple[int, str]] = []
    for idx, line in enumerate(raw_lines, start=1):
        stripped = line.strip()
        if idx == 1 and _FIRST_CMD_RE.match(stripped):
            remainder = _FIRST_CMD_RE.sub("", stripped, count=1).strip()
            if remainder:
                candidate_lines.append((idx, remainder))
            continue
        if stripped:
            candidate_lines.append((idx, stripped))

    if not candidate_lines:
        await update.effective_message.reply_text(
            "Отправьте список пар со следующей строки после <code>/import</code>:\n\n"
            "<code>/import\n"
            "ПН 08:15 ЧЕТ Матан https://telemost.yandex.ru/...\n"
            "СР 10:00 Физика</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    thread_id = getattr(update.effective_message, "message_thread_id", None)
    valid_items: list[dict] = []
    errors: list[str] = []

    for line_no, raw_line in candidate_lines:
        try:
            valid_items.append(_parse_manual_lesson_line(raw_line, thread_id))
        except ValueError as exc:
            errors.append(
                f"Строка {line_no}: <code>{_escape_html(_truncate(raw_line, 40))}</code> — "
                f"{_escape_html(str(exc))}"
            )

    added: list[ManualLesson] = []
    if valid_items:
        added = storage.bulk_add_manual_lessons(chat_id, valid_items)

    lines = [f"📥 Импортировано пар: <b>{len(added)}</b>"]
    if errors:
        lines.append(f"\n⚠️ Пропущено строк с ошибками: <b>{len(errors)}</b>")
        lines.extend(errors[:_MAX_INVALID_IMPORT_LINES])
        if len(errors) > _MAX_INVALID_IMPORT_LINES:
            lines.append(f"…и ещё {len(errors) - _MAX_INVALID_IMPORT_LINES}")

    await _send_chunks(update.effective_message, "\n".join(lines))


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    arg = _extract_args_text(update, context)
    if not arg:
        text, markup = _get_manual_remove_view(storage, chat_id)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return

    lessons = storage.list_manual_lessons(chat_id)
    if not lessons:
        await update.effective_message.reply_text("📭 Ручных пар нет.")
        return

    try:
        num = int(arg)
    except ValueError:
        await update.effective_message.reply_text(
            "Укажите номер пары из списка (например: <code>/remove 1</code>) или вызовите /remove без аргументов.",
            parse_mode="HTML",
        )
        return

    if not (1 <= num <= len(lessons)):
        await update.effective_message.reply_text(
            f"❌ Неверный номер. Доступно: от 1 до {len(lessons)}."
        )
        return

    target = lessons[num - 1]
    removed = storage.remove_manual_lesson_by_id(chat_id, target.id)
    if not removed:
        await update.effective_message.reply_text("❌ Не удалось найти эту пару.")
        return

    day_short = DAYS_SHORT_BY_NUM.get(removed.day, "?")
    await update.effective_message.reply_text(
        f"🗑 Удалена пара: <b>{day_short} {_escape_html(removed.time)} — {_escape_html(removed.name)}</b>",
        parse_mode="HTML",
    )


async def cmd_setgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    parser = _get_parser(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    query = _extract_args_text(update, context)
    if query:
        try:
            matches = await parser.search_groups(query)
        except ParserError as exc:
            await update.effective_message.reply_text(
                f"❌ Не удалось выполнить поиск на сайте ИРНИТУ: {_escape_html(str(exc))}\n"
                "Попробуйте позже или выберите группу через /setgroup.",
                parse_mode="HTML",
            )
            return

        if not matches:
            await update.effective_message.reply_text(
                f"🔍 Группа «{_escape_html(query)}» не найдена.\n"
                "Вызовите /setgroup без аргументов, чтобы выбрать через меню.",
                parse_mode="HTML",
            )
            return

        query_norm = query.strip().lower()
        exact = [g for g in matches if g.name.strip().lower() == query_norm]
        if exact:
            chosen = exact[0]
            msg = await _bind_and_sync_group(storage, parser, chat, chosen.id, chosen.name)
            await update.effective_message.reply_text(msg, parse_mode="HTML")
            return

        shown = matches[:_MAX_SEARCH_RESULTS]
        lookup = _group_lookup(context, chat_id)
        rows: list[list[InlineKeyboardButton]] = []
        for g in shown:
            lookup[g.id] = g.name
            cb = _fit_cb(f"sg:{g.id}", context, "sg:", g.id)
            btn_text = f"{g.name} ({g.course} курс)" if g.course else g.name
            rows.append([InlineKeyboardButton(_truncate(btn_text, 48), callback_data=cb)])

        await update.effective_message.reply_text(
            f"🔍 Найдено групп: <b>{len(matches)}</b>. Выберите нужную:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    try:
        institutes = await _load_wizard_institutes(storage, parser)
    except ParserError as exc:
        await update.effective_message.reply_text(
            f"❌ Не удалось загрузить список институтов: {_escape_html(str(exc))}",
            parse_mode="HTML",
        )
        return

    if not institutes:
        await update.effective_message.reply_text("❌ Список институтов пуст. Попробуйте позже.")
        return

    markup = _build_wizard_institutes_markup(institutes, context)
    await update.effective_message.reply_text(
        "🏫 <b>Шаг 1 из 3: выберите институт</b>",
        parse_mode="HTML",
        reply_markup=markup,
    )


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    parser = _get_parser(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    if not chat.group_id:
        await update.effective_message.reply_text(
            "Группа не привязана. Сначала выполните /setgroup."
        )
        return

    cooldowns: dict[int, float] = context.application.bot_data.setdefault("sync_cooldowns", {})
    now_mono = monotonic_time.monotonic()
    last_sync = cooldowns.get(chat_id)
    if last_sync is not None and (now_mono - last_sync) < _SYNC_COOLDOWN_SECONDS:
        wait_sec = int(_SYNC_COOLDOWN_SECONDS - (now_mono - last_sync)) + 1
        await update.effective_message.reply_text(
            f"⏳ Обновлять расписание можно раз в минуту. Подождите ещё <b>{wait_sec} сек</b>.",
            parse_mode="HTML",
        )
        return

    cooldowns[chat_id] = now_mono
    today = _today_local(chat)
    try:
        cur_count, next_count = await sync_group_schedule(parser, storage, chat.group_id, today)
    except ParserError as exc:
        await update.effective_message.reply_text(
            f"❌ Ошибка синхронизации: {_escape_html(str(exc))}\n"
            "Кэшированное расписание сохранено.",
            parse_mode="HTML",
        )
        return

    text = _render_sync_result_message(
        chat.group_name or chat.group_id,
        cur_count,
        next_count,
    )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def cmd_ungroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    storage.clear_group_for_chat(chat_id)
    await update.effective_message.reply_text(
        "✅ Группа отвязана. Ручные пары и сохранённые ссылки остались без изменений."
    )


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    raw = _extract_args_text(update, context)
    if not raw:
        links = storage.get_subject_links(chat_id)
        known = storage.list_known_subjects(chat_id)
        lines = ["🔗 <b>Ссылки на предметы</b>"]
        if links:
            lines.append("\nСохранённые:")
            for _, display, url in links:
                lines.append(f"• <b>{_escape_html(display)}</b> — {_escape_html(url)}")
        else:
            lines.append("\nСохранённых ссылок пока нет.")
        if known:
            sample = ", ".join(_escape_html(s) for s in known[:12])
            lines.append(f"\nИзвестные предметы: {sample}")
        lines.append(
            "\nПример:\n<code>/link Высшая математика https://telemost.yandex.ru/...</code>"
        )
        await _send_chunks(update.effective_message, "\n".join(lines))
        return

    tokens = raw.split()
    if len(tokens) < 2:
        await update.effective_message.reply_text(
            "Формат: <code>/link Предмет https://...</code>",
            parse_mode="HTML",
        )
        return

    url = tokens[-1].strip()
    subject_name = " ".join(tokens[:-1]).strip()
    if not _is_valid_http_url(url) or not subject_name:
        await update.effective_message.reply_text(
            "❌ Укажите название предмета и корректную ссылку (http:// или https://).\n"
            "Пример: <code>/link Матан https://telemost.yandex.ru/...</code>",
            parse_mode="HTML",
        )
        return

    storage.set_subject_link(chat_id, subject_name, url)
    await update.effective_message.reply_text(
        f"✅ Ссылка сохранена для предмета <b>{_escape_html(subject_name)}</b>.",
        parse_mode="HTML",
    )


async def cmd_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    text, markup = _build_links_view(storage, context, chat_id)
    await _send_chunks(update.effective_message, text, reply_markup=markup)


async def cmd_unlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    subject_name = _extract_args_text(update, context)
    if not subject_name:
        await update.effective_message.reply_text(
            "Использование: <code>/unlink Предмет</code>",
            parse_mode="HTML",
        )
        return

    removed = storage.remove_subject_link(chat_id, subject_name)
    if removed:
        await update.effective_message.reply_text(
            f"🗑 Ссылка для предмета <b>{_escape_html(subject_name)}</b> удалена.",
            parse_mode="HTML",
        )
    else:
        await update.effective_message.reply_text(
            f"❌ Ссылка для предмета «{_escape_html(subject_name)}» не найдена.",
            parse_mode="HTML",
        )


async def cmd_override(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    raw = _extract_args_text(update, context)
    if not raw:
        text, markup = _build_override_list_view(storage, context, chat_id)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    tokens = raw.split()
    if len(tokens) < 2:
        await update.effective_message.reply_text(
            "Формат: <code>/override Предмет always|ignore|default</code>\n"
            "Или вызовите /override без аргументов для меню.",
            parse_mode="HTML",
        )
        return

    mode_key = _OVERRIDE_MODES.get(tokens[-1].lower())
    subject_name = " ".join(tokens[:-1]).strip()
    if not mode_key or not subject_name:
        await update.effective_message.reply_text(
            "❌ Режим должен быть <code>always</code>, <code>ignore</code> или <code>default</code>.",
            parse_mode="HTML",
        )
        return

    storage.set_subject_override(chat_id, subject_name, mode_key)
    await update.effective_message.reply_text(
        f"✅ Для <b>{_escape_html(subject_name)}</b> установлен режим: "
        f"<b>{_OVERRIDE_LABELS[mode_key]}</b>.",
        parse_mode="HTML",
    )


async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    arg = _extract_args_text(update, context)
    if not arg:
        text, markup = _build_skip_view(storage, context, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    today = _today_local(chat)
    lessons = get_lessons_for_chat_date(storage, chat, today)
    if not lessons:
        await update.effective_message.reply_text("Сегодня пар нет — пропускать нечего.")
        return

    try:
        num = int(arg)
    except ValueError:
        await update.effective_message.reply_text(
            "Укажите номер пары из /today (например: <code>/skip 1</code>) или вызовите /skip без аргументов.",
            parse_mode="HTML",
        )
        return

    if not (1 <= num <= len(lessons)):
        await update.effective_message.reply_text(
            f"❌ Неверный номер. Сегодня пар: {len(lessons)}."
        )
        return

    lv = lessons[num - 1]
    label = f"{lv.time} — {lv.subject}"
    storage.add_skip(chat_id, lv.occurrence_key, today.isoformat(), label)
    await update.effective_message.reply_text(
        f"⏭ Пропущена пара на {today.strftime('%d.%m.%Y')}: "
        f"<b>{_escape_html(label)}</b>\nВернуть можно через /skip.",
        parse_mode="HTML",
    )


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    arg = _extract_args_text(update, context).strip()
    if not arg:
        text, markup = _build_pause_view(storage, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    low = arg.lower()
    if low in ("off", "снять", "нет", "resume"):
        storage.update_chat_settings(chat_id, paused_until=None)
        await update.effective_message.reply_text("▶️ Напоминания возобновлены.")
        return

    today = _today_local(chat)
    until: date | None = None

    dur_match = _DURATION_RE.match(arg)
    if dur_match:
        days = int(dur_match.group(1))
        if not (1 <= days <= 365):
            await update.effective_message.reply_text("❌ Укажите число дней от 1 до 365.")
            return
        until = today + timedelta(days=days)
    else:
        try:
            if "." in arg:
                until = datetime.strptime(arg, "%d.%m.%Y").date()
            else:
                until = date.fromisoformat(arg)
        except ValueError:
            await update.effective_message.reply_text(
                "❌ Неверный формат. Используйте:\n"
                "<code>/pause 15.01.2027</code>, <code>/pause 7д</code> или <code>/pause off</code>",
                parse_mode="HTML",
            )
            return

    if until < today:
        await update.effective_message.reply_text("❌ Дата паузы не может быть в прошлом.")
        return

    storage.update_chat_settings(chat_id, paused_until=until.isoformat())
    await update.effective_message.reply_text(
        f"⏸ Напоминания на паузе до <b>{until.strftime('%d.%m.%Y')}</b> включительно.",
        parse_mode="HTML",
    )


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    storage.update_chat_settings(chat_id, paused_until=None)
    await update.effective_message.reply_text("▶️ Напоминания возобновлены.")


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    raw = _extract_args_text(update, context)
    if not raw:
        text, markup = _build_settings_view(storage, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    tokens = raw.split()
    sub = tokens[0].lower()

    if sub == "mode":
        if len(tokens) < 2 or tokens[1].lower() not in ("online", "all"):
            await update.effective_message.reply_text(
                "Использование: <code>/settings mode online</code> или <code>/settings mode all</code>",
                parse_mode="HTML",
            )
            return
        new_mode = tokens[1].lower()
        chat = storage.update_chat_settings(chat_id, notify_mode=new_mode)
        await update.effective_message.reply_text(
            f"✅ Режим уведомлений: <b>{_format_mode_badge(chat.notify_mode)}</b>",
            parse_mode="HTML",
        )
        return

    if sub == "tz":
        if len(tokens) < 2:
            await update.effective_message.reply_text(
                "Использование: <code>/settings tz Asia/Irkutsk</code>",
                parse_mode="HTML",
            )
            return
        tz_name = tokens[1].strip()
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
            await update.effective_message.reply_text(
                f"❌ Неизвестный часовой пояс: <code>{_escape_html(tz_name)}</code>",
                parse_mode="HTML",
            )
            return
        chat = storage.update_chat_settings(chat_id, timezone=tz_name)
        await update.effective_message.reply_text(
            f"✅ Часовой пояс обновлён: <code>{_escape_html(chat.timezone)}</code>",
            parse_mode="HTML",
        )
        return

    if sub == "lead":
        if len(tokens) < 2:
            await update.effective_message.reply_text(
                "Использование: <code>/settings lead 15,0</code>",
                parse_mode="HTML",
            )
            return
        try:
            leads = _parse_lead_minutes_csv("".join(tokens[1:]))
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {_escape_html(str(exc))}", parse_mode="HTML")
            return
        chat = storage.update_chat_settings(chat_id, reminder_minutes=leads)
        await update.effective_message.reply_text(
            f"✅ Напоминания: <b>{_format_lead_minutes(chat.reminder_minutes)}</b>",
            parse_mode="HTML",
        )
        return

    if sub == "thread":
        thread_id = getattr(update.effective_message, "message_thread_id", None)
        if thread_id is None:
            await update.effective_message.reply_text(
                "ℹ️ Выполните <code>/settings thread</code> внутри нужного топика форума.",
                parse_mode="HTML",
            )
            return
        storage.update_chat_settings(chat_id, thread_id=thread_id)
        await update.effective_message.reply_text(
            f"📌 Напоминания привязаны к этому топику (ID {thread_id})."
        )
        return

    if sub == "clearthread":
        storage.update_chat_settings(chat_id, thread_id=None)
        await update.effective_message.reply_text("✖ Привязка к топику сброшена.")
        return

    await update.effective_message.reply_text(
        "Доступные подкоманды:\n"
        "• <code>/settings mode online|all</code>\n"
        "• <code>/settings tz Asia/Irkutsk</code>\n"
        "• <code>/settings lead 15,0</code>\n"
        "• <code>/settings thread</code>\n"
        "• <code>/settings clearthread</code>",
        parse_mode="HTML",
    )


# ─────────────────────────── Callbacks ──────────────────────────


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not update.effective_chat:
        return

    storage = _get_storage(context)
    parser = _get_parser(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    data = query.data or ""

    if data == "noop":
        await query.answer()
        return

    # ── Manual lesson removal ──
    if data == "rm:open":
        await query.answer()
        text, markup = _get_manual_remove_view(storage, chat_id)
        await query.message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return

    if data.startswith("del:"):
        lesson_id = data[4:]
        removed = storage.remove_manual_lesson_by_id(chat_id, lesson_id)
        if not removed:
            await query.answer("Пара уже удалена.", show_alert=True)
        else:
            await query.answer(f"Удалено: {removed.name}")
        text, markup = _get_manual_remove_view(storage, chat_id)
        await _safe_edit_message(query, text, markup)
        return

    # ── Group wizard & search selection ──
    if data == "wiz:back":
        await query.answer()
        try:
            institutes = await _load_wizard_institutes(storage, parser)
        except ParserError as exc:
            await _safe_edit_message(
                query,
                f"❌ Не удалось загрузить институты: {_escape_html(str(exc))}",
            )
            return
        markup = _build_wizard_institutes_markup(institutes, context)
        await _safe_edit_message(query, "🏫 <b>Шаг 1 из 3: выберите институт</b>", markup)
        return

    if data.startswith("wiz:i:"):
        await query.answer()
        inst_id = _resolve_cb_val(context, data[6:])
        try:
            groups = await _load_wizard_groups(storage, parser, inst_id)
        except ParserError as exc:
            await _safe_edit_message(
                query,
                f"❌ Не удалось загрузить группы: {_escape_html(str(exc))}",
            )
            return
        if not groups:
            await _safe_edit_message(
                query,
                "❌ Для этого института группы не найдены.",
                InlineKeyboardMarkup([[InlineKeyboardButton("← Институты", callback_data="wiz:back")]]),
            )
            return
        markup = _build_wizard_courses_markup(inst_id, groups, context)
        await _safe_edit_message(query, "🎓 <b>Шаг 2 из 3: выберите курс</b>", markup)
        return

    if data.startswith("wiz:c:") or data.startswith("wiz:p:"):
        await query.answer()
        is_paged = data.startswith("wiz:p:")
        raw_payload = _resolve_cb_val(context, data[6:])
        parts = raw_payload.split(":")
        try:
            if is_paged:
                inst_id, course_s, page_s = parts[0], parts[1], parts[2]
                page = int(page_s)
            else:
                inst_id, course_s = parts[0], parts[1]
                page = 0
            course = int(course_s)
        except (IndexError, ValueError):
            await _safe_edit_message(query, "❌ Некорректные данные выбора. Запустите /setgroup снова.")
            return
        try:
            groups = await _load_wizard_groups(storage, parser, inst_id)
        except ParserError as exc:
            await _safe_edit_message(
                query,
                f"❌ Не удалось загрузить группы: {_escape_html(str(exc))}",
            )
            return
        text, markup = _build_wizard_groups_markup(
            inst_id, course, groups, page, chat_id, context
        )
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("wiz:g:") or data.startswith("sg:"):
        prefix_len = 6 if data.startswith("wiz:g:") else 3
        group_id = _resolve_cb_val(context, data[prefix_len:])
        group_name = _group_lookup(context, chat_id).get(group_id, group_id)
        await query.answer("Синхронизирую расписание…")
        await _safe_edit_message(
            query,
            f"⏳ Синхронизирую расписание группы <b>{_escape_html(group_name)}</b>…",
        )
        msg = await _bind_and_sync_group(storage, parser, chat, group_id, group_name)
        await _safe_edit_message(query, msg)
        return

    # ── Settings dashboard ──
    if data == "set:back":
        await query.answer()
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:mode":
        new_mode = "all" if chat.notify_mode == "online" else "online"
        chat = storage.update_chat_settings(chat_id, notify_mode=new_mode)
        await query.answer(f"Режим: {_format_mode_badge(new_mode)}")
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("set:lead:"):
        try:
            leads = _parse_lead_minutes_csv(data[9:])
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        chat = storage.update_chat_settings(chat_id, reminder_minutes=leads)
        await query.answer(f"Напоминания: {_format_lead_minutes(leads)}")
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:tzmenu":
        await query.answer()
        text, markup = _build_tz_menu(chat.timezone)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("set:tz:"):
        try:
            idx = int(data[7:])
            tz_name, tz_label = PRESET_TIMEZONES[idx]
        except (ValueError, IndexError):
            await query.answer("Некорректный часовой пояс.", show_alert=True)
            return
        chat = storage.update_chat_settings(chat_id, timezone=tz_name)
        await query.answer(f"Пояс: {tz_label}")
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:thread":
        thread_id = getattr(query.message, "message_thread_id", None)
        if thread_id is None:
            await query.answer(
                "Откройте /settings внутри нужного топика форума.",
                show_alert=True,
            )
            return
        chat = storage.update_chat_settings(chat_id, thread_id=thread_id)
        await query.answer(f"Привязано к топику {thread_id}")
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:thread_clr":
        chat = storage.update_chat_settings(chat_id, thread_id=None)
        await query.answer("Привязка к топику сброшена.")
        text, markup = _build_settings_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:ovr":
        await query.answer()
        text, markup = _build_override_list_view(storage, context, chat_id)
        await _safe_edit_message(query, text, markup)
        return

    if data == "set:pause":
        await query.answer()
        text, markup = _build_pause_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    # ── Overrides ──
    if data.startswith("ovr:set:"):
        parts = data.split(":")
        if len(parts) != 4 or parts[3] not in ("always", "ignore", "default"):
            await query.answer("Некорректное действие.", show_alert=True)
            return
        try:
            idx = int(parts[2])
        except ValueError:
            await query.answer("Некорректный предмет.", show_alert=True)
            return
        subjects = context.application.bot_data.get("ovr_subjects", {}).get(chat_id)
        if not subjects:
            subjects = _get_override_subjects(storage, context, chat_id)
        if not (0 <= idx < len(subjects)):
            await query.answer("Список устарел, откройте /override снова.", show_alert=True)
            return
        subject = subjects[idx]
        mode = parts[3]
        storage.set_subject_override(chat_id, subject, mode)
        await query.answer(f"{_OVERRIDE_LABELS[mode]}")
        text, markup = _build_override_subject_view(storage, chat_id, idx, subject)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("ovr:"):
        await query.answer()
        try:
            idx = int(data[4:])
        except ValueError:
            return
        subjects = context.application.bot_data.get("ovr_subjects", {}).get(chat_id)
        if not subjects:
            subjects = _get_override_subjects(storage, context, chat_id)
        if not (0 <= idx < len(subjects)):
            text, markup = _build_override_list_view(storage, context, chat_id)
            await _safe_edit_message(query, text, markup)
            return
        text, markup = _build_override_subject_view(storage, chat_id, idx, subjects[idx])
        await _safe_edit_message(query, text, markup)
        return

    # ── Skips ──
    if data.startswith("skip:add:"):
        try:
            idx = int(data[9:])
        except ValueError:
            await query.answer("Некорректный индекс.", show_alert=True)
            return
        candidates = context.application.bot_data.get("skip_candidates", {}).get(chat_id)
        if candidates is None:
            candidates = _compute_skip_candidates(storage, chat)
        if not (0 <= idx < len(candidates)):
            await query.answer("Список устарел, обновите /skip.", show_alert=True)
            text, markup = _build_skip_view(storage, context, chat)
            await _safe_edit_message(query, text, markup)
            return
        occ_key, date_iso, label = candidates[idx]
        storage.add_skip(chat_id, occ_key, date_iso, label)
        await query.answer("Пара пропущена.")
        text, markup = _build_skip_view(storage, context, chat)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("skip:del:"):
        try:
            idx = int(data[9:])
        except ValueError:
            await query.answer("Некорректный индекс.", show_alert=True)
            return
        active = context.application.bot_data.get("skip_active", {}).get(chat_id)
        if active is None:
            active = storage.list_skips(chat_id, from_date=_today_local(chat).isoformat())
        if not (0 <= idx < len(active)):
            await query.answer("Список устарел, обновите /skip.", show_alert=True)
            text, markup = _build_skip_view(storage, context, chat)
            await _safe_edit_message(query, text, markup)
            return
        occ_key, date_iso, _ = active[idx]
        storage.remove_skip(chat_id, occ_key, date_iso)
        await query.answer("Напоминание возвращено.")
        text, markup = _build_skip_view(storage, context, chat)
        await _safe_edit_message(query, text, markup)
        return

    # ── Pause ──
    if data in ("p:indef", "p:7", "p:14", "p:off"):
        today = _today_local(chat)
        if data == "p:off":
            chat = storage.update_chat_settings(chat_id, paused_until=None)
            await query.answer("Напоминания возобновлены.")
        elif data == "p:indef":
            chat = storage.update_chat_settings(chat_id, paused_until="indefinite")
            await query.answer("Пауза включена бессрочно.")
        else:
            days = 7 if data == "p:7" else 14
            until = today + timedelta(days=days)
            chat = storage.update_chat_settings(chat_id, paused_until=until.isoformat())
            await query.answer(f"Пауза до {until.strftime('%d.%m.%Y')}")
        text, markup = _build_pause_view(storage, chat)
        await _safe_edit_message(query, text, markup)
        return

    # ── Links ──
    if data.startswith("lnk:del:"):
        try:
            idx = int(data[8:])
        except ValueError:
            await query.answer("Некорректный индекс.", show_alert=True)
            return
        link_keys = context.application.bot_data.get("link_keys", {}).get(chat_id)
        if link_keys is None:
            link_keys = [(k, d) for k, d, _ in storage.get_subject_links(chat_id)]
        if not (0 <= idx < len(link_keys)):
            await query.answer("Список устарел.", show_alert=True)
        else:
            key, display = link_keys[idx]
            storage.remove_subject_link(chat_id, key)
            await query.answer(f"Удалено: {display}")
        text, markup = _build_links_view(storage, context, chat_id)
        await _safe_edit_message(query, text, markup)
        return

    await query.answer()


# ─────────────────────────── Registration ───────────────────────


async def post_init(app: Application) -> None:
    """Register bot commands menu with Telegram."""
    await app.bot.set_my_commands(BOT_COMMANDS)


def register_handlers(app: Application) -> None:
    """Attach all command handlers and the unified callback handler."""
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("import", cmd_import))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("setgroup", cmd_setgroup))
    app.add_handler(CommandHandler("sync", cmd_sync))
    app.add_handler(CommandHandler("ungroup", cmd_ungroup))
    app.add_handler(CommandHandler("link", cmd_link))
    app.add_handler(CommandHandler("links", cmd_links))
    app.add_handler(CommandHandler("unlink", cmd_unlink))
    app.add_handler(CommandHandler("override", cmd_override))
    app.add_handler(CommandHandler("skip", cmd_skip))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CallbackQueryHandler(handle_callback))
