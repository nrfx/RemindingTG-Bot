"""Unified inline-keyboard callback query handler."""

from __future__ import annotations

from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from istu_parser import ParserError

from .common import (
    _escape_html,
    _format_lead_minutes,
    _format_mode_badge,
    _get_parser,
    _get_storage,
    _resolve_cb_val,
    _safe_edit_message,
    _today_local,
)
from .group_sync import (
    _bind_and_sync_group,
    _build_wizard_courses_markup,
    _build_wizard_groups_markup,
    _build_wizard_institutes_markup,
    _group_lookup,
    _load_wizard_groups,
    _load_wizard_institutes,
)
from .links_overrides import (
    _OVERRIDE_LABELS,
    _build_links_view,
    _build_override_list_view,
    _build_override_subject_view,
    _get_override_subjects,
)
from .manual import _get_manual_remove_view
from .pause_skip import _build_pause_view, _build_skip_view, _compute_skip_candidates
from .permissions import require_admin
from .settings import (
    PRESET_TIMEZONES,
    _build_settings_view,
    _build_tz_menu,
    _parse_lead_minutes_csv,
)
from .subgroups import (
    _build_subgroup_menu_view,
    _build_subgroup_subject_list_view,
    _build_subgroup_subject_view,
    _get_subgroup_subjects,
    _normalize_digits_token,
)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not update.effective_chat:
        return

    data = query.data or ""
    if data == "noop":
        await query.answer()
        return

    if not await require_admin(update, context):
        return

    storage = _get_storage(context)
    parser = _get_parser(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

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

    if data == "set:sub":
        await query.answer()
        text, markup = _build_subgroup_menu_view(
            storage, chat, chat_type=str(update.effective_chat.type)
        )
        await _safe_edit_message(query, text, markup)
        return

    # ── Subgroups ──
    if data == "sub:menu":
        await query.answer()
        text, markup = _build_subgroup_menu_view(
            storage, chat, chat_type=str(update.effective_chat.type)
        )
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("sub:set:"):
        raw_val = data[8:].strip().lower()
        chat_type = str(update.effective_chat.type)
        if raw_val == "all":
            chat = storage.update_chat_settings(chat_id, subgroup_filter="all")
            await query.answer("Фильтр: все подгруппы")
        else:
            num = _normalize_digits_token(raw_val)
            available = storage.list_group_subgroups(chat.group_id)
            if num is None or num not in available:
                await query.answer(
                    "Эта подгруппа не найдена в расписании группы.",
                    show_alert=True,
                )
            else:
                chat = storage.update_chat_settings(chat_id, subgroup_filter=num)
                await query.answer(f"Фильтр: подгруппа {num}")
        text, markup = _build_subgroup_menu_view(storage, chat, chat_type=chat_type)
        await _safe_edit_message(query, text, markup)
        return

    if data == "sub:subj_list":
        await query.answer()
        text, markup = _build_subgroup_subject_list_view(storage, context, chat_id)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("sub:sset:"):
        parts = data.split(":")
        if len(parts) != 4:
            await query.answer("Некорректное действие.", show_alert=True)
            return
        try:
            idx = int(parts[2])
        except ValueError:
            await query.answer("Некорректный предмет.", show_alert=True)
            return
        subjects = context.application.bot_data.get("sub_subjects", {}).get(chat_id)
        if not subjects:
            subjects = _get_subgroup_subjects(storage, context, chat_id)
        if not (0 <= idx < len(subjects)):
            await query.answer("Список устарел, откройте /subgroup снова.", show_alert=True)
            text, markup = _build_subgroup_subject_list_view(storage, context, chat_id)
            await _safe_edit_message(query, text, markup)
            return
        subject = subjects[idx]
        raw_val = parts[3].strip().lower()
        if raw_val == "all":
            storage.set_subject_subgroup(chat_id, subject, "all")
            await query.answer("Для предмета: все подгруппы")
        elif raw_val == "default":
            storage.set_subject_subgroup(chat_id, subject, None)
            await query.answer("Для предмета: по умолчанию чата")
        else:
            num = _normalize_digits_token(raw_val)
            available = storage.list_group_subgroups(chat.group_id)
            if num is None or num not in available:
                await query.answer(
                    "Эта подгруппа не найдена в расписании группы.",
                    show_alert=True,
                )
                return
            storage.set_subject_subgroup(chat_id, subject, num)
            await query.answer(f"Для предмета: подгруппа {num}")
        text, markup = _build_subgroup_subject_view(storage, chat, idx, subject)
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("sub:s:"):
        await query.answer()
        try:
            idx = int(data[6:])
        except ValueError:
            return
        subjects = context.application.bot_data.get("sub_subjects", {}).get(chat_id)
        if not subjects:
            subjects = _get_subgroup_subjects(storage, context, chat_id)
        if not (0 <= idx < len(subjects)):
            text, markup = _build_subgroup_subject_list_view(storage, context, chat_id)
            await _safe_edit_message(query, text, markup)
            return
        text, markup = _build_subgroup_subject_view(storage, chat, idx, subjects[idx])
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("sub:top_clr:"):
        num = _normalize_digits_token(data[12:])
        if num is None:
            await query.answer("Некорректный номер подгруппы.", show_alert=True)
            return
        storage.set_subgroup_topic(chat_id, num, None)
        await query.answer(f"Топик подгруппы {num} сброшен.")
        text, markup = _build_subgroup_menu_view(
            storage, chat, chat_type=str(update.effective_chat.type)
        )
        await _safe_edit_message(query, text, markup)
        return

    if data.startswith("sub:top:"):
        chat_type = str(update.effective_chat.type)
        if chat_type == "private":
            await query.answer("Топики доступны только в супергруппах.", show_alert=True)
            return
        num = _normalize_digits_token(data[8:])
        available = storage.list_group_subgroups(chat.group_id)
        if num is None or num not in available:
            await query.answer(
                "Эта подгруппа не найдена в расписании группы.",
                show_alert=True,
            )
            return
        thread_id = getattr(query.message, "message_thread_id", None)
        if thread_id is None:
            await query.answer(
                "Откройте /subgroup внутри нужного топика форума.",
                show_alert=True,
            )
            return
        storage.set_subgroup_topic(chat_id, num, thread_id)
        await query.answer(f"Подгруппа {num} → топик {thread_id}")
        text, markup = _build_subgroup_menu_view(storage, chat, chat_type=chat_type)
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
