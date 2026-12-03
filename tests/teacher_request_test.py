"""2026-12-03: a teacher request needs proof (any student could send one and the admins could not tell them apart):
an IELTS result sent as a photo / PDF, or a Speaking check done in the bot at 7.0 or more. Offline: a throwaway
Postgres + Redis (run_test.sh), Telegram a fake, everything through the real dispatcher. Checked: the requirements
come first and nothing reaches the admins; a low or missing Speaking band is turned back; 7.0+ goes to the admins
with its evidence; a text instead of a certificate is turned back; a photo and a PDF go with the decision buttons;
one request waits at a time; a decision (on a text or a photo message) frees it and notifies the student.
"""
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.config import settings  # noqa: E402

settings.admin_telegram_ids = "111"

fails: list[str] = []


def check(name: str, ok, detail="") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


NOW = datetime.now(timezone.utc)
ADMIN, LOW, HIGH, CERT = 111, 9_500_001, 9_500_002, 9_500_003


async def ensure_redis() -> None:
    from bot.utils import crm

    try:
        await asyncio.wait_for(crm.redis().ping(), 2)
    except Exception:  # noqa: BLE001
        import fakeredis

        crm._redis = fakeredis.FakeAsyncRedis(decode_responses=True)


async def seed() -> None:
    from db.database import get_session
    from db.models import SpeakingPart, SpeakingSubmission, User, UserRole, UserStatus

    async with get_session() as s:
        for uid in (LOW, HIGH, CERT):
            await s.merge(User(id=uid, full_name=f"U{uid}", status=UserStatus.approved, role=UserRole.student, language="uz"))
        await s.merge(User(id=ADMIN, full_name="Admin", status=UserStatus.approved, role=UserRole.admin))
        await s.flush()
        for uid, band, test in ((LOW, 6.5, False), (LOW, 8.0, True), (HIGH, 7.0, False), (HIGH, 5.0, False)):
            s.add(SpeakingSubmission(user_id=uid, part=SpeakingPart.part1, question_text="q", audio_file_path="x",
                                     overall_band=band, is_test=test))
        await s.commit()


async def flow() -> None:
    from aiogram import Bot
    from aiogram.client.session.base import BaseSession
    from aiogram.types import CallbackQuery, Chat, Document, Message, PhotoSize, Update, User

    from bot.main import build_dispatcher
    from bot.utils.crm import redis
    from db.database import get_session
    from db.models import User as DbUser, UserRole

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
            if type(method).__name__ in ("AnswerCallbackQuery", "DeleteMessage", "EditMessageReplyMarkup", "SendChatAction"):
                return True
            return Message(message_id=self.n, date=NOW, chat=Chat(id=getattr(method, "chat_id", None) or ADMIN, type="private"),
                           text=getattr(method, "text", None) or "x").as_(bot)

    session = TgSession()
    bot = Bot("8888548766:TEST", session=session)
    dp = build_dispatcher()
    counter = iter(range(800_000, 900_000))

    def who(uid):
        return User(id=uid, is_bot=False, first_name=f"U{uid}")

    async def press(uid, data, **message):
        start = len(session.calls)
        msg = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), **(message or {"text": "x"}))
        query = CallbackQuery(id=str(next(counter)), from_user=who(uid), chat_instance="ci", data=data, message=msg)
        await dp.feed_update(bot, Update(update_id=next(counter), callback_query=query))
        return session.calls[start:]

    async def send(uid, **content):
        start = len(session.calls)
        msg = Message(message_id=next(counter), date=NOW, chat=Chat(id=uid, type="private"), from_user=who(uid), **content)
        await dp.feed_update(bot, Update(update_id=next(counter), message=msg))
        return session.calls[start:]

    def to_admin(calls):
        return [c for c in calls if getattr(c, "chat_id", None) == ADMIN]

    def words(calls):
        return " ".join(str(getattr(c, "text", "") or getattr(c, "caption", "") or "") for c in calls)

    def buttons(call):
        markup = getattr(call, "reply_markup", None)
        return [b.callback_data for row in getattr(markup, "inline_keyboard", []) for b in row]

    out = await press(LOW, "gr:req")
    check("the request button shows the requirements with both ways, nothing to the admins",
          not to_admin(out) and "7.0" in words(out) and "6.5" in words(out)
          and any({"gr:req_cert", "gr:req_sp"} <= set(buttons(c)) for c in out), words(out))

    out = await press(LOW, "gr:req_sp")
    check("a best of 6.5 (the 8.0 is a test run) is turned back, with the best shown",
          not to_admin(out) and "6.5" in words(out) and not await redis().exists(f"teacher_req:{LOW}"), words(out))

    out = await press(LOW, "gr:req_sp")
    check("...under it a button to a Speaking check, and Back",
          any(buttons(c) == ["entry:speaking", "gr:req"] for c in out), [buttons(c) for c in out])
    out = await press(LOW, "entry:speaking")
    check("...which opens the Speaking Part picker",
          any(any(str(d).startswith("speaking:") for d in buttons(c)) for c in out), [buttons(c) for c in out])

    out = await press(HIGH, "gr:req_sp")
    admin = to_admin(out)
    check("7.0 in the bot: the request reaches the admin with the band and the decision buttons",
          len(admin) == 1 and "7.0" in admin[0].text and "Speaking Part 1" in admin[0].text
          and buttons(admin[0]) == [f"gr:t_ok:{HIGH}", f"gr:t_no:{HIGH}"], words(out))
    out = await press(HIGH, "gr:req")
    check("...a second one is not sent while it waits", not to_admin(out) and "ko'rib chiqilmoqda" in words(out), words(out))

    out = await press(ADMIN, f"gr:t_no:{HIGH}")
    check("refuse: the reason is asked for first, nothing decided and nothing to the student yet",
          not any(getattr(c, "chat_id", None) == HIGH for c in out) and "Sabab" in words(out)
          and any(buttons(c) == ["gr:t_cancel"] for c in out) and await redis().exists(f"teacher_req:{HIGH}"), words(out))
    out = await press(ADMIN, "gr:t_cancel")
    out = await send(ADMIN, text="shunchaki gap")
    check("...cancelled: a later message is not taken as the reason",
          not any(getattr(c, "chat_id", None) == HIGH for c in out) and await redis().exists(f"teacher_req:{HIGH}"))

    await press(ADMIN, f"gr:t_no:{HIGH}")
    out = await send(ADMIN, text="x" * 401)
    check("a reason over 400 characters is asked again", not any(getattr(c, "chat_id", None) == HIGH for c in out))
    out = await send(ADMIN, text="Speaking <past> kerak")
    student = [c for c in out if getattr(c, "chat_id", None) == HIGH]
    marked = [c for c in out if type(c).__name__ == "EditMessageText"]
    check("the reason typed: the student gets the refusal with it (escaped), the request is marked, they may apply again",
          len(student) == 1 and "Sabab:" in student[0].text and "Speaking &lt;past&gt; kerak" in student[0].text
          and len(marked) == 1 and "Rad etildi" in marked[0].text and "Speaking &lt;past&gt; kerak" in marked[0].text
          and not await redis().exists(f"teacher_req:{HIGH}"), words(out))
    out = await send(ADMIN, text="yana bir gap")
    check("...and the admin's next message is an ordinary one", not any(getattr(c, "chat_id", None) == HIGH for c in out))

    await press(CERT, "gr:req_cert")
    out = await send(CERT, text="mening ballim 8")
    check("a text instead of the certificate is turned back", not to_admin(out) and "PDF" in words(out), words(out))
    out = await send(CERT, photo=[PhotoSize(file_id="ph1", file_unique_id="u1", width=900, height=1200)])
    admin = to_admin(out)
    check("the photo goes to the admin as a photo with the buttons",
          len(admin) == 1 and type(admin[0]).__name__ == "SendPhoto" and admin[0].photo == "ph1"
          and buttons(admin[0]) == [f"gr:t_ok:{CERT}", f"gr:t_no:{CERT}"], [type(c).__name__ for c in out])
    out = await send(CERT, photo=[PhotoSize(file_id="ph2", file_unique_id="u2", width=900, height=1200)])
    check("...and the waiting is over: a later photo is not taken as a certificate", not to_admin(out))

    out = await press(ADMIN, f"gr:t_ok:{CERT}", caption="so'rov",
                      photo=[PhotoSize(file_id="ph1", file_unique_id="u1", width=900, height=1200)])
    async with get_session() as s:
        role = (await s.get(DbUser, CERT)).role
    check("approved on the photo message: its caption is edited and the student becomes a teacher",
          role == UserRole.teacher and any(type(c).__name__ == "EditMessageCaption" for c in out),
          [type(c).__name__ for c in out])
    out = await press(CERT, "gr:req")
    check("a teacher pressing the old button sends nothing", not to_admin(out))

    await redis().delete(f"teacher_req:{HIGH}")
    await press(HIGH, "gr:req_cert")
    out = await send(HIGH, document=Document(file_id="d1", file_unique_id="du", mime_type="application/pdf", file_name="r.pdf"))
    admin = to_admin(out)
    check("a PDF goes to the admin as a document", len(admin) == 1 and type(admin[0]).__name__ == "SendDocument",
          [type(c).__name__ for c in out])


async def main() -> int:
    from bot.utils import events
    from bot.utils.crm import redis

    await ensure_redis()
    await redis().flushdb()
    await seed()
    await flow()
    events._buffer.clear()
    print(f"\n{len(fails)} failed" if fails else "\nall passed")
    await redis().aclose()
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
