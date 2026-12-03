"""A plea to check, typed where the task's question belongs (2026-12-03: "Please check/review the writing." was
kept as the question, and the essay then refused as off-question; another student typed "Tekshiring" as the essay).

Only a message that is nothing but such a plea counts: the whole text must match, so a real question - which
always says more than "check my essay" - is never turned away. Kept outside services/ai: the marking's cache
version is a hash of those files, and this changes no mark.
"""
from __future__ import annotations

import re

MAX_CHARS = 90  # a longer message is not just a plea

_HELLO = r"(?:(?:hi|hello|hey|dear\s+\w+|salom|assalomu\s+alaykum|привет|здравствуйте)\W+)?"

_PLEAS = (
    # English: "please check/review the writing", "can you check my essay", "check my writing task 2 please"
    r"(?:(?:please|pls|plz|kindly)\W+)?(?:(?:can|could|will|would)\s+(?:you|u)\s+)?(?:(?:please|pls|plz)\W+)?"
    r"(?:check|review|grade|mark|assess|rate|score|correct|evaluate)(?:\s*(?:/|&|and)\s*(?:check|review|grade|mark))?"
    r"(?:\s+(?:my|this|the|our))?(?:\s+(?:writing|essay|report|answer|work|task|it))?(?:\s+task)?(?:\s*[12])?"
    r"(?:\W+(?:please|pls|plz))?",
    # Uzbek: "tekshiring", "inshoni tekshirib bering", "iltimos baholab bering", "ko'rib bering"
    r"(?:iltimos\W+)?(?:(?:mana\s+)?(?:shu\s+|bu\s+|mening\s+)?(?:insho|javob|writing|essay|yozgan|yozuv|task)\w*"
    r"(?:\s*[12])?\W+)?(?:iltimos\W+)?(?:tekshir\w*|baholab|baholang\w*|ko['ʻ’`]?rib\s+ber\w*)"
    r"(?:\W+(?:ber\w*|ko['ʻ’`]?ring|iltimos))*",
    # Russian: "проверьте пожалуйста", "проверь мое эссе", "оцените работу"
    r"(?:пожалуйста\W+)?(?:проверьте|проверь|проверить|оцените|оцени)(?:\W+пожалуйста)?"
    r"(?:\s+(?:мо[ёе]|мою|мой|это|эту|этот))?(?:\s+(?:эссе|работу|задание|ответ|письмо))?(?:\W+пожалуйста)?",
)
_PLEA = re.compile(rf"^\W*{_HELLO}(?:{'|'.join(_PLEAS)})\W*$", re.IGNORECASE)


def asks_to_check(text: str | None) -> bool:
    """True when `text` is only a request to check the work - no question in it."""
    text = " ".join((text or "").split())
    return bool(text) and len(text) <= MAX_CHARS and _PLEA.match(text) is not None
