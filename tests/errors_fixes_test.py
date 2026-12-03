"""The fixes from the errors page (2026-12-03): a message that never reached Telegram is sent again; a plea to
check is not taken for the task's question; an import that failed for want of OpenAI credit is not an attempt.

    python tests/errors_fixes_test.py     (no database, no network)
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import openai  # noqa: E402
from aiogram.exceptions import TelegramNetworkError  # noqa: E402
from aiogram.methods import GetUpdates, SendMessage  # noqa: E402

from bot.handlers import writing  # noqa: E402
from bot.middlewares import retry_unsent  # noqa: E402
from bot.states.writing_states import WritingStates  # noqa: E402
from bot.utils.question_guard import asks_to_check  # noqa: E402
from services.practice_import.writing import _out_of_credit  # noqa: E402

fails: list[str] = []


def check(name: str, ok: bool, got: object = "") -> None:
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  [{got}]"))
    if not ok:
        fails.append(name)


def sender(errors: list[str]):
    """A make_request that fails with each of `errors` in turn, then answers."""
    calls: list[object] = []

    async def make_request(bot, method):
        calls.append(method)
        if len(calls) <= len(errors):
            raise TelegramNetworkError(method=method, message=errors[len(calls) - 1])
        return "sent"

    return make_request, calls


RESET = "ClientConnectorError: Cannot connect to host api.telegram.org:443 ssl:default [Connection reset by peer]"
TIMEOUT = "Request timeout error"


async def retries() -> None:
    retry_unsent.DELAYS = (0.01, 0.01)
    send = SendMessage(chat_id=1, text="x")
    for name, errors, method, calls_wanted, answered in (
        ("a failed connection: sent again, and it arrives", [RESET], send, 2, True),
        ("two failures: the third try arrives", [RESET, RESET], send, 3, True),
        ("three failures: given up after the third", [RESET, RESET, RESET], send, 3, False),
        ("a timeout may have arrived: never sent twice", [TIMEOUT], send, 1, False),
        ("a dropped answer: never sent twice", ["ServerDisconnectedError: Server disconnected"], send, 1, False),
        ("getUpdates is the dispatcher's to retry", [RESET], GetUpdates(), 1, False),
    ):
        make_request, calls = sender(errors)
        try:
            got = await retry_unsent.RetryUnsent()(make_request, None, method)
        except TelegramNetworkError:
            got = None
        check(name, len(calls) == calls_wanted and (got == "sent") is answered, (len(calls), got))


PLEAS = ("Please check/review the writing.", "Tekshiring", "tekshirib bering", "Iltimos baholab bering",
         "inshoni tekshirib bering", "Check my essay", "can you check my writing task 2 please?",
         "Hello, please check this", "Проверьте пожалуйста", "оцените мое эссе", "shu javobni tekshiring")
QUESTIONS = (
    "Some people think exams should check practical skills. To what extent do you agree or disagree?",
    "Should teachers grade homework?", "Do exams really assess ability?",
    "Why do many people check their phones all the time? What are the effects?",
    "The chart below shows the results of a review of exam grades.", "Check-in times at airports are rising.",
    "Some people review films online. Is this a positive or negative development?", "",
)


class State:
    def __init__(self, **data):
        self.data, self.state = data, None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def set_state(self, state):
        self.state = state


async def question_step() -> None:
    check("every plea is recognised", all(asks_to_check(p) for p in PLEAS), [p for p in PLEAS if not asks_to_check(p)])
    check("no real question is turned away", not any(asks_to_check(q) for q in QUESTIONS),
          [q for q in QUESTIONS if asks_to_check(q)])
    said: list[str] = []

    async def answer(text, **kw):
        said.append(text)

    message = NS(chat=NS(id=1), answer=answer)
    state = State(task_type="task2", prompt_text="Please check/review the writing.")
    go = await writing._advance(message, state, "prompt", "uz")
    check("the question step: asked again for the question, nothing graded, the plea not kept",
          go is False and state.state == WritingStates.awaiting_prompt and state.data["prompt_text"] == ""
          and "savolning o'zini" in said[-1], (go, state.state, said[-1:]))


def quota() -> None:
    def refused(code: str, text: str) -> openai.RateLimitError:
        response = httpx.Response(429, request=httpx.Request("POST", "https://api.openai.com/v1/x"))
        return openai.RateLimitError(text, response=response, body={"code": code, "message": text})

    check("out of credit is not the post's failure",
          _out_of_credit(refused("insufficient_quota", "You have no credits remaining.")))
    check("a plain rate limit still counts", not _out_of_credit(refused("rate_limit_exceeded", "Slow down")))
    check("a parse error still counts", not _out_of_credit(ValueError("no credits")))


async def main() -> None:
    await retries()
    await question_step()
    quota()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{len(fails)} failed" if fails else "\nall passed")
    sys.exit(1 if fails else 0)
