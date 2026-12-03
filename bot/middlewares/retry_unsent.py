"""A message Telegram never received is sent again (2026-12-03, the errors page: "Cannot connect to host
api.telegram.org [Connection reset by peer]" - a student pressed a button and got nothing).

Only a failed connection (aiohttp's ClientConnector* errors): the request never left, so sending it again cannot
make a second copy. A timeout or a dropped answer may have arrived - those are never repeated here. getUpdates is
left to the dispatcher, which retries it itself.

Registered last in bot/main.py, so it sits closest to the network: only the HTTP request is repeated.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates

logger = logging.getLogger(__name__)

DELAYS = (1.0, 3.0)  # seconds before the second and the third try
NEVER_SENT = "ClientConnector"  # aiogram's message starts with the aiohttp error's name


class RetryUnsent(BaseRequestMiddleware):
    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        for attempt, delay in enumerate((*DELAYS, None), 1):
            try:
                return await make_request(bot, method)
            except TelegramNetworkError as e:
                if delay is None or isinstance(method, GetUpdates) or NEVER_SENT not in str(e.message):
                    raise
                logger.info("%s did not reach Telegram (try %d) - again in %ss: %s",
                            type(method).__name__, attempt, delay, e.message)
                await asyncio.sleep(delay)
