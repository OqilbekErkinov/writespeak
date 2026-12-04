"""2026-12-02, phase 2 of "where do users stop before paying": the one-tap payment survey (bot/utils/surveys.py,
bot/handlers/survey.py). Phase 1 (tests/steps_test.py) says WHERE they stop; this asks WHY, in three moments - on
the spot after a cancelled pack, and a few hours later to those who chose a pack and sent no receipt or saw the
paywall and chose none. Offline: a throwaway Postgres + Redis (run_test.sh), Telegram a fake. Checked:

1. the buttons and the texts (all three languages, one reason to a row, short callback data, a key per tap);
2. who is due, on a table of cases (too fresh, too old, receipt sent, cancelled, paid since, coins again, staff);
3. the rounds: the reminders' rules (hours, opt-out, blocked, using the bot now, gap), marked before sending,
   asked once per 14 days, the cap per round, a blocked bot remembered;
4. the question on the spot (a cancelled pack): once, never for someone who switched the reminders off, never
   breaking the cancel itself;
5. through the dispatcher: the cancel -> the question -> the tap -> the answer recorded once, the thanks, the
   support button for "another reason", a forged button ignored;
6. the panel: the answers counted per moment and shown with the people.
"""
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from bot.config import settings  # noqa: E402

settings.web_2fa = False
settings.admin_telegram_ids = "111"
settings.nudge_from_hour, settings.nudge_to_hour = 0, 24  # the rounds run at any hour of the test
settings.survey_after_hours, settings.survey_max_age_hours = 3.0, 48.0

fails: list[str] = []


def check(name: str, ok, detail="") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


NOW = datetime.now(timezone.utc)
H = timedelta(hours=1)
ADMIN, TEACHER = 111, 9_400_098
A, B, C, D, E, F, G, HH, J, K, L, M = range(9_400_001, 9_400_013)
FLOW, FLOW2 = 9_400_201, 9_400_202
NAMES = {A: "Chek Yubormagan", E: "Paywall Ko'rgan", J: "Paketlarni Ko'rgan", K: "Qaytib Kelgan", FLOW: "Bekor Qilgan"}


def client():
    from webapp.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


async def ensure_redis() -> None:
    from bot.utils import crm

    try:
        await asyncio.wait_for(crm.redis().ping(), 2)
    except Exception:  # noqa: BLE001
        import fakeredis

        crm._redis = fakeredis.FakeAsyncRedis(decode_responses=True)


# --- 1. the buttons and the texts ------------------------------------------------------------------------------


def buttons_and_texts() -> None:
    from bot.i18n import LANGS, t
    from bot.utils import events, surveys

    ok_texts = all(t(f"survey.q_{k}", lang) != f"survey.q_{k}" and t(f"survey.r_{r}", lang) != f"survey.r_{r}"
                   for lang in LANGS for k, rs in surveys.REASONS.items() for r in rs)
    check("every question and reason has a text in uz, ru and en", ok_texts)
    check("...and the thanks", all(t(k, lang) != k for lang in LANGS for k in ("survey.thanks", "survey.thanks_other")))
    check("the questions differ by moment (cancel / receipt / pack)",
          len({t(f"survey.q_{k}", "uz") for k in surveys.KINDS}) == 3)
    for kind in surveys.KINDS:
        kb = surveys.keyboard(kind, "uz")
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        check(f"{kind}: one reason to a row, 'other' last, every callback parses back and fits Telegram's 64 bytes",
              all(len(row) == 1 for row in kb.inline_keyboard) and data[-1].endswith(":other")
              and [surveys.parse(d) for d in data] == [(kind, r) for r in surveys.REASONS[kind]] and all(len(d.encode()) <= 64 for d in data),
              data)
    check("a tap is keyed by its moment and reason (the panel's button table)", events.tap_key("sv:receipt:price") == "sv:receipt:price")
    bad = ["", None, "sv:", "sv:cancel", "sv:cancel:", "sv:nope:price", "sv:cancel:no_need", "sv:pack:how", "sv:cancel:price:x",
           "xx:cancel:price", "sv:Cancel:price"]
    check("anything that is not one of the buttons does not parse", all(surveys.parse(b) is None for b in bad),
          [b for b in bad if surveys.parse(b) is not None])


# --- 2. who is due -----------------------------------------------------------------------------------------------


def decide_rules() -> None:
    from bot.utils import events as ev
    from bot.utils.surveys import decide

    def ago(h):
        return NOW - h * H

    cases = [
        ("a pack chosen 4 h ago, nothing since", {ev.PACK_CHOSEN: ago(4)}, "receipt"),
        ("exactly the wait (3 h) is enough", {ev.PACK_CHOSEN: ago(3)}, "receipt"),
        ("a pack chosen 1 h ago: they may be paying right now", {ev.PACK_CHOSEN: ago(1)}, None),
        ("a receipt sent after the pack", {ev.PACK_CHOSEN: ago(5), ev.RECEIPT_SENT: ago(4.9)}, None),
        ("a pack cancelled (asked on the spot)", {ev.PACK_CHOSEN: ago(5), ev.PAY_CANCELLED: ago(4.9)}, None),
        ("the paywall 4 h ago", {ev.PAYWALL: ago(4)}, "pack"),
        ("the packs list 4 h ago", {ev.PACKS_VIEW: ago(4)}, "pack"),
        ("the paywall 1 h ago", {ev.PAYWALL: ago(1)}, None),
        ("a pack chosen long ago, then the paywall again: they came back and still did not pay", {ev.PACK_CHOSEN: ago(10), ev.PAYWALL: ago(4)}, "pack"),
        ("the packs seen, then a pack chosen 4 h ago", {ev.PACKS_VIEW: ago(6), ev.PACK_CHOSEN: ago(4)}, "receipt"),
        ("a receipt, then the paywall 4 h ago (a second purchase not started)", {ev.RECEIPT_SENT: ago(10), ev.PAYWALL: ago(4)}, "pack"),
        ("nothing", {}, None),
    ]
    bad = [(name, decide(last, NOW), want) for name, last, want in cases if decide(last, NOW) != want]
    check("who is due, by the last thing they did at the payment", not bad, bad)


async def seed_targets() -> None:
    from db.database import get_session
    from db.models import PaymentKind, PaymentRequest, PaymentStatus, User, UserEvent, UserRole, UserStatus

    people = [(A, 0, UserRole.student), (B, 0, UserRole.student), (C, 0, UserRole.student), (D, 0, UserRole.student),
              (E, 0, UserRole.student), (F, 8, UserRole.student), (G, 0, UserRole.student), (HH, 0, UserRole.student),
              (J, 0, UserRole.student), (K, 0, UserRole.student), (L, 0, UserRole.student), (M, 0, UserRole.student),
              (TEACHER, 0, UserRole.teacher)]
    rows = [
        (A, "pack_chosen", 4), (B, "pack_chosen", 1),
        (C, "pack_chosen", 5), (C, "receipt_sent", 4.9),
        (D, "pack_chosen", 5), (D, "pay_cancelled", 4.9),
        (E, "paywall", 4), (F, "paywall", 4), (G, "paywall", 50),
        (HH, "pack_chosen", 6), (HH, "receipt_sent", 5.9),
        (J, "pack_chosen", 6), (J, "packs_view", 5),
        (K, "pack_chosen", 10), (K, "paywall", 4),
        (L, "pack_chosen", 4), (M, "paywall", 4),
        (ADMIN, "pack_chosen", 4), (TEACHER, "pack_chosen", 4),
    ]
    async with get_session() as s:
        for uid, coins, role in people:
            await s.merge(User(id=uid, full_name=NAMES.get(uid, f"U{uid}"), status=UserStatus.approved, role=role,
                               coin_balance=coins, created_at=NOW - 30 * H))
        await s.merge(User(id=ADMIN, full_name="Admin", status=UserStatus.approved, role=UserRole.admin, coin_balance=0))
        await s.flush()
        s.add_all([UserEvent(user_id=u, event=e, created_at=NOW - h * H) for u, e, h in rows])
        # H paid after choosing the pack (approved), L's payment was only a test
        s.add(PaymentRequest(user_id=HH, kind=PaymentKind.credits, coins=10, amount=10000, status=PaymentStatus.approved,
                             receipt_file_id="f", created_at=NOW - 6 * H, reviewed_at=NOW - 3 * H))
        s.add(PaymentRequest(user_id=L, kind=PaymentKind.credits, coins=10, amount=10000, status=PaymentStatus.approved,
                             receipt_file_id="f", created_at=NOW - 6 * H, reviewed_at=NOW - 3 * H, is_test=True))
        await s.commit()


async def targets_rules() -> None:
    from bot.utils import surveys
    from db.database import get_session

    async with get_session() as s:
        got = await surveys.targets(s, NOW)
    by = {t.user_id: t.kind for t in got}
    check("who is asked: the pack without a receipt, the paywall seen, the packs seen after a pack, the one who came back",
          by == {A: "receipt", E: "pack", J: "pack", K: "pack", L: "receipt", M: "pack"}, by)
    check("...not the fresh, the receipt, the cancelled, the paid (a test payment does not count), the one with coins "
          "again, the too old, the admin, the teacher", not ({B, C, D, F, G, HH, ADMIN, TEACHER} & set(by)))
    check("...in a fixed order (the same round on every try)", [t.user_id for t in got] == sorted(by))
    check("...each with their language", all(t.lang == "uz" for t in got))


# --- 3. the rounds -----------------------------------------------------------------------------------------------


class FakeBot:
    def __init__(self, blocked=()):
        self.sent = []
        self.blocked = set(blocked)

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage

        if chat_id in self.blocked:
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text="x"),
                                         message="Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text, reply_markup))


async def rounds() -> None:
    from bot.utils import activity, events, nudges, surveys
    from bot.utils.crm import redis

    r = redis()
    await r.flushdb()
    events._buffer.clear()
    await r.sadd(nudges.OPTOUT_KEY, M)  # M switched the reminders off
    await r.hset(activity.LAST_SEEN_KEY, K, int(NOW.timestamp()))  # K is using the bot right now
    await r.set(nudges.GAP_KEY.format(uid=J), 1, ex=3600)  # J got a reminder lately
    await r.hset(nudges.BLOCKED_KEY, L, NOW.timestamp())  # L blocked the bot earlier and has not been seen since
    bot = FakeBot()
    counts = await surveys.send_round(bot, NOW)
    to = {c: (txt, kb) for c, txt, kb in bot.sent}
    check("a round asks the due ones the reminders' rules leave: A and E only (M opted out, K is active, J had a "
          "reminder lately, L blocked)", set(to) == {A, E} and counts == {"sent": 2, "blocked": 0, "failed": 0}, (set(to), counts))
    check("...each its own question and buttons", "to'lov yakunlanmadi" in to[A][0] and "paket olmadingiz" in to[E][0]
          and to[A][1].inline_keyboard[0][0].callback_data == "sv:receipt:price"
          and to[E][1].inline_keyboard[0][0].callback_data == "sv:pack:price", [x[1].inline_keyboard[0][0].callback_data for x in to.values()])
    asked = [(e["user_id"], e["meta"]) for e in events._buffer if e["event"] == "survey_asked"]
    check("...the question is recorded as a step with its kind", sorted(asked) == [(A, {"kind": "receipt"}), (E, {"kind": "pack"})], asked)
    check("...and the gap to the next reminder is set (a survey counts as one)", await r.exists(nudges.GAP_KEY.format(uid=A)) == 1)
    again = FakeBot()
    counts = await surveys.send_round(again, NOW)
    check("the next round asks nobody again (once per 14 days, marked before sending)", not again.sent and counts["sent"] == 0)
    check("...the mark lives 14 days", 13 * 86400 < await r.ttl(surveys.ASKED_KEY.format(uid=A)) <= 14 * 86400)

    # blocked bot remembered, the cap, quiet hours, closed checks
    await r.flushdb()
    events._buffer.clear()
    bot = FakeBot(blocked={A})
    counts = await surveys.send_round(bot, NOW)
    check("a user who blocked the bot: counted as blocked, remembered, nobody else held up",
          counts == {"sent": 5, "blocked": 1, "failed": 0}, counts)
    check("...their block is kept for the reminders too", await r.hexists(nudges.BLOCKED_KEY, A) == 1)
    check("...and no step says they were asked", all(e["user_id"] != A for e in events._buffer if e["event"] == "survey_asked"))

    await r.flushdb()
    settings.survey_max_per_round = 2
    capped = FakeBot()
    counts = await surveys.send_round(capped, NOW)
    settings.survey_max_per_round = 40
    check("at most survey_max_per_round per round", counts["sent"] == 2 and len(capped.sent) == 2, counts)

    await r.flushdb()
    settings.nudge_from_hour, settings.nudge_to_hour = 25, 26  # never "in hours"
    quiet = FakeBot()
    await surveys.send_round(quiet, NOW)
    settings.nudge_from_hour, settings.nudge_to_hour = 0, 24
    check("outside the reminders' hours nothing is sent", not quiet.sent)
    await r.set(nudges.CLOSED_KEY, int(NOW.timestamp()))
    closed = FakeBot()
    await surveys.send_round(closed, NOW)
    check("just after checks were closed (a pause, a test window) nothing is sent", not closed.sent)
    await r.flushdb()
    settings.survey_enabled = False
    off = asyncio.create_task(surveys.run_surveys(FakeBot()))
    await asyncio.sleep(0.05)
    check("SURVEY_ENABLED=false: the background task ends at once", off.done())
    settings.survey_enabled = True
    events._buffer.clear()


# --- 4. on the spot ------------------------------------------------------------------------------------------------


async def on_the_spot() -> None:
    from bot.utils import events, nudges, surveys
    from bot.utils.crm import redis

    r = redis()
    await r.flushdb()
    events._buffer.clear()
    sent = []

    class Msg:
        def __init__(self, uid, boom=False):
            self.chat = SimpleNamespace(id=uid)
            self.boom = boom

        async def answer(self, text, reply_markup=None):
            if self.boom:
                raise RuntimeError("telegram away")
            sent.append((self.chat.id, text, reply_markup))

    check("a cancelled pack: the question is asked", await surveys.ask_now(Msg(FLOW), "uz") is True and len(sent) == 1
          and sent[0][2].inline_keyboard[0][0].callback_data == "sv:cancel:price")
    check("...and recorded as a step", [(e["event"], e["meta"]) for e in events._buffer] == [("survey_asked", {"kind": "cancel"})])
    check("...never twice in 14 days", await surveys.ask_now(Msg(FLOW), "uz") is False and len(sent) == 1)
    await nudges.set_reminders(FLOW2, False)
    check("someone who switched the reminders off is not asked", await surveys.ask_now(Msg(FLOW2), "uz") is False)
    check("a Telegram error never breaks the cancel", await surveys.ask_now(Msg(9_400_299, boom=True), "uz") is False)
    settings.survey_enabled = False
    check("SURVEY_ENABLED=false: not asked", await surveys.ask_now(Msg(9_400_298), "uz") is False)
    settings.survey_enabled = True
    # a round afterwards does not ask the same person again
    await r.flushdb()


# --- 5. through the dispatcher ---------------------------------------------------------------------------------------


async def dispatcher_flow() -> None:
    from aiogram import Bot
    from aiogram.client.session.base import BaseSession
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
    from sqlalchemy import select

    from bot.main import build_dispatcher
    from bot.utils import events
    from bot.utils.crm import redis
    from db.database import get_session
    from db.models import PaymentRequest, User as DbUser, UserRole, UserStatus

    await redis().flushdb()
    async with get_session() as s:
        s.add(DbUser(id=FLOW, full_name=NAMES[FLOW], status=UserStatus.approved, role=UserRole.student, coin_balance=0, language="ru"))
        await s.commit()

    class TgSession(BaseSession):
        def __init__(self):
            super().__init__()
            self.calls, self.n = [], 5000

        async def close(self):
            pass

        async def stream_content(self, *a, **k):
            yield b""

        async def make_request(self, bot, method, timeout=None):
            self.calls.append(method)
            self.n += 1
            if type(method).__name__ in ("AnswerCallbackQuery", "DeleteMessage", "EditMessageReplyMarkup", "EditMessageCaption",
                                         "SendChatAction", "SendSticker"):
                return True
            return Message(message_id=self.n, date=NOW, chat=Chat(id=getattr(method, "chat_id", None) or FLOW, type="private"),
                           text=getattr(method, "text", None) or "x").as_(bot)

    session = TgSession()
    bot = Bot("8888548766:TEST", session=session)
    dp = build_dispatcher()
    me = User(id=FLOW, is_bot=False, first_name="Flow")
    counter = iter(range(700_000, 900_000))

    async def press(data, message_id=None):
        start = len(session.calls)
        message = Message(message_id=message_id or next(counter), date=NOW, chat=Chat(id=FLOW, type="private"), text="x")
        query = CallbackQuery(id=str(next(counter)), from_user=me, chat_instance="ci", data=data, message=message)
        await dp.feed_update(bot, Update(update_id=next(counter), callback_query=query))
        return session.calls[start:]

    def steps():
        return [(e["event"], e["meta"]) for e in events._buffer if e["user_id"] == FLOW]

    events._buffer.clear()
    await press("buy:10")
    async with get_session() as s:
        req = (await s.execute(select(PaymentRequest).where(PaymentRequest.user_id == FLOW).order_by(PaymentRequest.id.desc()))).scalars().first()
    events._buffer.clear()
    out = await press(f"pay_cancel:{req.id}")
    sent = [c for c in out if type(c).__name__ == "SendMessage"]
    question = [c for c in sent if getattr(c.reply_markup, "inline_keyboard", None) and
                str(c.reply_markup.inline_keyboard[0][0].callback_data).startswith("sv:")]
    check("the pack cancelled: the cancel message, then the question in the student's language (ru) with its buttons",
          len(sent) == 2 and len(question) == 1 and "Что помешало" in question[0].text and
          [b[0].callback_data for b in question[0].reply_markup.inline_keyboard] == [f"sv:cancel:{r}" for r in ("price", "method", "trust", "later", "how", "other")],
          [c.text[:40] for c in sent])
    check("...recorded: the cancel, the question", [e[0] for e in steps()] == ["tap:pay_cancel", "pay_cancelled", "survey_asked"], steps())

    events._buffer.clear()
    out = await press("sv:cancel:price", message_id=7777)
    edits = [c for c in out if type(c).__name__ == "EditMessageText"]
    check("a tap on a reason: recorded once (kind and reason), the question becomes the thanks, no buttons",
          [e[0] for e in steps()] == ["tap:sv:cancel:price", "survey_answer"]
          and steps()[1][1] == {"kind": "cancel", "reason": "price"} and len(edits) == 1 and "Спасибо" in edits[0].text and edits[0].reply_markup is None, steps())
    events._buffer.clear()
    await press("sv:cancel:method", message_id=7777)
    check("a second tap on the same question counts nothing", not [e for e in steps() if e[0] == "survey_answer"], steps())
    events._buffer.clear()
    await press("sv:cancel:no_need", message_id=7778)
    await press("sv:nope:price", message_id=7779)
    await press("sv:", message_id=7780)
    check("a forged or broken button records no answer", not [e for e in steps() if e[0] == "survey_answer"], steps())
    events._buffer.clear()
    out = await press("sv:receipt:other", message_id=7781)
    edits = [c for c in out if type(c).__name__ == "EditMessageText"]
    check("'another reason': recorded, and the thanks leads to the admins' chat",
          ("survey_answer", {"kind": "receipt", "reason": "other"}) in steps() and len(edits) == 1
          and edits[0].reply_markup.inline_keyboard[0][0].callback_data == "support:write", steps())
    events._buffer.clear()

    from bot.utils import crm

    ready = crm.ready
    crm.ready = lambda: True
    try:
        await redis().delete(crm.HI_QUEUE, crm.QUEUE)
        await press("sv:pack:price", message_id=7782)
        await press("sv:pack:price", message_id=7782)
        jobs = [json.loads(x) for x in await redis().lrange(crm.HI_QUEUE, 0, -1)]
        check("an answer lands in Murojaatlar once, titled, with the reason, the moment and who may be replied to",
              len(jobs) == 1 and jobs[0]["topic"] == "support" and jobs[0].get("support_user") == FLOW
              and "To'lov so'rovnomasiga javob" in jobs[0]["text"] and "Narx qimmat" in jobs[0]["text"]
              and "coini yetmay qoldi" in jobs[0]["text"] and "reply" in jobs[0]["text"], jobs)
    finally:
        crm.ready = ready
        await redis().delete(crm.HI_QUEUE, crm.QUEUE)
    events._buffer.clear()
    await bot.session.close()


# --- 6. the panel -------------------------------------------------------------------------------------------------


async def panel() -> None:
    from db import step_stats
    from db.database import get_session
    from db.models import UserEvent

    def row(user, event, hours, **meta):
        return UserEvent(user_id=user, event=event, meta=meta or None, created_at=NOW - hours * H)

    async with get_session() as s:
        s.add_all([
            row(A, "survey_asked", 5, kind="receipt"), row(A, "survey_answer", 4.9, kind="receipt", reason="method"),
            row(E, "survey_asked", 5, kind="pack"), row(E, "survey_answer", 4.8, kind="pack", reason="price"),
            row(J, "survey_asked", 5, kind="pack"), row(J, "survey_answer", 4.7, kind="pack", reason="price"),
            row(K, "survey_asked", 5, kind="pack"),
            row(FLOW, "survey_asked", 3, kind="cancel"), row(FLOW, "survey_answer", 2.9, kind="cancel", reason="trust"),
            row(ADMIN, "survey_asked", 3, kind="cancel"), row(ADMIN, "survey_answer", 2.8, kind="cancel", reason="price"),  # staff: left out
            row(A, "start", 40),
        ])
        await s.commit()
    from bot.config import settings as cfg

    async with get_session() as s:
        d = await step_stats.survey(s, cfg.admin_ids, NOW - 48 * H, NOW)
    check("the survey counted per moment: asked", d["asked"] == {"receipt": 1, "pack": 3, "cancel": 1}, d["asked"])
    check("...answered, per reason, people not taps (the admin's is left out)",
          d["answers"] == {"receipt": {"method": 1}, "pack": {"price": 2}, "cancel": {"trust": 1}}
          and d["answered"] == {"receipt": 1, "pack": 2, "cancel": 1}, d["answers"])
    check("...the latest answers, newest first", [r[0] for r in d["recent"]] == [FLOW, J, E, A], d["recent"])

    async def sign_in(c):
        await c.post("/login", data={"username": settings.web_admin_username, "password": settings.web_admin_password})

    async with client() as owner:
        await sign_in(owner)
        r = await owner.get("/steps?days=7")
        html = r.text
        check("the page shows the survey: counts per moment and reason, with the people to talk to",
              r.status_code == 200 and "Nega to'lamadilar" in html and "💰 Narx qimmat" in html and "Paketni bekor qilgach" in html
              and NAMES[A] in html and "💳 Kartaga o&#39;tkazish noqulay" in html,
              r.status_code)
        r = await owner.get(f"/users/{A}")
        check("a profile names the answer in words", "To&#39;lov savoliga javob berdi: 💳 Kartaga o&#39;tkazish noqulay" in r.text)


async def main() -> int:
    from bot.utils import events
    from bot.utils.crm import redis

    await ensure_redis()
    await redis().flushdb()
    buttons_and_texts()
    decide_rules()
    await seed_targets()
    await targets_rules()
    await rounds()
    await on_the_spot()
    await dispatcher_flow()
    await panel()
    events._buffer.clear()
    print(f"\n{len(fails)} failed" if fails else "\nall passed")
    await redis().aclose()
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
