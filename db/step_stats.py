"""The queries behind the panel's 📍 Qadamlar page (webapp/steps.py) and a user's step list (2026-12-02): what
the students did in the bot, from `user_events` (bot/utils/events.py), and where they stopped.

Counted: the students only - not the admins (settings.admin_ids or role admin), not the teachers - as in
db/crud.py's analytics. A cohort is the students who signed up in a window; their steps are read with them, so
"reached the paywall" is always "of those who joined then". Steps exist only from the day recording began
(`tracking_start`): the pages never count a person who joined before it - they have no early steps, and
counting them would show a drop that is only missing data.

Everything here is a handful of aggregate queries (one row per user and step, never per event), so thousands
of students stay a matter of milliseconds. `now` is a parameter so the tests can pin it.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.utils import events as ev
from db.models import PaymentRequest, PaymentStatus, User, UserEvent, UserRole


def _students(admin_ids: set[int]) -> list:
    """The conditions that make a user a counted student."""
    return [User.role == UserRole.student, User.id.not_in(list(admin_ids))]


def _source_condition(source: str | None):
    """None: every source; "unknown": the users from before sources were recorded (users.source NULL)."""
    if source is None:
        return None
    return User.source.is_(None) if source == "unknown" else User.source == source


def cohort_conditions(admin_ids: set[int], since: datetime, now: datetime, source: str | None = None) -> list:
    conditions = [*_students(admin_ids), User.created_at >= since, User.created_at <= now]
    extra = _source_condition(source)
    if extra is not None:
        conditions.append(extra)
    return conditions


async def tracking_start(session: AsyncSession) -> datetime | None:
    """When the first step was recorded (None: nothing yet)."""
    return (await session.execute(select(func.min(UserEvent.created_at)))).scalar()


async def cohort(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime,
                 source: str | None = None) -> dict[int, datetime]:
    """{user id: signup time} of the counted students who signed up in the window."""
    rows = (await session.execute(
        select(User.id, User.created_at).where(*cohort_conditions(admin_ids, since, now, source))
    )).all()
    return {r[0]: r[1] for r in rows}


async def user_steps(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime,
                     source: str | None = None) -> dict[int, dict[str, tuple[int, datetime, datetime]]]:
    """{user id: {step key: (times, first time, last time)}} for the cohort - every step they have."""
    people = select(User.id).where(*cohort_conditions(admin_ids, since, now, source))
    rows = (await session.execute(
        select(UserEvent.user_id, UserEvent.event, func.count(), func.min(UserEvent.created_at),
               func.max(UserEvent.created_at))
        .where(UserEvent.user_id.in_(people))
        .group_by(UserEvent.user_id, UserEvent.event)
    )).all()
    out: dict[int, dict[str, tuple[int, datetime, datetime]]] = {}
    for user_id, event, n, first, last in rows:
        out.setdefault(user_id, {})[event] = (n, first, last)
    return out


async def approved_users(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime,
                         source: str | None = None) -> dict[int, datetime]:
    """{user id: first approved payment's time} for the cohort - real payments only (never a test one)."""
    people = select(User.id).where(*cohort_conditions(admin_ids, since, now, source))
    rows = (await session.execute(
        select(PaymentRequest.user_id, func.min(func.coalesce(PaymentRequest.reviewed_at, PaymentRequest.created_at)))
        .where(PaymentRequest.status == PaymentStatus.approved, PaymentRequest.is_test.is_(False),
               PaymentRequest.user_id.in_(people))
        .group_by(PaymentRequest.user_id)
    )).all()
    return {r[0]: r[1] for r in rows}


async def last_steps(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime,
                     source: str | None = None) -> dict[int, tuple[str, str | None, datetime, str | None]]:
    """{user id: (their last step, the FSM state it arrived in, when, why - for a step where the bot turned them
    back)} for the cohort. The reminders the bot sent do not count - they are not something the user did."""
    people = select(User.id).where(*cohort_conditions(admin_ids, since, now, source))
    rows = (await session.execute(
        select(UserEvent.user_id, UserEvent.event, func.json_extract_path_text(UserEvent.meta, "st"),
               UserEvent.created_at, func.json_extract_path_text(UserEvent.meta, "why"))
        .where(UserEvent.user_id.in_(people), UserEvent.event != ev.NUDGE_SENT)
        .distinct(UserEvent.user_id)
        .order_by(UserEvent.user_id, UserEvent.created_at.desc(), UserEvent.id.desc())
    )).all()
    return {r[0]: (r[1], r[2] or None, r[3], r[4] or None) for r in rows}


async def names(session: AsyncSession, user_ids: list[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    rows = (await session.execute(select(User.id, User.full_name).where(User.id.in_(user_ids)))).all()
    return {r[0]: r[1] for r in rows}


async def sources_in_use(session: AsyncSession, admin_ids: set[int]) -> list[str | None]:
    rows = (await session.execute(
        select(User.source).where(*_students(admin_ids)).group_by(User.source)
    )).all()
    return [r[0] for r in rows]


# --- payments ---------------------------------------------------------------------------------------------------


async def payment_steps(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime) -> list[tuple]:
    """Every payment-related step of the counted students in the window, oldest first:
    (user id, step, time, coins, where) - the paywall, the packs list, a pack chosen, a receipt sent, a pack
    cancelled."""
    students = select(User.id).where(*_students(admin_ids))
    names_ = (ev.PAYWALL, ev.PACKS_VIEW, ev.PACK_CHOSEN, ev.RECEIPT_SENT, ev.PAY_CANCELLED)
    rows = (await session.execute(
        select(UserEvent.user_id, UserEvent.event, UserEvent.created_at,
               func.json_extract_path_text(UserEvent.meta, "coins"),
               func.json_extract_path_text(UserEvent.meta, "where"))
        .where(UserEvent.event.in_(names_), UserEvent.created_at >= since, UserEvent.created_at <= now,
               UserEvent.user_id.in_(students))
        .order_by(UserEvent.created_at, UserEvent.id)
    )).all()
    return [tuple(r) for r in rows]


async def decided_payments(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime) -> list:
    """The real payment requests the admins decided in the window: (user id, status, reviewed_at, created_at,
    reject_reason, coins, amount)."""
    students = select(User.id).where(*_students(admin_ids))
    rows = (await session.execute(
        select(PaymentRequest.user_id, PaymentRequest.status, PaymentRequest.reviewed_at, PaymentRequest.created_at,
               PaymentRequest.reject_reason, PaymentRequest.coins, PaymentRequest.amount)
        .where(PaymentRequest.is_test.is_(False), PaymentRequest.reviewed_at >= since,
               PaymentRequest.reviewed_at <= now,
               PaymentRequest.status.in_((PaymentStatus.approved, PaymentStatus.rejected)),
               PaymentRequest.user_id.in_(students))
    )).all()
    return [tuple(r) for r in rows]


async def approved_after(session: AsyncSession, user_ids: list[int], since: datetime) -> dict[int, datetime]:
    """{user id: the first approved real payment after `since`} among `user_ids`."""
    if not user_ids:
        return {}
    rows = (await session.execute(
        select(PaymentRequest.user_id, func.min(PaymentRequest.reviewed_at))
        .where(PaymentRequest.user_id.in_(user_ids), PaymentRequest.status == PaymentStatus.approved,
               PaymentRequest.is_test.is_(False), PaymentRequest.reviewed_at >= since)
        .group_by(PaymentRequest.user_id)
    )).all()
    return {r[0]: r[1] for r in rows}


async def receipt_times(session: AsyncSession, user_ids: list[int], since: datetime, now: datetime) -> dict[int, list]:
    """{user id: the times they sent receipts} in the window (for the wait before a decision)."""
    if not user_ids:
        return {}
    rows = (await session.execute(
        select(UserEvent.user_id, UserEvent.created_at)
        .where(UserEvent.event == ev.RECEIPT_SENT, UserEvent.user_id.in_(user_ids),
               UserEvent.created_at >= since, UserEvent.created_at <= now)
        .order_by(UserEvent.created_at)
    )).all()
    out: dict[int, list] = {}
    for user_id, at in rows:
        out.setdefault(user_id, []).append(at)
    return out


# --- what is pressed most --------------------------------------------------------------------------------------


async def top_buttons(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime,
                      limit: int = 25) -> list[dict]:
    """The menu buttons and inline buttons pressed most in the window: {"event", "presses", "users"}."""
    students = select(User.id).where(*_students(admin_ids))
    rows = (await session.execute(
        select(UserEvent.event, func.count().label("presses"), func.count(func.distinct(UserEvent.user_id)).label("users"))
        .where(or_(UserEvent.event.like("menu:%"), UserEvent.event.like("tap:%")),
               UserEvent.created_at >= since, UserEvent.created_at <= now, UserEvent.user_id.in_(students))
        .group_by(UserEvent.event).order_by(func.count().desc(), UserEvent.event).limit(limit)
    )).mappings().all()
    return [dict(r) for r in rows]


async def friction(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime) -> list[dict]:
    """Where the bot turned the students back (a "friction" step: unreadable input, a too short answer, an essay
    where the question belongs, "your last check is still running"...) in the window: {"why", "times", "users"},
    the most common first."""
    students = select(User.id).where(*_students(admin_ids))
    why = func.json_extract_path_text(UserEvent.meta, "why")
    rows = (await session.execute(
        select(why.label("why"), func.count().label("times"), func.count(func.distinct(UserEvent.user_id)).label("users"))
        .where(UserEvent.event == ev.FRICTION, UserEvent.created_at >= since, UserEvent.created_at <= now,
               UserEvent.user_id.in_(students))
        .group_by(why).order_by(func.count().desc(), why)
    )).mappings().all()
    return [dict(r) for r in rows]


async def survey(session: AsyncSession, admin_ids: set[int], since: datetime, now: datetime, recent: int = 25) -> dict:
    """The payment survey in the window (bot/utils/surveys.py): {"asked": {kind: people asked}, "answers": {kind:
    {reason: people}}, "answered": {kind: people}, "recent": [(user id, kind, reason, when)]} - students only."""
    students = select(User.id).where(*_students(admin_ids))
    kind = func.json_extract_path_text(UserEvent.meta, "kind")
    reason = func.json_extract_path_text(UserEvent.meta, "reason")
    window = [UserEvent.created_at >= since, UserEvent.created_at <= now, UserEvent.user_id.in_(students)]
    asked = {r[0]: r[1] for r in (await session.execute(
        select(kind, func.count(func.distinct(UserEvent.user_id))).where(UserEvent.event == ev.SURVEY_ASKED, *window)
        .group_by(kind))).all()}
    answers: dict[str, dict[str, int]] = {}
    for k, why, n in (await session.execute(
            select(kind, reason, func.count(func.distinct(UserEvent.user_id)))
            .where(UserEvent.event == ev.SURVEY_ANSWER, *window).group_by(kind, reason))).all():
        answers.setdefault(k, {})[why] = n
    latest = (await session.execute(
        select(UserEvent.user_id, kind, reason, UserEvent.created_at)
        .where(UserEvent.event == ev.SURVEY_ANSWER, *window)
        .order_by(UserEvent.created_at.desc(), UserEvent.id.desc()).limit(recent))).all()
    return {"asked": asked, "answers": answers, "answered": {k: sum(v.values()) for k, v in answers.items()},
            "recent": [tuple(r) for r in latest]}


async def recent_steps(session: AsyncSession, user_id: int, limit: int = 150) -> list[tuple]:
    """A user's latest steps, newest first: (step, time, meta)."""
    rows = (await session.execute(
        select(UserEvent.event, UserEvent.created_at, UserEvent.meta)
        .where(UserEvent.user_id == user_id)
        .order_by(UserEvent.created_at.desc(), UserEvent.id.desc()).limit(limit)
    )).all()
    return [tuple(r) for r in rows]


async def counts(session: AsyncSession, since: datetime) -> dict:
    """How much has been recorded: {"rows", "users", "first"} since `since`."""
    row = (await session.execute(
        select(func.count(), func.count(func.distinct(UserEvent.user_id)), func.min(UserEvent.created_at))
        .where(UserEvent.created_at >= since)
    )).one()
    return {"rows": row[0], "users": row[1], "first": row[2]}
