"""Group binding, wizard builders, and schedule sync handlers (/setgroup, /sync, /ungroup)."""

from __future__ import annotations

import logging
import time as monotonic_time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from istu_parser import IstuScheduleParser, ParserError
from models import ChatSettings, StudyGroup
from scheduler_service import sync_group_schedule
from storage import ScheduleStorage

from .common import (
    _escape_html,
    _extract_args_text,
    _fit_cb,
    _get_parser,
    _get_storage,
    _today_local,
    _truncate,
)
from .permissions import require_admin

logger = logging.getLogger(__name__)

_SYNC_COOLDOWN_SECONDS = 60.0
_MAX_SEARCH_RESULTS = 15
_WIZARD_GROUP_PAGE_SIZE = 24
_WIZARD_PAGINATE_THRESHOLD = 30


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
    had_other_group = chat.group_id is not None and chat.group_id != group_id
    if chat.group_id != group_id:
        storage.reset_subgroup_settings(chat.chat_id)
    storage.update_chat_settings(chat.chat_id, group_id=group_id, group_name=group_name)
    prefix_note = (
        "ℹ️ Группа изменена: настройки подгрупп, переопределения по предметам и "
        "привязки топиков подгрупп сброшены."
        if had_other_group
        else ""
    )
    today = _today_local(chat)
    try:
        cur_count, next_count = await sync_group_schedule(parser, storage, group_id, today)
    except ParserError as exc:
        logger.warning("Initial sync failed for group %s: %s", group_id, exc)
        prefix = f"{prefix_note}\n" if prefix_note else ""
        return (
            f"{prefix}✅ Группа <b>{_escape_html(group_name)}</b> привязана, "
            "но не удалось сразу загрузить расписание.\n"
            f"Причина: {_escape_html(str(exc))}\n"
            "Попробуйте позже командой /sync."
        )
    return _render_sync_result_message(
        group_name,
        cur_count,
        next_count,
        prefix_note=prefix_note,
    )


async def cmd_setgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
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
    if not await require_admin(update, context):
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
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    storage.clear_group_for_chat(chat_id)
    await update.effective_message.reply_text(
        "✅ Группа отвязана, настройки подгрупп сброшены. "
        "Ручные пары и сохранённые ссылки остались без изменений."
    )
