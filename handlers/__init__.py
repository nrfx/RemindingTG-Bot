"""Telegram command and inline-callback handlers package for RemindingTG-Bot."""

from __future__ import annotations

from datetime import datetime

from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from .callbacks import handle_callback
from .common import BOT_COMMANDS
from .group_sync import cmd_setgroup, cmd_sync, cmd_ungroup
from .links_overrides import cmd_link, cmd_links, cmd_override, cmd_unlink
from .manual import cmd_add, cmd_import, cmd_remove
from .pause_skip import cmd_pause, cmd_resume, cmd_skip
from .permissions import require_admin
from .settings import PRESET_LEADS, PRESET_TIMEZONES, cmd_settings
from .subgroups import cmd_subgroup
from .view import cmd_next, cmd_schedule, cmd_start, cmd_today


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
    app.add_handler(CommandHandler("subgroup", cmd_subgroup))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CallbackQueryHandler(handle_callback))


__all__ = [
    "BOT_COMMANDS",
    "PRESET_LEADS",
    "PRESET_TIMEZONES",
    "cmd_add",
    "cmd_import",
    "cmd_link",
    "cmd_links",
    "cmd_next",
    "cmd_override",
    "cmd_pause",
    "cmd_remove",
    "cmd_resume",
    "cmd_schedule",
    "cmd_setgroup",
    "cmd_settings",
    "cmd_skip",
    "cmd_start",
    "cmd_subgroup",
    "cmd_sync",
    "cmd_today",
    "cmd_ungroup",
    "cmd_unlink",
    "datetime",
    "handle_callback",
    "post_init",
    "register_handlers",
    "require_admin",
]
