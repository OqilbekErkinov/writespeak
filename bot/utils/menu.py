"""Which main menu a user gets (bot/keyboards/main_menu_kb.py's kinds; the user, 2026-12-04): a student in a
teacher's group - all six buttons; a teacher - Guruh and Hisobim under Writing/Speaking; everyone else -
Lug'atim and Hisobim. Whoever is both a teacher and somebody's student gets all six. What a menu leaves out is a
button inside Hisobim (bot/keyboards/account_kb.py).
"""
from __future__ import annotations

import logging

from aiogram.types import ReplyKeyboardMarkup

from bot.keyboards.main_menu_kb import MENU_FULL, MENU_PLAIN, MENU_TEACHER, main_menu_kb
from db import crud
from db.database import get_session
from db.models import UserRole

logger = logging.getLogger(__name__)


async def menu_kind(user_id: int) -> str:
    """Never raises: with the database away, all the buttons (nothing is out of reach)."""
    try:
        async with get_session() as session:
            if await crud.get_member_groups(session, user_id):
                return MENU_FULL
            user = await crud.get_user(session, user_id)
            teaches = (
                (user is not None and user.role == UserRole.teacher)
                or bool(await crud.get_managed_groups(session, user_id))
                or await crud.get_user_center(session, user_id) is not None
            )
        return MENU_TEACHER if teaches else MENU_PLAIN
    except Exception:  # noqa: BLE001
        logger.warning("Menu of user %s not read - showing every button", user_id, exc_info=True)
        return MENU_FULL


async def main_menu(user_id: int, lang: str) -> ReplyKeyboardMarkup:
    return main_menu_kb(lang, await menu_kind(user_id))
