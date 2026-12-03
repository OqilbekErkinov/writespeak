"""Records every button press and message of a private chat as a step (bot/utils/events.py): the main menu's
buttons `menu:<section>`, an inline button's key `tap:<key>`, a command `cmd:<name>`, any other message
`msg:<kind>` - each with the FSM state it arrived in. Never the text of a message, never a button's ids or
tokens. Sits after AccessControlMiddleware, so a blocked or unknown user leaves nothing; never slows or stops
a handler (the flow's state is the one aiogram already read for the handler - `raw_state`; a bounded read only
when it is missing - and any failure is swallowed).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.keyboards import main_menu_kb as menu
from bot.utils import events

logger = logging.getLogger(__name__)

STATE_WAIT = 0.3  # seconds: a slow Redis never holds a student's update up

# main-menu button -> the section's key (the three languages of a label share one)
MENU_KEYS = {
    menu.BTN_WRITING: "writing", menu.BTN_SPEAKING: "speaking", menu.BTN_PRACTICE: "practice",
    menu.BTN_MY_WORKS: "my_works",
    menu.BTN_VOCAB_UZ: "vocab", menu.BTN_VOCAB_RU: "vocab", menu.BTN_VOCAB_EN: "vocab",
    menu.BTN_ACCOUNT_UZ: "account", menu.BTN_ACCOUNT_RU: "account", menu.BTN_ACCOUNT_EN: "account",
    menu.BTN_GROUP_UZ: "group", menu.BTN_GROUP_RU: "group", menu.BTN_GROUP_EN: "group",
    menu.BTN_SUPPORT_UZ: "support", menu.BTN_SUPPORT_RU: "support", menu.BTN_SUPPORT_EN: "support",
}
_COMMAND = re.compile(r"^/([A-Za-z_]{1,24})")


def classify(event: TelegramObject) -> tuple[str, int] | None:
    """(the step's key, the user's id) for an update, or None when it is not recorded (not a private chat, a bot,
    a button with nothing to key it by)."""
    user = getattr(event, "from_user", None)
    if user is None or user.is_bot:
        return None
    if isinstance(event, CallbackQuery):
        if event.message is not None and event.message.chat.type != "private":
            return None
        key = events.tap_key(event.data)
        return (f"tap:{key}", user.id) if key else None
    if isinstance(event, Message):
        if event.chat.type != "private":
            return None
        text = event.text or ""
        if text in MENU_KEYS:
            return f"menu:{MENU_KEYS[text]}", user.id
        command = _COMMAND.match(text)
        if command:
            return f"cmd:{command.group(1).lower()}", user.id
        # .value: content_type is a str enum, and in an f-string Python 3.11 writes "ContentType.TEXT"
        return f"msg:{getattr(event.content_type, 'value', event.content_type)}", user.id
    return None


class EventTracker(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        try:
            found = classify(event)
            if found is not None:
                key, user_id = found
                events.track(user_id, key, st=await self._state(data))
        except Exception:  # noqa: BLE001
            logger.debug("Step not recorded", exc_info=True)
        return await handler(event, data)

    @staticmethod
    async def _state(data: Dict[str, Any]) -> str | None:
        if "raw_state" in data:  # aiogram's FSM middleware has read it already: no second round trip to Redis
            return data["raw_state"]
        fsm = data.get("state")
        if fsm is None:
            return None
        try:
            return await asyncio.wait_for(fsm.get_state(), STATE_WAIT)
        except Exception:  # noqa: BLE001
            return None
