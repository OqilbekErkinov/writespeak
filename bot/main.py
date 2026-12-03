"""Application entrypoint: builds the Bot/Dispatcher and starts polling."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.redis import RedisStorage

from bot.config import settings
from db.database import init_models

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
# WeasyPrint lowers the fontTools logger to DEBUG while it subsets a report's
# fonts (weasyprint.logger.capture_logs), and those records reached this
# handler: hundreds of lines per report PDF, burying the lines that matter.
for _handler in logging.getLogger().handlers:
    _handler.setLevel(logging.INFO)
logger = logging.getLogger(__name__)


def build_dispatcher() -> Dispatcher:
    # A flow left untouched for 30 days is forgotten (2026-11-15: the FSM keys never expired and only grew).
    month = 30 * 24 * 3600
    storage = RedisStorage.from_url(settings.redis_url, state_ttl=month, data_ttl=month)
    dp = Dispatcher(storage=storage)

    # Middlewares (order matters: access control must run before routers below).
    from bot.middlewares.access_control import AccessControlMiddleware

    from bot.middlewares.premium_emoji import MenuPressText

    # a menu button whose emoji is its premium icon sends only its words: its full text back, before any filter
    dp.message.outer_middleware(MenuPressText())
    dp.message.middleware(AccessControlMiddleware())
    dp.callback_query.middleware(AccessControlMiddleware())

    # every button and message of a private chat is a step in user_events (bot/utils/events.py): the panel's
    # 📍 Qadamlar page - where users stop - reads them. After access control: an unknown user leaves nothing.
    from bot.middlewares.event_tracker import EventTracker

    dp.message.middleware(EventTracker())
    dp.callback_query.middleware(EventTracker())

    # Routers
    # NOTE: Mock Test (bot/handlers/mock_test.py, bot/utils/mock_test_flow.py)
    # is intentionally not registered here - built and DB-backed, just
    # switched off pending a later pass, per the user's request on
    # 2026-08-29. Re-enable by importing it and adding its router back below.
    from bot.handlers import (
        account,
        admin_tools,
        check_retry,
        crm,
        fallback,
        group,
        group_assignments,
        language,
        main_menu,
        my_works,
        payments,
        practice,
        progress_quiz,
        share,
        speaking,
        start,
        stats,
        support,
        vocabulary,
        writing,
    )

    # The admins' group (bot/handlers/crm.py) is the only group the bot is in;
    # everything else is for private chats only, so nothing said in the group
    # is ever taken for a student's input.
    dp.include_router(crm.router)
    from bot.handlers import chat_member, survey

    dp.include_router(chat_member.router)  # a user blocking the bot is a step too (bot/utils/events.py)
    private = Router(name="private_chats")
    private.message.filter(F.chat.type == "private")
    private.include_router(admin_tools.router)  # the admins' /emoji and /post, and the message each one awaits
    private.include_router(progress_quiz.router)  # the waiting card's questions, in any state
    private.include_router(survey.router)  # the payment survey's one-tap answer (bot/utils/surveys.py), in any state
    private.include_router(check_retry.router)  # "🔁 Try again" on a stopped check, in its `failed` state
    private.include_router(start.router)
    private.include_router(language.router)
    private.include_router(stats.router)
    private.include_router(payments.router)
    private.include_router(share.router)
    private.include_router(account.router)
    private.include_router(vocabulary.router)
    private.include_router(group.router)
    private.include_router(group_assignments.router)
    private.include_router(main_menu.router)
    private.include_router(support.router)
    private.include_router(writing.router)
    private.include_router(speaking.router)
    private.include_router(practice.router)
    private.include_router(my_works.router)
    private.include_router(fallback.router)  # last: whatever no handler above took gets a "what now" answer
    dp.include_router(private)

    return dp


async def main() -> None:
    await init_models()

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    from bot.middlewares.stale_callbacks import SkipStaleAnswers

    from bot.middlewares.premium_emoji import PremiumEmoji
    from bot.middlewares.retry_unsent import RetryUnsent

    bot.session.middleware(SkipStaleAnswers())  # a button pressed during a deploy still does its job
    bot.session.middleware(PremiumEmoji())  # the admins' premium emoji in every message (bot/utils/premium_emoji.py)
    bot.session.middleware(RetryUnsent())  # last, so closest to the network: a failed connection is tried again
    dp = build_dispatcher()

    from bot.utils import capacity, check_guard, crm, events, nudges, sponsor_alerts, surveys
    from bot.utils.checks_back import notify_back
    from bot.utils.group_scheduler import run_group_jobs
    from bot.utils.vocab_reminders import run_vocab_reminders

    sponsor_alerts.use(bot)  # a sponsor out of coins is told by this bot (bot/utils/quota.py check_quota)
    logger.info("Starting Bandzilla bot (polling mode)")
    # The messages sent while the bot was down (a deploy) are handled now, not dropped: an essay or a voice
    # answer sent during a restart used to vanish without a reply (until 2026-11-15).
    await bot.delete_webhook(drop_pending_updates=False)
    crm.install_error_forwarding()
    # The checks a stopped bot left running: coins back, "🔁 Try again" on their cards (bot/utils/check_guard.py).
    try:
        await check_guard.recover(bot, dp.storage)
    except Exception:  # noqa: BLE001 - the bot still starts; the sweep settles them later
        logger.exception("Recovering the interrupted checks failed")

    async def drain_checks() -> None:
        # aiogram's shutdown event, before the bot session closes: a deploy (SIGTERM) waits for the checks
        # being graded instead of killing them - docker-compose.yml's stop_grace_period is longer than this
        await check_guard.drain()
        await crm.flush_spent()  # the last checks' OpenAI spend into the ledger before the process exits
        await events.flush()  # and the last steps (bot/utils/events.py)

    dp.shutdown.register(drain_checks)
    background = [
        asyncio.create_task(run_vocab_reminders(bot)),
        asyncio.create_task(run_group_jobs(bot)),
        asyncio.create_task(crm.run_sender(bot)),
        asyncio.create_task(notify_back(bot)),  # after a test window: "checks are back"
        asyncio.create_task(check_guard.run_sweeper(bot, dp.storage)),
        asyncio.create_task(crm.run_heartbeat()),  # deploy/watchdog/watchdog.sh watches it
        asyncio.create_task(capacity.run_publisher()),  # the check gate's state, for the panel
        asyncio.create_task(nudges.run_nudges(bot)),  # re-engagement reminders (bot/utils/nudges.py)
        asyncio.create_task(surveys.run_surveys(bot)),  # "what got in the way?" for those who stopped at the payment
        asyncio.create_task(events.run_flusher()),  # the users' steps to the database (bot/utils/events.py)
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for task in background:
            task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
