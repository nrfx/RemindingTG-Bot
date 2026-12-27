"""Access control helpers for group and supergroup chats."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

_GROUP_ANON_BOT_ID = 1087968824
_GROUP_ANON_BOT_USERNAME = "GroupAnonymousBot"
_ADMIN_STATUSES = (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)

_DENY_CMD_TEXT = "⛔ Эта команда в групповом чате доступна только администраторам."
_DENY_CB_TEXT = "⛔ Менять расписание и настройки в группе могут только администраторы."


def _is_anonymous_admin_user(user: object | None) -> bool:
    if user is None:
        return False
    return (
        getattr(user, "id", None) == _GROUP_ANON_BOT_ID
        or getattr(user, "username", None) == _GROUP_ANON_BOT_USERNAME
    )


async def require_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return True if the caller may modify shared chat state; otherwise notify and return False."""
    chat = update.effective_chat
    if chat is None:
        return False

    if chat.type == ChatType.PRIVATE:
        return True

    if update.callback_query is not None:
        query = update.callback_query
        user = getattr(query, "from_user", None)
        if _is_anonymous_admin_user(user):
            return True
        if user is None:
            await query.answer(_DENY_CB_TEXT, show_alert=True)
            return False
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
        except TelegramError as exc:
            logger.warning(
                "Failed to verify admin status for callback user %s in chat %s: %s",
                user.id,
                chat.id,
                exc,
            )
            await query.answer(_DENY_CB_TEXT, show_alert=True)
            return False
        if getattr(member, "status", None) in _ADMIN_STATUSES:
            return True
        await query.answer(_DENY_CB_TEXT, show_alert=True)
        return False

    msg = update.effective_message
    if msg is None:
        return False

    sender_chat = getattr(msg, "sender_chat", None)
    if sender_chat is not None:
        if getattr(sender_chat, "id", None) == chat.id and not getattr(
            msg, "is_automatic_forward", False
        ):
            return True
        await msg.reply_text(_DENY_CMD_TEXT)
        return False

    user = getattr(msg, "from_user", None) or update.effective_user
    if _is_anonymous_admin_user(user):
        return True
    if user is None:
        await msg.reply_text(_DENY_CMD_TEXT)
        return False

    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except TelegramError as exc:
        logger.warning(
            "Failed to verify admin status for user %s in chat %s: %s",
            user.id,
            chat.id,
            exc,
        )
        await msg.reply_text(_DENY_CMD_TEXT)
        return False

    if getattr(member, "status", None) in _ADMIN_STATUSES:
        return True
    await msg.reply_text(_DENY_CMD_TEXT)
    return False
