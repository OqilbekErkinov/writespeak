"""The waiting card (bot/utils/progress.py, the user 2026-11-14): its stages follow the check's own calls, the bar
never shows 100% before the report, a tip or a one-tap question keeps the student company, and it stops the
moment the check takes its message back. Offline, no Telegram:

    python tests/progress_test.py
"""
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram.exceptions import TelegramBadRequest  # noqa: E402

from bot.utils import progress as live  # noqa: E402
from services.ai import usage  # noqa: E402

fails: list[str] = []


def check(name: str, ok, detail="") -> None:
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


class FakeMessage:
    def __init__(self, mid: int = 1):
        self.chat = NS(id=42)
        self.message_id = mid
        self.edits: list[tuple[str, object]] = []
        self.gone = False

    async def edit_text(self, text, reply_markup=None):
        if self.gone:
            raise TelegramBadRequest(method=None, message="Bad Request: message to edit not found")
        self.edits.append((text, reply_markup))


def percent(text: str) -> int:
    return int(re.search(r"<b>(\d+)%</b>", text).group(1))


def balanced(text: str) -> bool:
    return all(text.count(f"<{t}>") == text.count(f"</{t}>") for t in ("b", "i"))


async def main() -> None:
    live.TICK, live.FIRST, live.QUIZ_AFTER, live.CREEP = 0.05, 0.01, 0.25, 0.2

    msg = FakeMessage()
    card = live.begin(msg, "uz", "writing")
    await asyncio.sleep(0.12)
    first = msg.edits[-1][0] if msg.edits else ""
    check("the card: brand title, a bar, the first stage in progress, the others waiting, a tip",
          "Bandzilla tekshiryapti" in first and "🏁" in first and "🏆" in first and ("🦖" in first.split("\n")[2] or
                                                                                  "🦕" in first.split("\n")[2])
          and "Javobingizni o'qiyapman" in first and "▫️" in first and "💡" in first, first)
    check("the dino wears the icon of the stage: reading 👀", first.startswith("🦖👀 "), first[:20])
    usage._add(usage.Call("feedback", "gpt-5", 0.01))
    await asyncio.sleep(0.12)
    after = msg.edits[-1][0]
    check("a feedback call recorded: reading done, hunting for mistakes", "✅ Javobingiz o'qildi" in after
          and "Xatolarni ovlayapman" in after and after.startswith("🦖🦷 "), after)
    usage._add(usage.Call("verify", "gpt-5", 0.01))
    usage._add(usage.Call("score", "gpt-5", 0.01))
    await asyncio.sleep(0.6)
    texts = [t for t, _ in msg.edits]
    shares = [percent(t) for t in texts]
    check("the bar only goes forward, and never to 100% before the report", shares == sorted(shares)
          and max(shares) < 100, shares)
    asked = [(t, k) for t, k in msg.edits if k is not None]
    check("after a while: a one-tap vocabulary question with three options", asked
          and len(asked[-1][1].inline_keyboard[0]) == 3 and "🧠" in asked[-1][0], texts[-1][-200:])
    q = card.quiz[-1]
    right = card.choices(q).index(live.QUIZ[q][1])
    check("...the right option counts", card.answer(q, right) is True and card.answer(q, right) is None)
    await asyncio.sleep(0.08)
    check("...shown at once: 'To'g'ri!' and the score", "To'g'ri!" in msg.edits[-1][0] and "1/1" in msg.edits[-1][0]
          and msg.edits[-1][1] is None, msg.edits[-1][0][-160:])
    await asyncio.sleep(0.45)
    check("...then the next question", len(card.quiz) == 2 and msg.edits[-1][1] is not None, card.quiz)
    check("every frame is valid HTML for Telegram and short", all(balanced(t) and len(t) < 1500 for t in texts))
    await live.end(card)
    n = len(msg.edits)
    await asyncio.sleep(0.2)
    check("ended: no more edits, the card forgotten, its calls no longer heard", len(msg.edits) == n
          and live.find(42, 1) is None and usage._listener.get() is None)

    # the check deleted the message: the card stops by itself
    msg2 = FakeMessage(2)
    card2 = live.begin(msg2, "ru", "speaking")
    await asyncio.sleep(0.08)
    check("Russian, Speaking: listening first", "Слушаю вашу запись" in msg2.edits[-1][0], msg2.edits[-1][0][:200])
    msg2.gone = True
    await asyncio.sleep(0.15)
    check("a deleted message: the card stops itself", card2.task.done())
    await live.end(card2)

    msg3 = FakeMessage(3)
    card3 = live.begin(msg3, "en", "writing_task1")
    check("the same message again: the same card", live.begin(msg3, "en", "writing_task1") is card3)
    await asyncio.sleep(0.08)
    check("English, Task 1: its own usual time", "usually 3–6 minutes" in msg3.edits[-1][0])
    await live.end(card3)

    # 2026-11-16 (the owner): the same student's checks (a Task 1, then a Task 2...) met the same four words in
    # the same order, the options always in one order - now each card draws its own
    live._recent.clear()
    runs = []
    for n in range(3):
        c = live.Waiting(msg=FakeMessage(100 + n), lang="uz", kind="writing")
        for _ in range(4):
            c._next_question()
        runs.append(c.quiz)
    check("three checks in a row for one student: 12 different words, none repeated", len({q for r in runs for q in r})
          == 12, runs)
    positions = set()
    for n in range(40):
        c = live.Waiting(msg=FakeMessage(200 + n), lang="uz", kind="writing")
        c._next_question()
        q = c.quiz[-1]
        positions.add(c.choices(q).index(live.QUIZ[q][1]))
        check_ok = c.answer(q, c.choices(q).index(live.QUIZ[q][1]))
        if check_ok is not True:
            positions.add("broken")
    check("the right option moves around (every position over 40 cards), and the card's own order is the one "
          "answered", positions == {0, 1, 2}, positions)
    live._recent.clear()
    first_words = {live.Waiting(msg=FakeMessage(300 + n), lang="uz", kind="writing").rng.randrange(10**6)
                   for n in range(5)}
    check("each card rolls its own dice", len(first_words) == 5)
    check("80 words to ask, no word twice", len(live.QUIZ) == 80 and len({w for w, *_ in live.QUIZ}) == 80)

    # after a tap the words are explained (2026-11-29): every word has its meaning in three languages and an example
    from bot.utils import quiz_notes
    asked_words = {w for w, *_ in live.QUIZ}
    check("every question word has a note, and no note is for a word that is not asked",
          asked_words == set(quiz_notes.NOTES), set(quiz_notes.NOTES) ^ asked_words)
    check("every note: Uzbek, Russian, English and an example, no HTML characters",
          all(len(v) == 4 and all(s.strip() and not set("<>&") & set(s) for s in v)
              for v in quiz_notes.NOTES.values()))
    for lang, label in (("uz", "Ma'nosi"), ("ru", "Значение"), ("en", "Meaning")):
        c = live.Waiting(msg=FakeMessage(900), lang=lang, kind="writing")
        c._next_question()
        q = c.quiz[-1]
        wrong = next(i for i, o in enumerate(c.choices(q)) if o != live.QUIZ[q][1])
        c.answer(q, wrong)
        shown = "\n".join(c._quiz_lines(lang))
        word = live.QUIZ[q][0]
        check(f"a wrong tap ({lang}): the right word, the option picked, the meaning and an example",
              f"<b>{word}</b> ≈ <b>{live.QUIZ[q][1]}</b>" in shown and c.choices(q)[wrong] in shown
              and f"<b>{label}:</b> {word} = " in shown and "“" in shown and balanced(shown) and len(shown) < 600,
              shown)


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{len(fails)} failed" if fails else "\nall passed")
    sys.exit(1 if fails else 0)
