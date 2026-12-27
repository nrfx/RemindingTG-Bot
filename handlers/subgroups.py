"""Subgroup filter, per-subject override, and subgroup topic handlers (/subgroup)."""

from __future__ import annotations

import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from models import ChatSettings
from storage import ScheduleStorage

from .common import (
    _escape_html,
    _extract_args_text,
    _format_subgroup_badge,
    _get_storage,
    _truncate,
)
from .permissions import require_admin

_ALL_TOKENS = frozenset({"all", "все", "всё"})
_DEFAULT_TOKENS = frozenset({"default", "reset", "сброс", "авто"})
_DIGITS_RE = re.compile(r"^[0-9]+$")


def _normalize_digits_token(token: str) -> str | None:
    cleaned = (token or "").strip()
    if not _DIGITS_RE.fullmatch(cleaned):
        return None
    num = int(cleaned)
    return str(num) if num > 0 else None


def _format_subject_subgroup_label(value: str | None) -> str:
    if value is None:
        return "⚙️ По умолчанию чата"
    if value == "all":
        return "👥 Все подгруппы"
    return f"👤 Подгруппа {value}"


def _format_available_hint(available: list[str]) -> str:
    if not available:
        return "В расписании группы сейчас нет деления на подгруппы — доступен режим <code>all</code>."
    listed = ", ".join(f"<code>{n}</code>" for n in available)
    return f"Доступные подгруппы: {listed}, <code>all</code>."


def _get_subgroup_subjects(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> list[str]:
    subjects = list(storage.list_known_subjects(chat_id))
    context.application.bot_data.setdefault("sub_subjects", {})[chat_id] = subjects
    return subjects


def _build_subgroup_menu_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
    chat_type: str = "private",
) -> tuple[str, InlineKeyboardMarkup]:
    available = storage.list_group_subgroups(chat.group_id)
    overrides = storage.get_subject_subgroups(chat.chat_id)
    sub_topics = storage.get_subgroup_topics(chat.chat_id)

    lines = [
        "👥 <b>Подгруппы</b>",
        "",
        f"Текущий фильтр чата: <b>{_escape_html(_format_subgroup_badge(chat.subgroup_filter))}</b>",
    ]
    if not chat.group_id:
        lines.append("ℹ️ Группа не привязана (/setgroup). Пока доступен режим <code>all</code>.")
    elif not available:
        lines.append(
            "ℹ️ В текущем расписании группы нет деления на подгруппы — "
            "пока доступен только режим <code>all</code>."
        )
    else:
        lines.append(f"Подгруппы в расписании: <b>{', '.join(available)}</b>")

    if overrides:
        lines.append("\n<b>Переопределения по предметам:</b>")
        for _, display, sub_val in overrides[:12]:
            lines.append(
                f"• <b>{_escape_html(display)}</b>: {_escape_html(_format_subgroup_badge(sub_val))}"
            )
        if len(overrides) > 12:
            lines.append(f"• <i>…и ещё {len(overrides) - 12}</i>")

    is_group_chat = chat_type != "private"
    if is_group_chat:
        main_topic = (
            f"ID {chat.thread_id}" if chat.thread_id is not None else "общий чат"
        )
        lines.append(f"\n<b>Топики подгрупп</b> (основной: {main_topic}):")
        topic_nums = sorted(set(available) | set(sub_topics.keys()), key=int)
        if not topic_nums:
            lines.append("• Подгруппы в расписании не найдены.")
        else:
            for num in topic_nums:
                if num in sub_topics:
                    lines.append(f"• Подгруппа {num}: топик ID {sub_topics[num]}")
                else:
                    lines.append(f"• Подгруппа {num}: не привязан (основной)")

    filter_buttons: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            ("✅ " if chat.subgroup_filter == "all" else "") + "Все",
            callback_data="sub:set:all",
        )
    ]
    for num in available:
        prefix = "✅ " if chat.subgroup_filter == num else ""
        filter_buttons.append(
            InlineKeyboardButton(
                f"{prefix}Подгруппа {num}",
                callback_data=f"sub:set:{num}",
            )
        )

    rows: list[list[InlineKeyboardButton]] = [
        filter_buttons[i : i + 3] for i in range(0, len(filter_buttons), 3)
    ]
    rows.append(
        [InlineKeyboardButton("🎯 По предметам", callback_data="sub:subj_list")]
    )

    if is_group_chat:
        for num in available:
            topic_row = [
                InlineKeyboardButton(
                    f"📌 Топик для подгр. {num}",
                    callback_data=f"sub:top:{num}",
                )
            ]
            if num in sub_topics:
                topic_row.append(
                    InlineKeyboardButton(
                        f"✖ Сброс топика {num}",
                        callback_data=f"sub:top_clr:{num}",
                    )
                )
            rows.append(topic_row)
        stale_nums = sorted(set(sub_topics.keys()) - set(available), key=int)
        for num in stale_nums:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✖ Сброс топика {num}",
                        callback_data=f"sub:top_clr:{num}",
                    )
                ]
            )

    rows.append([InlineKeyboardButton("← К настройкам", callback_data="set:back")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _build_subgroup_subject_list_view(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
    subjects = _get_subgroup_subjects(storage, context, chat_id)
    if not subjects:
        text = (
            "🎯 <b>Подгруппы по предметам</b>\n\n"
            "Пока нет известных предметов. Привяжите группу (/setgroup) "
            "или добавьте ручную пару (/add)."
        )
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("← К подгруппам", callback_data="sub:menu")]]
        )
        return text, markup

    rows: list[list[InlineKeyboardButton]] = []
    for idx, subj in enumerate(subjects[:40]):
        sub_val = storage.get_subject_subgroup(chat_id, subj)
        if sub_val is None:
            badge = "⚙️"
        elif sub_val == "all":
            badge = "👥"
        else:
            badge = f"[{sub_val}]"
        label = _truncate(f"{badge} {subj}", 52)
        rows.append([InlineKeyboardButton(label, callback_data=f"sub:s:{idx}")])
    rows.append([InlineKeyboardButton("← К подгруппам", callback_data="sub:menu")])
    text = (
        "🎯 <b>Подгруппы по предметам</b>\n\n"
        "⚙️ — по умолчанию чата\n"
        "👥 — все подгруппы (<code>all</code>)\n"
        "[N] — только подгруппа N\n\n"
        "Выберите предмет:"
    )
    return text, InlineKeyboardMarkup(rows)


def _build_subgroup_subject_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
    idx: int,
    subject: str,
) -> tuple[str, InlineKeyboardMarkup]:
    available = storage.list_group_subgroups(chat.group_id)
    current = storage.get_subject_subgroup(chat.chat_id, subject)
    chat_badge = _format_subgroup_badge(chat.subgroup_filter)
    text = (
        f"🎯 <b>{_escape_html(subject)}</b>\n\n"
        f"Настройка предмета: <b>{_escape_html(_format_subject_subgroup_label(current))}</b>\n"
        f"Фильтр чата: {_escape_html(chat_badge)}"
    )

    choice_buttons: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            ("✅ " if current == "all" else "") + "Все (all)",
            callback_data=f"sub:sset:{idx}:all",
        )
    ]
    for num in available:
        prefix = "✅ " if current == num else ""
        choice_buttons.append(
            InlineKeyboardButton(
                f"{prefix}Подгр. {num}",
                callback_data=f"sub:sset:{idx}:{num}",
            )
        )

    rows: list[list[InlineKeyboardButton]] = [
        choice_buttons[i : i + 3] for i in range(0, len(choice_buttons), 3)
    ]
    rows.append(
        [
            InlineKeyboardButton(
                ("✅ " if current is None else "") + "⚙️ По умолчанию чата",
                callback_data=f"sub:sset:{idx}:default",
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton("← К списку предметов", callback_data="sub:subj_list")]
    )
    return text, InlineKeyboardMarkup(rows)


def _usage_text(available: list[str]) -> str:
    hint = _format_available_hint(available)
    return (
        f"{hint}\n\n"
        "<b>Использование:</b>\n"
        "• <code>/subgroup</code> — меню выбора и топиков\n"
        "• <code>/subgroup all</code> — показывать все подгруппы\n"
        "• <code>/subgroup N</code> — фильтр по подгруппе N\n"
        "• <code>/subgroup Предмет N|all|default</code> — переопределение для предмета\n"
        "• <code>/subgroup topic N</code> — привязать текущий топик к подгруппе N\n"
        "• <code>/subgroup cleartopic N</code> — сбросить топик подгруппы N"
    )


async def cmd_subgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return

    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    chat_type = str(update.effective_chat.type)
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)
    available = storage.list_group_subgroups(chat.group_id)

    raw = _extract_args_text(update, context)
    if not raw:
        text, markup = _build_subgroup_menu_view(storage, chat, chat_type=chat_type)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    tokens = raw.split()
    first_low = tokens[0].lower()

    if first_low == "topic":
        if len(tokens) != 2:
            await update.effective_message.reply_text(
                f"Использование: <code>/subgroup topic N</code>\n{_format_available_hint(available)}",
                parse_mode="HTML",
            )
            return
        if chat_type == "private":
            await update.effective_message.reply_text(
                "ℹ️ Привязка топиков работает только в супергруппах с включёнными темами."
            )
            return
        num = _normalize_digits_token(tokens[1])
        if num is None or num not in available:
            await update.effective_message.reply_text(
                f"❌ Некорректная или отсутствующая подгруппа: <code>{_escape_html(tokens[1])}</code>.\n"
                f"{_format_available_hint(available)}",
                parse_mode="HTML",
            )
            return
        thread_id = getattr(update.effective_message, "message_thread_id", None)
        if thread_id is None:
            await update.effective_message.reply_text(
                f"ℹ️ Выполните <code>/subgroup topic {num}</code> внутри нужного топика форума.",
                parse_mode="HTML",
            )
            return
        storage.set_subgroup_topic(chat_id, num, thread_id)
        await update.effective_message.reply_text(
            f"📌 Подгруппа <b>{num}</b> привязана к этому топику (ID {thread_id}).",
            parse_mode="HTML",
        )
        return

    if first_low == "cleartopic":
        if len(tokens) != 2:
            await update.effective_message.reply_text(
                "Использование: <code>/subgroup cleartopic N</code>",
                parse_mode="HTML",
            )
            return
        num = _normalize_digits_token(tokens[1])
        if num is None:
            await update.effective_message.reply_text(
                f"❌ Некорректный номер подгруппы: <code>{_escape_html(tokens[1])}</code>.",
                parse_mode="HTML",
            )
            return
        storage.set_subgroup_topic(chat_id, num, None)
        await update.effective_message.reply_text(
            f"✖ Привязка топика для подгруппы <b>{num}</b> сброшена.",
            parse_mode="HTML",
        )
        return

    if len(tokens) == 1:
        if first_low in _ALL_TOKENS:
            storage.update_chat_settings(chat_id, subgroup_filter="all")
            await update.effective_message.reply_text(
                "✅ Фильтр подгрупп: <b>все подгруппы</b>.",
                parse_mode="HTML",
            )
            return
        num = _normalize_digits_token(first_low)
        if num is not None:
            if not available:
                await update.effective_message.reply_text(
                    "❌ В расписании группы сейчас нет деления на подгруппы. Доступен режим <code>all</code>.",
                    parse_mode="HTML",
                )
                return
            if num not in available:
                await update.effective_message.reply_text(
                    f"❌ Подгруппа <code>{num}</code> не найдена в расписании группы.\n"
                    f"{_format_available_hint(available)}",
                    parse_mode="HTML",
                )
                return
            storage.update_chat_settings(chat_id, subgroup_filter=num)
            await update.effective_message.reply_text(
                f"✅ Фильтр подгрупп: <b>подгруппа {num}</b>.",
                parse_mode="HTML",
            )
            return
        await update.effective_message.reply_text(
            _usage_text(available),
            parse_mode="HTML",
        )
        return

    target_raw = tokens[-1].lower()
    subject_name = " ".join(tokens[:-1]).strip()
    if not subject_name:
        await update.effective_message.reply_text(
            _usage_text(available),
            parse_mode="HTML",
        )
        return

    if target_raw in _ALL_TOKENS:
        storage.set_subject_subgroup(chat_id, subject_name, "all")
        await update.effective_message.reply_text(
            f"✅ Для предмета <b>{_escape_html(subject_name)}</b> установлены: <b>все подгруппы</b>.",
            parse_mode="HTML",
        )
        return

    if target_raw in _DEFAULT_TOKENS:
        storage.set_subject_subgroup(chat_id, subject_name, None)
        await update.effective_message.reply_text(
            f"✅ Для предмета <b>{_escape_html(subject_name)}</b> восстановлен фильтр чата по умолчанию.",
            parse_mode="HTML",
        )
        return

    num = _normalize_digits_token(target_raw)
    if num is not None:
        if not available or num not in available:
            await update.effective_message.reply_text(
                f"❌ Подгруппа <code>{num}</code> не найдена в расписании группы.\n"
                f"{_format_available_hint(available)}",
                parse_mode="HTML",
            )
            return
        storage.set_subject_subgroup(chat_id, subject_name, num)
        await update.effective_message.reply_text(
            f"✅ Для предмета <b>{_escape_html(subject_name)}</b> установлена: <b>подгруппа {num}</b>.",
            parse_mode="HTML",
        )
        return

    await update.effective_message.reply_text(
        _usage_text(available),
        parse_mode="HTML",
    )
