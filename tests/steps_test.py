"""2026-12-02, the owner's request: "where do users stop - maybe the payment is not comfortable - we must know the
exact steps". The bot now records every step (bot/utils/events.py -> user_events, migration 0029) and the panel's
📍 Qadamlar page and a user's profile show them (db/step_stats.py, webapp/steps.py). Offline: a throwaway
Postgres + Redis (run_test.sh), Telegram a fake. Checked:

1. the migration, and the step key rules (what a button's key keeps, what never reaches the table);
2. the buffer: instant, never raises, the cut of long values, a batch written once, kept when the database is
   away, capped, the old rows purged;
3. the middleware and the real handlers through the dispatcher: /start, the language pick, a menu button, a
   paywall, a pack chosen, a pack cancelled, a receipt sent - one step each, with the state of the flow;
4. exact numbers on a seeded dataset: the way in, the payment way, where they stopped, the packs, the waits,
   the people who chose a pack and never sent a receipt - and who is left out (admins, teachers, test
   payments, people from before the recording began);
5. the pages: /steps for an admin, closed to a teacher and to a signed-out visitor, any odd parameter safe;
   the profile's step list.
"""
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from bot.config import settings  # noqa: E402

settings.web_2fa = False  # signs in with the password alone: the two-step sign-in is tests/panel_access_test.py
settings.admin_telegram_ids = "111"

fails: list[str] = []


def check(name: str, ok, detail="") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


NOW = datetime.now(timezone.utc)
DP: list = []  # the dispatcher of the first handler part, reused by the next
H = timedelta(hours=1)
ADMIN, TEACHER = 111, 9_300_098
U1, U2, U3, U4, U5, U6, U7, U8 = range(9_300_001, 9_300_009)
NEW, TAPPER = 9_300_201, 9_300_202  # the dispatcher part's students
NAMES = {U1: "Bir Instagram", U2: "Ikki Instagram", U3: "Uch Direkt", U4: "Tort Direkt", U5: "Besh Direkt",
         U6: "Olti Noma'lum", U7: "Yetti Eski", U8: "Sakkiz Faol"}


def client():
    from webapp.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


async def ensure_redis() -> None:
    """The real Redis of the test environment - or, on a PC without one, an in-memory stand-in."""
    from bot.utils import crm

    try:
        await asyncio.wait_for(crm.redis().ping(), 2)
    except Exception:  # noqa: BLE001
        import fakeredis

        crm._redis = fakeredis.FakeAsyncRedis(decode_responses=True)


# --- 1. the migration and the key rules ------------------------------------------------------------------------


async def migration() -> None:
    from sqlalchemy import text

    from db.database import get_session

    async with get_session() as s:
        cols = {r[0]: (r[1], r[2]) for r in (await s.execute(text(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'user_events'"))).all()}
        indexes = {r[0] for r in (await s.execute(text(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'user_events'"))).all()}
        version = (await s.execute(text("SELECT version_num FROM alembic_version"))).scalar()
    check("migration 0029: user_events has its columns", set(cols) == {"id", "user_id", "event", "meta", "created_at"}, cols)
    check("...id and user_id are bigints, meta may be empty", cols["id"][0] == "bigint" and cols["user_id"][0] == "bigint"
          and cols["meta"][1] == "YES" and cols["event"][1] == "NO", cols)
    check("...its three indexes", {"ix_user_events_user_at", "ix_user_events_event_at", "ix_user_events_at"} <= indexes, indexes)
    check("...and it is the head", version == "0029", version)


def key_rules() -> None:
    from bot.utils.events import tap_key

    cases = {
        None: None, "": None, "1234": None, ":": None,
        "pay_approve:1234": "pay_approve", "pay_rjr:12:amount": "pay_rjr", "pay_cancel:77": "pay_cancel",
        "writing:task1": "writing:task1", "speaking:part3": "speaking:part3", "speaking:mode:each": "speaking:mode:each",
        "lang_onboard:uz": "lang_onboard:uz", "buy:25": "buy", "giftbuy:50": "giftbuy", "acc:topup:st": "acc:topup:st",
        "chk:retry:" + "ab" * 16: "chk:retry",  # a token never reaches the table
        "gr:stu:5:77:0": "gr:stu", "gr:g:5": "gr:g", "vocab:ans:3:2": "vocab:ans", "practice:q:812": "practice:q",
        "nav:main": "nav:main", "confirm_text": "confirm_text", "Writing:Task1": None,
        "as:type:w1": "as:type:w1", "a:b:c:d:e": "a:b:c",
    }
    bad = {k: (tap_key(k), v) for k, v in cases.items() if tap_key(k) != v}
    check("a button's key keeps its words, never an id or a token", not bad, bad)


# --- 2. the buffer ---------------------------------------------------------------------------------------------


async def buffer_rules() -> None:
    from sqlalchemy import func, select

    from bot.utils import events
    from db import step_stats
    from db.database import get_session
    from db.models import UserEvent

    events._buffer.clear()
    started = time.perf_counter()
    for i in range(2000):
        events.track(5_000_000 + i, "tap:writing:task1", st="WritingStates:awaiting_prompt")
    took = time.perf_counter() - started
    check("2000 steps buffered at once, in well under a second, nothing written yet",
          took < 1 and events.pending() == 2000, took)
    events.track(None, "x")
    events.track(0, "x")
    events.track(1, "")
    check("no user or no key: nothing recorded, nothing raised", events.pending() == 2000)
    events._buffer.clear()

    events.track(5_100_001, "pack_chosen", coins=10, note="x" * 500, gone=None, ok=True)
    row = events._buffer[0]
    check("a value is cut, None dropped, numbers and booleans kept",
          row["meta"] == {"coins": 10, "note": "x" * events.MAX_TEXT, "ok": True}, row["meta"])
    events.track(5_100_001, "e" * 200)
    check("a long key is cut to the column", len(events._buffer[1]["event"]) == 64)
    events.track(5_100_001, "start")
    check("a step without facts has no meta", events._buffer[2]["meta"] is None)

    written = await events.flush()
    async with get_session() as s:
        n = (await s.execute(select(func.count()).select_from(UserEvent).where(UserEvent.user_id == 5_100_001))).scalar()
    check("flush writes the buffer in one go and empties it", written == 3 and n == 3 and events.pending() == 0, (written, n))

    # the database away: the batch stays for the next flush, nothing is lost or doubled
    import db.database as dbm

    real = events.get_session

    def broken():
        raise ConnectionError("db away")

    events.get_session = broken
    events.track(5_100_002, "start")
    events.track(5_100_002, "lang_picked")
    lost = await events.flush()
    events.get_session = real
    check("a database that is away: nothing written, both steps kept", lost == 0 and events.pending() == 2, events.pending())
    again = await events.flush()
    async with get_session() as s:
        n = (await s.execute(select(func.count()).select_from(UserEvent).where(UserEvent.user_id == 5_100_002))).scalar()
    check("...and written at the next flush, once each", again == 2 and n == 2 and events.pending() == 0, (again, n))

    # a long outage: the buffer is capped, the newest are dropped
    events._buffer.clear()
    old_max = events.MAX_BUFFER
    events.MAX_BUFFER = 10
    for i in range(25):
        events.track(5_100_003, "tap:x")
    events.MAX_BUFFER = old_max
    check("the buffer is capped while the database is away", events.pending() == 10, events.pending())
    events._buffer.clear()

    # the old rows
    async with get_session() as s:
        s.add_all([UserEvent(user_id=5_100_009, event="old", created_at=NOW - timedelta(days=events.KEEP_DAYS + 2)),
                   UserEvent(user_id=5_100_009, event="recent", created_at=NOW - timedelta(days=events.KEEP_DAYS - 2))])
        await s.commit()
    removed = await events.purge(NOW)
    async with get_session() as s:
        left = [r[0] for r in (await s.execute(select(UserEvent.event).where(UserEvent.user_id == 5_100_009))).all()]
    check("rows older than KEEP_DAYS are purged, newer kept", removed >= 1 and left == ["recent"], (removed, left))
    async with get_session() as s:
        from sqlalchemy import delete

        await s.execute(delete(UserEvent))  # the numbers below start from an empty table
        await s.commit()
        check("(the table emptied for the numbers)", await step_stats.tracking_start(s) is None)


# --- 3. the middleware and the real handlers -------------------------------------------------------------------


def keys(events_mod) -> list[tuple]:
    return [(e["user_id"], e["event"], e["meta"]) for e in events_mod._buffer]


def classify_rules() -> None:
    from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, User

    from bot.middlewares.event_tracker import MENU_KEYS, classify
    from bot.keyboards import main_menu_kb as menu

    me = User(id=7, is_bot=False, first_name="S")

    def msg(**kw):
        chat = kw.pop("chat", Chat(id=7, type="private"))
        return Message(message_id=1, date=NOW, chat=chat, from_user=kw.pop("user", me), **kw)

    check("a main-menu button: menu:<section>, in every language", classify(msg(text=menu.BTN_WRITING)) == ("menu:writing", 7)
          and classify(msg(text=menu.BTN_VOCAB_RU)) == ("menu:vocab", 7) and classify(msg(text=menu.BTN_ACCOUNT_EN)) == ("menu:account", 7))
    check("...every menu button has a key", set(MENU_KEYS) == menu.MENU_BUTTON_TEXTS)
    check("a command: cmd:<name>, its arguments never kept", classify(msg(text="/start gift_SECRET123")) == ("cmd:start", 7)
          and classify(msg(text="/Menu@bandzilla_bot")) == ("cmd:menu", 7))
    check("any other text: only its kind, never the words", classify(msg(text="Dear Sir, I write about robots")) == ("msg:text", 7))
    check("a photo, a voice message", classify(msg(photo=[PhotoSize(file_id="a", file_unique_id="b", width=1, height=1)])) == ("msg:photo", 7))
    cb = CallbackQuery(id="1", from_user=me, chat_instance="c", data="pay_approve:1234", message=msg(text="x"))
    check("a button: tap:<key> without its id", classify(cb) == ("tap:pay_approve", 7))
    cb = CallbackQuery(id="1", from_user=me, chat_instance="c", data="1234", message=msg(text="x"))
    check("a button with nothing to key it by: nothing", classify(cb) is None)
    check("a group chat is not recorded", classify(msg(text="hi", chat=Chat(id=-5, type="supergroup"))) is None)
    check("a bot is not recorded", classify(msg(text="hi", user=User(id=8, is_bot=True, first_name="B"))) is None)


async def tracker_rules() -> None:
    from aiogram.types import Chat, Message, User

    from bot.middlewares.event_tracker import EventTracker
    from bot.utils import events

    me = User(id=9_300_301, is_bot=False, first_name="S")
    message = Message(message_id=1, date=NOW, chat=Chat(id=me.id, type="private"), from_user=me, text="hello")

    class State:
        def __init__(self, value=None, delay=0.0, boom=False):
            self.value, self.delay, self.boom = value, delay, boom

        async def get_state(self):
            if self.boom:
                raise RuntimeError("redis away")
            await asyncio.sleep(self.delay)
            return self.value

    async def handler(event, data):
        return "handled"

    events._buffer.clear()
    out = await EventTracker()(handler, message, {"state": State("WritingStates:awaiting_answer")})
    check("the handler's answer passes through, the step carries its flow's state",
          out == "handled" and keys(events) == [(me.id, "msg:text", {"st": "WritingStates:awaiting_answer"})], keys(events))
    events._buffer.clear()
    started = time.perf_counter()
    out = await EventTracker()(handler, message, {"state": State("x", delay=5)})
    took = time.perf_counter() - started
    check("a slow state read never holds the handler up (it waits 0.3 s at most), the step is still recorded",
          out == "handled" and took < 1.5 and keys(events) == [(me.id, "msg:text", None)], (took, keys(events)))
    events._buffer.clear()
    out = await EventTracker()(handler, message, {"state": State(boom=True)})
    check("a state that cannot be read: the step is recorded without it, the handler runs",
          out == "handled" and keys(events) == [(me.id, "msg:text", None)])
    events._buffer.clear()
    out = await EventTracker()(handler, message, {"raw_state": "SpeakingStates:awaiting_recording", "state": State(boom=True)})
    check("the state aiogram already read (raw_state) is used - no second read",
          out == "handled" and keys(events) == [(me.id, "msg:text", {"st": "SpeakingStates:awaiting_recording"})], keys(events))
    events._buffer.clear()
    out = await EventTracker()(handler, message, {"raw_state": None})
    check("no flow at all: no state", out == "handled" and keys(events) == [(me.id, "msg:text", None)], keys(events))
    events._buffer.clear()
    out = await EventTracker()(handler, message, {})
    check("no state in the data: still fine", out == "handled" and len(events._buffer) == 1)
    events._buffer.clear()


async def dispatcher_rules() -> None:
    """The real handlers, fed through the dispatcher: each step the owner asked about is one recorded step."""
    from aiogram import Bot
    from aiogram.client.session.base import BaseSession
    from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User
    from sqlalchemy import update

    from bot.main import build_dispatcher
    from bot.utils import events
    from db import crud
    from db.database import get_session
    from db.models import PaymentRequest, User as DbUser

    class TgSession(BaseSession):
        def __init__(self):
            super().__init__()
            self.calls, self.n = [], 7000

        async def close(self):
            pass

        async def stream_content(self, *a, **k):
            yield b""

        async def make_request(self, bot, method, timeout=None):
            self.calls.append(method)
            self.n += 1
            if type(method).__name__ in ("AnswerCallbackQuery", "DeleteMessage", "EditMessageReplyMarkup",
                                         "EditMessageCaption", "EditMessageText", "SendChatAction", "SendSticker"):
                return True
            return Message(message_id=self.n, date=NOW, chat=Chat(id=getattr(method, "chat_id", None) or NEW, type="private"),
                           text=getattr(method, "text", None) or "x").as_(bot)

    session = TgSession()
    bot = Bot("8888548766:TEST", session=session)
    dp = build_dispatcher()
    DP.append(dp)
    counter = iter(range(600_000, 900_000))

    def who(uid):
        return User(id=uid, is_bot=False, first_name=f"S{uid}")

    async def send(uid, **kw):
        message = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), from_user=who(uid), **kw)
        await dp.feed_update(bot, Update(update_id=next(counter), message=message))

    async def press(uid, data):
        message = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), text="x")
        query = CallbackQuery(id=str(next(counter)), from_user=who(uid), chat_instance="ci", data=data, message=message)
        await dp.feed_update(bot, Update(update_id=next(counter), callback_query=query))

    def got(uid) -> list[tuple]:
        return [(e["event"], e["meta"]) for e in events._buffer if e["user_id"] == uid]

    events._buffer.clear()
    await send(NEW, text="/start src_instagram")
    check("/start of a new user: the command and the start, with where they came from",
          got(NEW) == [("cmd:start", None), ("start", {"new": True, "src": "instagram"})], got(NEW))

    events._buffer.clear()
    await press(NEW, "lang_onboard:uz")
    names = [e[0] for e in got(NEW)]
    check("the language pick: the tap, the language, and the end of the welcome",
          names[:2] == ["tap:lang_onboard:uz", "lang_picked"] and names[-1] == "onboarded"
          and dict(got(NEW))["lang_picked"] == {"lang": "uz"}, names)

    events._buffer.clear()
    await send(NEW, text="✍️ Writing")
    check("a menu button: menu:writing", [e[0] for e in got(NEW)] == ["menu:writing"], got(NEW))

    async with get_session() as s:  # no coins: the paywall
        await s.execute(update(DbUser).where(DbUser.id == NEW).values(coin_balance=0))
        await s.commit()
    events._buffer.clear()
    await press(NEW, "writing:task1")
    d = dict(got(NEW))
    check("a task chosen without the coins: the tap, then the paywall with the price and the balance",
          [e[0] for e in got(NEW)] == ["tap:writing:task1", "paywall"] and d["paywall"] == {"where": "entry", "price": 5, "balance": 0},
          got(NEW))

    events._buffer.clear()
    await press(NEW, "buy:10")
    d = got(NEW)
    check("a pack chosen: the tap and the pack (coins, amount, kind)",
          [e[0] for e in d] == ["tap:buy", "pack_chosen"] and d[1][1]["coins"] == 10 and d[1][1]["kind"] == "credits"
          and d[1][1]["amount"] > 0, d)
    async with get_session() as s:
        from sqlalchemy import select

        req = (await s.execute(select(PaymentRequest).where(PaymentRequest.user_id == NEW)
                               .order_by(PaymentRequest.id.desc()))).scalars().first()
    events._buffer.clear()
    await press(NEW, f"pay_cancel:{req.id}")
    d = got(NEW)
    check("the pack cancelled (the request is deleted - the step is all that is left)",
          [e[0] for e in d] == ["tap:pay_cancel", "pay_cancelled", "survey_asked"] and d[1][1] == {"coins": 10}
          and d[2][1] == {"kind": "cancel"}, d)  # the question after a cancel is a step too (bot/utils/surveys.py)

    events._buffer.clear()
    await press(NEW, "buy:25")
    await send(NEW, photo=[PhotoSize(file_id="rcpt", file_unique_id="u-steps-1", width=10, height=10)])
    d = got(NEW)
    check("a receipt sent: the photo, the receipt with its pack",
          [e[0] for e in d][-2:] == ["msg:photo", "receipt_sent"] and d[-1][1]["coins"] == 25 and d[-1][1]["file"] == "photo", d)
    check("...the photo step knows it arrived while waiting for the receipt", d[-2][1] == {"st": "PaymentStates:awaiting_receipt"}, d[-2])

    events._buffer.clear()
    await send(ADMIN, text="/menu")
    check("an admin's own steps are recorded too (the pages leave them out)", [e[0] for e in got(ADMIN)] == ["cmd:menu"], got(ADMIN))
    events._buffer.clear()
    await bot.session.close()


# --- 3b. what the first audit found missing -------------------------------------------------------------------------


async def poison_and_shutdown() -> None:
    """A batch the database refuses must not hold the rest for ever; a stopped bot writes what it holds."""
    from sqlalchemy import select

    from bot.utils import events
    from db.database import get_session
    from db.models import UserEvent

    async def users_written(*ids) -> set[int]:
        async with get_session() as s:
            return {r[0] for r in (await s.execute(select(UserEvent.user_id).where(UserEvent.user_id.in_(ids)))).all()}

    events._buffer.clear()
    events.track(5_200_001, "start")
    events._buffer.append({"user_id": 5_200_002, "event": "bad", "meta": {"x": {1, 2}}, "created_at": NOW})  # a set is not JSON
    events.track(5_200_003, "start")
    written = await events.flush()
    check("a row the database refuses is dropped, the others written, the buffer empty",
          written == 2 and events.pending() == 0 and await users_written(5_200_001, 5_200_002, 5_200_003) == {5_200_001, 5_200_003},
          (written, events.pending()))
    events._buffer.append({"user_id": 5_200_002, "event": "bad", "meta": {"x": {1, 2}}, "created_at": NOW})
    written = await events.flush()
    check("a batch of that one row alone is dropped too (it is not tried again for ever)", written == 0 and events.pending() == 0)

    events._buffer.clear()
    task = asyncio.create_task(events.run_flusher())
    await asyncio.sleep(0.05)
    events.track(5_200_004, "start")
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    check("the bot stopped: the flusher writes what it still holds before it ends",
          events.pending() == 0 and await users_written(5_200_004) == {5_200_004})


async def gaps_rules() -> None:
    """The steps the first audit found missing, through the real handlers: the bot blocked, input turned back,
    "your check is still running", an expired receipt - and a check's own start, stop and report."""
    from aiogram import Bot
    from aiogram.client.session.base import BaseSession
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.types import (CallbackQuery, Chat, ChatMemberBanned, ChatMemberMember, ChatMemberUpdated, Document, Message,
                               PhotoSize, Update, User)
    from sqlalchemy import delete, update

    from bot.main import build_dispatcher
    from bot.states.payment_states import PaymentStates
    from bot.states.speaking_states import SpeakingStates
    from bot.states.writing_states import WritingStates
    from bot.utils import check_guard as guard
    from bot.utils import events
    from db.database import get_session
    from db.models import CheckHold, PaymentKind, PaymentRequest, PaymentStatus, User as DbUser, UserRole, UserStatus

    uid = 9_300_203
    async with get_session() as s:
        s.add(DbUser(id=uid, full_name="Gaps", status=UserStatus.approved, role=UserRole.student, coin_balance=10))
        await s.commit()

    class TgSession(BaseSession):
        def __init__(self):
            super().__init__()
            self.n = 9000

        async def close(self):
            pass

        async def stream_content(self, *a, **k):
            yield b""

        async def make_request(self, bot, method, timeout=None):
            self.n += 1
            if type(method).__name__ in ("AnswerCallbackQuery", "DeleteMessage", "EditMessageReplyMarkup", "EditMessageCaption",
                                         "EditMessageText", "SendChatAction", "SendSticker"):
                return True
            return Message(message_id=self.n, date=NOW, chat=Chat(id=getattr(method, "chat_id", None) or uid, type="private"),
                           text=getattr(method, "text", None) or "x").as_(bot)

    bot = Bot("8888548766:TEST", session=TgSession())
    dp = DP[0]  # the one dispatcher (its routers can be attached to a single one)
    counter = iter(range(950_000, 990_000))
    me = User(id=uid, is_bot=False, first_name="Gaps")

    def ctx():
        return dp.fsm.get_context(bot=bot, chat_id=uid, user_id=uid)

    async def send(**kw):
        message = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), from_user=me, **kw)
        await dp.feed_update(bot, Update(update_id=next(counter), message=message))

    async def press(data):
        message = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), text="x")
        query = CallbackQuery(id=str(next(counter)), from_user=me, chat_instance="ci", data=data, message=message)
        await dp.feed_update(bot, Update(update_id=next(counter), callback_query=query))

    def got() -> list[tuple]:
        return [(e["event"], e["meta"]) for e in events._buffer if e["user_id"] == uid]

    def clear():
        events._buffer.clear()

    # the bot blocked and unblocked
    check("the dispatcher asks Telegram for my_chat_member updates (they are sent only to a bot with a handler)",
          "my_chat_member" in dp.resolve_used_update_types())
    bot_user = User(id=8_888_548_766, is_bot=True, first_name="Bandzilla")

    async def member_update(old, new):
        await dp.feed_update(bot, Update(update_id=next(counter), my_chat_member=ChatMemberUpdated(
            chat=Chat(id=uid, type="private"), from_user=me, date=NOW, old_chat_member=old, new_chat_member=new)))

    clear()
    await member_update(ChatMemberMember(user=bot_user, status="member"), ChatMemberBanned(user=bot_user, status="kicked", until_date=0))
    check("a user blocking the bot: blocked_bot", got() == [("blocked_bot", None)], got())
    clear()
    await member_update(ChatMemberBanned(user=bot_user, status="kicked", until_date=0), ChatMemberMember(user=bot_user, status="member"))
    check("...and opening it again: unblocked_bot", got() == [("unblocked_bot", None)], got())
    clear()

    # input turned back
    await ctx().set_state(SpeakingStates.awaiting_answer)
    await send(text="I would like to say something")
    check("Speaking asks for a recording and gets text: the message and why it was turned back",
          [e[0] for e in got()] == ["msg:text", "friction"] and got()[1][1] == {"why": "audio_only"}, got())
    clear()
    await ctx().set_state(WritingStates.awaiting_prompt)
    await send(document=Document(file_id="d", file_unique_id="du", file_name="a.zip", mime_type="application/zip"))
    check("Writing gets a file it cannot read: the file and why it was turned back",
          [e[0] for e in got()][:2] == ["msg:document", "friction"] and str(got()[1][1]["why"]).startswith("input_"), got())
    clear()

    # "your last check is still running"
    async with get_session() as s:
        s.add(CheckHold(id="gapsbusy" + "0" * 24, user_id=uid, chat_id=uid, module="w", kind="writing_task2", state="held"))
        await s.commit()
    await ctx().clear()
    await press("writing:task1")
    check("a task chosen while the last check still runs: the tap and 'busy'",
          [e[0] for e in got()] == ["tap:writing:task1", "friction"] and got()[1][1] == {"why": "busy"}, got())
    async with get_session() as s:
        await s.execute(delete(CheckHold).where(CheckHold.user_id == uid))
        await s.commit()
    clear()

    # an expired receipt
    async with get_session() as s:
        old = PaymentRequest(user_id=uid, kind=PaymentKind.credits, coins=10, amount=10000, status=PaymentStatus.pending,
                             created_at=NOW - timedelta(days=3))
        s.add(old)
        await s.commit()
        old_id = old.id
    await ctx().set_state(PaymentStates.awaiting_receipt)
    await ctx().update_data(payment_request_id=old_id)
    await send(photo=[PhotoSize(file_id="late", file_unique_id="late-1", width=10, height=10)])
    check("a receipt for a pack tapped days ago: the photo, and receipt_expired (not receipt_sent)",
          [e[0] for e in got()] == ["msg:photo", "receipt_expired"], got())
    clear()
    await ctx().clear()

    # a check's own start, stop and report - the middle of the whole story
    async with get_session() as s:
        await s.execute(update(DbUser).where(DbUser.id == uid).values(coin_balance=10))
        await s.commit()

    class Card:
        def __init__(self):
            self.chat = SimpleNamespace(id=uid)
            self.message_id = 4242
            self.deleted = False

        async def delete(self):
            self.deleted = True

    card, state = Card(), ctx()
    hold = await guard.begin(card, state, {"spend_credit": True}, module="w", kind="writing_task2", lang="uz",
                             failed_state=WritingStates.failed)
    check("a check started: check_start with its kind and price", hold is not None and got() == [("check_start", {"kind": "writing_task2", "coins": 5})], got())
    clear()
    refunded = await guard.end(hold, "chart unreadable")
    check("...stopped before its report: check_stopped with why, the coins back",
          refunded and got() == [("check_stopped", {"kind": "writing_task2", "why": "chart unreadable"})], (refunded, got()))
    clear()
    hold = await guard.begin(card, state, {"spend_credit": True}, module="w", kind="writing_task2", lang="uz",
                             failed_state=WritingStates.failed)
    clear()
    await guard.report_sent(card, True, "uz", "writing", 1)
    check("a report delivered: report_delivered, the waiting card removed", got() == [("report_delivered", {"kind": "writing"})] and card.deleted, got())
    clear()
    await guard.end(hold, "test cleanup")
    clear()
    await ctx().clear()
    await bot.session.close()


# --- 4. exact numbers ------------------------------------------------------------------------------------------


async def seed() -> None:
    from bot.utils import events as ev
    from db.database import get_session
    from db.models import PaymentKind, PaymentRequest, PaymentStatus, User, UserEvent, UserRole, UserStatus

    def ago(hours: float) -> datetime:
        return NOW - hours * H

    people = [
        (U1, "instagram", 99.99, UserRole.student), (U2, "instagram", 70, UserRole.student),
        (U3, "direct", 60, UserRole.student), (U4, "direct", 50, UserRole.student),
        (U5, "direct", 40, UserRole.student), (U6, None, 30, UserRole.student),
        (U7, "direct", 20 * 24, UserRole.student),  # joined long before the recording began
        (U8, "direct", 1, UserRole.student),
        (ADMIN, None, 90, UserRole.admin), (TEACHER, None, 90, UserRole.teacher),
    ]
    rows: list = []

    def e(user, hours, event, **meta):
        rows.append(UserEvent(user_id=user, event=event, meta=meta or None, created_at=ago(hours)))

    # U1: the whole way, two checks, a pack of 25 paid and approved 18 minutes after its receipt
    e(U1, 100, "start", new=True, src="instagram"); e(U1, 99.9, "lang_picked", lang="uz"); e(U1, 99.8, "onboarded")
    e(U1, 99, "menu:writing", st=None); e(U1, 98.9, "tap:writing:task2", st=None)
    e(U1, 98, "check_start", kind="writing_task2", coins=5); e(U1, 97, "report_delivered", kind="w")
    e(U1, 90, "check_start", kind="writing_task2", coins=5); e(U1, 89, "report_delivered", kind="w")
    e(U1, 80, "paywall", where="entry", price=5, balance=0); e(U1, 79.9, "pack_chosen", coins=25, amount=23000, kind="credits")
    e(U1, 79.8, "receipt_sent", coins=25, amount=23000, kind="credits")
    # U2: chose Task 1, typed - and nothing more
    e(U2, 70, "start", new=True, src="instagram"); e(U2, 69.9, "lang_picked", lang="uz"); e(U2, 69.8, "onboarded")
    e(U2, 69, "menu:writing", st=None); e(U2, 68.9, "tap:writing:task1", st=None)
    e(U2, 68.85, "friction", why="essay_as_question")
    e(U2, 68.8, "msg:text", st="WritingStates:awaiting_prompt")
    # U3: picked the language and left
    e(U3, 60, "start", new=True, src="direct"); e(U3, 59.9, "lang_picked", lang="ru")
    e(U3, 59.8, "friction", why="input_unreadable")
    # U4: one check, the paywall, a pack chosen - and no receipt
    e(U4, 50, "start", new=True, src="direct"); e(U4, 49.9, "lang_picked", lang="uz"); e(U4, 49.8, "onboarded")
    e(U4, 49.5, "menu:writing", st=None); e(U4, 49.4, "tap:writing:task2", st=None)
    e(U4, 49, "check_start", kind="writing_task2", coins=5); e(U4, 48, "report_delivered", kind="w")
    e(U4, 47, "paywall", where="entry", price=5, balance=0); e(U4, 46.9, "pack_chosen", coins=10, amount=10000, kind="credits")
    # U5: typed an essay straight in (no task tapped), one check; then a pack chosen and cancelled
    e(U5, 40, "start", new=True, src="direct"); e(U5, 39.9, "lang_picked", lang="uz"); e(U5, 39.8, "onboarded")
    e(U5, 39.5, "tap:entry:writing", st=None); e(U5, 39, "check_start", kind="writing_task2", coins=5)
    e(U5, 38, "report_delivered", kind="w"); e(U5, 37, "pack_chosen", coins=10, amount=10000, kind="credits")
    e(U5, 36.9, "pay_cancelled", coins=10)
    # U6: opened the packs from Hisobim and nothing else
    e(U6, 30, "start", new=True, src="direct"); e(U6, 29.9, "lang_picked", lang="uz"); e(U6, 29.8, "onboarded")
    e(U6, 29.5, "menu:account", st=None); e(U6, 29, "packs_view", where="account")
    # U7 (joined before the recording): a pack of 50, its receipt, rejected 9.8 hours later
    e(U7, 30, "paywall", where="entry", price=5, balance=0); e(U7, 29.9, "pack_chosen", coins=50, amount=45000, kind="credits")
    e(U7, 29.8, "receipt_sent", coins=50, amount=45000, kind="credits")
    # U8: joined an hour ago and pressed the menu five minutes ago - still here
    e(U8, 1, "start", new=True, src="direct"); e(U8, 0.9, "lang_picked", lang="uz"); e(U8, 5 / 60, "menu:writing", st=None)
    # the admin's and the teacher's own steps are never counted
    e(ADMIN, 95, "start", new=True, src="direct"); e(ADMIN, 94, "check_start", kind="writing_task2", coins=0)
    e(ADMIN, 93, "pack_chosen", coins=200, amount=170000, kind="credits")
    e(TEACHER, 92, "pack_chosen", coins=500, amount=400000, kind="credits")
    e(U5, 0.5, "nudge_sent", step="lapsed", result="sent")  # a reminder the bot sent is not "the last thing they did"

    def pay(user, coins, amount, status, created, reviewed=None, reason=None, test=False):
        return PaymentRequest(user_id=user, kind=PaymentKind.credits, coins=coins, amount=amount, status=status,
                              receipt_file_id="f", created_at=ago(created), reviewed_at=ago(reviewed) if reviewed is not None else None,
                              reject_reason=reason, is_test=test)

    async with get_session() as s:
        for uid, source, hours, role in people:
            await s.merge(User(id=uid, full_name=NAMES.get(uid, f"U{uid}"), status=UserStatus.approved, role=role,
                               source=source, created_at=ago(hours)))  # merge: the dispatcher part made the admin's row
        await s.flush()
        s.add_all(rows)
        s.add_all([
            pay(U1, 25, 23000, PaymentStatus.approved, 79.9, 79.5),
            pay(U7, 50, 45000, PaymentStatus.rejected, 29.9, 20, reason="unreadable"),
            pay(U2, 10, 10000, PaymentStatus.approved, 60, 59, test=True),  # approved to try the bot out: never counted
            pay(ADMIN, 200, 170000, PaymentStatus.approved, 93, 92),
            pay(TEACHER, 500, 400000, PaymentStatus.approved, 92, 91),
        ])
        await s.commit()


async def numbers() -> None:
    from db import step_stats
    from db.database import get_session
    from webapp import steps

    async with get_session() as s:
        d = await steps.overview(s, NOW, 30, None)
    check("the recording began with the first step", d["began"] is not None and not d["empty"])
    check("the cohort: the students who joined after it began (not the one from before, the admin, the teacher)",
          d["cohort"] == 7, d["cohort"])
    way = [(r["label"], r["n"]) for r in d["way_in"]]
    expect = [7, 7, 6, 6, 4, 3, 3, 1]
    check("the way in: 7, 7, 6, 6, 4 (the one who typed an essay straight in passed the task step), 3, 3, 1",
          [n for _, n in way] == expect, way)
    check("...the shares of the first step and of the previous one",
          d["way_in"][4]["of_first"] == 57 and d["way_in"][4]["of_prev"] == 67 and d["way_in"][4]["lost"] == 2, d["way_in"][4])
    check("...the first step has no previous", d["way_in"][0]["of_prev"] is None and d["way_in"][0]["lost"] is None)
    pay = [r["n"] for r in d["pay_way"]]
    check("the payment way of the cohort: saw 4, chose a pack 3, receipt 1, approved 1", pay == [4, 3, 1, 1] and d["pay_base"] == 4, pay)

    st = d["stopped"]
    nc = {r["event"]: r for r in st["never_checked"]["rows"]}
    check("never made a check: 3 stopped + 1 still here (5 minutes ago)", st["never_checked"]["n"] == 3 and st["never_checked"]["active"] == 1,
          (st["never_checked"]["n"], st["never_checked"]["active"]))
    check("...U2 stopped on a message while waiting for the question, U3 where the bot turned them back, U6 on the packs",
          set(nc) == {"msg:text", "friction", "packs_view"} and nc["msg:text"]["state"] == "Writing: savol yuborishni kutmoqda"
          and nc["msg:text"]["people"] == [(U2, NAMES[U2])] and nc["friction"]["people"] == [(U3, NAMES[U3])]
          and nc["friction"]["label"] == "Bot uni qaytardi: matn o'qilmadi", nc.keys())
    check("the table of where the bot turned people back (the essay-as-question of U2 and the unreadable input of U3)",
          {f["why"]: (f["times"], f["users"]) for f in d["friction"]} == {"essay_as_question": (1, 1), "input_unreadable": (1, 1)}
          and {f["label"] for f in d["friction"]} == {"savol o'rniga insho yubordi", "matn o'qilmadi"}, d["friction"])
    check("...each is a third", all(r["share"] == 33 for r in st["never_checked"]["rows"]))
    un = {r["event"]: r for r in st["unpaid"]["rows"]}
    check("had a report, never paid: U4 stopped on the pack chosen (no receipt), U5 on the cancelled pack (the reminder is not theirs)",
          st["unpaid"]["n"] == 2 and set(un) == {"pack_chosen", "pay_cancelled"} and un["pack_chosen"]["people"] == [(U4, NAMES[U4])],
          {k: v["n"] for k, v in un.items()})
    check("saw the packs and chose none: U6", st["no_pack"]["n"] == 1 and st["no_pack"]["rows"][0]["event"] == "packs_view"
          and st["no_pack"]["rows"][0]["label"] == "Paketlar ro'yxatini ochdi (Hisobim)", st["no_pack"])

    p = d["pay"]
    check("the payments of the window: 4 packs chosen (admin and teacher left out), 1 cancelled, 2 receipts",
          (p["taps"], p["cancels"], p["receipts"]) == (4, 1, 2), (p["taps"], p["cancels"], p["receipts"]))
    check("...saw 5, chose 4, sent 2, approved 1 (the test payment is not)",
          [(r["label"], r["n"]) for r in p["chain"]] == [("To'lov oynasini ko'rdi", 5), ("Paket tanladi", 4), ("Chek yubordi", 2),
                                                          ("To'lov tasdiqlandi", 1)], p["chain"])
    packs = {r["coins"]: (r["chosen"], r["sent"], r["approved"]) for r in p["packs"]}
    check("...the packs: 10 chosen twice, 25 chosen/sent/approved once, 50 chosen and sent once",
          packs == {"10": (2, 0, 0), "25": (1, 1, 1), "50": (1, 1, 0)} and [r["coins"] for r in p["packs"]] == ["10", "25", "50"], packs)
    check("...rejected: one, for an unreadable receipt", p["rejected"] == 1 and p["reasons"] == [{"label": "Chek o'qilmaydi", "n": 1}], p["reasons"])
    w = p["wait"]
    check("...the admins' wait: 18 minutes and 9 h 48 min - median 5 hours 3 minutes, one over an hour, none over twelve",
          w["n"] == 2 and w["median"] == "5 soat 3 daqiqa" and w["slow_1h"] == 1 and w["slow_12h"] == 0 and w["max"] == "9 soat 48 daqiqa", w)
    check("...chose a pack and sent no receipt: U4 only (U5 cancelled), paid later: nobody",
          p["left_total"] == 1 and p["left_people"] == 1 and p["left_paid_later"] == 0 and p["left"][0]["id"] == U4
          and p["left"][0]["coins"] == "10" and not p["left"][0]["paid_later"], p["left"])
    top = {b["event"]: (b["presses"], b["users"]) for b in d["buttons"]}
    check("the buttons pressed most: menu:writing 4 times by 4, Task 2 twice, Task 1 once; the admin's are left out",
          top.get("menu:writing") == (4, 4) and top.get("tap:writing:task2") == (2, 2) and top.get("tap:writing:task1") == (1, 1)
          and d["buttons"][0]["event"] == "menu:writing" and "cmd:menu" not in top, top)
    check("...named in the panel's words", d["buttons"][0]["label"] == "Menyu: ✍️ Writing")

    async with get_session() as s:
        by_source = await steps.overview(s, NOW, 30, "instagram")
        unknown = await steps.overview(s, NOW, 30, "unknown")
        week = await steps.overview(s, NOW, 7, None)
        empty = await steps.overview(s, NOW - timedelta(days=60), 30, None)
    check("one source: Instagram's two students, the way in and where they stopped",
          by_source["cohort"] == 2 and [r["n"] for r in by_source["way_in"]][:6] == [2, 2, 2, 2, 2, 1]
          and by_source["stopped"]["never_checked"]["n"] == 1, [r["n"] for r in by_source["way_in"]])
    check("the sources that have no source recorded (before 2026-11-16): U6", unknown["cohort"] == 1)
    check("7 days: the same people (all joined within 5 days)", week["cohort"] == 7)
    check("a moment before anyone joined: nobody, nothing divides by zero",
          empty["cohort"] == 0 and [r["n"] for r in empty["way_in"]] == [0] * 8 and empty["way_in"][3]["of_first"] is None)

    # the shown pages' numbers hold up with 3000 students
    async with get_session() as s:
        from db.models import User, UserEvent, UserRole, UserStatus

        base = 8_000_000
        s.add_all([User(id=base + i, full_name=f"Bulk {i}", status=UserStatus.approved, role=UserRole.student, source="direct",
                        created_at=NOW - timedelta(hours=1 + i % 90)) for i in range(3000)])
        await s.flush()
        s.add_all([UserEvent(user_id=base + i, event=k, created_at=NOW - timedelta(minutes=30 + i % 300))
                   for i in range(3000) for k in ("start", "lang_picked", "onboarded", "menu:writing", "tap:writing:task2")])
        await s.commit()
    started = time.perf_counter()
    async with get_session() as s:
        big = await steps.overview(s, NOW, 30, None)
    took = time.perf_counter() - started
    check("3000 more students: the page's numbers in about a second", big["cohort"] == 3007 and took < 5, (big["cohort"], took))
    async with get_session() as s:
        from sqlalchemy import delete

        await s.execute(delete(UserEvent).where(UserEvent.user_id.between(8_000_000, 8_999_999)))
        await s.execute(delete(User).where(User.id.between(8_000_000, 8_999_999)))
        await s.commit()


def helpers() -> None:
    from webapp import step_labels as L
    from webapp.steps import pct, wait_text

    check("a half rounds up (5 of 8 is 63%), nothing to divide by is None", pct(5, 8) == 63 and pct(1, 3) == 33 and pct(2, 0) is None)
    check("waits in words", wait_text(None) == "—" and wait_text(30) == "1 daqiqadan kam" and wait_text(12 * 60) == "12 daqiqa"
          and wait_text(3 * 3600 + 5 * 60) == "3 soat 5 daqiqa" and wait_text(26 * 3600) == "1 kun 2 soat")
    check("the panel's words for steps", L.step("tap:writing:task1") == "Writing Task 1 ni tanladi" and L.step("menu:vocab") == "Menyu: 📚 Lug'at"
          and L.step("msg:voice") == "Ovozli xabar yubordi" and L.step("cmd:menu") == "/menu" and L.step("pack_chosen").startswith("Paket tanladi"))
    check("...a step it does not know is shown by its key", L.step("tap:new:thing") == "Tugma: new:thing" and L.step("odd") == "odd"
          and L.step("msg:poll") == "Xabar yubordi (poll)")
    check("...a state in words, none as a dash", L.state("PaymentStates:awaiting_receipt") == "To'lov: chek yuborishni kutmoqda"
          and L.state(None) == "—" and L.state("X:y") == "X:y")


# --- 5. the pages ----------------------------------------------------------------------------------------------


async def pages() -> None:
    from db.database import get_session
    from db.models import WebAdmin
    from webapp import panel

    async with get_session() as s:
        s.add(WebAdmin(username="ustoz_st", name="ustoz_st", password_hash=panel.hash_password("pw-ustoz_st"), role="teacher", perms=""))
        await s.commit()

    async def sign_in(c, login=None):
        if login is None:
            await c.post("/login", data={"username": settings.web_admin_username, "password": settings.web_admin_password})
        else:
            await c.post("/login", data={"username": login, "password": "pw-" + login})

    async with client() as owner:
        await sign_in(owner)
        r = await owner.get("/steps")
        html = r.text
        check("an admin: /steps opens, its link active in the sidebar", r.status_code == 200 and 'class="si active" href="/steps"' in html, r.status_code)
        check("...the way in with its steps and the losses", "Botga kirishdan birinchi tekshiruvgacha" in html and "Tekshiruvni boshladi" in html
              and "2 kishi shu yerda to'xtadi" in html)
        check("...where they stopped, in the panel's words, with the people", "Writing: savol yuborishni kutmoqda" in html
              and NAMES[U2] in html and f'href="/users/{U2}"' in html)
        check("...the payment details: packs, the wait, the rejection reason, the person with no receipt",
              "5 soat 3 daqiqa" in html and "Chek o&#39;qilmaydi" in html and NAMES[U4] in html and "Paket tanlab, chek yubormaganlar" in html)
        check("...what is left out and since when it is recorded, said on the page",
              "hisobga olinmagan: 1 admin, 1 o'qituvchi" in html and "dan yozilmoqda" in html)
        check("...the buttons table with the key", "Menyu: ✍️ Writing" in html and "menu:writing" in html)
        check("...where the bot turned people back, and the last step named with its reason",
              "Bot foydalanuvchini qaytargan joylar" in html and "savol o&#39;rniga insho yubordi" in html
              and "Bot uni qaytardi: matn o&#39;qilmadi" in html)
        for q in ("days=7", "days=90", "days=abc", "days=-5", "days=1000000000000000000000", "src=instagram", "src=unknown",
                  "src=" + "x" * 500, "src=%3Cscript%3E", "days=7&src=nope"):
            r = await owner.get("/steps?" + q)
            check(f"/steps?{q[:40]}: opens (the default for what it cannot read)", r.status_code == 200 and "<script>alert" not in r.text, r.status_code)
        r = await owner.get("/steps?src=%3Cscript%3Ealert(1)%3C/script%3E")
        check("a source typed as markup is not echoed as markup", "<script>alert(1)</script>" not in r.text)
        r = await owner.get(f"/users/{U4}")
        check("a user's profile: their steps with the flow's state", r.status_code == 200 and "Botdagi qadamlari" in r.text
              and "Paket tanladi" in r.text and "Writing Task 2 ni tanladi" in r.text, r.status_code)
        r = await owner.get(f"/users/{U2}")
        check("...the state a message arrived in", "Writing: savol yuborishni kutmoqda" in r.text)

    async with client() as teacher:
        await sign_in(teacher, "ustoz_st")
        r = await teacher.get("/steps")
        check("a teacher's login: closed, back to its checks", r.status_code in (302, 303) and r.headers.get("location") == "/checks", r.status_code)
    async with client() as nobody:
        r = await nobody.get("/steps")
        check("signed out: to the login", r.status_code == 303 and r.headers.get("location") == "/login", r.status_code)

    async with get_session() as s:
        from sqlalchemy import delete

        from db.models import UserEvent

        await s.execute(delete(UserEvent))
        await s.commit()
    async with client() as owner:
        await sign_in(owner)
        r = await owner.get("/steps")
        check("nothing recorded yet: a clear message, not an error", r.status_code == 200 and "Hali birorta qadam yozilmagan" in r.text, r.status_code)
        r = await owner.get(f"/users/{U4}")
        check("...and the profile says so", r.status_code == 200 and "Hali qadam yozilmagan" in r.text)


async def migration_roundtrip() -> None:
    """The migration goes down and up again without touching anything else."""
    import os

    sync_url = os.environ.get("DATABASE_URL_SYNC") or settings.database_url_sync

    async def alembic(*args) -> int:
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "alembic", *args, cwd=str(Path(__file__).resolve().parents[1]),
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await proc.wait()

    from sqlalchemy import text

    from db.database import get_session

    async def has_table() -> bool:
        async with get_session() as s:
            return bool((await s.execute(text("SELECT to_regclass('public.user_events')"))).scalar())

    if not sync_url or os.environ.get("SKIP_ROUNDTRIP"):
        check("(migration roundtrip skipped)", True)
        return
    down, up = await alembic("downgrade", "0028"), None
    gone = not await has_table()
    up = await alembic("upgrade", "head")
    check("0029 downgrades (the table goes) and upgrades again", down == 0 and gone and up == 0 and await has_table(), (down, gone, up))


async def main() -> int:
    from bot.utils import events
    from bot.utils.crm import redis

    await ensure_redis()
    await redis().flushdb()
    await migration()
    key_rules()
    classify_rules()
    await buffer_rules()
    await tracker_rules()
    await dispatcher_rules()
    await poison_and_shutdown()
    await gaps_rules()
    events._buffer.clear()
    await seed()
    await numbers()
    helpers()
    await pages()
    await migration_roundtrip()
    print(f"\n{len(fails)} failed" if fails else "\nall passed")
    await redis().aclose()
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
