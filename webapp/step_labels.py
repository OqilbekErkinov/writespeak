"""The panel's words for the steps in `user_events` (bot/utils/events.py): "tap:writing:task1" is "Writing
Task 1 ni tanladi", the FSM state "WritingStates:awaiting_answer" is "Writing: javob kutilmoqda". Admin texts
are Uzbek only. A step the table does not know is shown by its key, so a new button never disappears from the
page - it just waits for a nicer name. No imports: the panel's other modules and the tests use it freely.
"""
from __future__ import annotations

STEPS = {
    "start": "/start bosdi",
    "lang_picked": "Tilni tanladi",
    "onboarded": "Xush kelibsiz xabarini oxirigacha ko'rdi",
    "check_start": "Tekshiruvni boshladi",
    "report_delivered": "Hisobotni oldi",
    "report_undelivered": "Hisobot yetib bormadi",
    "check_stopped": "Tekshiruv to'xtadi (coin qaytdi)",
    "paywall": "Coin yetmadi — paketlar ko'rsatildi",
    "packs_view": "Paketlar ro'yxatini ochdi (Hisobim)",
    "pack_chosen": "Paket tanladi (karta raqami ko'rsatildi)",
    "receipt_sent": "Chek yubordi",
    "pay_cancelled": "To'lovni bekor qildi",
    "nudge_sent": "Eslatma yuborildi",
}

MENUS = {
    "writing": "✍️ Writing", "speaking": "🎙 Speaking", "practice": "📝 Practice", "my_works": "📂 My Works",
    "vocab": "📚 Lug'at", "account": "👤 Hisobim", "group": "🏫 Guruh", "support": "💬 Admin bilan aloqa",
}

TAPS = {
    "lang_onboard": "Tilni tanlash tugmasi", "lang_change": "Tilni o'zgartirdi",
    "entry:writing": "Boshlash: Writing", "entry:speaking": "Boshlash: Speaking", "smart": "Aqlli kirish tugmasi",
    "writing:task1": "Writing Task 1 ni tanladi", "writing:task2": "Writing Task 2 ni tanladi",
    "writing:menu": "Writing menyusiga qaytdi", "writing:no_chart": "Grafiksiz tekshirishni tanladi",
    "writing:check_as_is": "«Shundayligicha tekshir» ni bosdi", "writing:length_ok": "«Javob to'liq» ni bosdi",
    "writing:switch_section": "Boshqa Task ga o'tkazdi", "confirm_text": "Matnni tasdiqladi", "edit_text": "Matnni tahrirlashni bosdi",
    "speaking:part1": "Speaking Part 1 ni tanladi", "speaking:part2": "Speaking Part 2 ni tanladi",
    "speaking:part3": "Speaking Part 3 ni tanladi", "speaking:menu": "Speaking menyusiga qaytdi",
    "speaking:mode:each": "Rejim: savolma-savol", "speaking:mode:one": "Rejim: bitta yozuv",
    "speaking:finish": "«Hozir baholash» ni bosdi", "speaking:rec:finish": "Yozuvni tugatdi",
    "practice:module": "Practice bo'limini tanladi", "practice:q": "Practice savolini ochdi",
    "practice:rand": "Practice: tasodifiy savol", "practice:page": "Practice sahifasini almashtirdi",
    "practice:kinds": "Practice: savol turlari", "practice:new": "Practice: yangi savol", "practice:next": "Practice: keyingi savol",
    "practice:menu": "Practice menyusiga qaytdi",
    "acc:home": "Hisobim", "acc:topup": "Hisobni to'ldirishni ochdi", "acc:topup:st": "Talaba paketlarini ochdi",
    "acc:topup:ce": "Markaz paketlarini ochdi", "acc:gift": "Sovg'a qilishni ochdi", "acc:hist": "Tarixni ochdi",
    "acc:stats": "Statistikani ochdi", "acc:lang": "Til sozlamasini ochdi", "acc:nudges": "Eslatma sozlamasi",
    "buy": "Paket tugmasini bosdi", "giftbuy": "Sovg'a paketini bosdi", "pay_cancel": "To'lovni bekor qilish tugmasi",
    "pay_resend": "«Chekni qayta yuborish» ni bosdi",
    "nav:main": "Asosiy menyuga qaytdi", "chk:retry": "«Qayta urinish» ni bosdi",
    "vocab:menu": "Lug'at menyusi", "vocab:start": "Lug'atni takrorlashni boshladi", "vocab:test": "Lug'at testini boshladi",
    "mywork:menu": "Ishlarim", "mywork:history": "Ishlar tarixi", "mywork:dl": "Hisobotni yuklab oldi",
    "support:write": "Adminga yozishni bosdi", "share": "Ulashish tugmasi",
    "gr:home": "Guruh menyusi", "gr:member": "Guruh a'zosi menyusi",
}

MESSAGES = {
    "text": "Matn yubordi", "photo": "Rasm yubordi", "voice": "Ovozli xabar yubordi", "audio": "Audio yubordi",
    "document": "Fayl yubordi", "video": "Video yubordi", "video_note": "Video-xabar yubordi",
    "sticker": "Stiker yubordi", "contact": "Kontakt yubordi", "location": "Joylashuv yubordi",
}

COMMANDS = {"start": "/start", "menu": "/menu", "cancel": "/cancel", "help": "/help"}

STATES = {
    "WritingStates:awaiting_prompt": "Writing: savol yuborishni kutmoqda",
    "WritingStates:confirming_prompt": "Writing: savolni tasdiqlayapti",
    "WritingStates:confirming_section": "Writing: boshqa Task ga o'tishni hal qilyapti",
    "WritingStates:awaiting_chart": "Writing: grafik rasmini kutmoqda",
    "WritingStates:awaiting_answer": "Writing: javob yuborishni kutmoqda",
    "WritingStates:confirming_answer": "Writing: javobni tasdiqlayapti",
    "WritingStates:confirming_recheck": "Writing: qayta tekshirishni hal qilyapti",
    "WritingStates:confirming_length": "Writing: qisqa javobni tasdiqlayapti",
    "WritingStates:processing": "Writing: baholanmoqda",
    "WritingStates:failed": "Writing: tekshiruv to'xtagan",
    "SpeakingStates:awaiting_question": "Speaking: savol kutmoqda",
    "SpeakingStates:confirming_question": "Speaking: savolni tasdiqlayapti",
    "SpeakingStates:choosing_mode": "Speaking: rejim tanlayapti",
    "SpeakingStates:awaiting_answer": "Speaking: javob yozishini kutmoqda",
    "SpeakingStates:awaiting_recording": "Speaking: yozuv kutmoqda",
    "SpeakingStates:confirming_split": "Speaking: bo'linishni tasdiqlayapti",
    "SpeakingStates:awaiting_split_fix": "Speaking: bo'linishni tuzatmoqda",
    "SpeakingStates:processing": "Speaking: baholanmoqda",
    "SpeakingStates:failed": "Speaking: tekshiruv to'xtagan",
    "PaymentStates:awaiting_receipt": "To'lov: chek yuborishni kutmoqda",
    "SupportStates:writing": "Admin bilan yozishmoqda",
}


def step(event: str) -> str:
    """The panel's name for a step key ("tap:writing:task1" -> "Writing Task 1 ni tanladi")."""
    if event in STEPS:
        return STEPS[event]
    kind, _, rest = event.partition(":")
    if kind == "menu":
        return "Menyu: " + MENUS.get(rest, rest)
    if kind == "tap":
        if rest in TAPS:
            return TAPS[rest]
        # a button with ids behind it ("vocab:ans", "gr:stu"): its first word's family, else the key itself
        return "Tugma: " + rest
    if kind == "msg":
        return MESSAGES.get(rest, "Xabar yubordi (" + rest + ")")
    if kind == "cmd":
        return COMMANDS.get(rest, "/" + rest)
    return event


def state(name: str | None) -> str:
    """Where in a flow a message arrived ("WritingStates:awaiting_answer" -> "Writing: javob yuborishni kutmoqda");
    "—" for no flow."""
    if not name:
        return "—"
    return STATES.get(name, name)
