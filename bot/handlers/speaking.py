"""Speaking module: Part 1 / Part 2 / Part 3.

Flow: pick part -> send question/s (any format, like Writing) -> [confirm if
needed] -> the bot asks the questions ONE AT A TIME like a real examiner
(bot/utils/speaking_questions.py splits Part 1/3 sets and drops repeated
questions; Part 2 is one cue card), collecting a voice/video/audio answer to
each -> after the last one (or "✅ Yakunlash" early) the whole set is graded
as one performance, one check, one PDF -> the model answers follow as voice
messages -> "check again" / "next question" buttons. Also entered directly
from Practice and group assignments, which preset part/practice_question_id
and call `start_question_set` with the stored question set.

Or, from the Speaking menu, one recording with every answer (the last
prompt's package D, 2026-10-26): after the questions, "🎧 Bitta audio" takes
a recording in one or more pieces - or "the questions are in the recording"
takes a mock test's recording with the examiner's voice - and
services/ai/single_recording.py splits it into answers (shown to the student
first when the split is uncertain) for the same grading. Practice, group
assignments and mock tests stay question by question.

The Full test (a Part 1 topic, a cue card and its Part 3 questions in one
report) was taken out of the menu on 2026-11-11: no student ever chose it.
The grading still handles part "full"; an old Full test button opens the
part menu.

Grading is services/ai/speaking_check.py (voice analysis, scores, feedback,
model answers); this module adds Telegram and the database: the student's
history (progress page), resubmissions (the same recordings again get their
saved report back, free; near-identical answers are labelled, with no
progress shown), the report, the voice messages.

From the smart entry (bot/handlers/fallback.py, 2026-11-16): a Part 2 talk
sent outside any flow is kept ("kept_voice") while the cue card is asked,
then graded as its answer (start_part, _use_kept_voice). A Part 1/3 voice is
not kept: which of a set's questions it answers can't be known before the set
is in, so the part starts and the answers are sent again.

`lang` (bot/i18n.py) is only auto-injected by AccessControlMiddleware into
top-level handlers - the internal helpers below take it as an explicit
parameter instead, since they're plain function calls within the same turn,
not separately-dispatched events (see the matching note in writing.py).
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import html
import json
import logging
import re
import time
import wave
from collections import defaultdict
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.config import settings
from bot.i18n import t
from bot.keyboards.confirm_kb import CB_CONFIRM, CB_EDIT, confirm_edit_kb
from bot.keyboards.group_kb import CB_MY_ASSIGNMENTS, assignment_after_kb
from bot.keyboards.main_menu_kb import BTN_SPEAKING, MENU_BUTTON_TEXTS
from bot.keyboards.nav_kb import CB_BACK_MAIN, back_kb, check_again_kb
from bot.keyboards.practice_kb import CB_BACK_TO_LIST_PREFIX, after_result_kb
from bot.keyboards.share_kb import share_card_kb
from bot.keyboards.speaking_part_kb import (
    CB_FINISH_NOW,
    CB_FULL_TEST,
    CB_LISTEN_PREFIX,
    CB_MODE_EACH,
    CB_MODE_ONE,
    CB_NO_QUESTIONS,
    CB_REC_ANYWAY,
    CB_REC_FINISH,
    CB_SPEAKING_MENU,
    CB_SPLIT_FIX,
    CB_SPLIT_OK,
    PART_CALLBACKS,
    listen_kb,
    mode_kb,
    question_kb,
    recording_kb,
    send_question_kb,
    speaking_part_kb,
    split_kb,
)
from bot.states.speaking_states import SpeakingStates
from bot.utils.input_extraction import (
    ReceiveFailed,
    UnsupportedInputError,
    extract_audio_from_message,
    read_text_input,
)
from bot.utils.messages import show_screen, strip_buttons
from bot.utils.mock_test_flow import record_mock_test_part
from bot.utils.report_names import report_filename, with_ai_note
from bot.handlers import share  # the story card after a report (2026-11-16)
from bot.utils import check_guard as guard
from bot.utils import crm_events, events, nudges, stickers
from bot.utils import progress as live
from bot.utils.coins import speaking_kind
from bot.utils.quota import check_quota, free_check_note, payment_of, send_paywall
from bot.utils.speaking_questions import split_questions
from db import crud
from db.database import get_session
from db.models import SourceType
from services.ai import pronunciation, single_recording as one, tts, usage
from services.ai.answer_relevance import OffQuestion
from services.ai.essay_marking import canon
from services.ai.schemas import VocabularyItem
from services.ai.speaking_check import run_check
from services.ai.speaking_grader import SHORT_SAMPLE_NOTICE, short_sample_size
from services.ai.speaking_marking import PART_NAMES, build_progress
from services.ai.transcription import concat_mp3, ensure_mp3
from services.ai.voice import to_wav16k, wav_seconds
from services.pdf.report_builder import build_speaking_report_pdf
from services.storage.file_storage import read_file, save_report, save_upload

logger = logging.getLogger(__name__)
router = Router(name="speaking")

PART_TO_CALLBACK = {part: cb for cb, part in PART_CALLBACKS.items()}
RESUBMISSION_SIMILARITY = 0.9
# One answer sent on its own: at most this long (a Part 2 talk is 2 minutes), at least this much sound
MAX_ANSWER_MINUTES = 5
MIN_ANSWER_SECONDS = 0.5
# A question shown to the student (a whole page OCR'd as one "question" would pass Telegram's 4096 characters)
MAX_QUESTION_CHARS = 2500

# Serializes one user's answer handling, so several voice messages sent in
# quick succession are recorded against consecutive questions instead of
# racing on the same FSM snapshot.
_user_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


@router.message(F.text == BTN_SPEAKING)
async def open_speaking_menu(message: Message, state: FSMContext, lang: str) -> None:
    await state.clear()  # abandon any in-progress flow so stale FSM data can't leak into a new one
    await message.answer(t("speaking.choose_part", lang), reply_markup=speaking_part_kb(lang))


@router.callback_query(F.data == CB_SPEAKING_MENU)
async def back_to_speaking_menu(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    await state.clear()
    await show_screen(callback, t("speaking.choose_part", lang), speaking_part_kb(lang))


@router.callback_query(F.data.in_(PART_CALLBACKS))
async def choose_part(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    await start_part(callback, state, PART_CALLBACKS[callback.data], lang)


async def start_part(callback: CallbackQuery, state: FSMContext, part: str, lang: str,
                     kept_voice: str | None = None, note: str = "") -> bool:
    """The part's "send the question" step, in place of the callback's message. Also the smart entry's hand-off
    (bot/handlers/fallback.py, 2026-11-16): `kept_voice` - a Part 2 talk sent outside any flow (its message, as
    JSON) - is the answer once the cue card is in (_use_kept_voice); `note` (HTML, ending in a blank line) heads
    the step. False when the check can't start now (the paywall or the pause note was sent)."""
    quota = await check_quota(callback.from_user.id, speaking_kind(part))
    if not quota.allowed:
        await send_paywall(callback.message, lang, quota)
        return False

    # See the matching comment in bot/handlers/writing.py's choose_task.
    await state.clear()
    await state.update_data(part=part, spend_credit=quota.spend_credit, payer_id=quota.payer_id,
                            **({"kept_voice": kept_voice} if kept_voice else {}))
    await state.set_state(SpeakingStates.awaiting_question)
    # a ready question from Practice too (2026-11-16) - not with a kept talk: it has its own cue card
    markup = back_kb(lang, CB_SPEAKING_MENU) if kept_voice else send_question_kb(lang, CB_SPEAKING_MENU, part)
    text = t("speaking.send_question", lang)
    if not kept_voice:
        text += "\n\n" + t("speaking.send_question_help", lang)
    await show_screen(callback, free_check_note(quota, lang) + note + text, markup)
    return True


@router.callback_query(F.data == CB_FULL_TEST)
async def full_test_retired(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    """The Full test was taken out of the menu (2026-11-11: never used - every
    Speaking check was one part, and the mock test asks Part 1-3 in turn).
    A Full test button left in an old message opens the part menu."""
    await callback.answer()
    await state.clear()
    await show_screen(callback, t("speaking.choose_part", lang), speaking_part_kb(lang))


@router.message(SpeakingStates.awaiting_question, ~F.text.in_(MENU_BUTTON_TEXTS))
async def receive_question(message: Message, state: FSMContext, lang: str) -> None:
    # a screenshot's buttons, counters and headers are not questions
    extracted = await read_text_input(message, lang, ocr_mode="speaking_questions")
    if extracted is None:
        return
    if extracted.cost:
        # reading a photo/file/voice costs too: it is added to the check's cost
        earlier = (await state.get_data()).get("input_cost")
        await state.update_data(input_cost=usage.merge(earlier, extracted.cost))

    if extracted.source == SourceType.text:
        await start_question_set(message, state, extracted.text, lang)
        return

    await state.update_data(question_candidate_text=extracted.text)
    await state.set_state(SpeakingStates.confirming_question)
    text = extracted.text
    preview = html.escape(text if len(text) <= 3500 else text[:3500] + "…", quote=False)
    await message.answer(
        t("writing.confirm_preview", lang, preview=preview),
        reply_markup=confirm_edit_kb(lang),
    )


@router.callback_query(SpeakingStates.confirming_question, F.data.in_({CB_CONFIRM, CB_EDIT}))
async def confirm_or_edit_question(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    await strip_buttons(callback.message)  # no double-confirm
    data = await state.get_data()

    if callback.data == CB_EDIT:
        back = CB_BACK_MAIN if data.get("mock_session_id") else CB_SPEAKING_MENU
        await callback.message.answer(t("writing.send_correct_text", lang), reply_markup=back_kb(lang, back))
        await state.set_state(SpeakingStates.awaiting_question)
        return

    await start_question_set(callback.message, state, data["question_candidate_text"], lang)


async def start_question_set(
    message: Message, state: FSMContext, text: str, lang: str, intro: str | None = None
) -> None:
    """Begins asking `text`'s questions one by one. Expects `part` (and
    optionally practice_question_id / mock_session_id) already in state.
    `intro` (HTML) heads the first question, e.g. the practice topic."""
    data = await state.get_data()
    questions = split_questions(text, data["part"])
    await state.update_data(
        questions=questions, question_parts=[data["part"]] * len(questions), q_index=0, answers=[], intro=intro
    )
    if data.get("rec_path"):  # a recording came first and its questions couldn't be heard - here they are
        await state.set_state(SpeakingStates.processing)
        await _checked(message, state, lang, lambda hold, card: _split_recording(message, state, lang, card, hold))
        return
    if data.get("kept_voice") and await _use_kept_voice(message, state, lang):
        return
    if _offers_one_recording(data):
        await _choose_mode(message, state, lang)
        return
    await state.set_state(SpeakingStates.awaiting_answer)
    await _ask_current_question(message, state, lang)


def _offers_one_recording(data: dict) -> bool:
    """Only the Speaking menu's own checks: Practice, group assignments and
    mock tests stay question by question (the last prompt's D). Never Part 2:
    one cue card, one talk - its voice message is the answer, no "how will
    you answer?" (the user, 2026-11-12); a recording with the examiner's
    voice still goes through "the questions are in the recording"."""
    if data.get("part") == "part2":
        return False
    return not (data.get("practice_question_id") or data.get("mock_session_id") or data.get("assignment_part_id"))


async def _choose_mode(message: Message, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    await state.set_state(SpeakingStates.choosing_mode)
    await message.answer(
        t("speaking.mode_choose", lang, n=len(data["questions"])),
        reply_markup=mode_kb(lang, _back_target(data), own_recording=data["part"] == "full"),
    )


@router.callback_query(SpeakingStates.choosing_mode, F.data == CB_MODE_EACH)
async def answer_each(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    await strip_buttons(callback.message)
    await state.set_state(SpeakingStates.awaiting_answer)
    await _ask_current_question(callback.message, state, lang)


def _back_target(data: dict) -> str:
    """Where "⬅️ Orqaga" leads from a question."""
    if data.get("mock_session_id"):
        return CB_BACK_MAIN
    if data.get("practice_question_id"):
        return f"{CB_BACK_TO_LIST_PREFIX}{data['practice_question_id']}"
    if data.get("assignment_part_id"):
        return CB_MY_ASSIGNMENTS
    if data["part"] == "full":
        return CB_SPEAKING_MENU
    return PART_TO_CALLBACK[data["part"]]  # asks for a new question set


def _question_parts(data: dict) -> list[str]:
    # Flows started before full tests existed have no question_parts.
    return data.get("question_parts") or [data["part"]] * len(data["questions"])


async def _ask_current_question(message: Message, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    questions = data["questions"]
    parts = _question_parts(data)
    index = data["q_index"]
    shown = questions[index] if len(questions[index]) <= MAX_QUESTION_CHARS else questions[index][:MAX_QUESTION_CHARS] + "…"
    question = html.escape(shown, quote=False)

    if parts[index] == "part2":
        text = t("speaking.cue_card", lang, question=question)
    elif len(questions) == 1:
        text = t("speaking.question_single", lang, question=question)
    else:
        text = t("speaking.question_n", lang, n=index + 1, total=len(questions), question=question)
    if data["part"] == "full" and (index == 0 or parts[index] != parts[index - 1]):
        text = t("speaking.part_start", lang, part=PART_NAMES[parts[index]]) + "\n\n" + text
    if index == 0 and data.get("intro"):
        text = f"{data['intro']}\n\n{text}"
    if index == 0:
        # before the first answer only, not under every question (the user, 2026-11-10)
        text += "\n\n" + t("speaking.honest_note", lang)

    # Only the current question keeps its buttons.
    if data.get("question_msg_id"):
        try:
            await message.bot.edit_message_reply_markup(
                chat_id=message.chat.id, message_id=data["question_msg_id"], reply_markup=None
            )
        except TelegramBadRequest:
            pass

    can_finish = bool(data.get("answers")) and data["part"] != "full"  # a full test is answered in full
    sent = await message.answer(text, reply_markup=question_kb(lang, _back_target(data), can_finish=can_finish))
    await state.update_data(question_msg_id=sent.message_id)


async def _received_answer(message: Message, lang: str) -> dict | None:
    """One answer's recording, downloaded, stored and heard: {"path", "filename"} - or None, the student told
    why (the flow is left as it is, so the same answer sent again goes on)."""
    try:
        content, filename, saved_path = await extract_audio_from_message(
            message, message.bot, message.from_user.id, lang
        )
    except UnsupportedInputError as e:
        await message.answer(str(e))
        return None
    except TelegramBadRequest as e:
        logger.warning("Audio download failed for user %s: %s", message.from_user.id, e)
        key = "input.file_too_big" if "too big" in str(e).lower() else "writing.could_not_read"
        await message.answer(t(key, lang))
        return None
    except ReceiveFailed:
        # not downloaded (tried twice) or not stored - logged there; the state is left as it is, so the same
        # answer sent again goes on (2026-11-16: the recording was lost without a reply)
        await message.answer(t("input.voice_not_received", lang))
        return None
    except Exception:  # noqa: BLE001
        logger.exception("Answer of user %s not received", message.from_user.id)
        await message.answer(t("input.voice_not_received", lang))
        return None
    # Heard before it is taken (2026-11-15): a video without sound, or one answer of half an hour, used to be
    # accepted and fail the whole check later (Whisper takes up to ~13 minutes) - with every answer lost.
    try:
        seconds = wav_seconds(await to_wav16k(content, filename))
    except (RuntimeError, EOFError, wave.Error):
        logger.warning("Answer unreadable for user %s (%s)", message.from_user.id, filename)
        await message.answer(t("speaking.answer_no_sound", lang))
        return None
    except Exception:  # noqa: BLE001 - our side (a temporary file, ffmpeg itself): the answer is asked again
        logger.exception("Answer of user %s not measured", message.from_user.id)
        await message.answer(t("input.voice_not_received", lang))
        return None
    if seconds < MIN_ANSWER_SECONDS:
        await message.answer(t("speaking.answer_no_sound", lang))
        return None
    if seconds > MAX_ANSWER_MINUTES * 60:
        await message.answer(t("speaking.answer_too_long", lang, length=one.clock(seconds), max=MAX_ANSWER_MINUTES))
        return None
    return {"path": saved_path, "filename": filename}


async def _use_kept_voice(message: Message, state: FSMContext, lang: str) -> bool:
    """The Part 2 talk the smart entry kept (bot/handlers/fallback.py, 2026-11-16), now that its cue card is in:
    heard and measured like an answer sent under the cue card, then graded - True. False when it can't be used
    (the student was told why): the cue card is then asked as usual and the talk is sent again."""
    async with _user_locks[message.chat.id]:
        data = await state.get_data()
        raw = data.get("kept_voice")
        if not raw:
            return False
        await state.update_data(kept_voice=None)
        if data.get("part") != "part2" or len(data.get("questions") or []) != 1:
            return False  # one cue card, one talk - nothing else maps a recording to its question cleanly
        await state.set_state(SpeakingStates.processing)  # nothing else is taken for this step meanwhile
    try:
        voice = Message.model_validate_json(raw).as_(message.bot)
    except Exception:  # noqa: BLE001
        logger.warning("Kept Part 2 talk of user %s unreadable", message.chat.id, exc_info=True)
        await message.answer(t("smart.gone", lang))
        return False
    answer = await _received_answer(voice, lang)
    if answer is None:
        return False
    await state.update_data(answers=[answer], q_index=1)
    await _run_grading(message, state, lang)
    return True


@router.message(
    SpeakingStates.awaiting_answer,
    F.voice | F.video_note | F.audio | F.video | F.document,
)
async def receive_answer(message: Message, state: FSMContext, lang: str) -> None:
    answer = await _received_answer(message, lang)
    if answer is None:
        return

    async with _user_locks[message.from_user.id]:
        if await state.get_state() != SpeakingStates.awaiting_answer.state:
            return  # the set was finished/abandoned while this one was downloading
        data = await state.get_data()
        if "questions" not in data:
            # A flow started before question sets existed (pre-2026-10-06
            # deploy): one question in `question_text`, no answers yet.
            data = {**data, "questions": [data.get("question_text", "")], "q_index": 0}
            await state.update_data(questions=data["questions"], q_index=0)
        answers = [*data.get("answers", []), answer]
        next_index = data["q_index"] + 1
        await state.update_data(answers=answers, q_index=next_index)

        if next_index < len(data["questions"]):
            await _ask_current_question(message, state, lang)
            return
        await state.set_state(SpeakingStates.processing)

    await _run_grading(message, state, lang)


@router.callback_query(SpeakingStates.awaiting_answer, F.data == CB_FINISH_NOW)
async def finish_now(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    async with _user_locks[callback.from_user.id]:
        if await state.get_state() != SpeakingStates.awaiting_answer.state:
            return
        data = await state.get_data()
        if not data.get("answers") or data.get("part") == "full":
            return
        await state.set_state(SpeakingStates.processing)
    await strip_buttons(callback.message)
    await _run_grading(callback.message, state, lang)


@router.message(SpeakingStates.awaiting_answer, ~F.text.in_(MENU_BUTTON_TEXTS))
async def reject_non_audio_answer(message: Message, lang: str) -> None:
    events.track(message.chat.id, events.FRICTION, why="audio_only")
    await message.answer(t("speaking.audio_only", lang))


def _combine(questions: list[str], transcripts: list[str]) -> tuple[str, str]:
    """(question_text, transcript_text) for storage - a multi-question set is
    labelled Q/A so each answer stays with its question."""
    if len(questions) == 1:
        return questions[0], transcripts[0]
    question_text = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))
    transcript_text = "\n\n".join(
        f"Q{i}: {q}\nA: {a}" for i, (q, a) in enumerate(zip(questions, transcripts), 1)
    )
    return question_text, transcript_text


def _fingerprint(clips: list[bytes]) -> str:
    digest = hashlib.sha256()
    for clip in clips:
        digest.update(hashlib.sha256(clip).digest())
    return digest.hexdigest()


def _said(texts: list[str]) -> str:
    return canon(" ".join(texts)).lower()


def _find_resubmission(sessions, audio_hash: str, transcripts: list[str] | None = None):
    """The earlier session these answers repeat: the very same recordings
    (by fingerprint), or - with `transcripts` - answers more than 90% the same.
    The second is a character-level comparison with up to 20 sessions of up to
    ~10k characters - seconds of work: the handler runs it off the event loop
    (2026-11-16: it froze every student's messages meanwhile)."""
    if transcripts is None:
        return next((s for s in sessions if (s.report_data or {}).get("audio_hash") == audio_hash), None)
    matcher = difflib.SequenceMatcher(None, autojunk=False)
    matcher.set_seq2(_said(transcripts))  # b: the new answers, as before - only the earlier session changes
    for s in sessions:
        before = (s.report_data or {}).get("transcripts")
        if not before or len(before) != len(transcripts):
            continue
        matcher.set_seq1(_said(before))
        # real_quick_ratio() >= quick_ratio() >= ratio() (difflib's own upper bounds): one of them at or under
        # the threshold already means "not over it" - the same decision as ratio(), without its quadratic work
        if matcher.real_quick_ratio() <= RESUBMISSION_SIMILARITY or matcher.quick_ratio() <= RESUBMISSION_SIMILARITY:
            continue
        if matcher.ratio() > RESUBMISSION_SIMILARITY:
            return s
    return None


def _session_number(submission) -> int:
    return (submission.report_data or {}).get("number") or submission.id


async def _send_saved_report(message: Message, state: FSMContext, data: dict, earlier, lang: str) -> bool:
    """The same recordings again: the saved report, no new check. False if
    the saved PDF is gone (then the answers are graded as new)."""
    path = earlier.feedback_pdf_path
    if not path or not Path(path).exists():
        return False
    # a failure sending it: the caller's "🔁 Try again" (the recordings are still in the FSM data) sends it then
    await message.answer_document(
        BufferedInputFile(read_file(path), filename=report_filename("speaking", earlier.part)),
        caption=with_ai_note(t("speaking.resubmitted", lang, number=_session_number(earlier), band=earlier.overall_band), lang),
        reply_markup=share_card_kb("speaking", earlier.id, lang),
    )
    try:  # sent: what follows never turns it into a failed check
        if data.get("mock_session_id"):
            await record_mock_test_part(message, state, submission_id=earlier.id, submission_type="speaking",
                                        band=earlier.overall_band)
        else:
            await state.clear()
            await nudges.what_next(message, lang, speaking_kind(data["part"]), data,
                                   _after_result_kb(data, lang))  # with the coins left (2026-11-16)
    except Exception:  # noqa: BLE001
        logger.exception("Speaking resubmission of user %s: the steps after the saved report failed", message.chat.id)
    return True


async def _run_grading(message: Message, state: FSMContext, lang: str) -> None:
    """The answers sent one by one, graded: the very same recordings again get their saved report (free),
    anything else is a paid check under its hold."""
    try:
        data = await state.get_data()
        answers = data["answers"]
        clips = [(read_file(a["path"]), a["filename"]) for a in answers]
        audio_hash = _fingerprint([clip for clip, _ in clips])
        repeated, sessions = (False, None) if data.get("test_run") else \
            await _repeated(message, state, data, audio_hash, lang)
    except Exception as e:  # noqa: BLE001 - the database or Redis away: "try again", never a stuck flow
        await _failed_early(message, state, lang, None, e)
        return
    if repeated:
        return

    async def run(hold: guard.Hold, card_msg: Message) -> None:
        await _grade(
            message, state, lang, hold, card_msg, questions=data["questions"][: len(answers)],
            parts=_question_parts(data)[: len(answers)], clips=clips, paths=[a["path"] for a in answers],
            audio_hash=audio_hash, sessions=sessions,
        )

    await _checked(message, state, lang, run)


async def _checked(message: Message, state: FSMContext, lang: str, run, waiting: Message | None = None) -> None:
    """Runs `run(hold, card_msg)` - the paid part of a Speaking check - under its hold
    (bot/utils/check_guard.py): one check at a time, its coins taken now and given back unless the report is
    saved, a place in the queue, a deadline. A failure says so on the card, with "🔁 Try again" (the
    recordings stay in the FSM data). `waiting`: the "listening…" card, if one is already shown."""
    card_msg = waiting
    try:
        data = await state.get_data()
        if card_msg is None:
            card_msg = await message.answer(t("speaking.grading_in_progress", lang))
        hold = await guard.begin(card_msg, state, data, module="s", kind=speaking_kind(data["part"]), lang=lang,
                                 failed_state=SpeakingStates.failed)
    except Exception as e:  # noqa: BLE001 - before grading (a hold begin() took is given back there)
        await _failed_early(message, state, lang, card_msg, e)
        return
    if hold is None:
        return
    card = live.begin(card_msg, lang, "speaking")  # the waiting message, alive (bot/utils/progress.py)
    try:
        async with guard.slot(hold, card), asyncio.timeout(settings.check_deadline_seconds):
            await run(hold, card_msg)
    except OffQuestion as e:
        logger.warning("Speaking answers of user %s don't fit their questions - not marked: %s", message.chat.id, e)
        refunded = await guard.end(hold, f"off question: {e}"[:300])
        await live.end(card)
        await _off_question(message, state, lang, card_msg, data, hold, refunded)
    except Exception as e:
        if hold.saved:  # the report is saved and paid - only its delivery went wrong (logged there)
            logger.exception("Speaking check of user %s failed after its report was saved", message.chat.id)
            return
        if isinstance(e, TimeoutError):
            logger.error("Speaking check of user %s ran past %ss - stopped", message.chat.id,
                         settings.check_deadline_seconds)
        else:
            logger.exception("Speaking grading failed for user %s", message.chat.id)
        refunded = await guard.end(hold, _reason(e))
        await live.end(card)
        await _failed(message, state, lang, card_msg, hold, data, refunded)
    finally:
        # not graded (no speech, no questions heard...) or stopped at shutdown: the coins go back
        await guard.end(hold, "not graded")


def _reason(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:300]


async def _off_question(message: Message, state: FSMContext, lang: str, card: Message, data: dict,
                        hold: guard.Hold, refunded: bool) -> None:
    """The answers don't fit their questions (services/ai/answer_relevance.py, 2026-11-18): not marked, the coins
    back, and the same questions are asked again from the first - the recordings sent are dropped."""
    text = t("speaking.off_question", lang)
    if refunded:
        text += "\n\n" + t("check.coins_back", lang, coins=hold.coins)
    await _edit_or_send(card, text)
    if not await guard.owns(state, hold):  # they started something else meanwhile
        return
    await state.update_data(answers=[], q_index=0, pieces=[], rec_path=None, split=None, split_cost=None,
                            question_msg_id=None, kept_voice=None)
    if _offers_one_recording(await state.get_data()):
        await _choose_mode(message, state, lang)
    else:
        await state.set_state(SpeakingStates.awaiting_answer)
        await _ask_current_question(message, state, lang)


async def _failed(message: Message, state: FSMContext, lang: str, card: Message, hold: guard.Hold, data: dict,
                  refunded: bool) -> None:
    """The check stopped: the card says so - with "🔁 Try again" while the recordings are still this check's
    (the state moves to `failed`, which the button needs; bot/handlers/check_retry.py)."""
    note = ("\n\n" + t("check.coins_back", lang, coins=hold.coins)) if refunded else ""
    if data.get("mock_session_id"):
        await state.clear()
        await _edit_or_send(card, t("check.failed_lost", lang) + note)
    elif await guard.owns(state, hold):
        await state.set_state(SpeakingStates.failed)
        await guard.park(message.chat.id, state)  # "try again" survives a top-up's own steps (C3)
        await _edit_or_send(card, t("check.failed", lang) + note, guard.retry_kb(lang, hold.id))
    else:
        await _edit_or_send(card, t("check.failed_lost", lang) + note)
    await stickers.send(message.bot, message.chat.id, "oops")


async def _failed_early(message: Message, state: FSMContext, lang: str, card: Message | None,
                        error: BaseException) -> None:
    """A step before grading failed - the database or Redis away, Telegram down (2026-11-16: it escaped to
    aiogram, the card said "analysing…" for good and the state stayed `processing`). Nothing was charged (a
    hold begin() took is given back there): the check moves to `failed` with "🔁 Try again" while its
    recordings are in the FSM data and on disk, else the student is asked to send them again. `card`: the
    check's card, None when there is none yet (a new message then)."""
    logger.error("Speaking check of user %s could not start: %s", message.chat.id, _reason(error), exc_info=error)
    target = card or message
    try:
        data = await state.get_data()
        if (data.get("answers") or data.get("pieces")) and not data.get("mock_session_id") \
                and not isinstance(error, FileNotFoundError):
            await guard.refuse(target, state, SpeakingStates.failed, lang, t("check.failed", lang),
                               edit=card is not None)
            return
        await state.clear()
    except Exception:  # noqa: BLE001 - the FSM is away too: at least the student hears it
        logger.warning("FSM of user %s not updated after a failed start", message.chat.id, exc_info=True)
    await guard.show(target, t("check.failed_lost", lang), edit=card is not None)


async def _edit_or_send(msg: Message, text: str, markup=None) -> None:
    """The card becomes `text`, or a new message when it is gone - never raising (guard.show, 2026-11-16)."""
    await guard.show(msg, text, markup)


async def retry(message: Message, state: FSMContext, lang: str) -> None:
    """"🔁 Try again" after a failed or interrupted check (the state already claimed `processing` by
    bot/handlers/check_retry.py): it goes on from the last step whose result is kept - the recording already
    heard and split, heard only, or the answers sent one by one."""
    try:
        data = await state.get_data()
    except Exception as e:  # noqa: BLE001 - Redis away: never left in `processing`
        await _failed_early(message, state, lang, None, e)
        return
    if data.get("pieces"):
        if data.get("rec_path") and data.get("split") is not None and data.get("questions"):
            await _checked(message, state, lang, lambda hold, card: _grade_recording(message, state, lang, card, hold))
        elif data.get("rec_path"):
            await _checked(message, state, lang, lambda hold, card: _split_recording(message, state, lang, card, hold))
        else:
            await _grade_pieces(message, state, lang)
    elif data.get("answers"):
        await _run_grading(message, state, lang)
    else:
        await state.clear()
        await message.answer(t("check.retry_gone", lang))


async def _repeated(message: Message, state: FSMContext, data: dict, audio_hash: str, lang: str):
    """(True if the very same recordings were checked before and their saved
    report went out again, the student's earlier sessions of this part)."""
    user_id = message.chat.id
    async with get_session() as session:
        sessions = await crud.get_speaking_sessions(session, user_id, data["part"])
    earlier = _find_resubmission(sessions, audio_hash)
    if earlier is not None and await _send_saved_report(message, state, data, earlier, lang):
        logger.info("Speaking resubmission by user %s: same recordings as submission %s", user_id, earlier.id)
        await crm_events.check_repeated("s", user_id, earlier.id)
        return True, sessions
    return False, sessions


async def _grade(
    message: Message, state: FSMContext, lang: str, hold: guard.Hold, processing_msg: Message, *,
    questions: list[str], parts: list[str], clips: list[tuple[bytes, str]], audio_hash: str, paths: list[str] = (),
    transcribed=None, notices: list[str] = (), recording: bytes | None = None, extra: dict | None = None,
    sessions=None,
) -> None:
    """Grades, saves (paid by `hold`) and sends one Speaking check - inside _checked, which handles a failure.
    `clips`: (audio, filename) per question; `paths`: where the student's own clips are saved;
    `transcribed`, `notices`, `recording` (the whole recording as mp3, kept as the session's audio) and
    `extra` (added to report_data) come from one recording split into answers; `processing_msg`: the live
    card's message; `sessions`: the student's earlier sessions of this part (read here when not given)."""
    data = await state.get_data()
    user_id = message.chat.id
    part = data["part"]
    # A test run (scripts/live_check.py) is always graded anew, costs nothing and is
    # kept apart: no progress, word bank or admins' card from it.
    test_run = bool(data.get("test_run"))
    started = time.monotonic()
    card = live.begin(processing_msg, lang, "speaking")  # the card _checked started
    async with get_session() as session:
        earlier_sessions, previous = await crud.get_speaking_history(session, user_id, part)
        if sessions is None:
            sessions = [] if test_run else await crud.get_speaking_sessions(session, user_id, part)
    number = earlier_sessions + 1
    with usage.track(f"speaking {part} user={user_id}") as calls:
        check = await run_check(
            part,
            [{"part": p, "text": q} for p, q in zip(parts, questions)],
            clips,
            seed=user_id + earlier_sessions,
            transcribed=transcribed,
            check_relevance=not data.get("mock_session_id"),  # answers to other questions: not marked (2026-11-18)
        )
    report = check.report
    short_words = short_sample_size(part, check.items)  # one short answer: the band is approximate
    report.notices = list(notices) + ([SHORT_SAMPLE_NOTICE.format(words=short_words)] if short_words else [])
    transcripts = [item.audio.text for item in check.items]
    # character by character over the earlier sessions - off the event loop (the Writing check's way)
    repeat = await asyncio.to_thread(_find_resubmission, sessions, audio_hash, transcripts)
    progress = build_progress(
        part, report.overall_band, check.metrics, None if repeat else previous, report.priorities,
        _session_number(repeat) if repeat else None,
    )
    listen = tts.enabled() and bool(check.answers)
    for a in check.answers:
        a["voice"] = listen  # spoken on demand: a "🔊" button under the report
    # WeasyPrint is CPU-bound for a few seconds - off the event loop.
    pdf_bytes = await asyncio.to_thread(
        build_speaking_report_pdf, report, check.answers, progress, message.chat.full_name,
        listen,
    )
    if recording is not None:
        joined = recording
    else:
        mp3s = [await ensure_mp3(clip, name) for clip, name in clips]
        joined = mp3s[0] if len(mp3s) == 1 else await concat_mp3(mp3s)

    pdf_path = save_report(user_id, pdf_bytes, ".pdf")
    audio_path = paths[0] if recording is None and len(paths) == 1 else save_upload(user_id, joined, ".mp3")
    question_text, transcript_text = _combine(questions, transcripts)
    vocabulary = [
        VocabularyItem(word_or_phrase=v.term, meaning=v.meaning, example_sentence=v.example)
        for v in report.vocabulary
    ]
    coins = 0 if test_run else hold.coins
    report_data = {
        "number": number,
        "metrics": check.metrics.as_json(),
        "audio_hash": audio_hash,
        "transcripts": transcripts,
        "questions": questions,
        "question_parts": parts,
        "pronunciation_measured": not report.pron_estimated,
        "pronunciation_scores": pronunciation.scores_json(check.pron),  # Azure's, for calibration
        "resubmission_of": repeat.id if repeat else None,
        # this check's OpenAI cost (estimated from tokens), reading the question
        # photo/file included ("input: ..."; the voices, made on demand, are
        # added later), how long the student waited, and how it was paid
        "cost": usage.merge(usage.merge(usage.summary(calls), data.get("split_cost")), data.get("input_cost"),
                            prefix="input: "),
        "seconds": round(time.monotonic() - started),
        "paid_with": {"mode": "test-run"} if test_run else await payment_of(user_id, coins, hold.sponsor_id),
        "check_token": hold.id,
        # what each sample is: its source, the band it was aimed at (provisional),
        # the priorities it demonstrates - and its text, spoken when the student
        # taps its button (voice_file_id: Telegram's copy, reused after that)
        "model_answers": [
            {"label": a["label"], "source": a.get("source", "ai_generated"), "aimed_at": a["band"],
             "provisional": a.get("source") != "human_reviewed", "words": a["words"],
             "shows": [s["n"] for s in a.get("shows") or []],
             "text": " ".join(a["paragraphs"]), "voice_file_id": None}
            for a in check.answers
        ],
        **(extra or {}),
    }

    async with get_session() as session:
        # paid by the hold, in this same transaction (db/crud.py _charge)
        submission = await crud.save_speaking_submission(
            session,
            user_id=user_id,
            part=part,
            question_text=question_text,
            audio_file_path=audio_path,
            transcript_text=transcript_text,
            overall_band=report.overall_band,
            criteria_scores=report.criteria_scores(),
            mistakes=report.mistakes_json(),
            vocabulary=vocabulary,
            report_data=report_data,
            feedback_pdf_path=pdf_path,
            practice_question_id=data.get("practice_question_id"),
            coins=coins,
            assignment_part_id=data.get("assignment_part_id"),
            payer_id=hold.sponsor_id,
            is_test=test_run,
            hold_id=hold.id if hold.persisted else None,
        )
    hold.saved = True

    # Saved and paid: what follows only delivers it - a failure here never fails the check (the report stays
    # in "My works").
    try:
        async with get_session() as session:
            if data.get("practice_question_id") and not test_run:
                await crud.mark_practice_complete(
                    session,
                    user_id=user_id,
                    practice_question_id=data["practice_question_id"],
                    submission_id=submission.id,
                    submission_type="speaking",
                )
            new_words = 0 if test_run else await crud.add_vocabulary_entries(session, user_id, vocabulary,
                                                                             source="speaking")
    except Exception:
        logger.exception("Practice mark / word bank of speaking submission %s not saved", submission.id)
        new_words = 0

    found = len(report.mistakes)
    caption = (t("writing.done_caption", lang, band=report.overall_band, mistakes=found) if found
               else t("writing.done_caption_clean", lang, band=report.overall_band))
    if new_words:
        caption += "\n" + t("vocab.added_after_check", lang, count=new_words)
    if short_words:
        caption += "\n\n" + t("speaking.short_sample", lang, words=short_words)
    await live.end(card)
    await stickers.send(message.bot, user_id, stickers.for_result(report.overall_band, found))  # the Gotcha moment
    sent = await guard.deliver(lambda: message.answer_document(
        BufferedInputFile(pdf_bytes, filename=report_filename("speaking", part)),
        caption=with_ai_note(caption, lang),
        reply_markup=share_card_kb("speaking", submission.id, lang),
    ), f"speaking report {submission.id}")
    # the card goes only now the report is there; not delivered: the card says it is saved, with its button
    await guard.report_sent(processing_msg, sent, lang, "speaking", submission.id)
    if listen:
        await guard.deliver(lambda: message.answer(
            t("speaking.listen_prompt", lang),
            reply_markup=listen_kb(submission.id, [a["label"] for a in check.answers]),
        ), f"speaking voices of {submission.id}")
    if sent and not test_run and not data.get("mock_session_id"):
        await share.send_story(message.bot, user_id, "speaking", submission, lang)  # the story card (2026-11-16)

    if data.get("mock_session_id"):
        await record_mock_test_part(
            message,
            state,
            submission_id=submission.id,
            submission_type="speaking",
            band=report.overall_band,
        )
    elif await guard.owns(state, hold):  # not when they started something else meanwhile
        await state.clear()
        await nudges.what_next(message, lang, speaking_kind(part), data,
                               _after_result_kb(data, lang))  # with the coins left (2026-11-16)
    if not test_run:
        await crm_events.check_done("s", submission.id)


# --- One recording with every answer (the last prompt's D) --------------------------------------


@router.callback_query(SpeakingStates.choosing_mode, F.data == CB_MODE_ONE)
async def answer_in_one(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    await strip_buttons(callback.message)
    await _start_recording(callback.message, state, lang)


@router.callback_query(StateFilter(SpeakingStates.awaiting_question, SpeakingStates.choosing_mode),
                       F.data == CB_NO_QUESTIONS)
async def recording_with_questions(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    """A recording whose questions are in it (the examiner's voice)."""
    await callback.answer()
    await strip_buttons(callback.message)
    await state.update_data(questions=[], question_parts=[])
    await _start_recording(callback.message, state, lang)


def _question_list(data: dict, lang: str) -> str:
    lines, parts = [], _question_parts(data)
    for i, (q, p) in enumerate(zip(data["questions"], parts)):
        if data["part"] == "full" and (i == 0 or p != parts[i - 1]):
            lines.append(t("speaking.part_start", lang, part=PART_NAMES[p]))
        lines.append(f"<b>Q{i + 1}.</b> {html.escape(q, quote=False)}")
    return "\n".join(lines)


async def _start_recording(message: Message, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    await state.update_data(pieces=[], rec_path=None, split=None, rec_msg_id=None, split_cost=None)
    await state.set_state(SpeakingStates.awaiting_recording)
    text = (t("speaking.one_intro", lang, questions=_question_list(data, lang)) if data.get("questions")
            else t("speaking.one_intro_noq", lang))
    note = "\n\n" + t("speaking.honest_note", lang)
    if len(text) + len(note) <= 4000:  # a Telegram message holds 4096 characters
        text += note
    await message.answer(text, reply_markup=back_kb(lang, _back_target(data)))


def _total(pieces: list[dict]) -> float:
    return sum(p["seconds"] for p in pieces)


@router.message(SpeakingStates.awaiting_recording, F.voice | F.video_note | F.audio | F.video | F.document)
async def receive_recording(message: Message, state: FSMContext, lang: str) -> None:
    try:
        content, filename, saved_path = await extract_audio_from_message(
            message, message.bot, message.from_user.id, lang
        )
    except UnsupportedInputError as e:
        await message.answer(str(e))
        return
    except TelegramBadRequest as e:
        logger.warning("Recording download failed for user %s: %s", message.from_user.id, e)
        await message.answer(t("speaking.one_too_big" if "too big" in str(e).lower() else "writing.could_not_read",
                               lang))
        return
    except ReceiveFailed:  # logged there; the pieces so far and the state are kept: this one is sent again
        await message.answer(t("input.voice_not_received", lang))
        return
    except Exception:  # noqa: BLE001
        logger.exception("Recording piece of user %s not received", message.from_user.id)
        await message.answer(t("input.voice_not_received", lang))
        return
    try:
        seconds = wav_seconds(await to_wav16k(content, filename))
    except (RuntimeError, EOFError, wave.Error):  # ffmpeg can't read it, or no audio in it
        logger.warning("Recording piece unreadable for user %s (%s)", message.from_user.id, filename)
        await message.answer(t("writing.could_not_read", lang))
        return
    except Exception:  # noqa: BLE001 - our side (a temporary file): the piece is asked again
        logger.exception("Recording piece of user %s not measured", message.from_user.id)
        await message.answer(t("input.voice_not_received", lang))
        return

    async with _user_locks[message.from_user.id]:
        if await state.get_state() != SpeakingStates.awaiting_recording.state:
            return
        data = await state.get_data()
        pieces = data.get("pieces") or []
        total = _total(pieces) + seconds
        most = one.limits()["max_minutes"].get(data["part"], 20)
        if total > most * 60:
            await message.answer(t("speaking.one_too_long", lang, part=_part_name(data["part"]), max=most,
                                   total=one.clock(total)))
            return
        pieces = [*pieces, {"path": saved_path, "filename": filename, "seconds": round(seconds, 1)}]
        if data.get("rec_msg_id"):  # only the newest acknowledgement keeps its buttons
            try:
                await message.bot.edit_message_reply_markup(
                    chat_id=message.chat.id, message_id=data["rec_msg_id"], reply_markup=None)
            except TelegramBadRequest:
                pass
        if data["part"] == "part2":
            # one cue card, one talk: graded as soon as it comes, no "send another piece or start"
            # (the user, 2026-11-14)
            await state.update_data(pieces=pieces, rec_msg_id=None)
            go = await _end_recording(message, state, lang, anyway=False)
        else:
            sent = await message.answer(
                t("speaking.one_piece_ok", lang, n=len(pieces), length=one.clock(seconds), total=one.clock(total)),
                reply_markup=recording_kb(lang, _back_target(data)),
            )
            await state.update_data(pieces=pieces, rec_msg_id=sent.message_id)
            go = False
    if go:
        await _grade_pieces(message, state, lang)


def _part_name(part: str) -> str:
    return "Full test" if part == "full" else PART_NAMES[part]


@router.message(SpeakingStates.awaiting_recording, ~F.text.in_(MENU_BUTTON_TEXTS))
async def reject_non_recording(message: Message, lang: str) -> None:
    events.track(message.chat.id, events.FRICTION, why="audio_only")
    await message.answer(t("speaking.audio_only", lang))


@router.callback_query(SpeakingStates.awaiting_recording, F.data.in_({CB_REC_FINISH, CB_REC_ANYWAY}))
async def finish_recording(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    async with _user_locks[callback.from_user.id]:
        if await state.get_state() != SpeakingStates.awaiting_recording.state:
            return
        if not (await state.get_data()).get("pieces"):
            return
        await strip_buttons(callback.message)
        go = await _end_recording(callback.message, state, lang, anyway=callback.data == CB_REC_ANYWAY)
    if go:
        await _grade_pieces(callback.message, state, lang)


async def _end_recording(message: Message, state: FSMContext, lang: str, anyway: bool) -> bool:
    """The recording is complete (under the user's lock): too short for its questions - say so, with "grade
    it anyway", and wait (False); else on to grading (True)."""
    data = await state.get_data()
    pieces = data.get("pieces") or []
    least = one.limits()["min_seconds_per_question"]
    need = sum(least.get(p, 0) for p in _question_parts(data)) if data.get("questions") else 0
    if not anyway and _total(pieces) < need:
        events.track(message.chat.id, events.FRICTION, why="recording_short")
        sent = await message.answer(
            t("speaking.one_too_short", lang, n=len(data["questions"]), total=one.clock(_total(pieces))),
            reply_markup=recording_kb(lang, _back_target(data), anyway=True),
        )
        await state.update_data(rec_msg_id=sent.message_id)
        return False
    await state.set_state(SpeakingStates.processing)
    return True


async def _grade_pieces(message: Message, state: FSMContext, lang: str) -> None:
    try:
        data = await state.get_data()
        # the very same pieces again: their saved report, before anything is paid for (a test run: always anew)
        repeated, _ = (False, None) if data.get("test_run") else \
            await _repeated(message, state, data, _fingerprint(_piece_bytes(data)), lang)
    except Exception as e:  # noqa: BLE001 - the database or Redis away: "try again", never a stuck flow
        await _failed_early(message, state, lang, None, e)
        return
    if not repeated:
        await _checked(message, state, lang, lambda hold, card: _read_recording(message, state, lang, card, hold))


def _piece_bytes(data: dict) -> list[bytes]:
    return [read_file(p["path"]) for p in data["pieces"]]


async def _joined(data: dict) -> bytes:
    return one.join_wavs([await to_wav16k(read_file(p["path"]), p["filename"]) for p in data["pieces"]])


async def _back_to_recording(message: Message, state: FSMContext, data: dict, key: str, lang: str) -> None:
    """Nothing to grade in this recording: say why (no coins were taken) and wait for another."""
    await state.update_data(pieces=[], rec_path=None, split=None, rec_msg_id=None)
    await state.set_state(SpeakingStates.awaiting_recording)
    await message.answer(t(key, lang), reply_markup=back_kb(lang, _back_target(data)))


async def _read_recording(message: Message, state: FSMContext, lang: str, waiting: Message,
                          hold: guard.Hold) -> None:
    """One "listening and analysing" card from the recording to the report - no "splitting the answers" step
    of its own (the user, 2026-11-14). Inside _checked: a failure is handled there."""
    data = await state.get_data()
    user_id = message.chat.id
    with usage.track(f"speaking recording user={user_id}") as calls:
        rec = await one.transcribe_recording(await _joined(data))
    cost = usage.summary(calls)
    if not rec.has_speech or not rec.english:
        logger.info("Recording of user %s not graded (%s, language %s); spent %s", user_id,
                    "no speech" if not rec.has_speech else "not English", rec.language, cost)
        await _drop(waiting)
        events.track(user_id, events.FRICTION, why="no_speech" if not rec.has_speech else "not_english")
        await _back_to_recording(message, state, data,
                                 "speaking.one_no_speech" if not rec.has_speech else "speaking.one_not_english", lang)
        return
    rec_path = save_upload(user_id, json.dumps(rec.as_json()).encode("utf-8"), ".json")
    await state.update_data(rec_path=rec_path, split_cost=cost)
    await _split_recording(message, state, lang, waiting, hold)


async def _drop(msg: Message | None) -> None:
    if msg is not None:
        await live.end(live.find(msg.chat.id, msg.message_id))
        try:
            await msg.delete()
        except TelegramBadRequest:
            pass


def _spans(split: list) -> list[list[tuple[float, float]]]:
    return [[(float(s), float(e)) for s, e in q] for q in split]


def _recording(data: dict) -> one.Recording:
    return one.Recording.from_json(json.loads(read_file(data["rec_path"])))


async def _split_recording(message: Message, state: FSMContext, lang: str, waiting: Message,
                           hold: guard.Hold) -> None:
    """The recording's units matched to the questions - the student's, or the
    examiner's heard in it - and straight on to grading: the split is no longer
    shown for the student to check (the user, 2026-11-14: "the bot splits them
    right, no need to ask"); its doubts only go to the log. `waiting`: the
    "listening and analysing" card, kept until the report. Inside _checked."""
    data = await state.get_data()
    rec = _recording(data)
    found = one.units(rec)
    questions = data.get("questions") or []
    parts = _question_parts(data) if questions else []
    with usage.track(f"speaking split user={message.chat.id}") as calls:
        result = await one.align(found, questions, parts, data["part"])
    cost = usage.merge(data.get("split_cost"), usage.summary(calls))
    await state.update_data(split_cost=cost)
    if result is None:
        # our model call failed, not the student's recording (until 2026-11-15 they were told "no answer was
        # found in it"): a failed check, "try again" goes on from here - the recording is already heard
        raise RuntimeError("splitting the recording into answers failed")
    if not questions:
        asked = result.asked
        if not asked:
            await _drop(waiting)
            if data["part"] == "full":
                await state.clear()
                await message.answer(t("speaking.one_no_questions_full", lang),
                                     reply_markup=_after_result_kb(data, lang))
                return
            await state.set_state(SpeakingStates.awaiting_question)
            await message.answer(t("speaking.one_need_questions", lang), reply_markup=back_kb(lang, _back_target(data)))
            return
        questions = [a.text.strip() for a in asked]
        parts = [a.part if data["part"] == "full" else data["part"] for a in asked]
    spans = one.spans_of(found, result.labels, len(questions))
    doubts = one.problems(spans, result, rec, parts)
    await state.update_data(questions=questions, question_parts=parts, split=spans,
                            asked_from_recording=not data.get("questions"))
    if doubts:
        logger.info("Split of user %s's recording uncertain, graded as split: %s", message.chat.id, "; ".join(doubts))
    await _grade_recording(message, state, lang, waiting, hold)


async def _show_split(message: Message, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    split = one.format_split(_spans(data["split"]), data["questions"], t("speaking.one_missing", lang))
    await state.set_state(SpeakingStates.confirming_split)
    await message.answer(t("speaking.one_split_check", lang, split=html.escape(split, quote=False)),
                         reply_markup=split_kb(lang, _back_target(data)))


@router.callback_query(SpeakingStates.confirming_split, F.data.in_({CB_SPLIT_OK, CB_SPLIT_FIX}))
async def confirm_split(callback: CallbackQuery, state: FSMContext, lang: str) -> None:
    await callback.answer()
    async with _user_locks[callback.from_user.id]:
        if await state.get_state() != SpeakingStates.confirming_split.state:
            return
        await strip_buttons(callback.message)
        data = await state.get_data()
        if callback.data == CB_SPLIT_FIX:
            await state.set_state(SpeakingStates.awaiting_split_fix)
            await callback.message.answer(t("speaking.one_split_fix", lang),
                                          reply_markup=back_kb(lang, _back_target(data)))
            return
        await state.set_state(SpeakingStates.processing)
    await _checked(callback.message, state, lang,
                   lambda hold, card: _grade_recording(callback.message, state, lang, card, hold))


@router.message(SpeakingStates.awaiting_split_fix, F.text, ~F.text.in_(MENU_BUTTON_TEXTS))
async def receive_split_fix(message: Message, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    rec = _recording(data)
    split = one.parse_split(message.text, len(data["questions"]), rec.duration, _spans(data["split"]))
    if split is None:
        await message.answer(t("speaking.one_split_bad", lang))
        return
    await state.update_data(split=split)
    await _show_split(message, state, lang)


async def _grade_recording(message: Message, state: FSMContext, lang: str, waiting: Message,
                           hold: guard.Hold) -> None:
    """Each answered question's audio cut from the recording, its transcript
    from the recording's readings - then the same grading as answers sent one
    by one. A question with no answer is left out and named in the report.
    `waiting`: the "listening and analysing" card. Inside _checked."""
    data = await state.get_data()
    split = _spans(data["split"])
    answered = [i for i, s in enumerate(split) if s]
    if not answered:
        await _drop(waiting)
        await _back_to_recording(message, state, data, "speaking.one_no_answers", lang)
        return
    rec = _recording(data)
    joined = await _joined(data)
    parts = _question_parts(data)
    missing = [q for q, s in zip(data["questions"], split) if not s]
    try:
        recording = await one.to_mp3(joined)
    except Exception:
        logger.exception("Encoding the recording failed - keeping its first piece")
        recording = await ensure_mp3(read_file(data["pieces"][0]["path"]), data["pieces"][0]["filename"])
    await _grade(
        message, state, lang, hold, waiting,
        questions=[data["questions"][i] for i in answered],
        parts=[parts[i] for i in answered],
        clips=[(one.cut(joined, split[i]), f"q{i + 1}.wav") for i in answered],
        audio_hash=_fingerprint(_piece_bytes(data)),
        transcribed=[one.answer_audio(rec, split[i]) for i in answered],
        notices=[one.NOTICE_ONE_RECORDING] + [one.NOTICE_NO_ANSWER.format(question=q) for q in missing],
        recording=recording,
        extra={"one_recording": {
            "pieces": len(data["pieces"]), "seconds": round(rec.duration, 1),
            "split": [[[round(s, 1), round(e, 1)] for s, e in q] for q in split],
            "missing": missing, "questions_from_recording": bool(data.get("asked_from_recording")),
        }},
    )


_listen_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


@router.callback_query(F.data.startswith(CB_LISTEN_PREFIX))
async def listen_model_answer(callback: CallbackQuery, lang: str) -> None:
    """A model answer spoken (OpenAI TTS) the first time it is asked for, then
    Telegram's saved copy - so a voice is paid for at most once, and only
    when a student actually wants to hear it."""
    await callback.answer()
    try:
        submission_id, index = (int(x) for x in callback.data.removeprefix(CB_LISTEN_PREFIX).split(":"))
    except ValueError:
        return
    user_id = callback.from_user.id
    async with _listen_locks[user_id]:  # a double tap waits and reuses the first voice
        async with get_session() as session:
            submission = await crud.get_speaking_submission(session, submission_id, user_id)
        answers = ((submission.report_data or {}).get("model_answers") or []) if submission else []
        if not (0 <= index < len(answers)) or not answers[index].get("text"):
            await callback.message.answer(t("speaking.listen_gone", lang))
            return
        a = answers[index]
        caption = t("speaking.model_voice_caption", lang, label=a["label"], band=f"{a['aimed_at']:.1f}")
        if a.get("voice_file_id"):
            try:
                await callback.message.answer_voice(a["voice_file_id"], caption=caption)
                return
            except TelegramBadRequest:
                pass  # Telegram no longer has it - speak it again
        try:
            with usage.track(f"tts user={user_id}") as calls:
                audio = await tts.speak(a["text"], a["words"])
            sent = await callback.message.answer_voice(
                BufferedInputFile(audio, filename=f"model_answer_{re.sub(r'[^A-Za-z0-9]+', '_', a['label'])}.ogg"),
                caption=caption,
            )
        except Exception:
            logger.exception("Model answer voice %s for submission %s failed", a["label"], submission_id)
            await callback.message.answer(t("speaking.listen_failed", lang))
            return
        async with get_session() as session:
            await crud.save_model_answer_voice(
                session, submission_id, index, sent.voice.file_id if sent.voice else None, usage.summary(calls)
            )
        await crm_events.cost_updated("s", submission_id)


def _after_result_kb(data: dict, lang: str):
    if data.get("assignment_part_id"):
        return assignment_after_kb(data.get("next_part_id"), lang)
    if data.get("practice_question_id"):
        return after_result_kb(data["practice_question_id"], lang)
    if data.get("part") == "full":
        return check_again_kb(CB_FULL_TEST, lang)
    return check_again_kb(PART_TO_CALLBACK[data["part"]], lang)
