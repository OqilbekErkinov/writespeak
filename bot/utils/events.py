"""What users do in the bot, step by step (the owner's request, 2026-12-02: "where do they stop - maybe the
payment is not comfortable - we must know the exact steps").

Until now the bot knew only the two ends of a story: the user row and the checks/payments they ended with
(webapp/analytics.py's 📈 Voronka). Nothing said what happened in between - which screen the person saw last,
whether the paywall was shown and the packs opened, whether a card number was seen and no receipt followed. A
pack request tapped and cancelled was even deleted. Now every step is one row of `user_events`:

- by a middleware (bot/middlewares/event_tracker.py) for everything a user presses or sends: `menu:<section>`
  (a main-menu button), `tap:<callback key>` (an inline button - its key without any id or token, see
  `tap_key`), `cmd:<name>`, `msg:<kind>` (the KIND of message - text, photo, voice - never its content), each
  with the FSM state it arrived in (`st`): that is where "stopped at awaiting_answer" comes from;
- by the handlers, for the steps that matter and that a button alone does not tell: `start`, `lang_picked`,
  `onboarded`, `check_start`, `report_delivered`, `check_stopped`, `paywall`, `packs_view`, `pack_chosen`,
  `receipt_sent`, `pay_cancelled`, `nudge_sent` (a payment's outcome is read from payment_requests: the
  panel decides payments in another process, which writes no steps).

Private by design: no essay, no answer, no question, no callback token, no payment id in any row - only keys,
small numbers and the names of FSM states. `track` never blocks and never raises: a step is added to an
in-memory buffer, and `run_flusher` writes the buffer in one INSERT every few seconds (a bot that is busy with
100 checks must not wait for a database round trip per button). A crash loses at most the last few seconds;
a database that is away keeps the buffer (capped) and tries again. Rows older than KEEP_DAYS are deleted.

The panel reads them in webapp/steps.py; admins' own steps are recorded too (testing the bot shows up on their
profile) and left out of every count there, as everywhere in the business pages.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, insert
from sqlalchemy import exc as sa_exc

from db.database import get_session
from db.models import UserEvent

logger = logging.getLogger(__name__)

KEEP_DAYS = 180
FLUSH_EVERY = 3.0  # seconds
PURGE_EVERY = 3600.0
MAX_BUFFER = 5000  # steps kept in memory while the database is away
MAX_BATCH = 1000
MAX_TEXT = 60  # a meta value's text is cut to this

# the steps the handlers write by name (the panel's funnels count these)
START = "start"
LANG_PICKED = "lang_picked"
ONBOARDED = "onboarded"
CHECK_START = "check_start"
REPORT_DELIVERED = "report_delivered"
CHECK_STOPPED = "check_stopped"
PAYWALL = "paywall"
PACKS_VIEW = "packs_view"
PACK_CHOSEN = "pack_chosen"
RECEIPT_SENT = "receipt_sent"
PAY_CANCELLED = "pay_cancelled"
NUDGE_SENT = "nudge_sent"
RECEIPT_EXPIRED = "receipt_expired"  # a receipt for a pack tapped over a day ago
FRICTION = "friction"  # the bot turned them back: input not readable, too short, an essay as the question, busy...
BLOCKED = "blocked_bot"  # they blocked (or deleted) the bot
UNBLOCKED = "unblocked_bot"
SURVEY_ASKED = "survey_asked"  # the payment question was sent (bot/utils/surveys.py): its kind
SURVEY_ANSWER = "survey_answer"  # one tap on a reason: the kind and the reason (bot/handlers/survey.py)

_buffer: list[dict] = []
_dropped = 0

_SEGMENT = re.compile(r"^[a-z][a-z0-9_]{0,15}$")  # a word (maybe with a digit: "task1"), never an id or a token


def tap_key(data: str | None) -> str | None:
    """An inline button's callback data without anything that identifies a record: its leading words only -
    "pay_approve:1234" -> "pay_approve", "gr:stu:5:77:0" -> "gr:stu", "chk:retry:<token>" -> "chk:retry",
    "lang_onboard:uz" -> "lang_onboard:uz". The key stops at the first segment that is not a plain lower-case
    word (a number, a token, a code), and keeps at most three."""
    if not data:
        return None
    words: list[str] = []
    for segment in data.split(":"):
        if not _SEGMENT.match(segment):
            break
        words.append(segment)
        if len(words) == 3:
            break
    return ":".join(words) or None


def _clean(meta: dict) -> dict | None:
    out: dict = {}
    for key, value in meta.items():
        if value is None:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            out[key] = value
        else:
            out[key] = str(value)[:MAX_TEXT]
    return out or None


def track(user_id: int | None, event: str, **meta) -> None:
    """One step of `user_id`. Synchronous, instant, never raises: the step waits in the buffer for the next flush."""
    global _dropped
    if not user_id or not event:
        return
    try:
        if len(_buffer) >= MAX_BUFFER:
            _dropped += 1  # the database has been away a long time: the newest are dropped, the buffer stays small
            return
        _buffer.append({"user_id": int(user_id), "event": event[:64], "meta": _clean(meta),
                        "created_at": datetime.now(timezone.utc)})
    except Exception:  # noqa: BLE001 - tracking must never break a handler
        logger.debug("Step %r of %s not recorded", event, user_id, exc_info=True)


def pending() -> int:
    return len(_buffer)


async def flush() -> int:
    """Writes the buffered steps (in batches). Returns how many were written; what a failed batch holds goes
    back to the front of the buffer for the next try."""
    global _dropped
    written = 0
    while _buffer:
        batch = _buffer[:MAX_BATCH]
        del _buffer[:MAX_BATCH]
        try:
            async with get_session() as session:
                await session.execute(insert(UserEvent), batch)
                await session.commit()
            written += len(batch)
        except Exception as e:  # noqa: BLE001
            if _is_poison(e) and len(batch) > 1:
                # the data is the trouble, not the database: one bad row must not hold the others for ever
                written += await _one_by_one(batch)
                continue
            if _is_poison(e):
                logger.error("A step the database refuses was dropped: %r", batch[0], exc_info=True)
                continue
            # the database is away: try again at the next flush
            logger.warning("%s steps not written - kept for the next flush", len(batch), exc_info=True)
            _buffer[:0] = batch[: max(0, MAX_BUFFER - len(_buffer))]
            return written
    if _dropped:
        logger.warning("%s steps dropped while the buffer was full", _dropped)
        _dropped = 0
    return written


def _is_poison(error: BaseException) -> bool:
    """True when the batch itself is refused (a value the column cannot take, a value that cannot be turned into
    JSON) - as opposed to a database that cannot be reached, whose batch is kept and tried again."""
    if isinstance(error, (sa_exc.DataError, sa_exc.IntegrityError)):  # a value the column cannot take
        return True
    if isinstance(error, sa_exc.DBAPIError):  # the connection, the server, a missing table: not the data's fault
        return False
    # a value that cannot be turned into JSON / bound (psycopg raises it as it is, SQLAlchemy as a StatementError)
    return isinstance(error, (sa_exc.StatementError, TypeError, ValueError, OverflowError))


async def _one_by_one(batch: list[dict]) -> int:
    """A refused batch, row by row: the rows that go in are written, the ones the database refuses are logged and
    dropped, and a database that goes away halfway keeps the rest for the next flush."""
    written = 0
    for i, row in enumerate(batch):
        try:
            async with get_session() as session:
                await session.execute(insert(UserEvent), [row])
                await session.commit()
            written += 1
        except Exception as e:  # noqa: BLE001
            if _is_poison(e):
                logger.error("A step the database refuses was dropped: %r", row, exc_info=True)
                continue
            _buffer[:0] = batch[i: i + max(0, MAX_BUFFER - len(_buffer))]
            break
    return written


async def purge(now: datetime | None = None) -> int:
    """Deletes the steps older than KEEP_DAYS days."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)
    async with get_session() as session:
        result = await session.execute(delete(UserEvent).where(UserEvent.created_at < cutoff))
        await session.commit()
    return result.rowcount or 0


async def run_flusher() -> None:
    """The bot's background task: the buffer to the database every FLUSH_EVERY seconds, the old rows out once
    an hour, and a last flush when the bot is stopped."""
    last_purge = 0.0
    loop = asyncio.get_running_loop()
    try:
        while True:
            await asyncio.sleep(FLUSH_EVERY)
            await flush()
            if loop.time() - last_purge >= PURGE_EVERY:
                last_purge = loop.time()
                try:
                    removed = await purge()
                    if removed:
                        logger.info("%s old steps deleted", removed)
                except Exception:  # noqa: BLE001
                    logger.warning("Old steps not deleted", exc_info=True)
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(flush(), 5)
        except Exception:  # noqa: BLE001
            pass
        raise
