"""A user blocking (or later unblocking) the bot, as a step (bot/utils/events.py, 2026-12-02): "stopped because
they blocked the bot" is a different story from "stopped at the paywall", and the panel's last-step table must be
able to say so. Telegram sends this update (my_chat_member) only to a bot that has a handler for it - hence this
router. Private chats only; the admins' group has its own handler (bot/handlers/crm.py)."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.types import ChatMemberUpdated

from bot.utils import events

router = Router(name="chat_member")

GONE = {ChatMemberStatus.KICKED, ChatMemberStatus.LEFT}


@router.my_chat_member(F.chat.type == "private")
async def bot_blocked_or_unblocked(update: ChatMemberUpdated) -> None:
    status = update.new_chat_member.status
    if status in GONE:
        events.track(update.chat.id, events.BLOCKED)
    elif status == ChatMemberStatus.MEMBER and update.old_chat_member.status in GONE:
        events.track(update.chat.id, events.UNBLOCKED)
