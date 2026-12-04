"""What the admins' group (bot/utils/crm.py) is told. Each event is called
where the thing happens, after the student has been answered, and never
raises: a failure is only logged - and the group's own log lines are never
forwarded to the group, so that can't loop.

Cards are built from the database, so the same card serves a live event, a
later edit (a payment decided, a voice made) and the one-time backfill of
everything before the group was set up.
"""
from __future__ import annotations

import functools
import html
import json
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from bot.config import settings
from bot.keyboards.payment_kb import REJECT_REASONS
from bot.utils import crm
from bot.utils.coins import speaking_kind, writing_kind
from db import crud
from db.database import get_session
from db.models import (
    FULL_TEST_CHECKS,
    SPEAKING_LABELS,
    CoinGift,
    PaymentKind,
    PaymentRequest,
    PaymentStatus,
    SpeakingSubmission,
    User,
    UserEvent,
    UserRole,
    WritingSubmission,
)
from services.ai.essay_marking import count_words

logger = logging.getLogger(__name__)

WEB_REVIEWER_ID = -1  # webapp/main.py's reviewer id for decisions made in the web panel
WEEKDAYS = ["dushanba", "seshanba", "chorshanba", "payshanba", "juma", "shanba", "yakshanba"]
SOURCES = {"text": "matn", "photo": "rasm", "pdf": "PDF", "docx": "Word", "audio": "ovoz"}
PAID_NAMES = {
    "free": "bepul", "coins": "coin", "credit": "kredit (eski)", "subscription": "obuna", "sponsor": "homiy",
    "test": "test", "unknown": "noma'lum",
}
# Before coins (2026-10-17): every user had 2 free checks, and a paid check
# was 1 credit = 5000 so'm - for reading old checks' "paid_with".
LEGACY_FREE_CHECKS = 2
LEGACY_CREDIT_PRICE = 5000
# OpenAI call purposes (services/ai/*) in plain words
PURPOSES = {
    "feedback": "hisobot matni",
    "score": "ball qo'yish",
    "self_check": "ballni qayta tekshirish",
    "missed_errors": "o'tkazib yuborilgan xatolar",
    "cc_examiner": "Coherence tekshiruvi",
    "verify": "xatolarni tasdiqlash",
    "model_answer": "namuna javob",
    "answer_check": "namuna javobni tekshirish",
    "audio_listen": "ovozni tinglash (talaffuz)",
    "transcribe": "nutqni matnga o'girish",
    "transcribe_check": "nutqni qayta o'qish",
    "fillers": "to'ldiruvchi so'zlar",
    "tts": "namuna javob ovozi",
    "ocr": "rasmdan matn o'qish",
    "embedding": "o'xshash namuna qidirish",
    "label": "namuna turini aniqlash",
    "style_profile": "muallif uslubi",
    "practise_words": "mashq so'zlari",
}
# usage.take_spent() categories in the daily report
CATEGORIES = {
    "writing": "Writing tekshiruvlari",
    "speaking": "Speaking tekshiruvlari",
    "tts": "Namuna javob ovozlari",
    "input": "Savolni o'qish (rasm, fayl, ovoz)",
    "practice": "Practice import (kanallardan savollar)",
    "vocab_translate": "Lug'at: tarjima",
    "vocab_describe": "Lug'at: izoh",
    # entered once on 2026-11-14 for the days before: test and calibration runs outside the bot, and the first
    # weeks' checks that kept no cost (an estimate)
    "tests": "Testlar va kalibrlash (bot tashqarisida)",
    "early": "Dastlabki davr tekshiruvlari (taxminiy)",
}


def _safe(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if not crm.ready():
            return None
        try:
            return await fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            logger.warning("Admins' group: %s failed", fn.__name__, exc_info=True)
            return None

    return wrapper


def _esc(text) -> str:
    return html.escape(str(text) if text is not None else "?", quote=False)


def _who(user_id: int, full_name: str | None, username: str | None = None) -> str:
    parts = [f'<a href="tg://user?id={user_id}">{_esc(full_name or "?")}</a>']
    if username:
        parts.append(f"@{_esc(username)}")
    parts.append(f"<code>{user_id}</code>")
    return " · ".join(parts)


def _user(user: User | None, user_id: int | None = None) -> str:
    if user is None:
        return f"<code>{user_id}</code> (bazada yo'q)"
    return _who(user.id, user.full_name, user.username)


def _when(dt: datetime | None) -> str:
    return crm.local(dt).strftime("%d.%m.%Y %H:%M") if dt else "?"


def _now() -> str:
    return _when(datetime.now(timezone.utc))


def _som(amount: float) -> str:
    return f"{round(amount):,}".replace(",", " ")


def _usd(value: float) -> str:
    return f"${value:.4f}" if value < 10 else f"${value:.2f}"


def _num(n) -> str:
    return f"{int(n):,}".replace(",", " ")


def _duration(seconds: float) -> str:
    minutes, sec = divmod(int(round(seconds)), 60)
    return f"{minutes} daq {sec:02d} s" if minutes else f"{sec} s"


def _band(value) -> str:
    return f"{value:.1f}" if isinstance(value, (int, float)) else "?"


def _subscribed(user: User | None) -> bool:
    return bool(user and user.subscription_expires_at and user.subscription_expires_at > datetime.now(timezone.utc))


# --- 🆕 Ro'yxatdan o'tganlar ---------------------------------------------------------------------


@_safe
async def user_registered(tg, referrer_id: int | None, start_arg: str | None, join=None, center_join=None) -> None:
    """A first /start (bot/handlers/start.py): `join` is its group invite's
    GroupJoin, `center_join` its center invite's (status, center)."""
    async with get_session() as session:
        total = await crud.count_users(session)
        referrer = await crud.get_user(session, referrer_id) if referrer_id else None
    lines = [f"🆕 <b>Yangi foydalanuvchi #{total}</b>", f"👤 {_who(tg.id, tg.full_name, tg.username)}"]
    lines.append(f"🌐 Telegram tili: {_esc(tg.language_code or '?')}" + (" · ⭐ Premium" if tg.is_premium else ""))
    if referrer is not None:
        lines.append(f"🔗 Referal orqali: {_user(referrer)}")
    if join is not None:
        lines.append(
            f"🏫 Guruh havolasi: «{_esc(join.group_name)}» · o'qituvchi {_esc(join.teacher_name)}"
            if join.group_name else "🏫 Eskirgan guruh havolasi"
        )
    if center_join is not None:
        lines.append(f"🏢 Markaz havolasi: «{_esc(center_join[1].name if center_join[1] else '?')}»")
    if len(lines) == 3:
        lines.append(
            f"🔗 Havola: <code>start={_esc(start_arg)}</code>" if start_arg and not start_arg.startswith("ref_")
            else "📍 To'g'ridan-to'g'ri (havolasiz)"
        )
    lines.append(f"🕒 {_now()}")
    await crm.post("users", "\n".join(lines), key=f"user:{tg.id}")


def _user_history_card(user: User, n: int, activity: dict, referrer: User | None) -> str:
    a = activity.get(user.id, {})
    lines = [f"👤 <b>#{n}</b> {_user(user)}", f"🕒 Ro'yxatdan o'tgan: {_when(user.created_at)} · til: {user.language}"]
    if referrer is not None:
        lines.append(f"🔗 Referal orqali: {_user(referrer)}")
    if user.role != UserRole.student:
        role = "admin" if user.role == UserRole.admin else "o'qituvchi"
        lines.append(f"🎓 Rol: {role}")
    lines.append(
        f"📊 Writing {a.get('writing', 0)} · Speaking {a.get('speaking', 0)} · to'lagan {_som(a.get('paid', 0))} so'm"
        f" · balans {user.coin_balance} coin"
    )
    if _subscribed(user):
        lines.append(f"♾ Obuna: {_when(user.subscription_expires_at)} gacha")
    return "\n".join(lines)


# --- 💳 To'lovlar --------------------------------------------------------------------------------

_PAY_STATUS = {
    PaymentStatus.pending: "⏳ Ko'rib chiqilmoqda",
    PaymentStatus.approved: "✅ Tasdiqlandi",
    PaymentStatus.rejected: "⛔ Rad etildi",
}


async def _payment_card(session, request: PaymentRequest, panel_admin: str | None = None) -> str:
    """`panel_admin`: the panel login that decided it (2026-11-16: the card said only "web panel")."""
    user = await crud.get_user(session, request.user_id)
    if request.kind == PaymentKind.subscription:
        item = f"{request.subscription_months} oylik cheksiz obuna"
    elif request.kind == PaymentKind.gift:
        item = f"🎁 {request.coins} coin — sovg'a"
    else:
        item = f"{request.coins} coin"
    lines = [
        f"💳 <b>To'lov #{request.id}</b> · {_PAY_STATUS[request.status]}",
        f"👤 {_user(user, request.user_id)}",
        f"📦 {item} — <b>{_som(request.amount)} so'm</b>",
        f"🕒 So'rov: {_when(request.created_at)}",
    ]
    if request.receipt_file_id is None:
        lines.append("🧾 Chek yuborilmagan")
    twins = await crud.same_receipt(session, request)
    if twins:  # the same receipt picture sent for another payment (2026-11-15)
        lines.append("⚠️ <b>Bu chek rasmi avval ishlatilgan:</b> " + ", ".join(
            f"#{p.id} ({'tasdiqlangan' if p.status == PaymentStatus.approved else 'kutmoqda'})" for p in twins))
    if request.status != PaymentStatus.pending:
        if request.reviewed_by == WEB_REVIEWER_ID:
            by = f"{_esc(panel_admin)} (web panel)" if panel_admin else "web panel"
        else:
            reviewer = await crud.get_user(session, request.reviewed_by) if request.reviewed_by else None
            by = _esc(reviewer.full_name) if reviewer else _esc(request.reviewed_by)
        verb = "✅ Tasdiqladi" if request.status == PaymentStatus.approved else "⛔ Rad etdi"
        lines.append(f"{verb}: {by} · {_when(request.reviewed_at)}")
        if request.status == PaymentStatus.rejected and request.reject_reason:
            label = _esc(REJECT_REASONS.get(request.reject_reason, request.reject_reason))
            lines.append(f"💬 {label}" if request.reject_reason == "none" else f"💬 Sabab: {label}")
    if user is not None:
        balance = f"💼 Balans: {user.coin_balance} coin"
        if _subscribed(user):
            balance += f" · ♾ obuna {_when(user.subscription_expires_at)} gacha"
        lines.append(balance)
    return "\n".join(lines)


async def payment_receipt(request_id: int, file_message: tuple[int, int] | None = None) -> None:
    """A receipt was sent (bot/handlers/payments.py); the admins still
    decide in their private chats. `file_message`: (chat id, message id) of
    a receipt sent as a file - an image file or a PDF (2026-11-16) - which
    can't go as a photo: that message is copied into the topic (a copy
    takes any kind of message) and the card follows it as a text message of
    its own, the one payment_decided edits. When it came is kept first, with
    or without the group: the admins' reminders count from it (2026-11-16)."""
    from bot.utils import admin_reminders

    await admin_reminders.receipt_sent(request_id)
    await _payment_receipt_card(request_id, file_message)


@_safe
async def _payment_receipt_card(request_id: int, file_message: tuple[int, int] | None) -> None:
    async with get_session() as session:
        request = await session.get(PaymentRequest, request_id)
        text = await _payment_card(session, request)
    if file_message is not None:
        await crm.post("payments", "", copy_from=file_message)
        await crm.post("payments", text, key=f"pay:{request_id}")
        return
    await crm.post("payments", text, photo=request.receipt_file_id, key=f"pay:{request_id}")


@_safe
async def payment_decided(request_id: int, by: str | None = None) -> None:
    """Approved or rejected - in the bot or the web panel (`by`: the panel
    login that did it): the card changes."""
    async with get_session() as session:
        request = await session.get(PaymentRequest, request_id)
        text = await _payment_card(session, request, panel_admin=by)
    await crm.edit(f"pay:{request_id}", "payments", text)


@_safe
async def gift_claimed(gift_id: int) -> None:
    """Someone opened a gift link (bot/utils/gifts.py) and got its coins."""
    async with get_session() as session:
        gift = await session.get(CoinGift, gift_id)
        buyer = await crud.get_user(session, gift.buyer_id)
        claimer = await crud.get_user(session, gift.claimed_by)
    payment = f" · to'lov #{gift.payment_request_id}" if gift.payment_request_id else ""
    text = (
        f"🎁 <b>Sovg'a olindi</b> · {gift.coins} coin{payment}\n"
        f"🛍 Sotib olgan: {_user(buyer, gift.buyer_id)}\n"
        f"👤 Oldi: {_user(claimer, gift.claimed_by)} · balans {claimer.coin_balance if claimer else '?'} coin\n"
        f"🕒 {_when(gift.claimed_at)}"
    )
    await crm.post("payments", text)


@_safe
async def coins_adjusted(user_id: int, delta: int, balance: int, note: str | None) -> None:
    """An admin added or took away coins in the web panel (/users/<id>/coins)."""
    async with get_session() as session:
        user = await crud.get_user(session, user_id)
    sign = "+" if delta > 0 else "−"
    lines = [
        f"🟡 <b>Coin qo'lda o'zgartirildi</b> · {sign}{abs(delta)} coin (web panel)",
        f"👤 {_user(user, user_id)} · balans {balance} coin",
    ]
    if note:
        lines.append(f"💬 {_esc(note)}")
    lines.append(f"🕒 {_now()}")
    await crm.post("payments", "\n".join(lines))


# --- ✍️ Writing / 🎙 Speaking / 💰 Xarajatlar ------------------------------------------------------


async def _old_payment(session, sub) -> dict:
    """How an old check (saved before "paid_with" was) was most likely paid."""
    credits = FULL_TEST_CHECKS if getattr(sub, "part", None) == "full" else 1
    if sub.paid_by_id:
        return {"mode": "sponsor", "credits": credits, "payer_id": sub.paid_by_id}
    if await crud.checks_before(session, sub.user_id, sub.created_at) < LEGACY_FREE_CHECKS:
        return {"mode": "free", "credits": 0}
    return {"mode": "unknown"}


def _paid_line(paid: dict, user: User | None, payer: User | None) -> tuple[str, int | None]:
    """(the line, so'm this check brought in - None when unknown). Revenue
    is estimated at the nominal coin price (settings.coin_price; packs sell
    coins up to 28% cheaper); checks from before coins carry "credits"."""
    mode = paid.get("mode")
    if "coins" in paid:
        n, unit, price = paid.get("coins") or 0, "coin", settings.coin_price
    else:
        n, unit, price = paid.get("credits") or 0, "kredit", LEGACY_CREDIT_PRICE
    if mode == "coins":
        left = user.coin_balance if user is not None else "?"
        return f"🟡 Coin bilan: {n} coin · balansda {left} coin", n * price
    if mode == "credit":
        left = user.coin_balance if user is not None else "?"
        return f"💳 Kredit bilan (eski): {n} ta · hozir balansda {left} coin", n * price
    if mode == "sponsor":
        left = payer.coin_balance if payer is not None else "?"
        return f"🏫 Homiy to'ladi: {_user(payer, paid.get('payer_id'))} · {n} {unit} (qoldi {left} coin)", n * price
    if mode == "subscription":
        return "♾ Obuna (cheksiz)", 0
    if mode == "free":
        return "🎁 Bepul tekshiruv", 0
    if mode == "test":
        return "🧪 Test oynasi (bepul)", 0
    return "💳 Kredit yoki obuna (eski yozuv - aniq saqlanmagan)", None


def _purpose(purpose: str) -> str:
    prefix = ""
    if purpose.startswith("input: "):
        prefix, purpose = "savolni o'qish: ", purpose.removeprefix("input: ")
    return f"{prefix}{PURPOSES.get(purpose, purpose)} <code>{_esc(purpose)}</code>"


def _detail_line(purpose: str, d: dict) -> str:
    models = d.get("models") or []
    calls, flex = d.get("calls", 0), d.get("flex", 0)
    tier = ""
    if flex:
        tier = " · flex" if flex == calls else f" · flex {flex}/{calls}"
    elif any(m.startswith("gpt-5") and not m.startswith(("gpt-5-mini", "gpt-5-nano")) for m in models):
        tier = " · oddiy narx"
    tokens = []
    if d.get("in"):
        tokens.append(f"kirish {_num(d['in'])}" + (f" (keshdan {_num(d['cached'])})" if d.get("cached") else ""))
    if d.get("out"):
        tokens.append(
            f"chiqish {_num(d['out'])}" + (f" (shundan fikrlash {_num(d['reasoning'])})" if d.get("reasoning") else "")
        )
    if d.get("audio_s"):
        tokens.append(f"{d['audio_s']:.0f} s audio")
    line = f"• {_purpose(purpose)} — <b>{_usd(d.get('usd', 0.0))}</b> · {calls}× {_esc(', '.join(models))}{tier}"
    return line + ("\n    " + " · ".join(tokens) if tokens else "")


def _cost_card(head: str, cost: dict, seconds, paid_text: str, revenue: int | None, rate: float) -> str:
    total = cost.get("total_usd", 0.0)
    total_som = total * rate
    lines = [
        f"💰 {head}",
        f"Jami: <b>{_usd(total)}</b> ≈ <b>{_som(total_som)} so'm</b> · {cost.get('calls', 0)} ta so'rov"
        + (f" · ⏱ {_duration(seconds)}" if seconds else ""),
        "",
    ]
    details = cost.get("details")
    if details:
        lines.extend(_detail_line(purpose, d) for purpose, d in details.items())
    else:
        lines.extend(f"• {_purpose(p)} — <b>{_usd(v)}</b>" for p, v in (cost.get("by_purpose") or {}).items())
    lines.append("")
    if revenue is None:
        lines.append("💵 Tushum: noma'lum (eski yozuv)")
    elif revenue == 0:
        lines.append(f"💵 Tushum yo'q ({_esc(paid_text)}) → sof xarajat {_som(total_som)} so'm")
    else:
        lines.append(f"💵 Tushum {_som(revenue)} so'm → foyda ≈ <b>{_som(revenue - total_som)} so'm</b>")
    lines.append(f"<i>1 $ = {_som(rate)} so'm</i>")
    return "\n".join(lines)


async def _check_cards(kind: str, submission_id: int, rate: float | None = None, info: dict | None = None):
    """(card, cost card or None, PDF path, PDF file name) of a saved check; `info` (when given) gets what the
    cost guard needs (bot/utils/cost_guard.py): its check kind, label, id, student, cost and revenue."""
    model = WritingSubmission if kind == "w" else SpeakingSubmission
    async with get_session() as session:
        sub = await session.get(model, submission_id)
        if sub is None:
            return None
        user = await crud.get_user(session, sub.user_id)
        data = sub.report_data or {}
        paid = data.get("paid_with") or await _old_payment(session, sub)
        payer = await crud.get_user(session, paid["payer_id"]) if paid.get("payer_id") else None
        essay_number = await crud.writing_essay_number(session, sub.user_id, sub.id) if kind == "w" else None
        homework = None
        if sub.assignment_part_id:
            found = await crud.get_part(session, sub.assignment_part_id)
            if found is not None:
                group = await crud.get_group(session, found[1].group_id)
                homework = (found[1].title, group.name if group else "?")
    rate = rate or await crm.usd_rate()
    name = user.full_name if user else str(sub.user_id)

    if kind == "w":
        task1 = _value(sub.task_type) == "task1"
        label = "Writing Task 1" if task1 else "Writing Task 2"
        first = "TA" if task1 else "TR"
        scores = sub.criteria_scores or {}
        lines = [
            f"✍️ <b>{label}</b> · #{sub.id} · {essay_number}-insho",
            f"👤 {_user(user, sub.user_id)}",
            f"🏅 <b>Band {_band(sub.overall_band)}</b> · {first} {_band(scores.get('TA'))} · "
            f"CC {_band(scores.get('CC'))} · LR {_band(scores.get('LR'))} · GRA {_band(scores.get('GRA'))}",
            f"📝 {count_words(sub.answer_text)} so'z · savol: {SOURCES.get(_value(sub.prompt_source), '?')}, "
            f"javob: {SOURCES.get(_value(sub.answer_source), '?')}",
        ]
        sample = data.get("model_answer")
        if sample:
            lines.append(f"🧩 Namuna javob: Band {_band(sample.get('aimed_at'))} ga mo'ljallangan")
    else:
        label = SPEAKING_LABELS.get(_value(sub.part), "Speaking")
        scores = sub.criteria_scores or {}
        estimated = " (audiosiz, matndan)" if data.get("pronunciation_measured") is False else ""
        lines = [
            f"🎙 <b>{label}</b> · #{sub.id} · {data.get('number') or '?'}-sessiya",
            f"👤 {_user(user, sub.user_id)}",
            f"🏅 <b>Band {_band(sub.overall_band)}</b> · FC {_band(scores.get('FC'))} · LR {_band(scores.get('LR'))} · "
            f"GRA {_band(scores.get('GRA'))} · P {_band(scores.get('Pronunciation'))}{estimated}",
        ]
        metrics = data.get("metrics") or {}
        if metrics:
            lines.append(
                f"🗣 {len(data.get('questions') or []) or 1} ta javob · {_duration(metrics.get('speaking_seconds', 0))} nutq"
                f" · {metrics.get('words', 0)} so'z · {metrics.get('wpm', 0)} so'z/daq"
                f" · {metrics.get('fillers', 0)} ta to'ldiruvchi so'z"
            )
        answers = data.get("model_answers") or []
        if answers:
            voices = sum(1 for a in answers if a.get("voice_file_id"))
            lines.append(
                f"🧩 {len(answers)} ta namuna javob (Band {_band(answers[0].get('aimed_at'))})"
                + (f" · 🔊 {voices} tasi tinglandi" if voices else "")
            )

    paid_text, revenue = _paid_line(paid, user, payer)
    lines.append(paid_text)
    cost = data.get("cost")
    seconds = data.get("seconds")
    summary = []
    if seconds:
        summary.append(f"⏱ Kutish {_duration(seconds)}")
    if cost:
        summary.append(f"💰 {_usd(cost.get('total_usd', 0.0))} ≈ {_som(cost.get('total_usd', 0.0) * rate)} so'm")
    if summary:
        lines.append(" · ".join(summary))
    if data.get("resubmission_of"):
        lines.append(f"🔁 Avvalgi #{data['resubmission_of']} bilan deyarli bir xil")
    if sub.practice_question_id:
        lines.append("📚 Practice savoli")
    if homework is not None:
        lines.append(f"🏫 Vazifa: «{_esc(homework[0])}» · guruh «{_esc(homework[1])}»")
    lines.append(f"🕒 {_when(sub.created_at)}")

    cost_card = None
    if cost:
        head = f"<b>{label} · #{sub.id}</b> · {_esc(name)}"
        cost_card = _cost_card(head, cost, seconds, PAID_NAMES.get(paid.get("mode"), "?"), revenue, rate)
    if info is not None:
        info.update(kind=writing_kind(_value(sub.task_type)) if kind == "w" else speaking_kind(_value(sub.part)),
                    label=label, id=sub.id, user_id=sub.user_id, name=name, who=_user(user, sub.user_id),
                    cost=cost or {}, revenue=revenue)
    pdf = sub.feedback_pdf_path
    filename = f"{'writing' if kind == 'w' else 'speaking'}_{sub.id}_{sub.user_id}.pdf"
    return "\n".join(lines), cost_card, pdf, filename


def _value(x) -> str:
    return getattr(x, "value", x)


NOTES_KEY = "crm:check_notes:{}:{}"  # + w/s, submission id: what went worse than it should, kept for its edits


def _with_notes(card: str, notes: list[str]) -> str:
    """The check's card with what went worse than it should (bot/utils/check_incidents.py card_lines) - marked
    ⚠️ at its head, the notes at its end (2026-11-16: one card a check, also for a degraded one)."""
    return "\n".join([f"⚠️ {card}", *notes]) if notes else card


@_safe
async def check_done(kind: str, submission_id: int) -> None:
    """A new report was sent ("w" Writing, "s" Speaking): its card with the PDF - and what went worse than it
    should, when anything did - and its cost in 💰 Xarajatlar (cost_guard: 💸 over its limit or far over its
    kind's usual; folded into a digest while the group's queue is long)."""
    from bot.utils import check_incidents  # noqa: PLC0415

    info: dict = {}
    built = await _check_cards(kind, submission_id, info=info)
    if built is None:
        return
    card, cost_card, pdf, filename = built
    notes = await check_incidents.card_lines()  # the check running here: this one
    if notes:
        await crm.redis().set(NOTES_KEY.format(kind, submission_id), json.dumps(notes, ensure_ascii=False),
                              ex=crm.KEEP)
    await crm.post(
        "writing" if kind == "w" else "speaking", _with_notes(card, notes), document=pdf, filename=filename,
        key=f"check:{kind}:{submission_id}"
    )
    if cost_card:
        await _post_cost(kind, submission_id, info, cost_card)


async def _post_cost(kind: str, submission_id: int, info: dict, cost_card: str) -> None:
    from bot.utils import cost_guard  # noqa: PLC0415

    key = f"cost:{kind}:{submission_id}"
    verdict = await cost_guard.judge(info["kind"], float(info["cost"].get("total_usd") or 0.0))
    if verdict["flagged"]:
        await cost_guard.remember_flag(kind, submission_id, verdict)
        await crm.post("costs", _flagged_card(verdict, info, cost_card), key=key)
        if verdict["severe"]:
            await crm.post("errors", cost_guard.severe_card(verdict, info))
        return
    if await cost_guard.fold_cost(kind, submission_id, info):
        return  # the group's queue is long: its line goes in the next "💰 jamlanmasi"
    await crm.post("costs", cost_card, key=key)


def _flagged_card(verdict: dict, info: dict, cost_card: str) -> str:
    """A 💸 check's cost card: the alert's head over its plain cost card (by purpose, with each one's models)."""
    from bot.utils import cost_guard  # noqa: PLC0415

    return "\n".join(cost_guard.alert_lines(verdict, info)) + "\n\n" + cost_card


async def _notes(kind: str, submission_id: int) -> list[str]:
    raw = await crm.redis().get(NOTES_KEY.format(kind, submission_id))
    try:
        return json.loads(raw) if raw else []
    except ValueError:
        return []


@_safe
async def cost_updated(kind: str, submission_id: int) -> None:
    """A model answer was spoken on demand: the check's cards show its cost - a check it takes over its limit
    becomes 💸 now (a folded cost card stays folded otherwise)."""
    from bot.utils import cost_guard  # noqa: PLC0415

    info: dict = {}
    built = await _check_cards(kind, submission_id, info=info)
    if built is None:
        return
    card, cost_card, _, _ = built
    await crm.edit(f"check:{kind}:{submission_id}", "writing" if kind == "w" else "speaking",
                   _with_notes(card, await _notes(kind, submission_id)))
    if not cost_card:
        return
    before = await cost_guard.flag_of(kind, submission_id)
    verdict = await cost_guard.judge(info["kind"], float(info["cost"].get("total_usd") or 0.0), record=False)
    if before and before.get("anomaly"):  # judged against the checks before it, once
        verdict.update(anomaly=True, median=before.get("median"), samples=before.get("samples"), flagged=True)
    if verdict["flagged"]:
        await cost_guard.remember_flag(kind, submission_id, verdict)
        await crm.edit(f"cost:{kind}:{submission_id}", "costs", _flagged_card(verdict, info, cost_card))
        if verdict["severe"] and not (before and before.get("severe")):
            await crm.post("errors", cost_guard.severe_card(verdict, info))
    elif not await cost_guard.was_folded(kind, submission_id):
        await crm.edit(f"cost:{kind}:{submission_id}", "costs", cost_card)


@_safe
async def check_repeated(kind: str, user_id: int, earlier_id: int) -> None:
    """The same essay / recordings again: the saved report went out, no new check."""
    model = WritingSubmission if kind == "w" else SpeakingSubmission
    async with get_session() as session:
        user = await crud.get_user(session, user_id)
        earlier = await session.get(model, earlier_id)
    what = "insho" if kind == "w" else "yozuvlar"
    band = _band(earlier.overall_band) if earlier is not None else "?"
    text = (
        f"🔁 <b>Qayta yuborildi</b> · {_user(user, user_id)}\n"
        f"O'sha {what}: saqlangan hisobot (#{earlier_id}, Band {band}) qayta berildi - yangi tekshiruv "
        f"qilinmadi, pul ketmadi.\n🕒 {_now()}"
    )
    await crm.post("writing" if kind == "w" else "speaking", text)


# --- 👨‍🏫 O'qituvchi va guruhlar ---------------------------------------------------------------------


async def _teachers(text: str, key: str | None = None) -> None:
    await crm.post("teachers", f"{text}\n🕒 {_now()}", key=key)


@_safe
async def teacher_request(tg, evidence: str) -> None:
    await _teachers(
        f"🙋 <b>O'qituvchi bo'lish so'rovi</b> · ⏳ kutilmoqda\n👤 {_who(tg.id, tg.full_name, tg.username)}\n"
        f"{evidence}\nTasdiqlash tugmalari adminlarning shaxsiy chatida.",
        key=f"teacher:{tg.id}",
    )


@_safe
async def teacher_decided(user_id: int, approve: bool, already: bool, by_name: str, reason: str | None = None) -> None:
    async with get_session() as session:
        user = await crud.get_user(session, user_id)
    status = "ℹ️ allaqachon o'qituvchi edi" if already else ("✅ Tasdiqlandi" if approve else "⛔ Rad etildi")
    await crm.edit(
        f"teacher:{user_id}", "teachers",
        f"🙋 <b>O'qituvchi bo'lish so'rovi</b> · {status}\n👤 {_user(user, user_id)}\n"
        + (f"Sabab: {_esc(reason)}\n" if reason and not already else "")
        + f"Qaror: {_esc(by_name)} · {_now()}",
    )


@_safe
async def teacher_revoked(user_id: int) -> None:
    async with get_session() as session:
        user = await crud.get_user(session, user_id)
    await _teachers(f"🚫 <b>O'qituvchilik huquqi olindi</b> (web panel)\n👤 {_user(user, user_id)}")


@_safe
async def group_created(group_id: int) -> None:
    async with get_session() as session:
        group = await crud.get_group(session, group_id)
        teacher = await crud.get_user(session, group.teacher_id)
        center = await crud.get_center(session, group.center_id) if group.center_id else None
    lines = [f"🏫 <b>Yangi guruh</b>: «{_esc(group.name)}» (#{group.id})", f"👨‍🏫 O'qituvchi: {_user(teacher)}"]
    if center is not None:
        lines.append(f"🏢 Markaz: «{_esc(center.name)}»")
    await _teachers("\n".join(lines))


@_safe
async def group_deleted(group_name: str, by) -> None:
    await _teachers(f"🗑 <b>Guruh o'chirildi</b>: «{_esc(group_name)}»\n👤 {_who(by.id, by.full_name, by.username)}")


@_safe
async def group_joined(tg, group_name: str, teacher_name: str, members: int) -> None:
    await _teachers(
        f"➕ {_who(tg.id, tg.full_name, tg.username)}\n«{_esc(group_name)}» guruhiga qo'shildi · o'qituvchi "
        f"{_esc(teacher_name)} · a'zolar: {members}"
    )


@_safe
async def group_left(group_name: str, student_id: int, by=None) -> None:
    async with get_session() as session:
        student = await crud.get_user(session, student_id)
    how = "guruhdan chiqdi" if by is None else f"guruhdan chiqarildi ({_esc(by.full_name)})"
    await _teachers(f"➖ {_user(student, student_id)}\n«{_esc(group_name)}» {how}")


@_safe
async def center_joined(tg, center_name: str) -> None:
    await _teachers(
        f"🏢 {_who(tg.id, tg.full_name, tg.username)}\n«{_esc(center_name)}» markaziga o'qituvchi bo'lib qo'shildi"
    )


@_safe
async def center_teacher_removed(center_name: str, teacher_id: int, by) -> None:
    async with get_session() as session:
        teacher = await crud.get_user(session, teacher_id)
    await _teachers(
        f"🏢 {_user(teacher, teacher_id)}\n«{_esc(center_name)}» markazidan chiqarildi ({_esc(by.full_name)})"
    )


@_safe
async def center_created(owner_id: int, name: str) -> None:
    async with get_session() as session:
        owner = await crud.get_user(session, owner_id)
    await _teachers(f"🏢 <b>Yangi markaz</b> (web panel): «{_esc(name)}»\n👤 Egasi: {_user(owner, owner_id)}")


@_safe
async def coins_gifted(group_name: str, by, students: list, amount: int) -> None:
    names = ", ".join(_esc(s.full_name) for s in students[:10]) + (" ..." if len(students) > 10 else "")
    await _teachers(
        f"🎁 <b>Coin sovg'a qilindi</b> · guruh «{_esc(group_name)}»\n👤 {_who(by.id, by.full_name, by.username)}\n"
        f"{len(students)} ta o'quvchiga {amount} coindan (jami {amount * len(students)}): {names}"
    )


@_safe
async def assignment_created(group_name: str, kind: str, title: str, due_at: datetime, by, sent: int) -> None:
    what = "Mock test" if kind == "mock" else "Uy vazifasi"
    await _teachers(
        f"📝 <b>{what}</b> · guruh «{_esc(group_name)}»\n«{_esc(title)}»\n"
        f"👤 {_who(by.id, by.full_name, by.username)} · muddat {_when(due_at)} · {sent} ta o'quvchiga yuborildi"
    )


# --- 💬 Murojaatlar --------------------------------------------------------------------------------


@_safe
async def support_message(message) -> None:
    """A student's message to the admins (bot/handlers/support.py); a reply to
    it in the group goes back to them (bot/handlers/crm.py)."""
    tg = message.from_user
    async with get_session() as session:
        user = await crud.get_user(session, tg.id)
        checks = await crud.get_total_submission_count(session, tg.id)
    head = [
        f"💬 <b>Murojaat</b> · {_who(tg.id, tg.full_name, tg.username)}",
        f"📊 Tekshiruvlar: {checks} · balans: {user.coin_balance if user else 0} coin"
        f" · til: {user.language if user else '?'}",
        "<i>↩️ Javob berish uchun shu xabarga reply qiling</i>",
    ]
    if message.text:
        await crm.post("support", "\n".join(head) + "\n\n" + _esc(message.text), support_user=tg.id)
        return
    await crm.post("support", "\n".join(head) + "\n⬇️ <i>xabari quyida</i>", support_user=tg.id)
    await crm.post("support", "", copy_from=(message.chat.id, message.message_id), support_user=tg.id)


# the payment survey's moments (bot/utils/surveys.py), as the admins read them
SURVEY_MOMENTS = {
    "cancel": "paketni tanlab, bekor qildi",
    "receipt": "paket tanladi, chek yubormadi",
    "pack": "coini yetmay qoldi, paket olmadi",
}


@_safe
async def survey_answer(user_id: int, kind: str, reason: str, when: datetime | None = None) -> None:
    """A payment survey's answer in 💬 Murojaatlar (the owner, 2026-12-04: "price is too high" had no way to be
    answered): a reply to it in the group reaches the student, like a reply to their own message. `when`: an
    answer given before this was posted."""
    from bot.i18n import t
    from bot.utils import events

    async with get_session() as session:
        user = await crud.get_user(session, user_id)
        checks = await crud.get_total_submission_count(session, user_id)
        pack = (await session.execute(
            select(UserEvent.meta).where(UserEvent.user_id == user_id, UserEvent.event == events.PACK_CHOSEN)
            .order_by(UserEvent.id.desc()).limit(1)
        )).scalar_one_or_none()
    lines = [
        f"📋 <b>To'lov so'rovnomasiga javob</b> · {_user(user, user_id)}",
        f"📊 Tekshiruvlar: {checks} · balans: {user.coin_balance if user else 0} coin"
        f" · til: {user.language if user else '?'}",
        f"❓ Holat: {SURVEY_MOMENTS.get(kind, kind)}",
    ]
    if pack and pack.get("coins"):
        price = f" — {pack['amount']:,} so'm".replace(",", " ") if pack.get("amount") else ""
        lines.append(f"📦 Oxirgi tanlagan paketi: {pack['coins']} coin{price}")
    lines.append(f"💬 Javobi: <b>{_esc(t(f'survey.r_{reason}', 'uz'))}</b>")
    if when is not None:
        lines.append(f"🕒 Avvalroq berilgan javob: {_when(when)}")
    lines.append("<i>↩️ Javob yozish uchun shu xabarga reply qiling</i>")
    await crm.post("support", "\n".join(lines), support_user=user_id)


# --- 📥 Practice import (importer service) ----------------------------------------------------------

# The importer's last run (services/practice_import/runner.py save_status, 2026-11-16): {"at", "ok", "writing",
# "speaking", "error"[, "skipped"]} - the daily report flags a failed run, or none for IMPORT_STALE.
IMPORTER_STATUS_KEY = "importer:last"


async def import_done(result: dict) -> None:
    """After an import run (services/practice_import/runner.py): its OpenAI
    spend goes to the day's totals, and to 💰 Xarajatlar when there was any."""
    try:
        spent = await crm.flush_spent()
        total = sum(spent.values())
        if total <= 0 or not crm.ready():
            return
        rate = await crm.usd_rate()
        lines = [
            "📥 <b>Practice import</b> (kanallardan yangi savollar)",
            f"Jami: <b>{_usd(total)}</b> ≈ <b>{_som(total * rate)} so'm</b>",
        ]
        for part, counts in result.items():
            if counts:
                lines.append(f"• {part}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
        lines.append(f"🕒 {_now()}")
        await crm.post("costs", "\n".join(lines))
    except Exception:  # noqa: BLE001
        logger.warning("Admins' group: import_done failed", exc_info=True)


# --- 👩‍🏫 Ustozlar va bot (weekly) -----------------------------------------------------------------------


async def teacher_report_if_due() -> None:
    """Monday from 09:00 Tashkent time: the teachers' bands of the week against the bot's (once a week; nothing
    when no check was marked)."""
    if not crm.ready():
        return
    now = crm.local_now()
    if now.weekday() != 0 or now.hour < 9:
        return
    year, week, _ = now.isocalendar()
    key = f"crm:teachers:{year}-{week}"
    if not await crm.redis().set(key, "1", nx=True, ex=60 * 24 * 3600):
        return
    try:
        text = await teacher_report(7)
        if text:
            await crm.post("daily", text)
    except Exception:
        await crm.redis().delete(key)  # not sent: tried again on the next minute (2026-11-15: lost for the week)
        raise


async def teacher_report(days: int | None = 7) -> str:
    """How far the bot is from the teachers (bot/utils/teacher_bands.py) over the checks marked in the last
    `days` days, with the all-time figures; "" when nothing was marked in them."""
    from bot.utils import teacher_bands

    rows = []
    async with get_session() as session:
        for kind, model in (("w", WritingSubmission), ("s", SpeakingSubmission)):
            found = (await session.execute(
                select(model.id, model.overall_band, model.criteria_scores, model.teacher_bands)
                .where(model.teacher_bands.isnot(None)))).all()
            rows += [{"kind": kind, "id": r[0], "overall": r[1], "criteria_scores": r[2], "teacher": r[3]}
                     for r in found if r[3]]
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None

    def recent(r) -> bool:
        try:
            return since is None or datetime.fromisoformat(r["teacher"].get("at", "")) >= since
        except ValueError:
            return False

    week = [r for r in rows if recent(r)]
    if not week:
        return ""

    def block(s: dict) -> list[str]:
        out = [f"Bot minus ustoz: o'rtacha <b>{s['mean']:+.2f}</b> band · o'rtacha farq {s['mae']:.2f} · "
               f"±0.5 ichida {s['within_half']}/{s['n']}"]
        if s["criteria"]:
            out.append("   " + " · ".join(f"{k} {v:+.1f}" for k, v in s["criteria"].items()))
        return out

    s = teacher_bands.summary(week)
    lines = [f"👩‍🏫 <b>Ustozlar va bot</b> - oxirgi {days} kun: <b>{s['n']}</b> ta tekshiruvni ustoz baholadi"
             if days else f"👩‍🏫 <b>Ustozlar va bot</b> - jami {s['n']} ta tekshiruv"]
    lines += block(s)
    if s["far"]:
        lines.append("1 band va undan ko'p farq:")
        for r, d in s["far"][:10]:
            lines.append(f"   • {'W' if r['kind'] == 'w' else 'S'}#{r['id']}: bot {r['overall']:g}, ustoz "
                         f"{r['teacher']['overall']:g} ({d['overall']:+.1f})")
    if days and len(rows) > len(week):
        lines.append("")
        lines.append(f"Hammasi ({len(rows)} ta):")
        lines += block(teacher_bands.summary(rows))
    lines.append("<i>Manfiy - bot ustozdan past, musbat - baland. Baholar: admin panel → Tekshiruvlar.</i>")
    return "\n".join(lines)


# --- ⏰ Eslatmalar (every minute) ----------------------------------------------------------------------


async def reminders_due(bot) -> None:
    """Every minute (crm.run_sender), with or without the group: the payments and support threads still waiting,
    and the balance warnings for the admins' private chats (bot/utils/admin_reminders.py). Never raises."""
    try:
        from bot.utils import admin_reminders

        await admin_reminders.tick(bot)
    except Exception:  # noqa: BLE001 - never the daily report's failure
        logger.warning("Admins' reminders failed", exc_info=True)


# --- 📊 Kunlik hisobot --------------------------------------------------------------------------------


async def daily_report_if_due() -> None:
    """Yesterday's report, once, from 00:05 Tashkent time on."""
    if not crm.ready():
        return
    now = crm.local_now()
    if now.hour == 0 and now.minute < 5:
        return
    day = now.date() - timedelta(days=1)
    if not await crm.redis().set(f"crm:daily:{day.isoformat()}", "1", nx=True, ex=60 * 24 * 3600):
        return
    try:
        await crm.post("daily", await daily_report(day))
    except Exception:
        await crm.redis().delete(f"crm:daily:{day.isoformat()}")  # tried again a minute later
        raise


async def daily_report(day: date, partial: bool = False) -> str:
    """The day's report. What needs someone comes first (2026-11-16, the owner: "problems first"): ⚠️ lines -
    the bot's errors, checks that stopped, a payment or a student's message waiting too long, a backup or the
    importer not working - then what merely waits (a teacher's marks for the owner); the day's figures; and at
    the end the system's healthy parts, in one line each. A part that is fine and has nothing to say is left
    out."""
    start = datetime(day.year, day.month, day.day, tzinfo=crm.TZ)
    end = start + timedelta(days=1)
    async with get_session() as session:
        new_users = await crud.count_users(session, start, end)
        total_users = await crud.count_users(session, None, end)
        writing, speaking = await crud.checks_between(session, start, end)
        decided = await crud.payments_decided_between(session, start, end)
        pending = await crud.count_pending_payments(session)
        watch = await _watch_lines(session, start, end)
    r = crm.redis()
    spend = {k: float(v) for k, v in (await r.hgetall(crm.spend_key(day))).items()}
    errors = int(await r.get(f"crm:errors:{day.isoformat()}") or 0)
    rate = await crm.usd_rate()
    system = await _system_lines()
    problems = ([f"⚠️ Xatolar: <b>{errors} ta</b> — «⚠️ Xatolar» bo'limida"] if errors else []) \
        + watch["problems"] + system["problems"]

    lines = [f"📊 <b>Kunlik hisobot · {day.strftime('%d.%m.%Y')}, {WEEKDAYS[day.weekday()]}</b>"
             + (" (hozirgacha)" if partial else ""), ""]
    if problems or watch["waiting"]:
        lines += [*problems, *watch["waiting"], ""]
    lines.append(f"👥 Yangi foydalanuvchilar: <b>{new_users}</b> (jami {total_users})")
    lines.append(f"🧑‍🎓 Tekshiruv qilganlar: {len({s.user_id for s in [*writing, *speaking]})} kishi")
    lines.append("")

    def avg_band(rows) -> str:
        bands = [s.overall_band for s in rows if s.overall_band is not None]
        return f" · o'rtacha Band {sum(bands) / len(bands):.1f}" if bands else ""

    w_types = {t: sum(1 for s in writing if _value(s.task_type) == t) for t in ("task1", "task2")}
    lines.append(f"✍️ Writing: <b>{len(writing)}</b> — Task 1: {w_types['task1']} · Task 2: {w_types['task2']}"
                 + avg_band(writing))
    s_parts = {p: sum(1 for s in speaking if _value(s.part) == p) for p in ("part1", "part2", "part3", "full")}
    lines.append(
        f"🎙 Speaking: <b>{len(speaking)}</b> — Part 1: {s_parts['part1']} · Part 2: {s_parts['part2']} · "
        f"Part 3: {s_parts['part3']} · Full: {s_parts['full']}" + avg_band(speaking)
    )
    modes: dict[str, int] = {}
    for s in [*writing, *speaking]:
        mode = ((s.report_data or {}).get("paid_with") or {}).get("mode", "unknown")
        modes[mode] = modes.get(mode, 0) + 1
    if modes:
        lines.append("💳 To'lov turi: " + " · ".join(f"{PAID_NAMES.get(m, m)} {n}" for m, n in modes.items()))
    waits = []
    for name, rows in (("Writing", writing), ("Speaking", speaking)):
        secs = [(s.report_data or {}).get("seconds") for s in rows]
        secs = [x for x in secs if x]
        if secs:
            waits.append(f"{name} {_duration(sum(secs) / len(secs))}")
    if waits:
        lines.append("⏱ O'rtacha kutish: " + " · ".join(waits))
    lines.append("")

    approved = [p for p in decided if p.status == PaymentStatus.approved and not p.is_test]  # real money only
    revenue = sum(p.amount for p in approved)
    lines.append(
        f"💵 To'lovlar: tasdiqlandi <b>{len(approved)}</b> ta — <b>{_som(revenue)} so'm</b> · rad etildi "
        f"{sum(1 for p in decided if p.status == PaymentStatus.rejected)} · hozir kutilmoqda {pending}"
    )
    lines.append("")

    def check_costs(rows) -> list[float]:
        return [((s.report_data or {}).get("cost") or {}).get("total_usd") for s in rows
                if ((s.report_data or {}).get("cost") or {}).get("total_usd") is not None]

    note = ""
    if not spend:
        # Before the spend was recorded by category: the checks' own costs only.
        spend = {"writing": sum(check_costs(writing)), "speaking": sum(check_costs(speaking))}
        note = "<i>(faqat tekshiruvlar narxi - boshqa xarajatlar bu kun yozilmagan)</i>"
    total = sum(spend.values())
    lines.append(f"💰 OpenAI xarajati: <b>{_usd(total)}</b> ≈ <b>{_som(total * rate)} so'm</b>")
    for category, cost in sorted(spend.items(), key=lambda kv: -kv[1]):
        if cost <= 0:
            continue
        line = f"   • {CATEGORIES.get(category, category)}: {_usd(cost)}"
        rows = writing if category == "writing" else speaking if category == "speaking" else None
        if rows is not None:
            known = check_costs(rows)
            if known:
                line += f" ({len(rows)} ta tekshiruv, bittasi o'rtacha {_usd(sum(known) / len(known))})"
        lines.append(line)
    if note:
        lines.append(note)
    lines.append(f"<i>1 $ = {_som(rate)} so'm</i>")
    from bot.utils import balance  # the balances now (bot/utils/balance.py)

    lines += await balance.summary_lines()
    lines.append("")
    result = revenue - total * rate
    lines.append(
        f"📈 Kun natijasi: tushum {_som(revenue)} − xarajat {_som(total * rate)} = "
        f"<b>{'+' if result >= 0 else '−'}{_som(abs(result))} so'm</b>"
    )
    if not errors:
        lines.append("✅ Xatolar: 0")
    if system["fine"]:
        lines += ["", *system["fine"]]
    return "\n".join(lines)


BACKUP_STALE = timedelta(hours=30)  # the nightly backup runs at ~04:50 Tashkent
IMPORT_STALE = timedelta(hours=8)  # the importer runs every 3 hours
PAY_LATE = timedelta(minutes=20)  # as the reminders (bot/utils/admin_reminders.py)
SUPPORT_LATE = timedelta(hours=2)
# Why a check stopped (CheckHold.reason, bot/utils/check_guard.py - a handler's words, or an error's type), in
# Uzbek; anything else shows its first part. BENIGN_STOPS are the student's input, asked for again - no fault.
STOP_REASONS = {
    "chart unreadable": "grafik o'qilmadi (qayta so'raldi)", "chart refused": "grafik rad etildi (qayta so'raldi)",
    "not graded": "baholanmadi (nutq topilmadi va h.k.)", "stopped": "to'xtatildi", "not finished": "tugamadi",
    "the bot restarted": "bot qayta ishga tushdi", "left running": "tugallanmay qoldi",
    "TimeoutError": "vaqt tugadi", "the FSM state could not be saved": "holati saqlanmadi",
}
BENIGN_STOPS = {"chart unreadable", "chart refused", "not graded"}
IMPORT_WORDS = {"done": "yangi", "added": "yangi", "updated": "yangilangan", "removed": "olib tashlangan",
                "failed": "xato"}


def _stop_reason(hold) -> str:
    if hold.state == "interrupted":
        return "the bot restarted"
    if hold.state == "expired":
        return "left running"
    return (hold.reason or "not finished").split(":")[0].strip() or "not finished"


async def _watch_lines(session, start: datetime, end: datetime) -> dict[str, list[str]]:
    """{"problems": the ⚠️ lines, "waiting": what waits but is not late yet} - the checks that stopped in the
    day, the payments and support threads waiting now, the teachers' marks waiting for the owner."""
    from bot.utils import admin_reminders  # it imports this module

    now = datetime.now(timezone.utc)
    problems, waiting = [], []

    stopped = await crud.checks_stopped_between(session, start, end)
    if stopped:
        reasons: dict[str, int] = {}
        for hold in stopped:
            reason = _stop_reason(hold)
            reasons[reason] = reasons.get(reason, 0) + 1
        parts = [f"{STOP_REASONS.get(k) or f'<code>{_esc(k[:60])}</code>'} ×{n}"
                 for k, n in sorted(reasons.items(), key=lambda kv: -kv[1])[:6]]
        line = f"To'xtagan tekshiruvlar: <b>{len(stopped)} ta</b> (coinlari qaytarildi) — " + " · ".join(parts)
        if set(reasons) - BENIGN_STOPS:
            problems.append(f"⚠️ {line}")
        else:
            waiting.append(f"ℹ️ {line}")

    payments = await crud.pending_payments(session)
    if payments:
        since = await admin_reminders._receipt_times(payments)
        oldest = min(payments, key=lambda p: since[p.id])
        late = now - since[oldest.id]
        line = (f"To'lov tasdiq kutmoqda: <b>{len(payments)} ta</b> — eng eskisi #{oldest.id} "
                f"({_esc(oldest.user.full_name if oldest.user else oldest.user_id)}, {_som(oldest.amount)} so'm) "
                f"{admin_reminders.waited(late.total_seconds())}dan beri")
        if late >= PAY_LATE:
            problems.append(f"⚠️ {line}")
        else:
            waiting.append(f"💳 {line}")

    threads = await crud.support_waiting(session)
    if threads:
        oldest = threads[0]
        user = await crud.get_user(session, oldest.user_id)
        late = now - oldest.since
        line = (f"Murojaatlar: <b>{len(threads)} tasi</b> javob kutmoqda — eng eskisi "
                f"{admin_reminders.waited(late.total_seconds())}dan beri "
                f"({_esc(user.full_name if user else oldest.user_id)})")
        if late >= SUPPORT_LATE:
            problems.append(f"⚠️ {line}")
        else:
            waiting.append(f"💬 {line}")

    marks = await crud.teacher_marks_waiting(session)
    if marks:
        waiting.append(f"👩‍🏫 Ustoz baholari tasdig'ingizni kutmoqda: <b>{marks} ta</b> — panel → Tekshiruvlar")
    return {"problems": problems, "waiting": waiting}


def _status_file(name: str) -> dict | None:
    """data/<name>, next to crm.json on the volume the backup scripts write (deploy/backup/); None when missing."""
    try:
        data = json.loads((crm.config_path().parent / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unreadable": True}
    return data if isinstance(data, dict) else {"unreadable": True}


def _status_at(state: dict) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(state.get("at")))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _health(name: str, state: dict | None, stale: timedelta, detail: str = "") -> tuple[bool, str]:
    """(fine, its line): missing, failed, stale - or when it last went well."""
    if state is None:
        return False, f"⚠️ {name}: holati haqida yozuv yo'q"
    if state.get("unreadable"):
        return False, f"⚠️ {name}: holat yozuvi o'qilmadi (buzilgan)"
    at = _status_at(state)
    when = _when(at) if at else "?"
    if not state.get("ok", True):
        return False, f"⚠️ {name} xato bilan tugadi ({when}): {_esc(str(state.get('error') or '?')[:200])}"
    if at is None:
        return False, f"⚠️ {name}: oxirgi marta qachon ishlagani noma'lum"
    age = datetime.now(timezone.utc) - at
    if age > stale:
        return False, f"⚠️ {name} {int(age.total_seconds() // 3600)} soatdan beri ishlamagan — oxirgisi {when}"
    return True, f"✅ {name}: {when}" + (f" · {detail}" if detail else "")


async def _system_lines() -> dict[str, list[str]]:
    """{"problems", "fine"}: the nightly backup on the server (data/backup_status.json), its copy sent to the
    group (data/offsite_status.json, deploy/backup/offsite.sh) and the importer's last run (Redis)."""
    out: dict[str, list[str]] = {"problems": [], "fine": []}

    def add(result: tuple[bool, str]) -> None:
        out["fine" if result[0] else "problems"].append(result[1])

    backup = _status_file("backup_status.json")
    sizes = ", ".join(f"{label} {_esc(backup[key])}" for key, label in (("db", "baza"), ("files", "fayllar"))
                      if backup and backup.get(key))
    add(_health("💾 Zaxira (serverda)", backup, BACKUP_STALE, sizes))
    offsite = _status_file("offsite_status.json")
    detail = ""
    if offsite and offsite.get("bytes"):
        detail = f"{offsite.get('parts') or 1} qism, {offsite['bytes'] / 1024 / 1024:.0f} MB" \
            + (" (to'liq)" if offsite.get("full") else "")
    add(_health("☁️ Zaxira nusxasi (guruhga)", offsite, BACKUP_STALE, detail))

    try:
        raw = await crm.redis().get(IMPORTER_STATUS_KEY)
        state = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        state = {"unreadable": True}
    if not isinstance(state, (dict, type(None))):
        state = {"unreadable": True}
    if state is not None and state.get("skipped") == "credit":
        at = _status_at(state)
        out["problems"].append(f"⚠️ 📥 Practice import to'xtab turibdi: OpenAI balansi tugagan "
                               f"({_when(at) if at else '?'})")
        return out
    detail = ""
    if state is not None:
        parts = []
        for label, key in (("Writing", "writing"), ("Speaking", "speaking")):
            counts = state.get(key) or {}
            said = [f"{IMPORT_WORDS[k]} {v}" for k, v in counts.items() if k in IMPORT_WORDS and v]
            if said:
                parts.append(f"{label} " + ", ".join(said))
        detail = " · ".join(parts) or "yangi savol yo'q"
    add(_health("📥 Practice import", state, IMPORT_STALE, detail))
    return out


# --- Setup: what each topic is for, and everything from before -------------------------------------

INTROS = {
    "users": "Har bir yangi foydalanuvchi: kimligi, qayerdan kelgani (referal, guruh yoki markaz havolasi).",
    "payments": "Har bir yuborilgan chek. Tasdiqlash avvalgidek adminlarning shaxsiy chatida; qaror "
                "qilinganda shu yerdagi karta o'zgaradi. Chek 20 daqiqa, 2 soat (keyin har 12 soatda) javobsiz "
                "tursa, shu yerga va adminlarga eslatma keladi.",
    "writing": "Har bir Writing tekshiruvi: ballar, to'lov turi, kutish vaqti, narxi va o'quvchiga borgan PDF.",
    "speaking": "Har bir Speaking tekshiruvi: ballar, nutq ko'rsatkichlari, to'lov turi, kutish vaqti, narxi va PDF.",
    "costs": "Har bir tekshiruvning OpenAI narxi: qaysi qadam qancha turdi, tokenlar, Flex yoki oddiy narx, "
             "tushum va foyda. Namuna javob ovozi tinglansa, narx yangilanadi.",
    "errors": "Botdagi xatolar (traceback bilan) va Flex ishlamay qolgan holatlar. OpenAI balansi tugasa, "
              "bu yerda 🚨 bilan chiqadi.",
    "daily": "Har kuni 00:05 da kechagi kun: yangi foydalanuvchilar, tekshiruvlar, to'lovlar, OpenAI xarajati, "
             "kun natijasi. /crm_today - bugungi hisobot hozirgacha.",
    "teachers": "O'qituvchi so'rovlari, yangi guruhlar va markazlar, guruhga qo'shilish/chiqish, coin "
                "sovg'alari, vazifalar.",
    "support": "O'quvchilarning adminga yozgan xabarlari (botda «💬 Admin bilan aloqa») va to'lov "
               "so'rovnomasiga javoblari. Javob berish uchun xabarga reply qiling - javob o'quvchiga bot orqali boradi. Javobni faqat bot adminlari va "
               "/crm_agents da belgilanganlar bera oladi. 2 soat javobsiz qolgan murojaat shu yerda va ularga "
               "eslatiladi.",
    "backup": "Har kuni ~04:50 da (Toshkent) bazaning shifrlangan zaxirasi (server buzilsa ham ma'lumotlar shu yerda qoladi): "
              "har kuni baza va yangi fayllar, yakshanba kunlari barcha fayllar. Ochish uchun zaxira kaliti kerak - "
              "u admin panelda (Sozlamalar → Zaxira), uni xavfsiz joyda saqlang. Tiklash: deploy/backup/RESTORE.md.",
}


async def post_intros(keys) -> None:
    for key in keys:
        await crm.post(key, f"<b>{crm.TOPICS[key][0]}</b>\n{INTROS[key]}")


async def backfill(until: datetime) -> None:
    """Everything before the group was set up, once (bot/handlers/crm.py)."""
    try:
        await _backfill(until)
    except Exception:  # noqa: BLE001
        logger.warning("Admins' group: backfill failed", exc_info=True)


async def _backfill(until: datetime) -> None:
    rate = await crm.usd_rate()
    async with get_session() as session:
        users = await crud.users_until(session, until)
        activity = await crud.user_activity(session)
        payments = await crud.payments_until(session, until)
        payment_cards = [(p, await _payment_card(session, p)) for p in payments]
        writing_ids, speaking_ids = await crud.submission_ids_until(session, until)
        teachers = await crud.list_teachers_with_stats(session)
        centers = await crud.list_centers_with_stats(session)
        groups = await crud.list_groups_with_counts(session)
    by_id = {u.id: u for u in users}
    head = f"📦 <b>Eski ma'lumotlar</b> - {_when(until)} gacha, eskisidan yangisiga."
    tail = "✅ <b>Eski ma'lumotlar tugadi.</b> Bundan keyingilari shu yerga real vaqtda tushadi."

    await crm.post("users", f"{head}\n👥 Jami: {len(users)} ta foydalanuvchi")
    for n, user in enumerate(users, 1):
        await crm.post("users", _user_history_card(user, n, activity, by_id.get(user.referred_by)))
    await crm.post("users", tail)

    approved = [p for p in payments if p.status == PaymentStatus.approved]
    await crm.post(
        "payments",
        f"{head}\n💳 Jami: {len(payments)} ta so'rov · tasdiqlangan {len(approved)} ta — "
        f"{_som(sum(p.amount for p in approved))} so'm",
    )
    for p, card in payment_cards:
        await crm.post("payments", card, photo=p.receipt_file_id, key=f"pay:{p.id}")
    await crm.post("payments", tail)

    costs = []
    for kind, ids, topic in (("w", writing_ids, "writing"), ("s", speaking_ids, "speaking")):
        await crm.post(topic, f"{head}\nJami: {len(ids)} ta tekshiruv")
        for submission_id in ids:
            built = await _check_cards(kind, submission_id, rate)
            if built is None:
                continue
            card, cost_card, pdf, filename = built
            await crm.post(topic, card, document=pdf, filename=filename, key=f"check:{kind}:{submission_id}")
            if cost_card:
                costs.append((kind, submission_id, cost_card))
        await crm.post(topic, tail)

    await crm.post(
        "costs",
        f"{head}\nTekshiruv narxi 16.10.2026 dan beri saqlanadi - undan oldingilariniki yozilmagan. "
        f"Saqlanganlari: {len(costs)} ta.",
    )
    for kind, submission_id, cost_card in costs:
        await crm.post("costs", cost_card, key=f"cost:{kind}:{submission_id}")
    await crm.post("costs", tail)

    lines = [head, "", f"👨‍🏫 <b>O'qituvchilar: {len(teachers)}</b>"]
    for t in teachers:
        lines.append(
            f"• {_user(t['user'])} · guruh {t['groups']} · o'quvchi {t['students']} · 30 kunda tekshiruv "
            f"{t['checks_30d']}" + (f" · markaz «{_esc(t['center'].name)}»" if t["center"] else "")
        )
    lines += ["", f"🏢 <b>Markazlar: {len(centers)}</b>"]
    for c in centers:
        lines.append(
            f"• «{_esc(c['center'].name)}» · egasi {_user(c['owner'], c['center'].owner_id)} · o'qituvchi "
            f"{c['teachers']} · guruh {c['groups']} · o'quvchi {c['students']} · balans {c['balance']}"
        )
    lines += ["", f"🏫 <b>Guruhlar: {len(groups)}</b>"]
    for g in groups:
        lines.append(f"• «{_esc(g['name'])}» · o'qituvchi {_esc(g['teacher_name'])} · a'zolar {g['member_count']}")
    await crm.post("teachers", "\n".join(lines))
    await crm.post("teachers", tail)
