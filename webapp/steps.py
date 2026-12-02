"""📍 Qadamlar - the panel page that answers "where do the users stop, and is it the payment?" (the owner's
request, 2026-12-02). It reads the steps the bot records (bot/utils/events.py -> `user_events`, queries in
db/step_stats.py) and shows, for the students who signed up in the last 7/30/90 days (optionally one source):

- the way in: /start -> language -> the welcome -> a section -> a task chosen -> a check started -> the report
  -> a second check - how many reached each step and where the rest were lost;
- the payment way: the paywall or the packs seen -> a pack chosen (the card number shown) -> a receipt sent ->
  approved; the packs chosen and cancelled, which packs sell, the rejections by reason, how long the admins
  take, and the people who chose a pack and never sent a receipt (with whether they paid later);
- where they stopped: for those who never made a check, those who made one but never paid, and those who saw
  the packs and chose none - the LAST thing each did (the button or the message, and the state of the flow it
  arrived in), grouped, with a few of the people;
- the buttons pressed most.

The numbers are honest ones, as on the Voronka page: students only (no admin, no teacher), no test payment;
a person is counted from the day the steps began to be recorded. A step "reached" counts everyone who went
further too (someone who typed an essay straight into the bot never tapped "Task 2" but did start a check).
Admins only; read-only. Registered in webapp/main.py.
"""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from bot.config import settings
from bot.utils import events as ev
from bot.utils import signup_source
from db import step_stats
from db.database import get_session
from webapp import insights, panel, step_labels

router = APIRouter()

PERIODS = (7, 30, 90)
DEFAULT_DAYS = 30
STILL_ACTIVE = timedelta(minutes=30)  # a last step this recent is "still here", not "stopped"
ABANDONED_AFTER = timedelta(minutes=30)  # a pack chosen and no receipt for this long is left
SAMPLE_PEOPLE = 3
LIST_PEOPLE = 25
TOP_STOPS = 12

TASK_TAPS = {
    "tap:writing:task1", "tap:writing:task2", "tap:speaking:part1", "tap:speaking:part2", "tap:speaking:part3",
    "tap:practice:q", "tap:practice:rand",
}
PAYMENT_STEPS = (ev.PAYWALL, ev.PACKS_VIEW, ev.PACK_CHOSEN, ev.RECEIPT_SENT)


def _templates():
    from webapp.main import templates  # noqa: PLC0415 - the panel's own, set up there with its globals

    return templates


def _admin_only(request: Request):
    """Admins (and the owner) only: a teacher's login goes back to its checks page."""
    if (r := panel.guard(request)) is not None:
        return r
    if panel.is_teacher(request):
        return RedirectResponse("/checks", status_code=303)
    return None


def now() -> datetime:
    return datetime.now(timezone.utc)


def pct(n: int | None, of: int | None) -> int | None:
    """n of `of` in whole per cent, a half rounded up; None when there is nothing to divide by."""
    return ((n or 0) * 200 + of) // (2 * of) if of else None


def wait_text(seconds: float | None) -> str:
    """A wait in words: "12 daqiqa", "3 soat 5 daqiqa", "1 kun 2 soat"."""
    if seconds is None:
        return "—"
    minutes = int(seconds // 60)
    if minutes < 1:
        return "1 daqiqadan kam"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} kun" + (f" {hours} soat" if hours else "")
    if hours:
        return f"{hours} soat" + (f" {minutes} daqiqa" if minutes else "")
    return f"{minutes} daqiqa"


# --- the way in ------------------------------------------------------------------------------------------------


def _opened_section(f: dict) -> bool:
    return any(k.startswith("menu:") for k in f) or "tap:entry:writing" in f or "tap:entry:speaking" in f


def _checks(f: dict) -> int:
    return f[ev.CHECK_START][0] if ev.CHECK_START in f else 0


# (label, what it means, did this person do it? - given their steps `f` and whether they have a real payment)
WAY_IN = [
    ("Botga kirdi (/start)", "", lambda f, paid: True),
    ("Tilni tanladi", "", lambda f, paid: ev.LANG_PICKED in f),
    ("Xush kelibsiz xabarini oxirigacha ko'rdi", "namuna hisobot va coin sovg'asi", lambda f, paid: ev.ONBOARDED in f),
    ("Bo'lim ochdi", "menyu tugmasi yoki «Boshlash»", lambda f, paid: _opened_section(f)),
    ("Vazifani tanladi", "Writing Task / Speaking Part / Practice savoli",
     lambda f, paid: any(k in f for k in TASK_TAPS)),
    ("Tekshiruvni boshladi", "coin ushlandi, baholash ketdi", lambda f, paid: _checks(f) >= 1),
    ("Hisobotni oldi", "", lambda f, paid: ev.REPORT_DELIVERED in f),
    ("2-tekshiruvni qildi", "qaytib keldi", lambda f, paid: _checks(f) >= 2),
]

PAY_WAY = [
    ("To'lov oynasini ko'rdi", "coin yetmadi yoki «Hisobim» → paketlar",
     lambda f, paid: any(k in f for k in (ev.PAYWALL, ev.PACKS_VIEW, ev.PACK_CHOSEN, ev.RECEIPT_SENT)) or paid),
    ("Paket tanladi", "karta raqami ko'rsatildi", lambda f, paid: ev.PACK_CHOSEN in f or ev.RECEIPT_SENT in f or paid),
    ("Chek yubordi", "", lambda f, paid: ev.RECEIPT_SENT in f or paid),
    ("To'lov tasdiqlandi", "admin tasdiqladi", lambda f, paid: paid),
]


def funnel(spec: list, people: dict[int, dict], approved: dict, only: set[int] | None = None) -> list[dict]:
    """The steps' numbers. `reached` counts a person who did a LATER step too (they went past this one even if
    nothing says so) - except the last, which only counts itself. {"label", "hint", "n", "of_first", "of_prev",
    "lost"}."""
    ids = [u for u in people if only is None or u in only]
    did = {u: [step_fn(people[u], u in approved) for _, _, step_fn in spec] for u in ids}
    out = []
    for i, (label, hint, _) in enumerate(spec):
        n = sum(1 for u in ids if any(did[u][i:]))
        out.append({"label": label, "hint": hint, "n": n})
    for i, row in enumerate(out):
        prev = out[i - 1]["n"] if i else None
        row["of_first"] = pct(row["n"], out[0]["n"])
        row["of_prev"] = pct(row["n"], prev) if prev is not None else None
        row["lost"] = (prev - row["n"]) if prev is not None else None
    return out


# --- where they stopped ----------------------------------------------------------------------------------------


def stops(last: dict, ids: set[int], at: datetime, name_of: dict) -> dict:
    """The last thing each of `ids` did, grouped: {"n", "active", "rows": [{"label", "state", "n", "share",
    "people": [(id, name)]}]}. Someone whose last step is within STILL_ACTIVE of `at` is "active", not stopped."""
    groups: dict[tuple[str, str | None, str | None], list[int]] = defaultdict(list)
    active = 0
    for u in ids:
        if u not in last:
            groups[("—", None, None)].append(u)
            continue
        event, state, when, why = last[u]
        if at - when < STILL_ACTIVE:
            active += 1
            continue
        groups[(event, state, why)].append(u)
    total = sum(len(v) for v in groups.values())
    rows = []
    for (event, state, why), users in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1] or "", kv[0][2] or "")):
        rows.append({
            "label": step_labels.step(event, {"why": why} if why else None) if event != "—" else "Hech qanday qadam yozilmagan",
            "event": event, "state": step_labels.state(state), "n": len(users), "share": pct(len(users), total),
            "people": [(u, name_of.get(u, str(u))) for u in sorted(users)[:SAMPLE_PEOPLE]],
        })
    return {"n": total, "active": active, "rows": rows[:TOP_STOPS], "more": max(0, len(rows) - TOP_STOPS)}


# --- payments --------------------------------------------------------------------------------------------------


def payment_view(steps: list, decided: list, receipts: dict, at: datetime) -> dict:
    """The payment way over a window, from the recorded steps and the decided requests."""
    by_user: dict[int, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for user_id, event, when, coins, where in steps:
        by_user[user_id][event].append((when, coins, where))

    def users(*events: str) -> set[int]:
        return {u for u, d in by_user.items() if any(e in d for e in events)}

    saw = users(ev.PAYWALL, ev.PACKS_VIEW, ev.PACK_CHOSEN, ev.RECEIPT_SENT)
    chose, sent = users(ev.PACK_CHOSEN, ev.RECEIPT_SENT), users(ev.RECEIPT_SENT)
    approved = {d[0] for d in decided if d[1].value == "approved"}
    rejected = [d for d in decided if d[1].value == "rejected"]
    taps = sum(len(d.get(ev.PACK_CHOSEN, [])) for d in by_user.values())
    cancels = sum(len(d.get(ev.PAY_CANCELLED, [])) for d in by_user.values())
    receipts_n = sum(len(d.get(ev.RECEIPT_SENT, [])) for d in by_user.values())

    chain = [("To'lov oynasini ko'rdi", len(saw)), ("Paket tanladi", len(chose | sent)),
             ("Chek yubordi", len(sent)), ("To'lov tasdiqlandi", len(approved))]
    chain_rows = []
    for i, (label, n) in enumerate(chain):
        prev = chain[i - 1][1] if i else None
        chain_rows.append({"label": label, "n": n, "of_first": pct(n, chain[0][1]),
                           "of_prev": pct(n, prev) if prev is not None else None,
                           "lost": (prev - n) if prev is not None and prev >= n else None})

    packs: dict[str, dict] = {}
    for d in by_user.values():
        for key, bucket in ((ev.PACK_CHOSEN, "chosen"), (ev.RECEIPT_SENT, "sent")):
            for _, coins, _ in d.get(key, []):
                packs.setdefault(coins or "?", {"chosen": 0, "sent": 0, "approved": 0})[bucket] += 1
    for d in decided:
        if d[1].value == "approved":
            packs.setdefault(str(d[5]), {"chosen": 0, "sent": 0, "approved": 0})["approved"] += 1
    pack_rows = [{"coins": c, **v} for c, v in sorted(packs.items(), key=lambda kv: (-kv[1]["chosen"], kv[0]))]

    from bot.keyboards.payment_kb import REJECT_REASONS  # noqa: PLC0415

    reasons = Counter(d[4] or "none" for d in rejected)
    reason_rows = [{"label": REJECT_REASONS.get(k, k), "n": n} for k, n in reasons.most_common()]

    # how long the admins took: from the receipt the student sent to the decision
    waits = []
    for user_id, status, reviewed, created, _, _, _ in decided:
        sent_times = [t for t in receipts.get(user_id, []) if created <= t <= reviewed]
        if sent_times:
            waits.append((reviewed - max(sent_times)).total_seconds())
    wait = {
        "n": len(waits), "median": wait_text(statistics.median(waits)) if waits else "—",
        "slow_1h": sum(1 for w in waits if w > 3600), "slow_12h": sum(1 for w in waits if w > 12 * 3600),
        "max": wait_text(max(waits)) if waits else "—",
    }

    # the packs chosen and no receipt, the person gone: the payment way's biggest hole
    left = []
    for user_id, d in by_user.items():
        for when, coins, _ in d.get(ev.PACK_CHOSEN, []):
            if at - when < ABANDONED_AFTER:
                continue
            later = [t for t, _, _ in d.get(ev.RECEIPT_SENT, []) if t >= when] + \
                    [t for t, _, _ in d.get(ev.PAY_CANCELLED, []) if t >= when]
            if not later:
                left.append((user_id, when, coins))
    left.sort(key=lambda x: x[1], reverse=True)
    return {
        "saw": len(saw), "chain": chain_rows, "taps": taps, "cancels": cancels, "receipts": receipts_n,
        "packs": pack_rows, "reasons": reason_rows, "rejected": len(rejected), "wait": wait,
        "left": left, "left_total": len(left),
    }


# --- the page --------------------------------------------------------------------------------------------------


async def overview(session, at: datetime, days: int, source: str | None) -> dict:
    admins = settings.admin_ids
    began = await step_stats.tracking_start(session)
    out = {"days": days, "source": source, "began": began, "began_str": insights.fmt(began) if began else None}
    if began is None:
        return {**out, "empty": True}
    window = max(at - timedelta(days=days), began)
    people = await step_stats.user_steps(session, admins, window, at, source)
    cohort = await step_stats.cohort(session, admins, window, at, source)
    approved = await step_stats.approved_users(session, admins, window, at, source)
    last = await step_stats.last_steps(session, admins, window, at, source)
    for u in cohort:
        people.setdefault(u, {})

    way_in = funnel(WAY_IN, people, approved)
    pay_base = {u for u, f in people.items() if any(k in f for k in PAYMENT_STEPS) or u in approved}
    pay_way = funnel(PAY_WAY, people, approved, only=pay_base)

    never_checked = {u for u, f in people.items() if _checks(f) == 0}
    paid_never = {u for u, f in people.items() if ev.REPORT_DELIVERED in f and u not in approved}
    no_pack = {u for u, f in people.items()
               if (ev.PAYWALL in f or ev.PACKS_VIEW in f) and ev.PACK_CHOSEN not in f and ev.RECEIPT_SENT not in f
               and u not in approved}
    sample_ids = sorted(never_checked | paid_never | no_pack)
    name_of = await step_stats.names(session, sample_ids[:2000])
    stopped = {
        "never_checked": stops(last, never_checked, at, name_of),
        "unpaid": stops(last, paid_never, at, name_of),
        "no_pack": stops(last, no_pack, at, name_of),
    }

    steps = await step_stats.payment_steps(session, admins, window, at)
    decided = await step_stats.decided_payments(session, admins, window, at)
    receipts = await step_stats.receipt_times(session, list({d[0] for d in decided}), window - timedelta(days=2), at)
    pay = payment_view(steps, decided, receipts, at)
    left_ids = list({u for u, _, _ in pay["left"]})
    later = await step_stats.approved_after(session, left_ids, window)
    left_names = await step_stats.names(session, left_ids)
    pay["left"] = [{"id": u, "name": left_names.get(u, str(u)), "coins": c or "?", "when": insights.fmt(w),
                    "ago": insights.ago(w), "paid_later": u in later} for u, w, c in pay["left"][:LIST_PEOPLE]]
    pay["left_people"] = len(left_ids)
    pay["left_paid_later"] = len(later)

    survey = await step_stats.survey(session, admins, window, at)
    asked_names = await step_stats.names(session, [r[0] for r in survey["recent"]])
    survey_view = {
        "kinds": [{"kind": k, "label": step_labels.SURVEY_KINDS[k], "asked": survey["asked"].get(k, 0),
                   "answered": survey["answered"].get(k, 0),
                   "rate": pct(survey["answered"].get(k, 0), survey["asked"].get(k, 0)),
                   "reasons": [{"label": step_labels.SURVEY_REASONS.get(why, why), "n": n,
                                "share": pct(n, survey["answered"].get(k, 0))}
                               for why, n in sorted(survey["answers"].get(k, {}).items(), key=lambda kv: (-kv[1], kv[0]))]}
                  for k in step_labels.SURVEY_KINDS],
        "recent": [{"id": u, "name": asked_names.get(u, str(u)), "kind": step_labels.SURVEY_KINDS.get(k, k),
                    "reason": step_labels.SURVEY_REASONS.get(why, why), "ago": insights.ago(w)}
                   for u, k, why, w in survey["recent"]],
        "asked": sum(survey["asked"].values()), "answered": sum(survey["answered"].values()),
    }
    friction = await step_stats.friction(session, admins, window, at)
    for f in friction:
        f["label"] = step_labels.FRICTION.get(f["why"], f["why"] or "—")
    buttons = await step_stats.top_buttons(session, admins, window, at)
    for b in buttons:
        b["label"] = step_labels.step(b["event"])

    return {
        **out, "empty": False, "window": insights.fmt(window), "cohort": len(cohort), "way_in": way_in,
        "pay_way": pay_way, "pay_base": len(pay_base), "stopped": stopped, "pay": pay, "buttons": buttons,
        "friction": friction, "survey": survey_view,
        "left_out": await _left_out(session),
        "recorded": await step_stats.counts(session, window),
    }


async def _left_out(session) -> dict:
    from db import crud  # noqa: PLC0415

    return await crud.analytics_left_out(session, settings.admin_ids)


def source_options(keys: list) -> list[dict]:
    """The source filter's choices: every source in use, the panel's name for each."""
    seen = {signup_source.key(k) for k in keys}
    return sorted(({"key": k, "label": signup_source.label(None if k == signup_source.UNKNOWN else k)} for k in seen),
                  key=lambda o: (o["key"] == signup_source.UNKNOWN, o["label"]))


@router.get("/steps", response_class=HTMLResponse)
async def steps_page(request: Request, days: str = str(DEFAULT_DAYS), src: str | None = None):
    if (r := _admin_only(request)) is not None:
        return r
    days = int(days) if days.isdigit() and int(days) in PERIODS else DEFAULT_DAYS  # anything else: the default
    src = src if src and (src == signup_source.UNKNOWN or len(src) <= 64) else None
    async with get_session() as session:
        data = await overview(session, now(), days, src)
        options = source_options(await step_stats.sources_in_use(session, settings.admin_ids))
    return _templates().TemplateResponse(request, "steps.html", {
        "active": "steps", "d": data, "periods": PERIODS, "options": options, "src": src,
    })
