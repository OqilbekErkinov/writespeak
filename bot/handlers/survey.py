"""The answer to the payment survey (bot/utils/surveys.py): one tap on a reason. It is recorded as a step
(`survey_answer`: the kind of question and the reason - bot/utils/events.py) the panel shows next to the person;
the buttons go, the message thanks them, and the answer lands in the admins' group's 💬 Murojaatlar, where a
reply reaches the student. "Another reason" also leads to the admins' chat (bot/handlers/support.py), where
they can say it in words. A second tap on the same message counts once."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.i18n import t
from bot.keyboards.support_kb import CB_SUPPORT_WRITE
from bot.utils import crm_events, events, surveys
from bot.utils.crm import redis

logger = logging.getLogger(__name__)
router = Router(name="survey")


@router.callback_query(F.data.startswith(surveys.PREFIX))
async def answer(callback: CallbackQuery, lang: str) -> None:
    await callback.answer()
    parsed = surveys.parse(callback.data)
    if parsed is None or callback.message is None:
        return
    kind, reason = parsed
    user_id = callback.from_user.id
    first = True
    try:
        first = bool(await redis().set(surveys.ANSWERED_KEY.format(uid=user_id, message_id=callback.message.message_id),
                                       1, nx=True, ex=surveys.TTL))
    except Exception:  # noqa: BLE001 - Redis away: the answer still counts
        logger.warning("Survey answer lock not taken for %s", user_id, exc_info=True)
    if first:
        events.track(user_id, events.SURVEY_ANSWER, kind=kind, reason=reason)
        await crm_events.survey_answer(user_id, kind, reason)  # 💬 Murojaatlar: a reply there reaches them
    markup = None
    if reason == "other":
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t("acc.btn_support", lang), callback_data=CB_SUPPORT_WRITE)]])
    text = t("survey.thanks_other" if reason == "other" else "survey.thanks", lang)
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramAPIError:  # too old to edit, or already edited: say it as a new message
        try:
            await callback.message.answer(text, reply_markup=markup)
        except TelegramAPIError:
            logger.info("Survey thanks to %s not sent", user_id)
