"""DAN.OS settings loaded from environment variables."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Build identity. One constant, updated per round — /health/live and /start
# read it instead of carrying a hardcoded round number that goes stale.
APP_VERSION = "r16"
APP_RELEASE = ("R19 — гроші з monobank: вебхук, пейджер на годинник, бриф, /money, MCP")
SCANNER_BUILD = 2   # app.core.secret_policy.SCANNER_VERSION, surfaced in /health


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    telegram_bot_token: str = ""
    webhook_secret: str = ""
    owner_telegram_id: int = 0
    database_url: str = ""
    railway_public_domain: str = ""  # injected by Railway

    # Round 1: providers
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    extractor: str = "haiku"  # haiku | mock
    transcriber: str = "openai"  # openai | mock
    model_extract: str = "claude-haiku-4-5"
    stt_model: str = "gpt-4o-mini-transcribe"
    tz_name: str = "Europe/Kyiv"

    # Round 2: Google + rituals
    google_client_id: str = ""
    google_client_secret: str = ""
    cred_key: str = ""  # Fernet key for encrypting stored OAuth tokens
    brief_time: str = "07:30"
    checkin_time: str = "21:30"

    # Round 3a: knowledge base + digest
    embedder: str = "openai"  # openai | mock
    embed_model: str = "text-embedding-3-small"
    digest_times: str = "13:00,18:30"
    weekly_time: str = "19:00"  # Sunday coverage report

    # Full chat engine (agentic: model reaches for data via tools)
    chat_model: str = "claude-opus-5-6"  # set "mock" or empty to disable
    chat_effort: str = "high"  # adaptive-thinking effort (sonnet 5+)
    chat_thinking_budget: int = 1500  # budget-style thinking (opus 4.x)
    chat_history_window: int = 24
    web_search_max_uses: int = 3

    # Round 4: Mini App + TravelON pulse
    webapp_max_age: int = 3600  # initData freshness window, seconds
    travelon_token: str = ""  # full-access report token — secret, never logged

    # Round 4b: voice replies (TTS)
    tts_model: str = "gpt-4o-mini-tts"
    tts_voice: str = "ash"
    tts_max_chars: int = 600  # longer replies stay text-only

    # TravelON owner pack: daily debt alert (empty string disables)
    travelon_sync_time: str = "04:30"  # nightly order-cache warm-up
    debt_alert_time: str = "10:00"

    # Round 7: English coach. A single daily nudge, and only when the
    # day was actually missed — a reminder that fires after a finished
    # session is how a habit tracker gets muted. Empty disables it.
    english_time: str = "20:00"

    # R8: home power status. Deye Cloud mails «grid lost / restored» per
    # station; DAN.OS turns them into ONE pinned status card (personal domain,
    # deterministic, no model). Empty POWER_MAIL_FROM disables the job.
    power_mail_from: str = "noreply@deye.cloud"
    power_poll_seconds: int = 120
    power_debounce_minutes: int = 3   # blinks shorter than this never push
    power_push: bool = True           # silent push on a settled change
    # R11: chat for the power dashboard (card, pushes, reports). Empty = the
    # owner's private chat; /power_here in a chat overrides this.
    power_chat_id: str = ""
    # R15: GET /widget/power for the Android Home screen widget — public by
    # the owner's decision (DECISIONS 2026-12-19); false answers 404.
    widget_power_public: bool = True
    # R12: Ajax hub → SIA DC-09 receiver (TCP, behind a Railway TCP proxy).
    sia_port: int = 7700                 # 0 disables the receiver
    sia_zones: str = ""                  # «3:Вхідні двері,5:Рух кухня»
    # R8 stage 2 (optional): Deye Cloud OpenAPI for battery / PV / load and
    # «inverter offline». All four must be set; the token lives in memory only.
    deye_app_id: str = ""
    deye_app_secret: str = ""
    deye_email: str = ""
    deye_password_sha256: str = ""
    deye_base_url: str = "https://eu1-developer.deyecloud.com/v1.0"
    deye_offline_minutes: int = 20
    # R8.2: energy features on top of the Deye API.
    # Usable battery per station (name:kWh, names as in Deye Cloud).
    power_battery_kwh: str = "дом:32,баня:10"
    power_battery_min_soc: int = 10          # inverter cut-off, for runtime math
    # Stations whose SOC the inverter estimates from voltage (no BMS link):
    # shown as «≈», never used to control charging.
    power_voltage_soc: str = "баня"
    power_low_soc: str = "30,15"             # outage alerts; the last one rings
    power_tariff_uah: float = 4.32           # household tariff, UAH/kWh (day zone)
    # R10: two-zone meter — night 23:00–07:00 at 0.5 of the tariff. Set the
    # night price equal to the day one if the meter is single-zone.
    power_tariff_night_uah: float = 2.16
    power_night_from: int = 23
    power_night_to: int = 7
    energy_month_report_hour: int = 10       # monthly report on the 1st
    energy_report_time: str = "21:00"        # daily energy report; empty = off
    power_surplus_kw: float = 3.0            # «battery full, sun to spare» push
    power_alerts_minutes: int = 10           # inverter alarm polling
    # R13: three-phase station → names of its phases (load side), e.g. the
    # neighbour on L2. «station:Lx=name,…;station2:…». Empty = no phase view.
    power_phases: str = "дом:L2=Сусід,L3=Будинок"
    # R14 smart charging (owner, 05.12.2026): floor while the grid is there,
    # soft start after an outage («kW:minutes,…,steady kW»), the voltage
    # below which a step up waits, and the station it applies to.
    # R14.5: battery temperature alarms (°C) — LiFePO4 should not charge near
    # 0 °C; above ~45 °C it ages fast. Back to normal with a 2 °C margin.
    battery_temp_cold: float = 5.0
    battery_temp_hot: float = 45.0
    smartcharge_station: str = "дом"
    smartcharge_floor_soc: int = 60
    smartcharge_ramp: str = "2:30,4:30,6"
    smartcharge_min_volt: float = 207.0
    precharge_max_hours: int = 6
    # R9: token & cost meter — one owner alert a day above this spend (USD).
    usage_alert_usd_day: float = 5.0

    # R8.1: TravelON booking feed — a daily digest instead of ~40 «бронювання
    # готове» e-mails, plus alerts on exceptions only. Empty time disables
    # the digest; interval 0 disables the alerts. Thresholds compare an
    # APPROXIMATE EUR value (EUR, USD); other currencies never trigger them.
    # Each digest covers the time since the previous slot, plus the day so far.
    # OFF by the owner's request 30.12.2026 (he reads the dashboards); it was
    # "12:00,15:00,18:00,21:00,00:00". /bookings and the alerts stay.
    bookings_digest_times: str = ""
    bookings_digest_grace_min: int = 50  # a slot missed by more is skipped
    bookings_alert_interval_min: int = 10
    bookings_alert_hours: str = "08:00-22:00"  # Kyiv; no pushes at night
    bookings_alert_big_eur: float = 5000
    bookings_alert_group: int = 8
    bookings_alert_lastminute_days: int = 3
    bookings_alert_cancel_eur: float = 3000

    # R16: attention bus — one place decides what reaches the owner's wrist.
    # The PAGER chat is the only chat that should vibrate the Garmin (a group
    # with the bot; /pager_here inside it overrides this). Empty = private chat.
    attention_chat_id: str = ""
    attention_quiet: str = "23:00-07:30"   # Kyiv; P1 held, P0 still rings
    attention_p1_cap: int = 15             # P1 pages a day; beyond → P2
    attention_repeat_min: int = 5          # P0 repeats until ✅ …
    attention_repeat_max: int = 2          # … at most this many times
    # R16: Garmin Connect (unofficial API, library garminconnect ≥ 0.3).
    # GARMIN_TOKENS (JSON from scripts/garmin_tokens.py) or email + password;
    # the refreshed tokens are kept Fernet-encrypted in app_state.
    garmin_email: str = ""
    garmin_password: str = ""
    garmin_tokens: str = ""
    garmin_sync_min: int = 60              # regular sync; 0 disables Garmin
    garmin_morning: str = "05:30-11:30"    # every 10 min until last night lands
    garmin_backfill_days: int = 90
    coach_plan_time: str = "19:30"         # R17b Sunday: next week's training plan
    # R16: Railway fleet watch — account token (Workspace = No workspace).
    railway_api_token: str = ""
    fleet_poll_min: int = 5                # 0 disables
    fleet_ignore: str = ""                 # service names to skip, comma-separated

    # R19: monobank (personal API). MONO_TOKEN from api.monobank.ua — secret,
    # never logged; empty disables the whole module. Thresholds in UAH.
    mono_token: str = ""
    mono_sync_min: int = 60                # statement catch-up behind the webhook
    mono_backfill_days: int = 90
    mono_big_uah: float = 5000             # a debit this big → pager (P1)
    mono_income_uah: float = 10000         # an incoming payment this big → pager
    mono_new_merchant_uah: float = 2000    # first time at a merchant and this big → «перевір»
    mono_burst_n: int = 4                  # this many debits …
    mono_burst_min: int = 15               # … within this many minutes → «перевір»
    # Read-only MCP endpoint /mcp/money/<key> for Claude. Empty = off (404);
    # at least 24 characters. Set by the owner in Railway, never in chat.
    money_mcp_key: str = ""

    # Cowork knowledge channel: enables POST /admin/ingest when set
    admin_token: str = ""

    # Full-Drive indexing cap per account per run (/drive_all)
    drive_index_max: int = 300

    # R6.1A: autonomous wiki compilation is OFF by default. Compilation is a
    # provider call over stored sources, so it stays opt-in AND gated on a
    # completed local security scan — see app/core/security.py.
    auto_wiki_compile_enabled: bool = False

    # R6.1A.1 (owner decision): passwords in business tables are searchable
    # working data for this single-owner bot — the bot is meant to answer
    # «який логін/пароль до партнера X». Only HARD technical secrets (API keys,
    # OAuth/bearer tokens, private keys, session cookies, recovery codes, seed
    # phrases) are blocked from the knowledge base. Set true to also block
    # password values (the original, stricter R6.1A behaviour).
    quarantine_passwords: bool = False

    @property
    def public_url(self) -> str:
        return f"https://{self.railway_public_domain}" if self.railway_public_domain else ""

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url.split("?", 1)[0] if "?sslmode" in url else url


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
