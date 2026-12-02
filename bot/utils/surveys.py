"""The one-tap question to a student who stopped at the payment: "what got in the way?" (the owner's request,
2026-12-02, phase 2 of "where do they stop before paying" - phase 1 is bot/utils/events.py and the panel's
📍 Qadamlar page, which say WHERE; this says WHY, in the student's own words - one button).

Three moments, three questions (the same few reasons, so the answers add up):
- `cancel`: right after they cancelled a pack (bot/handlers/payments.py) - the best moment there is;
- `receipt`: they chose a pack, saw the card number and sent no receipt - asked SURVEY_AFTER_HOURS later, when
  they have surely had time to pay (the pack request itself expires after a day);
- `pack`: the paywall or the packs list was shown and no pack was chosen, and their coins are still short of a
  check - the same wait.
A student is asked once per SURVEY_REPEAT_DAYS days, whatever the moment; the answer is a step too
(`survey_answer`: the kind and the reason, bot/handlers/survey.py), and so is the question (`survey_asked`), so
the panel counts both and shows the answers next to the people (db/step_stats.py survey).

The rules of bot/utils/nudges.py apply to the two later moments, because they are messages the bot starts: only
students, only between nudge_from_hour and nudge_to_hour Tashkent time, never while checks are closed, never to
someone who switched the reminders off or blocked the bot, never to someone using the bot right now, and not
within nudge_min_gap_hours of another reminder (the survey sets that gap too - it counts as one). Marked before
sending, so a restart never asks twice. The question on the spot (`cancel`) answers their own tap, so only the
once-per-14-days rule and the reminders switch apply to it.

Redis: survey:asked:<user id> (once per SURVEY_REPEAT_DAYS), survey:answered:<user id>:<message id> (a double tap
counts once). No table: the question and the answer live in `user_events`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select

from bot.config import settings
from bot.i18n import t
from bot.utils import activity, events, nudges
from bot.utils.coins import TYPICAL_CHECK
from bot.utils.crm import redis
from db.database import get_session
from db.models import PaymentRequest, PaymentStatus, User, UserEvent

logger = logging.getLogger(__name__)

PREFIX = "sv:"  # the buttons: sv:<kind>:<reason>
ASKED_KEY = "survey:asked:{uid}"
ANSWERED_KEY = "survey:answered:{uid}:{message_id}"
START_DELAY = 90  # seconds after the bot starts before the first round
TTL = 40 * 24 * 3600

# kind -> the reasons offered, in this order (the texts: bot/i18n.py survey.r_<reason>)
REASONS = {
    "cancel": ("price", "method", "trust", "later", "how", "other"),
    "receipt": ("price", "method", "trust", "later", "how", "other"),
    "pack": ("price", "method", "trust", "no_need", "other"),
}
KINDS = tuple(REASONS)
PAYMENT_STEPS = (events.PAYWALL, events.PACKS_VIEW, events.PACK_CHOSEN, events.RECEIPT_SENT, events.PAY_CANCELLED)


@dataclass
class Target:
    user_id: int
    lang: str
    kind: str  # receipt | pack


def keyboard(kind: str, lang: str) -> InlineKeyboardMarkup:
    """One reason to a row, "other" last."""
    rows = [[InlineKeyboardButton(text=t(f"survey.r_{reason}", lang), callback_data=f"{PREFIX}{kind}:{reason}")]
            for reason in REASONS[kind]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def question(kind: str, lang: str) -> str:
    return t(f"survey.q_{kind}", lang)


def parse(data: str | None) -> tuple[str, str] | None:
    """("receipt", "price") from "sv:receipt:price"; None for anything that is not one of our buttons."""
    if not data or not data.startswith(PREFIX):
        return None
    parts = data[len(PREFIX):].split(":")
    if len(parts) != 2 or parts[0] not in REASONS or parts[1] not in REASONS[parts[0]]:
        return None
    return parts[0], parts[1]


# --- on the spot --------------------------------------------------------------------------------------------


async def ask_now(message, lang: str, kind: str = "cancel") -> bool:
    """The question under a student's own action (a pack cancelled), in the chat of `message`. Once per
    SURVEY_REPEAT_DAYS days; never for someone who switched the reminders off. Never raises. True when asked."""
    if not settings.survey_enabled:
        return False
    try:
        user_id = message.chat.id
        if not await nudges.reminders_on(user_id):
            return False
        if not await redis().set(ASKED_KEY.format(uid=user_id), int(time.time()), nx=True,
                                 ex=settings.survey_repeat_days * 24 * 3600):
            return False
        await message.answer(question(kind, lang), reply_markup=keyboard(kind, lang))
        events.track(user_id, events.SURVEY_ASKED, kind=kind)
        return True
    except Exception:  # noqa: BLE001 - the question is a nicety: the flow it comes after goes on
        logger.warning("Survey question not sent", exc_info=True)
        return False


# --- later: who is due ----------------------------------------------------------------------------------------


def decide(last: dict[str, datetime], now: datetime) -> str | None:
    """Which question a student is due, from the time of their latest step of each payment kind: "receipt" - the
    last thing they did was choose a pack, SURVEY_AFTER_HOURS ago or more; "pack" - it was seeing the paywall or
    the packs; None - they sent a receipt or cancelled (asked on the spot), or it is too soon."""
    if not last:
        return None
    event = max(last, key=lambda e: last[e])
    ready = now - timedelta(hours=settings.survey_after_hours)
    if last[event] > ready:
        return None
    if event == events.PACK_CHOSEN:
        return "receipt"
    if event in (events.PAYWALL, events.PACKS_VIEW):
        return "pack"
    return None


async def targets(session, now: datetime) -> list[Target]:
    """The students due a question now (before the Redis rules: asked lately, switched off, active...)."""
    since = now - timedelta(hours=settings.survey_max_age_hours)
    rows = (await session.execute(
        select(UserEvent.user_id, UserEvent.event, func.max(UserEvent.created_at))
        .where(UserEvent.event.in_(PAYMENT_STEPS), UserEvent.created_at >= since, UserEvent.created_at <= now)
        .group_by(UserEvent.user_id, UserEvent.event)
    )).all()
    per_user: dict[int, dict[str, datetime]] = {}
    for user_id, event, when in rows:
        per_user.setdefault(user_id, {})[event] = when
    due = {u: k for u, last in per_user.items() if (k := decide(last, now))}
    if not due:
        return []
    paid = {r[0] for r in (await session.execute(
        select(PaymentRequest.user_id).where(PaymentRequest.user_id.in_(list(due)), PaymentRequest.is_test.is_(False),
                                             PaymentRequest.status == PaymentStatus.approved,
                                             PaymentRequest.reviewed_at >= since))).all()}
    people = (await session.execute(
        select(User.id, User.language, User.coin_balance).where(User.id.in_(list(due)), *nudges._students())
    )).all()
    out = []
    for user_id, lang, balance in people:
        kind = due[user_id]
        if user_id in paid:
            continue  # their payment went through meanwhile
        if kind == "pack" and balance >= TYPICAL_CHECK:
            continue  # coins for a check again (a gift, a group): no payment is in their way
        out.append(Target(user_id, lang or "uz", kind))
    return sorted(out, key=lambda x: x.user_id)


async def send_round(bot: Bot, now: datetime | None = None) -> dict[str, int]:
    """Asks everyone due now. {"sent", "blocked", "failed"}."""
    now = now or datetime.now(timezone.utc)
    counts = {"sent": 0, "blocked": 0, "failed": 0}
    r = redis()
    if await nudges._closed() or not nudges.in_hours(now):
        return counts
    closed_at = await r.get(nudges.CLOSED_KEY)
    if closed_at and time.time() - float(closed_at) < settings.nudge_min_gap_hours * 3600:
        return counts
    async with get_session() as session:
        due = await targets(session, now)
    if not due:
        return counts
    optout = {int(x) for x in await r.smembers(nudges.OPTOUT_KEY)}
    blocked = {int(k): float(v) for k, v in (await r.hgetall(nudges.BLOCKED_KEY)).items()}
    ids = [x.user_id for x in due]
    seen = {uid: float(v) for uid, v in zip(ids, await r.hmget(activity.LAST_SEEN_KEY, ids)) if v}
    pause = 1 / max(settings.nudge_per_second, 0.1)
    for target in due:
        if counts["sent"] >= settings.survey_max_per_round:
            break
        uid = target.user_id
        if uid in optout:
            continue
        if uid in blocked:
            if seen.get(uid, 0) <= blocked[uid]:
                continue
            await r.hdel(nudges.BLOCKED_KEY, uid)
        if seen.get(uid, 0) > time.time() - settings.nudge_skip_active_minutes * 60:
            continue  # using the bot right now: a later round
        if await r.exists(nudges.GAP_KEY.format(uid=uid)):
            continue  # another message went lately
        # marked before sending: a restart halfway never asks twice
        if not await r.set(ASKED_KEY.format(uid=uid), int(time.time()), nx=True,
                           ex=settings.survey_repeat_days * 24 * 3600):
            continue
        await r.set(nudges.GAP_KEY.format(uid=uid), 1, ex=max(1, settings.nudge_min_gap_hours) * 3600)
        result = await nudges._send(bot, uid, question(target.kind, target.lang), keyboard(target.kind, target.lang))
        counts[result] += 1
        if result == "sent":
            events.track(uid, events.SURVEY_ASKED, kind=target.kind)
        elif result == "blocked":
            await r.hset(nudges.BLOCKED_KEY, uid, time.time())
        await asyncio.sleep(pause)
    if any(counts.values()):
        logger.info("Payment survey: %(sent)d asked, %(blocked)d blocked, %(failed)d failed", counts)
    return counts


async def run_surveys(bot: Bot) -> None:
    """The background task (bot/main.py): a round every settings.nudge_every_minutes."""
    if not settings.survey_enabled:
        logger.info("The payment survey is off (SURVEY_ENABLED=false)")
        return
    await asyncio.sleep(START_DELAY)
    while True:
        try:
            await send_round(bot)
        except Exception:  # noqa: BLE001 - the next round tries again
            logger.exception("Sending the payment survey failed")
        await asyncio.sleep(max(1, settings.nudge_every_minutes) * 60)
