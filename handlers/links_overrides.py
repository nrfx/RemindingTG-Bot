"""Subject links and notification override handlers (/link, /links, /unlink, /override)."""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from storage import ScheduleStorage

from .common import (
    _escape_html,
    _extract_args_text,
    _get_storage,
    _is_valid_http_url,
    _send_chunks,
    _truncate,
)
from .permissions import require_admin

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


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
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
    if not await require_admin(update, context):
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
    if not await require_admin(update, context):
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
