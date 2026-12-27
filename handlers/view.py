"""Schedule viewing command handlers (/start, /help, /today, /next, /schedule)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from academic_calendar import (
    format_week_header,
    ptb_weekday,
    resolve_timezone,
    week_monday_for,
)
from models import DAYS_RU_FULL
from scheduler_service import LessonView, get_lessons_for_chat_date, is_chat_paused

from .common import (
    _LOOKAHEAD_DAYS,
    _escape_html,
    _format_countdown,
    _format_lesson_entry,
    _format_location_badge,
    _format_mode_badge,
    _format_subgroup_badge,
    _get_storage,
    _is_valid_http_url,
    _send_chunks,
    _today_local,
    _truncate,
    _unique_url_buttons,
)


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
        "• /subgroup — выбор подгруппы, переопределения и топики подгрупп\n"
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
            f"{_format_mode_badge(chat.notify_mode)} · "
            f"{_format_subgroup_badge(chat.subgroup_filter)} · <i>{sync_note}</i>"
        )
    else:
        lines.append(
            f"{_format_mode_badge(chat.notify_mode)} · "
            f"{_format_subgroup_badge(chat.subgroup_filter)} · "
            "<i>группа не привязана (/setgroup)</i>"
        )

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
    import handlers as _handlers_pkg

    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    tz = resolve_timezone(chat.timezone)
    now_local = _handlers_pkg.datetime.now(tz)
    today = now_local.date()
    paused, pause_label = is_chat_paused(storage, chat, today)

    reminded_group: list[tuple[LessonView, date, datetime]] = []
    any_group: list[tuple[LessonView, date, datetime]] = []

    for offset in range(_LOOKAHEAD_DAYS + 1):
        target_date = today + timedelta(days=offset)
        for lv in get_lessons_for_chat_date(storage, chat, target_date):
            try:
                lesson_t = time.fromisoformat(lv.time)
            except ValueError:
                continue
            lesson_dt = _handlers_pkg.datetime.combine(target_date, lesson_t, tzinfo=tz)
            if lesson_dt <= now_local or lv.is_skipped:
                continue
            if not any_group:
                any_group.append((lv, target_date, lesson_dt))
            elif (target_date, lv.time) == (any_group[0][1], any_group[0][0].time):
                any_group.append((lv, target_date, lesson_dt))
            if lv.should_remind:
                if not reminded_group:
                    reminded_group.append((lv, target_date, lesson_dt))
                elif (target_date, lv.time) == (
                    reminded_group[0][1],
                    reminded_group[0][0].time,
                ):
                    reminded_group.append((lv, target_date, lesson_dt))
                else:
                    break
        if reminded_group:
            break

    header_lines: list[str] = []
    if paused:
        header_lines.append(f"⏸ <i>Напоминания на паузе ({_escape_html(pause_label or '')}).</i>\n")

    chosen_group = reminded_group or any_group
    if not chosen_group:
        header_lines.append(f"📭 В ближайшие {_LOOKAHEAD_DAYS} дней пар не найдено.")
        if not chat.group_id:
            header_lines.append("Можно привязать группу командой /setgroup или добавить пару через /add.")
        await update.effective_message.reply_text(
            "\n".join(header_lines),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    lv, target_date, lesson_dt = chosen_group[0]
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

    if len(chosen_group) == 1:
        if not reminded_group:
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
    else:
        if not reminded_group:
            lines.append(
                "🔕 <b>Ближайших пар с напоминанием нет</b> "
                "(ниже ближайшие пары без уведомления):\n"
            )
        else:
            lines.append("⏭ <b>Ближайшие пары</b>\n")

        lines.append(f"📅 {_escape_html(when_label)} в <b>{_escape_html(lv.time)}</b> ({countdown})")
        btn_rows: list[list[InlineKeyboardButton]] = []
        for item_lv, _, _ in chosen_group:
            sub_label = item_lv.subgroup.strip() if item_lv.subgroup.strip() else "общая пара"
            type_tag = f" ({_escape_html(item_lv.lesson_type)})" if item_lv.lesson_type else ""
            lines.append("")
            lines.append(f"📘 <b>{_escape_html(item_lv.subject)}</b>{type_tag}")
            lines.append(f"👥 <b>{_escape_html(sub_label)}</b>")
            lines.append(_format_location_badge(item_lv))
            if item_lv.teacher:
                lines.append(f"👤 {_escape_html(item_lv.teacher)}")
            if _is_valid_http_url(item_lv.effective_url):
                sub_short = _truncate(sub_label, 24)
                subj_limit = min(26, max(12, 54 - len(sub_short)))
                btn_label = _truncate(
                    f"🔗 {_truncate(item_lv.subject, subj_limit)} ({sub_short})",
                    60,
                )
                btn_rows.append(
                    [InlineKeyboardButton(btn_label, url=item_lv.effective_url.strip())]
                )
        markup = InlineKeyboardMarkup(btn_rows) if btn_rows else None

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
            f"{_format_mode_badge(chat.notify_mode)} · "
            f"{_format_subgroup_badge(chat.subgroup_filter)} · <i>{sync_note}</i>"
        )
    else:
        lines.append(
            f"{_format_mode_badge(chat.notify_mode)} · "
            f"{_format_subgroup_badge(chat.subgroup_filter)} · "
            "<i>группа не привязана (/setgroup)</i>"
        )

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
