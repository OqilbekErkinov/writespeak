"""Central application configuration, loaded from environment variables / .env."""
from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Telegram ---
    telegram_bot_token: str
    admin_telegram_ids: str  # comma-separated, parsed via admin_ids property
    # No leading @ - used to build referral links (bot/handlers/referral.py).
    telegram_bot_username: str = "bandzilla_bot"
    # Our Instagram and Telegram channel (the owner, 2026-11-16): on the story card, under its caption, and as
    # buttons under every report (bot/handlers/share.py, bot/keyboards/share_kb.py)
    instagram_username: str = "bandzilla_uz"
    telegram_channel: str = "bandzilla_uz"
    # Signs group/center invite links (bot/utils/group_invite.py); empty = the
    # bot token. Since the move to @bandzilla_bot (2026-10-17) it is the old
    # bot's token, so the links and QR codes handed out before keep working.
    invite_secret: str = ""
    # The previous bot (@writespeak_bot): bot/moved.py answers everyone there
    # with a link to this one. Empty = that service idles.
    moved_bot_token: str = ""

    # --- OpenAI ---
    # 2026-12-12: OpenAI retired gpt-5 and gpt-5-mini (404 "deprecated") - gpt-5.1 and gpt-5.4-mini replace them.
    # Verified against a live key on 2026-08-28: gpt-4o-audio-preview has been
    # fully retired (404 model_not_found); gpt-5 supports structured outputs
    # and vision; gpt-audio-1.5 is audio-capable but does NOT support
    # structured `response_format` (see services/ai/speaking_grader.py for
    # how that's worked around). Re-verify with a live key before changing
    # these again - this is the fastest-moving part of OpenAI's API surface.
    openai_api_key: str
    openai_model_grading: str = "gpt-5.1"
    # Book-style "Namuna" samples, writer style profiles and book-library
    # classification: a cheaper model is enough there (the grade itself stays
    # on openai_model_grading).
    openai_model_sample: str = "gpt-5.4-mini"
    openai_model_vision: str = "gpt-5.1"  # photos of essays and questions (OCR)
    # A Task 1 chart read into its data sheet (services/ai/visual_reading.py) - the owner, 2026-11-26: 24 Cambridge
    # 13-19 charts set against two expert readings, gpt-5 had 51 major misreadings (series mixed up on black
    # lines, maps' repeated features), gpt-6.2-sol with the fixed code 10, then 0 on the figures. About $0.065
    # per chart (no Flex tier) against gpt-5's $0.04.
    openai_model_chart: str = "gpt-6.2-sol"
    # Reasoning effort for OCR: transcribing a photo needs little reasoning, and
    # reasoning tokens are billed as output.
    openai_ocr_reasoning_effort: str = "low"
    # Reasoning effort for Writing grading (feedback, missed-errors pass,
    # model-answer self-check). Measured 2026-10-13 against the approved
    # report's 25 mistakes: "low" found 24/25 with the same bands as the
    # default, at about half the cost and time.
    openai_grading_reasoning_effort: str = "low"
    # Reasoning effort for reading a Task 1 chart into its data sheet - once per
    # check, and every other call uses its figures (services/ai/visual_reading.py).
    # "low" misread 3D bars by 2-5 points and ranked equal bars (report #62).
    openai_chart_reasoning_effort: str = "medium"
    # The Writing mistake filter (2026-10-26, the last prompt's A1): "medium" -
    # at "low" it kept correct English ("a renewed interest", "Malala Fund").
    openai_verify_reasoning_effort: str = "medium"
    # The Writing scoring runs: "low" until the low-vs-medium B4 experiment is
    # decided (academic lead + developer).
    openai_scoring_reasoning_effort: str = "low"
    # The grading calls (gpt-5: scores, feedback, missed-errors pass, checks) run
    # on OpenAI's Flex tier - half the token price, sometimes slower - and fall
    # back to the default tier when Flex is busy or takes longer than
    # openai_flex_timeout seconds (services/ai/openai_client.py). "" = default tier.
    openai_service_tier: str = "flex"
    openai_flex_timeout: float = 240.0
    # The default tier's own limit per call (it is the fallback, so never left at the SDK's 600 s x 3 tries).
    openai_default_timeout: float = 300.0

    # --- Running checks (bot/utils/check_guard.py, the 2026-11-15 audit) ---
    # The most checks graded at the same time - the server's safety cap; OpenAI's own rate limit for the
    # account usually decides first (bot/utils/capacity.py). Changed without a deploy on the panel's settings
    # page (Redis runtime:max_parallel_checks). The rest wait their turn on the live card.
    max_parallel_checks: int = 150
    # The database pool of each process (the bot's is raised in docker-compose.yml: 100+ checks at once)
    db_pool_size: int = 5
    db_max_overflow: int = 10
    # A check still running after this long is stopped: the student gets "try again", the coins go back.
    check_deadline_seconds: int = 15 * 60
    # At shutdown (a deploy) the running checks are waited for this long before the process exits -
    # docker-compose.yml's stop_grace_period for the bot must be longer.
    check_drain_seconds: int = 12 * 60
    openai_model_audio: str = "gpt-audio-1.5"
    openai_model_transcribe: str = "whisper-1"
    openai_embedding_model: str = "text-embedding-3-small"
    # Speaking model answers sent as voice messages (services/ai/tts.py).
    # Empty = no voice messages.
    openai_model_tts: str = "gpt-4o-mini-tts"
    openai_tts_voice: str = "coral"

    # --- Azure AI Speech: pronunciation assessment (services/ai/pronunciation.py) ---
    # Both empty = no assessment; the Speaking report then hides "Words to
    # practise" and "Intonation" and marks Pronunciation "(estimated)".
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    # The most Azure requests in flight at once, over every running check (2026-11-16: each Speaking check sends
    # ~4 at once, so launch volume on the free F0 tier brought 429s).
    azure_max_parallel: int = 8
    # One check's whole Pronunciation assessment at most this long: past it the check goes on with the
    # estimated band (as when Azure fails) instead of using up the check's deadline after OpenAI was paid.
    azure_timeout_seconds: float = 120.0
    # --- Watching the checks and what they cost (bot/utils/cost_guard.py, bot/utils/check_incidents.py) ---
    # One check's OpenAI cost over its kind's limit (USD) posts a 💸 card to 💰 Xarajatlar - to ⚠️ Xatolar as well
    # over twice the limit (2026-11-16, before the launch: measured Writing $0.13-0.24, a Speaking part
    # $0.18-0.62). The owner changes them on the panel's settings page (Redis runtime:cost_limits).
    cost_limit_writing_task1: float = 0.40
    cost_limit_writing_task2: float = 0.40
    cost_limit_speaking_part: float = 0.75  # Part 1, 2 or 3 on its own
    cost_limit_speaking_full: float = 2.00
    # The Tashkent day's OpenAI spend (USD, every category) the owner is warned about at 80% and at 100%
    daily_spend_cap_usd: float = 20.0
    # A check that took longer than this many minutes, from its hold to its end, is reported as slow
    slow_check_minutes: float = 8.0

    # --- Speaking model answers (services/ai/speaking_answers.py) ---
    # True = a session question that matches a book question exactly is answered
    # with the book's own answer. Off since 2026-10-14: book content isn't
    # reproduced; books only lend an author's style. Turn on only for sources
    # you have permission to show.
    allow_book_answers_verbatim: bool = False

    # --- Database ---
    database_url: str
    database_url_sync: str = ""

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"
    marking_cache_enabled: bool = True  # the same text gets the same marks (services/ai/result_cache.py)

    # --- Storage ---
    file_storage_path: str = "./data/storage"
    books_path: str = "./data/books"

    # --- Coins & payments (bot/utils/coins.py: what each check and pack costs) ---
    # Coins every new user gets once, on signup.
    welcome_coins: int = 8
    # Re-engagement reminders (bot/utils/nudges.py, 2026-11-16, approved by the owner): a student who has not
    # used the free check gets one message nudge_signup_first_hours and one nudge_signup_second_hours after
    # signup; one whose last check was nudge_lapsed_first_days / nudge_lapsed_second_days ago gets one each,
    # with their weakest criterion. Only between nudge_from_hour and nudge_to_hour Tashkent time, never in a
    # test window or a pause, at most nudge_per_second messages a second. false switches them off.
    nudges_enabled: bool = True
    nudge_signup_first_hours: int = 24
    nudge_signup_second_hours: int = 72
    nudge_lapsed_first_days: int = 7
    nudge_lapsed_second_days: int = 14
    # A step whose time came while the bot slept (quiet hours, a deploy) may still go this long after it; later
    # it is skipped - so nobody gets a "24 h" message on day 5, or two steps at once.
    nudge_late_hours: int = 48
    nudge_from_hour: int = 10
    nudge_to_hour: int = 20
    nudge_per_second: float = 15.0
    nudge_every_minutes: int = 10  # how often the due reminders are looked for
    nudge_min_gap_hours: int = 20  # two reminders to one student at least this far apart
    nudge_skip_active_minutes: int = 60  # a student using the bot right now is not interrupted (tried later)
    # The one-tap payment survey (bot/utils/surveys.py, 2026-12-02): "what got in the way?" for a student who
    # chose a pack and sent no receipt, or saw the paywall and chose none - asked survey_after_hours later
    # (and only for steps up to survey_max_age_hours old), at most once per survey_repeat_days days, with the
    # reminders' rules (hours, opt-out, gap). The question after a cancelled pack goes at once. false: none.
    survey_enabled: bool = True
    survey_after_hours: float = 3.0
    survey_max_age_hours: float = 48.0
    survey_repeat_days: int = 14
    survey_max_per_round: int = 40
    # Text sent outside any flow that looks like an essay - this many words or more, English (bot/handlers/
    # fallback.py's smart entry): "Task 1 or Task 2?", the text kept as the answer.
    smart_entry_min_words: int = 60
    # Coins the inviter and the invited user each get on the invited user's
    # first approved purchase.
    referral_coins: int = 5
    # So'm one coin is worth at the smallest pack's price - for revenue
    # estimates and "= N so'm" hints.
    coin_price: int = 1000
    # Card shown to students for the manual top-up flow (bot/handlers/payments.py).
    payment_card_number: str = "0000 0000 0000 0000"
    payment_card_holder: str = "F.I.Sh."
    # Test window - see the checks_only_for_ids property. Empty = off.
    checks_only_for: str = ""
    # Encrypts the nightly backup sent to the admins' group (deploy/backup/offsite.sh); the owner sees it in
    # the panel (Sozlamalar -> Zaxira) and keeps a copy off the server.
    backup_passphrase: str = ""
    # So'm per US dollar for the admins' group's cost figures (bot/utils/crm.py)
    # when the Central Bank's daily rate can't be fetched.
    usd_uzs_rate: float = 11800.0

    # --- Vocabulary bank (bot/handlers/vocabulary.py) ---
    # Tashkent hour (0-23) of the daily "words to review" reminder
    # (bot/utils/vocab_reminders.py); -1 switches the reminders off.
    vocab_reminder_hour: int = 20

    # --- Web admin panel (webapp/main.py) ---
    # Single shared login, not tied to Telegram accounts - see webapp/main.py's
    # module docstring. Served as https://admin.bandzilla.uz via the host's
    # nginx (TLS from certbot) since 2026-10-06; the container port is only
    # published on 127.0.0.1 (docker-compose.yml).
    web_admin_username: str = "admin"
    web_admin_password: str = "change-me"
    web_session_secret: str = "change-me-too"
    # Session cookie only sent over HTTPS - true in production, false for a
    # local http:// run (otherwise login can't stick).
    web_cookie_secure: bool = False
    # Two-step sign-in (bot/utils/second_factor.py, 2026-11-16): after the password, a code from the bot in the
    # login's own Telegram. false only as a break-glass (Telegram unreachable and no recovery code at hand):
    # set WEB_2FA=false in .env and restart admin_web.
    web_2fa: bool = True
    # The panel's address in the admins' reminders (bot/utils/admin_reminders.py, 2026-11-16): a payment waiting
    # for a decision, a support message waiting for an answer.
    panel_url: str = "https://admin.bandzilla.uz"
    # Teachers' web cabinet (webapp/cabinet.py), e.g. https://bandzilla.uz/cabinet
    # - the bot's "Web-kabinet" button signs them in there. Empty = button hidden.
    cabinet_base_url: str = ""

    @property
    def checks_only_for_ids(self) -> set[int]:
        """A test window (CHECKS_ONLY_FOR, comma-separated Telegram IDs): while
        set, only these users and the admins can start checks - free of charge -
        and everyone else's coins and subscriptions are kept but
        paused (bot/utils/quota.py). Empty = normal operation."""
        return {int(x.strip()) for x in self.checks_only_for.split(",") if x.strip()}

    @property
    def admin_ids(self) -> set[int]:
        return {int(x.strip()) for x in self.admin_telegram_ids.split(",") if x.strip()}

    @property
    def storage_dir(self) -> Path:
        p = Path(self.file_storage_path)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def books_dir(self) -> Path:
        p = Path(self.books_path)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def sample_library_dir(self) -> Path:
        """The model-answer library (index.json, embeddings.json, styles/),
        next to the books so it sits on the same mounted volume."""
        p = Path(self.books_path).parent / "sample_library"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def calibration_dir(self) -> Path:
        """The Writing scorer's anchors and Task 1 overview patterns
        (services/ai/writing_anchors.py) and the calibration data behind
        them - book text, so on the data volume, never in the repo."""
        return Path(self.books_path).parent / "calibration"


settings = Settings()
