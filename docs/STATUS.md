# STATUS

_Last verified: 2026-12-27 against Railway deployments and logs for
20–27.12. Production runs `e296c3c` (R16–R19, R18.2, chat on Opus 5.6), no
failed deployment in the week. Not verified live: the pager on the owner's
wrist (on 20.12 the phone did not show the pager group's notifications) and
the Ajax hub (R12: no message from the hub since 03.12)._

## Booking digests off: CODE COMPLETE 2026-12-30

The scheduled «📊 Заявки …» messages (R8.1) are disabled by default at the
owner's request (`BOOKINGS_DIGEST_TIMES` empty). `/bookings` and the order
alerts are unchanged. At start the log says `bookings digest: off`.

## R20 — reliable alerts: CODE COMPLETE 2026-12-27

- `app/core/attention.py`: an event is stored as `pending` before the send
  and leaves that state only when Telegram accepted it. The tick retries
  (30 s → 15 min pause) for 24 h; P0 repeats and the quiet-hours summary are
  owed until sent; a pager that keeps refusing falls back to the private chat;
  a page more than 10 min late says when the event happened.
- `bot._post_and_offer`, `main._alert_owner`: a home message (power, Ajax,
  inverter, provider) that could not be posted is carried by the bus.
- `bookings.poll_alerts(deliver=…)`: orders are marked as announced after the
  send. Last-minute departures and first orders of an agency no longer page;
  the digest lists them («⏱ Виїзд протягом 3 днів», «🌱 Нові агенції»).
- `GET /watch/face` schema 3: `al` / `ak` / `ac` = level, topic word and count
  of unread pages; the face draws «▲ ЗАЯВКА +1» above the date.
- Tests: `tests/test_r20_reliable_alerts.py`. No migration.

## R18.2 — watch «ЗАЯВКИ» counted as the Travelon dashboard: CODE COMPLETE 2026-12-21

Hotfix to R18.1. The face showed 32 while the dashboard showed 23 (+ 6
cancellations): the watch counted every order created today except tests
and rebooking copies. Now `watch_face.counts_as_order` mirrors the
dashboard's «Заявки» (dashboard-travelon `analytics.agg`): booked (not
cancelled, not «Not confirmed») with a hotel country; tests out, rebooking
copies in. A week ago and the plan curve are counted «as it looked then»
(cancelled after that day still counts). The plan curve carries `cv: 2`, so
today's old curve is rebuilt. Each sales refresh logs
`watch_face: orders today all=… orders=… cancelled=… not_confirmed=…
no_country=… test=…` (counts only) to check against the dashboard.

## R19 — money from monobank: CODE COMPLETE 2026-12-21

`app/core/money.py` + `app/webapp/money_routes.py`, table
`mono_transactions` (migration b0c1d2e3f4a5). monobank personal API with
`MONO_TOKEN`: webhook `/mono/hook/<derived secret>` (registered by the bot
itself), statement catch-up and a 90-day back-fill at one call a minute,
balances from client-info, rates from /bank/currency. Pager alerts
`money.big` (P1), `money.income` (P1), `money.suspicious` (P0). Morning
brief «💳 Гроші». `/money`, `/money ops`, `/money sync`, `/money budget N`.
Chat tool `money_mono` (personal only) and MCP `/mcp/money/<MONEY_MCP_KEY>`
(tools `money_overview`, `money_query`). Tests `tests/test_r19_money.py` (18, incl. the Codex review fixes of #7: a failed statement window stays queued, a settled hold takes the final amount, state writes are serialized, the last-month comparison is clamped, the chat tool trims operations instead of failing).

## R18.1 — watch face v2 (plan-fact, health half-ring, HR, steps, weather): CODE COMPLETE 2026-12-21

Owner ask 21.12 after a day with v1. The face now has two half-rings instead
of one ring: left = Body Battery (length) in the colour of the health tier
(the training verdict made worse by the doctor's signals: P1 → red, P2 →
yellow), right = Travelon sales today against the day's plan with a white
tick where the day should be by now (green on pace, yellow up to 20 % behind,
red worse, blue while the pace is unknown). New on the watch itself, no
server: heart rate, steps (green at the goal), outside temperature + a
weather icon from Garmin's weather, Kyiv time at the bottom when the watch
is in another time zone. Server `GET /watch/face` schema `v: 2` adds `hl`,
`fl`, `sp`, `se`, `koff` (v1 builds ignore them). The plan (`sp`) is the
typical same weekday — the average of the last 4 same weekdays, hour by
hour, refreshed once a day in the background — times a growth factor, or a
fixed number: `/watch plan`, `/watch plan 35`, `/watch plan +15%`,
`/watch plan auto`. Tests `tests/test_r18_watch_face.py` (8).

## R18 — fenix 7 watch face (Connect IQ): CODE COMPLETE 2026-12-20

`watchface/` (Monkey C, product `fenix7`, API ≥ 3.3): time and date, the
day's verdict as the colour of the outer ring + a word (МОЖНА / ЛЕГКО /
ПАУЗА, grey when unknown or older than 2 h), live Body Battery from the
watch's own sensor history + this morning's value, Travelon sales today so
far with the change against the same time a week ago and ≈ EUR, the time of
the data and the watch battery. A background service fetches
`GET /watch/face` through the phone every 15 min (5 min while pairing).
Pairing: the watch makes its own random key; the server answers an unknown
key with a 6-digit code the face shows; `/watch 123456` in the bot makes that
key the only one (`/watch off` revokes). Server: `app/core/watch_face.py`
(numbers only, verdict cached 5 min, sales 10 min), route in
`app/webapp/routes.py`, `trainer.day_verdict` shared with the morning card.
Build: GitHub Actions `.github/workflows/watchface.yml` → release
`watchface-build` with `DanOS.prg` + a simulator screenshot (checked: renders
Cyrillic and € on the fenix 7 fonts). Tests `tests/test_r18_watch_face.py` (5).

## R17c — Doctor: early warnings, labs, screening, month in review: CODE COMPLETE 2026-12-20

`app/core/doctor.py`: rule-based signals once a day after the night lands
(RHR +10 → P1 `health.alert`; RHR ≥ +5 two days with HRV below corridor,
sleep < 6 h 5 of 7, HRV below corridor 4 of 7, 28-day RHR trend +5 → P2
`health.flag`; night SpO2 < 92 % / min < 85 % on 3 of 7 nights → P1);
labs from a PDF / photo with «/lab» or «аналіз» → model extraction (text, or
the PDF / image itself) → `lab_results` (never the knowledge base), reply
with out-of-range values + previous value + a plain reading; screening
calendar by age / sex (done from lab names or `/checkup`); month in review on
the 1st after 10:00. Garmin day sync now reads night SpO2 (health_daily
spo2_avg / spo2_low). `/doctor`, `/checkup`, `/lab`; chat tool block
`doctor`. Migration `a9b0c1d2e3f4`. Tests `tests/test_r17c_doctor.py` (14).
Full suite with R17a–c: 604 passed (test_r61d deselected).

## R17b — Trainer: day verdict, weekly plan, workouts on the watch: CODE COMPLETE 2026-12-20

`app/core/trainer.py`: rule-based day verdict (readiness, HRV corridor, RHR vs
28-day median, sleep, yesterday's hard session, ACWR) appended to the morning
card against today's plan; Sunday `COACH_PLAN_TIME` (19:30) plan for next
week — model draft (chat model, JSON) or rule-based fallback, guardrails in
`validate` (≤ 6 sessions, ≤ 2 hard never on consecutive days, one a day,
volume ≤ +15 % + 30 min over the 28-day weekly average); preview + ✅ (policy
`workout.schedule`, L3) → Garmin upload_workout + schedule_workout, audited;
silent after-workout note per new activity (activities now synced hourly).
`/plan`, `/plan new`, callback `wp:`. Tests `tests/test_r17b_trainer.py`
(15, incl. the review fixes: zones with gaps, cap on real steps, atomic
approval, Sunday retry).

## R17a — Coach data from Garmin: CODE COMPLETE 2026-12-20

`app/core/fitness.py` (profile from user-settings, training status / loads /
ACWR, activities without names, weigh-ins), table `fitness_activities`,
health_daily columns weight_kg / vo2max / load_acute / load_chronic /
train_status (migration `f8a9b0c1d2e3`); synced from `health.tick` every 6 h
after a good wellness sync; `/coach` (+ `/coach sync`), `/coach_note`
(app_state `coach_intake`, secrets refused); chat tool `health_garmin` carries
a `fitness` block. Tests `tests/test_r17a_fitness.py` (11). Full suite: 575
passed (test_r61d deselected).

## R16 — Garmin readiness, health × workload, attention bus: CODE COMPLETE 2026-12-20

`app/core/attention.py` (bus P0–P3, pager chat, quiet hours, cap, P0
repeats, 🔕/⏸), `app/core/garmin.py` (garminconnect, encrypted tokens,
MFA), `app/core/health.py` (workload counts, morning card, analytics,
scheduler job), `app/core/fleet.py` (Railway watch); migration
`e7f8a9b0c1d2` (health_daily, attention_events); `/alerts`, `/pager_here`,
`/garmin`, `/garmin_code`, `/health`; brief + weekly blocks; chat tool
`health_garmin`; Mini App tab ⌚; producers wired: power card pushes, Ajax,
TravelON alerts, provider alerts. Tests `tests/test_r16_attention.py`,
`tests/test_r16_health.py`. Full suite: 564 passed (test_r61d deselected —
its date-dependent pair). Also fixed: the Mini App script did not parse
(«зв\'язку» in the ⚡ tab collapsed to a bare quote in the Python string),
so every tab hung on «Завантаження…»; pinned by `test_mini_app_script_parses`. NOT live until the owner sets GARMIN_* and
RAILWAY_API_TOKEN and creates the pager group (NEXT R16).

## R15 — Public power snapshot for the Android widget: CODE COMPLETE, PUSHED 2026-12-19

`app/core/power_widget.py` (pure `build` / `curve_points` + cached
`snapshot`), route `GET /widget/power` in `app/webapp/routes.py`, setting
`WIDGET_POWER_PUBLIC` (default true). Tests `tests/test_r15_power_widget.py`
(6). Full suite: 562 passed. See DECISIONS 2026-12-19.

## R14.8 — 1106000 «order sent» read as accepted: CODE COMPLETE 2026-12-10

`deye_api.call` returns the answer for code 1106000 with an orderId, so the
order is confirmed through GET /order/{id}. Test:
`test_tou_update_sends_colon_times_and_logs_deyes_reason`. NOT verified live.

## R14.7 — TOU times «HH:MM», Deye refusal reasons logged: DEPLOYED, VERIFIED LIVE 2026-12-10

Railway logs 10.12: from the owner's ✅ (05.12 20:40 UTC) tou/update was
refused with 2101015 «time format error» (slots sent as «0700»);
battery/parameter/update answered 1106000, which R14.7's log showed is
«order sent successfully» (R14.8). Deploy `036c597` (Railway `79a502db`
SUCCESS 17:30 UTC): 17:48 tou/update → 1106000 «order sent successfully»
with an orderId — the table was accepted.
`precharge.normalize` / `fmt_time` and `smartcharge.build_tou` now always
give «HH:MM»; `deye_api.tou_update` converts stored «0700» at the boundary;
`deye_api.call` logs Deye's `msg` + `connectionStatus` on refusals. Tests:
`test_tou_digit_style_is_read_but_written_with_colon`,
`test_tou_update_sends_colon_times_and_logs_deyes_reason`.

## R14 — Smart charging of Дом: CODE COMPLETE, PUSHED 2026-12-05

`app/core/smartcharge.py` (pure ramp / target / TOU builder + tick),
deye_api.battery_param / battery_config / order_state, readings carry
battery and per-phase grid voltage, `/smartcharge [off | skip | status]`,
sc: buttons, tick after the phase sheet. Tests `tests/test_r14_smartcharge.py`
(7). Nothing is written to the inverter until the owner's ✅.

## R13.6 — Phases sheet as a dashboard: CODE COMPLETE, PUSHED 2026-12-05

Layout 2 (`phase_sheet.build_layout / dashboard / layout_requests /
migrate`), tests `tests/test_r134_phase_sheet.py` (8). The live sheet
(created 05.12 19:25 UTC, 23 days synced) migrates on the next tick.

## R13.4 — Phases log in Google Sheets: CODE COMPLETE, PUSHED 2026-12-05

`app/core/phase_sheet.py` (create / push / sync, mocked Sheets API in
`tests/test_r134_phase_sheet.py`, 6); scope drive.file; policy phases.sheet
L3; `/phases_sheet [stop]`, ps: buttons; sync from power.tick after save.
Excel removed. Not yet live: needs the owner's reconnect + ✅.

## R13 — Phases of Дом (neighbour on L2): CODE COMPLETE, PUSHED 2026-12-05

`app/core/phases.py`; deye_api.phase_watts / parse_device_history /
device_frames; card line, 21:00 block, monthly report + .xlsx via power.tick;
`/phases [prev]` + ph: buttons. Tests `tests/test_r13_phases.py` (11). Full
suite 504 passed (test_r61d deselected: its 2 date-dependent failures are
pre-existing). Live 05.12 19:00 UTC: /device/history answers with endAt =
the day (406 frames ≈ every 3 min, epoch times, item {key, value, unit});
backfill 2 days/tick running; R10 curve fixed the same way (r13.2). Owner
check of the numbers pending (NEXT R13).

## R10 — Grid money by zone + monthly report: CODE COMPLETE, PUSHED 2026-11-29

`app/core/energy_money.py`; daily report rebuilt on it; monthly report via
power.tick; `/energy month | prev`. Tests `tests/test_r10_energy_money.py`
(7). Full suite 502 passed, 2 failed — the pre-existing test_r61d pair.

## R9 — Token & cost meter: CODE COMPLETE, PUSHED 2026-11-25

`app/core/usage.py`, hook in `provider_health.post`, table `token_usage`
(migration d4e5f6a7b8c9), `/usage [days]`, daily alert above $5. Tests:
`tests/test_r9_usage.py` (7). Full suite 495 passed, 2 failed — the
pre-existing date-dependent `test_r61d` pair.

## R8.2 — Energy on top of the power card: CODE COMPLETE, PUSHED 2026-11-23

Owner ask: «Роби все» on the list of inverter ideas. Batteries (owner,
23.11.2026): Дом — Felicity 2×16 kWh with BMS link; Баня — 4×2.5 kWh LiFePO4,
BMS NOT linked to the inverter (SOC estimated from voltage → shown «≈», never
controlled).

- `app/core/energy.py` (runs inside power.tick, own keys in power_state):
  runtime «вистачить/запас ~X год при Y кВт» per station; low-battery alerts
  during an outage at 30 % (silent) / 15 % (rings), once per outage; daily
  report at ENERGY_REPORT_TIME (21:00): generation, consumption, from/to grid,
  savings in UAH (own energy × POWER_TARIFF_UAH 4.32), hours without power,
  panel check (kWh per kWh/m² of Open-Meteo sun vs own median, 5-day
  calibration), capacity estimate from outage discharge (ΔSOC ≥ 20 %);
  surplus push (battery ≥ 97 %, installed kWp × irradiance − load ≥ 3 kW,
  09–17, cooldown 3 h); Deye inverter alarms every 10 min with Deye's own
  reason/solution translated by Haiku after a secret scan (first run records
  existing alarms silently).
- `app/core/precharge.py` + `/precharge [год] [станція] | stop`: grid
  pre-charge to 100 % by editing the inverter's time-of-use slots — preview +
  ✅ button (policy `inverter.control`, L3, audited), original table restored
  on time (3 tries, then an alert). Own app_state row with a row lock.
- `/energy [month]`, chat tool `home_power` (PERSONAL only, refused elsewhere),
  Mini App tab ⚡ Дім (personal domain): stations now + today's curve.
- `deye_api`: history (day / frames), station + device alarms, TOU read /
  update, order status; logs the field names of each endpoint once per
  process («deye shape …») to check against the swagger.
- Tests: `tests/test_r82_energy.py` (18). Full suite 477 passed, 2 failed —
  the pre-existing date-dependent `test_r61d` pair.
- NOT verified live yet: field names of station/history and alertList, TOU
  read format (precharge refuses anything it cannot parse).

## R7.1 — Rituals cannot be lost to markup: PUSHED 2026-11-23 (on top of R8.1)

2026-11-22: the 07:30 brief never arrived. A mail sender «Joyce Tours
<receivable@joyce-tours.net>» went into the brief unescaped, Telegram rejected
the HTML («can't parse entities: Unsupported start tag»), and the scheduler
rebuilt and resent the brief every tick from 07:30 to 13:07 Kyiv — at least
496 attempts, each one calling Calendar, Gmail and the TravelON report.

- **Escaping at the source.** Every string that did not come from our own code
  is escaped before it enters Telegram HTML: brief (event titles, mail
  senders and subjects, account labels, task titles), evening summary, memory
  candidates in the check-in, digest (the Haiku ranking AND the plain
  fallback), weekly report (open questions, Haiku suggestions, goal and habit
  titles), TravelON debt alert / pulse / weekly block (hotel and country
  names), reminder task titles. `briefs.h()` is the shared helper. (R8 / R8.1
  already escaped their own output.)
- **A net under it** (`app/telegram/safe_send.py`): ritual sends (the R8.1
  booking digest and alerts included), reminders and owner alerts go through
  `send_html()`. If Telegram still rejects the markup, the same message is
  resent once as plain text — Telegram's own tags removed, entities decoded,
  everything else (an email address in <>) kept. Other Telegram errors
  propagate unchanged. The R8 power card keeps its own send/edit path.
- **Backoff, a cap and one alert** (`scheduler.py`): after a failure the
  ritual pauses 5 → 15 → 60 → 60 min; the 5th failure in a day ends attempts
  until tomorrow and sends ONE owner message (ritual name + the manual command,
  never the error text). State in `app_state` as `ritual_fail_<key>` (JSON),
  so it survives restarts; a success clears it; a new day starts clean. Every
  failure is audited as `ritual.failed` (`retry` / `gave_up`). Covers the
  R8.1 `bookings_digest` ritual too; R8.1 interval jobs keep their
  claim-before-run rule.
- No migration (`app_state` is an existing key/value table). `APP_VERSION`
  is `r8.1.1`.
- Tests: `tests/test_r71.py` — 12 cases, driven by the real 22.11 sender: six
  hours of 30-second ticks against a broken brief make exactly 5 attempts and
  1 alert (the old code made ~700).

## R8 — Home power status (Deye): DEPLOYED 2026-11-23 (not verified live)

Owner ask (23.11.2026): Deye Cloud «відключення / відновлення мережі» mails are
noise in Telegram, but «чи є зараз світло» matters — one pinned card, «Зелений
вогонь ЕЛЕКТРО Є».

- `app/core/power.py` — deterministic, no model. Every 120 s reads
  `from:noreply@deye.cloud` in PERSONAL-domain Gmail accounts (archived mail
  included — a Gmail filter takes them out of the inbox), regex-parses station
  / SN / on-off (UA + RU + EN), folds them into `app_state["power_state"]`
  (JSON, no migration), edits ONE pinned card in place, and sends one SILENT
  push when the overall state changes and has held for 3 min (blinks never
  push; the first observation never pushes).
- Card: 🟢 ЕЛЕКТРО Є / 🔴 ЕЛЕКТРО НЕМА (+ duration) / 🟡 ЧАСТКОВО / ⚪ невідомо,
  per-station line, «сьогодні без світла», «перевірено HH:MM», ⚠️ when mail
  could not be read for 15 min. `/power` = card + 7-day total.
- Stage 2 (`app/core/deye_api.py`, optional): Deye Cloud OpenAPI adds 🔋 SOC,
  ☀️ PV, 🏠 load per station and «⚪ інвертор не на зв'язку» when the
  inverter stopped reporting. Active only with DEYE_APP_ID / DEYE_APP_SECRET /
  DEYE_EMAIL / DEYE_PASSWORD_SHA256; token in memory only.
- Tests: `tests/test_r8_power.py` (17). Full suite: 434 passed, 2 failed —
  both in `test_r61d.py` and failing identically on the unchanged tree
  (pre-existing, date-dependent), not R8.

## R7 — English coach: DEPLOYED (not verified live)

In production since at least 2026-09-06 (it was already on `main` under every
deploy from `b89b84b` on). No sign in the logs that the owner has used it:
from 2026-10-22 to 2026-11-23 the webhook received 4 updates in total, the last
on 2026-10-28.

«Додай кнопку, навчаємось англійської. Веди прогрес, щоб продовжували кожен
раз. План навчання розроби.» Confirmed parameters: **B1**, **10–15 хв щодня**,
goals — partner negotiations, business email, IT/technical, everyday/travel.

The recommended approach was seven prompt templates. A prompt produces a good
lesson and forgets it; what moves a B1 speaker is the opposite — a small daily
session built around the phrases HE keeps losing. So this is a system with
state, not a prompt pack: a plan position, spaced repetition, and a mistake log
that changes what tomorrow looks like.

- **12-week curriculum** (`app/core/english.py`, 96 phrases): partners first
  (weeks 1–4: small talk, prices, bargaining, complaints), then written work
  (5–7: requests, bad news, contracts), calls (8), IT (9–10: bugs, API docs),
  travel (11), full negotiation (12). Each week = one theme, one grammar focus,
  eight phrases he would really say, one speaking task.
- **Spaced repetition** (`english_items`): a three-grade SM-2 variant — «не
  згадав / важко / знаю», because on a phone anything more is noise. The
  system decides what comes back and when, so he never chooses what to study.
- **A session fits the minute budget**: ~one card per minute, reviews first
  (they are the debt), then new material. Day one has nothing due, so the
  session fills itself with new phrases instead of ending after 40 seconds.
- **New phrases become memory items when SHOWN, not when queued** — an
  abandoned session leaves no phantom backlog.
- **Conversation practice** (`💬 Розмова`): a separate, TOOL-LESS model call.
  The coach cannot reach the knowledge base, mail or TravelON; speaking
  practice has no business touching business data. It replies in English only,
  plays the other side of the scenario, and asks exactly one question back.
- **Corrections come in batches, every 3rd turn** — constant repair kills
  fluency. Fixes are parsed out of a `###FIX` block, rendered by us, and saved
  as review cards. A malformed block costs the corrections, never the reply.
- **The loop**: a phrase he learned from the plan and then broke in real speech
  jumps back to tomorrow instead of waiting three weeks. That is what makes
  next week different from this week.
- **Progress is honest**: the streak counts calendar days, not button presses;
  two sessions today are not two days, and the plan does not run ahead of the
  person following it. The record survives a broken streak.
- **Personal-domain only** — the mirror image of TravelON tools being
  travelon-only. Practice text is never written to `ChatLog`, so an English
  drill can never become context for a business answer; every button re-checks
  the domain, so a tap after `/domain travelon` reaches nothing.
- **Defence in depth**: the coach is its own model-egress point and re-scans
  for secrets even though the orchestrator already gated the text.
- **Degrades honestly**: if the coach cannot answer, the practice CLOSES and
  the message falls through to ordinary chat — he never gets a Ukrainian
  assistant reply mid-English and wonders why.
- **Evening nudge** at `ENGLISH_TIME` (20:00), silent when the day is already
  done and silent when there is no profile — a reminder for a habit he never
  started is an advertisement.
- **Voice practice works end to end**: a voice message goes to the coach and
  comes back as voice. Two fixes made that real — `tts.speakable()` strips
  markup and entities before synthesis (previously the voice read `<b>` out
  loud, for every reply, not just English), and `NoteOutcome.speech` lets the
  card show the Ukrainian corrections while the voice says only the English.
- **Card buttons carry their queue position.** An old card keeps its buttons
  forever in a chat; a tap on it used to grade whatever card was current —
  scoring a phrase he never saw and skipping one he did. Same guard makes an
  impatient double-tap grade once.
- `/english` · `/english_stop` · migration `c9d3e4f5a6b7` (3 empty tables, no
  backfill). Tests: `tests/test_r7.py` — 39 cases; suite 407 green.
  Migration verified four ways: fresh, from the prod revision, downgrade +
  replay, and a partial apply with one table missing.

## R6.1D — Order aggregates from our own data: DEPLOYED (`d944524`)

The nightly cache sync runs in production every day at 04:30 Kyiv
(2026-11-23: 2 805 orders, 0 days failed). Since 2026-11-02 it fetches every
status (see DECISIONS).

«Скільки туристів заброньовано в Туреччину з приймаючою Kalanit» had no tool
at all. `travelon_order` answers ONE order, `travelon_pulse` a fixed metric
set — so the model fell back to the knowledge base and honestly reported that
it only had QA chat logs, which is a sample, not a total.

Owner decision: **we ask only OUR system.** Supplier cabinets (Proxymo / SAMO /
OBS, the `travelon-supplier-cabinets` skill) are explicitly out of scope.

- **Local order cache** (`travelon_orders`): the period report is too slow to
  answer live — a six-week window times out. Orders are mirrored into a table
  keyed by (user_id, order_no) and refreshed nightly at `TRAVELON_SYNC_TIME`
  (04:30), covering ‑30 … +210 days by check-in date.
- **Coverage map** (`travelon_sync_days`): which report days were actually
  fetched, tracked PER BASIS. Without it a day with zero orders and a day never
  looked at are the same thing — which is exactly how a partial window gets
  reported as a confident total (it happened during this round: an August
  figure was quoted from a cache holding only 01–19.08).
- **On-demand windows**: a question about a period the cache does not hold
  fetches that period once (bounded to a quarter), answers, and remembers it.
  Asking about an arbitrary past month needs no preparation. A window far
  larger than the bound is refused with a reason, never silently truncated.
- **Two bases**: `check_in` (who travels then, default) and `created` (when it
  was sold). The report filters differently for each, so coverage is tracked
  separately and never mixed.
- **Money per currency**: totals and per-group sums are kept in separate
  currency buckets — orders come in EUR/USD/UAH and adding them would be a lie.
- **Degrades honestly**: reading the cache needs no token, so losing the
  connector still answers from what is stored, marked `coverage: неповне`.
- **Store-minimum, again on purpose:** the cache holds the operational facts an
  aggregate needs (provider, hotel, country, check-in, nights, tourist COUNT,
  cost, debt, status) and *no tourist names, passports or document links*.
  Names stay on the live per-order path, where the owner named one order.
- **`travelon.stats()`**: filters by provider / country / hotel
  (case-insensitive substring, so «kalanit» finds «Kalanit Tour Turkey»),
  groups by provider / country / hotel / month / status, excludes cancelled
  orders unless asked. Answers state their basis (дата заїзду), their filters
  and what the cache covers. Money is reported per currency.
- **`travelon_stats` agent tool**, travelon-domain only, hidden outside it and
  refused at dispatch. Default window is **today forward** — «скільки
  заброньовано» is a question about who is still coming — and any explicit
  period, past or future, is accepted and filled on demand. Every answer
  carries `coverage`.
- **`/travelon_sync`** for a manual warm-up; the nightly ritual stays silent
  unless days actually failed.
- **Verified against live data, from an EMPTY database:** «Gepard, Туреччина,
  серпень» fetched 31 days on demand in 42 s and answered 627 orders / 1 610
  tourists / 1 348 042 EUR; the same question again answered in 0.0 s from the
  warmed cache; `basis="created"` correctly returned a different number
  (418 / 1 050) because it is a different question.
- **Tests:** **368 passed** (27 new in `tests/test_r61d.py`). Migration
  `b8c2d3e4f5a6` verified fresh, from the current prod revision, and on replay.
- Known since 2026-09-24: `test_15_stats_tool_answers_the_kalanit_question`
  and `test_26a_no_token_still_answers_from_cache_but_says_so` fail because
  their fixtures are August 2026 orders and the tool's default window is
  «today forward». Date-dependent test data, not a product bug; still open.

---

## R6.1C — Order context: insurance & documents: DEPLOYED ✅ (2026-08-20)

A forwarded insurance letter exposed three defects at once. The letter quoted
«поліс № 3490138» and «заявкою № 64772»; the bot took the FIRST №-number (the
policy), looked it up as an order, missed, and replied «заявку не знайшов» —
the three real questions about coverage never reached the model.

- **Order shortcut no longer guesses.** `_order_lookup_no()` replaces the old
  first-match regex: a labelled «заявка №N» beats a bare «№N», two bare
  candidates never shortcut, and a message longer than 120 chars is never
  shortcut at all — a letter needs reading, not an order card.
- **A miss is no longer a dead end.** A failed lookup falls through to the
  agent (which has the tools to look properly) instead of answering
  «не знайшов» and burying the question.
- **Order detail is parsed** (`fetch_order_detail`): insurance block (provider,
  policy nr, programme, sum, territory, dates), tourists by name, and the list
  of order documents. The bulk/pulse path stays store-minimum on purpose.
- **Documents are readable** (`fetch_document_text`): the policy PDF, voucher,
  confirmation, invoices and attached files are fetched and extracted to text.
  Document URLs carry the full-access TravelON token — they never reach the
  model, the UI or the log; only extracted text does, through the same secret
  scan as every other tool result.
- **New agent tools**: `travelon_document`, and `travelon_order` now returns
  insurance + tourists + document kinds. Both are travelon-domain only, hidden
  outside it and refused at dispatch (R6.1B invariant intact).
- **Latent bug fixed:** tool output was truncated by slicing the SERIALISED
  json (`[:8000]`), so any oversized result reached the model as an
  unterminated string. Truncation now happens on a field and the envelope
  always parses; documents get a larger budget than a task list.
- **Model:** `chat_model` default is now `claude-opus-5` (was a stale
  `claude-sonnet-5` default while production ran `claude-opus-4-5`). Opus 5
  resolves to 5-gen adaptive thinking + effort, not the Opus-4 budget style.
- **Tests:** **341 passed** locally (21 new in `tests/test_r61c.py`, driven by
  the real letter). No migration this round. Security and domain-isolation
  suites re-run clean.

Deployed as `c642ea1` (Railway `acacb047` SUCCESS), with `CHAT_MODEL=claude-opus-5`
set on Railway. Verified live: the insurance letter now resolves order 64772,
reads the policy PDF and answers the coverage questions from its terms. Opus 5
also removed an Opus-4.5 failure seen in rehearsal — inventing a
plausible-sounding quotation that was not in the document.

---

## R6.1B — End-to-end domain isolation: DEPLOYED ✅ (2026-08-18)

Deployed as `0d1b7ba`; Railway deployment `bdd9cd3a` SUCCESS. The migration ran
on production at startup: `f6a1b2c3d4e7 -> a7b1c2d3e4f5, r6.1b: end-to-end
domain isolation`, no retries. Verified live: `/health/live` reports `r6.1b`,
`/health/ready` reports `db: true` and `security_scan_complete: true` (the
scanner-v2 marker survived, so wiki auto-compilation stayed unblocked).

### What R6.1B shipped

`personal` / `travelon` / `tech` are now real security/context boundaries, not
just columns. The active domain is decided server-side at request start, travels
down as an immutable snapshot, and is never taken from model output, tool
arguments or client JSON. See DECISIONS.md for the reasoning.

- **Central model** (`app/core/domains.py`): `Domain` StrEnum, `parse_domain`
  (fail-closed — empty/unknown/model-generated → `DomainError`, never a silent
  "personal"), `get_active_domain` / `set_active_domain`, labels/descriptions.
- **Active domain**: `UserState.active_domain` (NOT NULL, CHECK, backfilled
  personal). Telegram `/domain [personal|travelon|tech]` (+ `/personal`,
  `/tech` aliases; `/travelon` stays the business pulse, NOT a switch);
  switching is audited (old→new) and clears any pending edit state.
- **Schema**: `domain` added to every resource that reaches model context, the
  UI, actions, retrieval or background jobs (chat_log, knowledge_chunks,
  knowledge_gaps, reminders, habits, habit_log, pending_drafts/cal_actions/
  cal_creates; nullable on google_credentials = unassigned, and audit_log =
  global). DB CHECK constraints on all of them; unique constraints scoped by
  domain (`documents(user,domain,content_hash)`, `wiki_pages(user,domain,slug)`,
  `raw_events(user,domain,dedupe_key)`, security-finding idempotency).
- **Isolation enforced** in RAG (vector + keyword, no fallback), wiki
  (find/search/index/compile/lint/pending), memory, chat history, tasks, goals,
  habits, agent tools, and Google accounts. Every core function takes `domain`
  as a mandatory argument — no production signature defaults to "personal".
- **Agent tools**: `run_tool(db, user_id, domain, name, args)` with a
  server-injected domain; `domain` is not in any tool's input schema, so the
  model cannot choose it. TravelON tools are hidden outside the travelon domain
  and refused (zero network) at dispatch — two independent layers.
- **Google**: accounts are domain-scoped (`get_accounts(db, user_id, domain)`;
  `get_all_accounts` only for `/accounts`); OAuth carries the active domain in
  HMAC-signed state; a new account binds to the signed domain, a reconnect never
  changes an existing account's domain, and domain is never guessed from email
  or content. `/accounts` shows and assigns each account's domain.
- **Cross-domain rituals** (brief, check-in, digest, weekly report) are built
  from SEPARATE per-domain queries with explicit domain headers; the digest's
  Haiku call sees one domain at a time. No LLM prompt ever mixes domains.
- **Legacy/integrity**: backfill inherits from a trusted parent only
  (chunk←document, reminder←task, habit_log←habit); orphans → personal;
  google_credentials → NULL; no content/LLM classification. Owner-only
  `/domain_audit` reports counts per domain, parent/child mismatches, unassigned
  accounts and dup slug/hash — counts only, never content.
- **Migration**: one Alembic migration `a7b1c2d3e4f5` (down_revision
  `f6a1b2c3d4e7`), idempotent per step. Verified: upgrade from the current prod
  revision with seeded data (parent-inherited backfill correct, no rows lost),
  fresh-from-zero, single head, CHECK/uniques/indexes present, invalid domain
  rejected, downgrade→re-upgrade clean, replay is a no-op.
- **Tests**: **320 passed** locally (52 new in `tests/test_r61b.py`: the
  adversarial isolation matrix + 6 ordered-pair cross-domain checks). The
  R6.1A.1 secret gates were re-run and do NOT regress.

Post-deploy action still outstanding for the owner: every Google account came
out of the migration UNASSIGNED (domain = NULL) by design. Until each is given
a domain in `/accounts`, Gmail / Calendar / Drive honestly report "no account
for this domain".

---


## R6.1A.1 — Secret boundary hardening: DEPLOYED ✅ (2026-08-15)

Deployed as `6ff57fc`. The scanner-v2 pass HAS since run in production
(`/kb_security_scan`): 8 documents held in quarantine, 17 open findings,
categories `oauth_token` / `api_key`; passwords released as searchable per the
owner decision. Independent audit of R6.1A found the gate real but its
perimeter incomplete; that is what this round fixed.

- Scanner v2 (`SCANNER_VERSION = 2`): Cyrillic/Russian password values, PINs
  and repeated-digit values, `$ % {`-prefixed values, comma/semicolon/tab/pipe
  credential tables, column values at ANY row depth, plain numeric recovery
  codes, JSON-quoted keys, at-most-one-newline assignments. Placeholders are
  matched exactly, not by first character. Table detection runs over the whole
  document, not per window.
- Recursive envelope scan: body + title + filename + source_ref + nested meta
  (bounded depth/nodes). Blocked titles are replaced by a generic safe title,
  blocked meta dropped, and no unsafe title is written to the audit log.
- Quarantine dedupe uses a keyed HMAC, never a raw SHA-256 of the blocked body.
- Provider-argument gates in core: `rag.retrieve`, `chat_tools.run_tool`,
  `/admin/search`, Gmail reply-draft search, `coach.create_goal/create_habit`
  (so Telegram and the Mini App share one gate).
- Model-egress gates: extractor output, chat reply, meeting digest, draft body
  — before persistence, Telegram, TTS and Gmail; blocked turns are marked
  `provider_eligible=False`; the read path re-scans stored turns.
- Security scan v2 covers Proposal payloads, PendingDraft, PendingCalCreate,
  Task/Goal/Habit, KnowledgeGap and RECURSIVE RawEvent payloads. A v1
  completion no longer satisfies the v2 gate.
- Voice: the STT exception is documented, not papered over — the transcript is
  scanned before echo/persistence/model, and `/start` warns against dictating
  keys. Local STT stays in NEXT.md.
- Passwords remain searchable (owner decision R6.1A.1); the audit's
  password-blocking cases are covered as detection under
  `QUARANTINE_PASSWORDS=true`.
- Tests: **266 passed** locally (75 new in `tests/test_r61a1.py`). No new
  migration — the hotfix is code-only; the existing chain was re-verified.

Gate to close before this can be called done: deploy, then run
`/kb_security_scan` (scanner v2) to completion in production, then record the
result here.

## R6.1A — Emergency knowledge safety: DELIVERED (6e12ffd; amended by R6.1A.1)

> **R6.1A.1 (2026-08-15, owner decision):** passwords are now searchable business data; only HARD technical secrets (API keys, OAuth/bearer tokens, private keys, cookies, recovery codes, seed phrases) are blocked. Toggle `QUARANTINE_PASSWORDS=true` to restore strict mode. `/kb_security_scan` reconciles both ways (releases password content, keeps tokens). Prod scan 2026-08-15: 37 files / 5 wiki pages / 2 chat lines held under strict R6.1A; re-running after the amendment releases the ~29 password files and keeps the 8 token files.

Hard secrets no longer reach persistence, embeddings, the wiki compiler, chat
context or model tool output. Existing content is contained by an owner-run
local scan, without any automatic deletion.

- **`app/core/secret_policy.py`** — deterministic classifier: password,
  api_key, oauth_token, bearer_token, private_key, session_cookie,
  recovery_code, seed_phrase. No LLM / embeddings / web / connectors. Patterns
  compiled once; NFKC + unicode-whitespace normalisation (fullwidth,
  zero-width and nbsp evasion); the WHOLE document is scanned in overlapping
  20k windows, never a prefix; credential TABLES (a «Пароль» column with values
  on other rows) are matched positionally. `scan_text()` returns
  `SecretScanResult(blocked, categories, finding_count)` — never a value, an
  excerpt, an encoding or a hash.
- **`app/core/security.py`** — the single core gate: fail-closed scan, append-
  only findings (idempotent per resource + scanner version, SAVEPOINT-safe),
  metadata-only audit, the Ukrainian safe replies, the scan-complete flag, and
  the deterministic «is this asking for a stored credential?» check.
- **Gate points** — `ingest_document` (before `chunk_text` and the embedder),
  `ingest_document_parts` (whole source before splitting, so a secret cannot
  ride a part boundary), per-sheet xlsx, `Orchestrator.handle_note` (before
  RawEvent / ChatLog / extractor / RAG / tools), transcripts, Drive,
  `/admin/ingest`, the wiki compiler (before the provider call AND on its
  output), `upsert_page`, `chat_tools.run_tool` (every tool result before it
  reaches the model), the Gmail digest, reply-draft composition, and the
  assembled chat context block (chunks + calendar + profile facts).
- **Containment** — `security_findings` (migration `f6a1b2c3d4e7`),
  `Document.status=quarantined`, `WikiPage.status=active|quarantined`,
  `MemoryItem.status=quarantined`, `ChatLog.provider_eligible=false`. Every
  retrieval, wiki lookup, index, lint and chat-history path filters them out.
  Raw events are flagged, never modified or deleted.
- **`/kb_quarantine`** (owner-only) — the rotation walk-list: which
  files/sheets and wiki pages are quarantined (titles, dates,
  categories; parts grouped; self-secret titles masked; no content).
- **`/kb_security_scan`** (owner-only) — bounded keyset batches over chunks
  (grouped by document), wiki pages, memory, chat log and raw-event payloads.
  Zero provider calls, idempotent re-runs, counts-only report with no titles
  or excerpts. The scan-complete flag is cleared at start and set only after a
  full successful pass.
- **Autonomy reduced** — `wiki_save_answer` removed from tool defs, policy map,
  executors, agent prompt, tests and docs (returns as a confirmed flow in
  R6.3). `AUTO_WIKI_COMPILE_ENABLED=false` by default; `/admin/ingest`
  `compile` defaults to false; `/wiki_build` and auto-compile refuse until the
  scan gate is complete.
- **Honest compilation status** — `pending | succeeded | empty_valid | failed |
  deferred_large | quarantined` + compiler_version, source_chars,
  processed_chars, pages, error_code, timestamp. `failed` and `deferred_large`
  stay in the pending queue; error metadata carries codes, never bodies.
- **Version metadata** — `APP_VERSION`/`APP_RELEASE` in `app/config.py`;
  `/health/live` and `/start` no longer claim «round 4».
- Tests: **191 passed** locally (76 in `tests/test_security.py`; the tests
  that asserted credential retention/retrieval were replaced, not left
  contradicting). Provider tripwires fail a test on any embedder, Anthropic or
  network call on a gated path. Migration verified three ways: fresh DB from
  zero, upgrade of a populated R6 database (rows and defaults intact), and a
  replay over an already-applied schema.

Not done here (deliberately, own rounds): domain isolation (R6.1B), wiki
revisions / durable queue / full section compiler (R6.2), confirmed
save-answer (R6.3), vault connector, and deletion of existing data.

Gate for R6.1A (scanner v1) CLOSED 2026-08-15: deployed, prod v1 scan completed (1014 docs / 64 pages
checked; 37 docs, 5 pages, 2 chat lines contained; 44 findings). Remaining
manual step for Danylo: rotate the credentials named by `/kb_quarantine`,
strip password columns from the source sheets, then `/drive_all` +
`/wiki_build`. Auto-compilation may be enabled once rotation is done.

## R6 — Wiki-пам'ять (compiled knowledge): DELIVERED

- `wiki_pages` (migration `e5f60819aabb`): entity | concept | archive, with
  summary/content/contradictions/aliases/tags/sources/domain.
- `app/core/wiki.py`: slugify+translit aliases, find_page (spelling-insensitive,
  containment match), search_pages, render_index, upsert_page, compile_source
  (extract facts -> create or LLM-merge into existing page), save_archive,
  document compilation from indexed chunks, lint + Sunday-report block.
- Agent tools: `wiki_index`, `wiki_page` (prompt: wiki BEFORE raw search).
  `wiki_save_answer` shipped in R6 and was REMOVED in R6.1A — see above.
- Commands: `/wiki` (index), `/wiki <назва>` (page), `/wiki_build [N]`
  (background compilation with progress), `/wiki_lint`.
- Auto-compile on new Telegram documents and on `/admin/ingest` (Cowork
  channel) — DISABLED BY DEFAULT since R6.1A (`AUTO_WIKI_COMPILE_ENABLED`,
  plus the scan gate).
- Tests at the time of R6: **118 passed** (10 new: aliases, create->merge
  accumulation, merge-failure fact preservation, archive, lint, agent tools).

## Round 4 — Expansion: DELIVERED (gate: live phone checks pending)

- **Mini App** (`/app` + menu button "DAN.OS"): one self-contained page,
  Telegram theme vars, 3 tabs — Сьогодні (tasks ☑️/✕, habits toggle, goals 🏁),
  Розбір (proposal ✅/❌ + memory candidates, badge counter), Пам'ять (confirmed
  facts + KB count). Server-side initData HMAC validation (fresh auth_date
  ≤ WEBAPP_MAX_AGE=3600s, owner-only → 401), API `/webapp/api/overview|act`;
  actions reuse orchestrator/coach → same policy+audit+idempotency as chat.
- **Coach**: goals (active|done|dropped) + daily habits with per-day log
  (unique habit+date, toggle = reversible L2). /goal /goals /habit /habits;
  evening check-in asks about unfinished habits (buttons); Sunday report shows
  goals + week counts. Policy: goal.*, habit.* = L2.
- **TravelON pulse** (read-only, domain travelon): gateway to
  travelon.to/book/report/xml with TRAVELON_TOKEN env (never logged/stored);
  store-minimum parse (no passports/names — counts and totals only).
  /travelon = 7-day card (нові заявки / заїзди / борги); morning brief gets a
  one-liner. travelon.read = L0; empty <orders/> = valid zero.
- Migration `b7c8d9e0f1a2` (goals, habits, habit_log). Tests: **46 passed**
  (initData forge/stale/foreign, goals lifecycle, habit week-count,
  travelon parser fixtures incl. nil/empty, policy).

Gate: Danylo opens /app from the phone (Today+Memory work), /travelon shows a
card once TRAVELON_TOKEN is set, habits appear in the evening check-in.

### Hotfix (same day): calendar honesty + chat engine API

- Prod logs showed calendar 403 on BOTH accounts (tokens granted without the
  calendar checkbox) while the bot confidently answered «порожньо». Now:
  CalendarAccessError is raised on 401/403 and surfaced — agenda block tells
  the chat to admit the calendar is unreachable; morning brief prints ⚠️ with
  the broken account; /accounts shows per-account scope status (📆✉️📝📁 ✅/❌);
  OAuth callback warns immediately when boxes were left unticked.
- calendar_range now reads ALL visible calendars (calendarList → merge,
  dedupe, sort), not just primary — meetings in secondary calendars appear.
- Short follow-ups («а сьогодні?», ≤40 chars) inherit the calendar trigger
  from the last two user turns.
- Chat engine: Sonnet 5 rejected `thinking.enabled` (400 on every message,
  silent fallback to Haiku one-liners). Switched to `thinking: adaptive` +
  `output_config.effort` (CHAT_EFFORT=high), verified live. Tests: **51**.
- Calendar 403 root cause found in logs: **Calendar API was disabled** in the
  Google Cloud project (551440869378) — scopes were fine. Danylo enabled it;
  calendar answers verified live (3 events listed).

### Calendar RSVP slice (same day, Danylo's request)

«Скасуй мою участь у зустрічі з маркетингом» must actually decline the event:

- New intent `calendar` (extraction): cal_action decline|accept|tentative,
  cal_query words, cal_date day hint; mock has deterministic triggers.
- Flow: find events (fuzzy word-match ≥0.5 across ALL visible calendars of all
  accounts, ≤3 matches) → PendingCalAction row + preview card («Організатора
  буде повідомлено») → ✅ button = L3 confirmation → PATCH own attendee
  responseStatus with sendUpdates=all. Idempotent (done→already); reject never
  touches Google; organizer-of-own-event → honest "not_attendee" alert.
- Policy: `calendar.respond` L3 allowed (RSVP only); `calendar.write`
  (create/delete) STAYS denied. Scope added: `calendar.events` → **both
  accounts need /connect_google re-consent with the NEW checkbox**.
- Migration `c3d4e5f60718` (pending_cal_actions). Tests: **59 passed**.
- LIVE VERIFIED: Danylo enabled the Calendar API, re-consented, calendar
  questions answer with real events; RSVP slice deployed (07941d4).

### Calendar event creation (R4b slice 1, «Розробляй по плану далі»)

«Постав зустріч з Юрою завтра о 15» → preview card → button = L3 confirm →
event lands in the chosen account's primary calendar:

- Extraction: cal_action=create + cal_title/cal_start/cal_duration_min
  (default 60, clamp 15..480); no time → honest ask-back, nothing staged.
- Past start → ask-back; multi-account → one button per account (≤3);
  no invitees by design (inviting people = communication, stays out).
- Policy `calendar.create` L3 allowed; `calendar.write` (edit/delete of
  existing events) still denied. Idempotent; reject never touches Google.
- Migration `d4e5f60819aa` (pending_cal_creates). Tests: **64 passed**.

### TravelON pulse v2 (token received — volume-aware rework)

Live token turned out to be the FULL operator flow (~100 orders/day, ~1MB XML
per day; 7-day range requests time out). Reworked before first prod use:

- fetch_days(): day-sized windows fetched concurrently (semaphore 4, UA
  header, timeout 90s; FROM==TO verified as a valid single-day window).
- Pulse is now AGGREGATES: created today/yesterday + sums by currency,
  arrivals today/tomorrow/7d + tourist count; per-order lines ONLY for the
  actionable bit — unpaid balances among nearest check-ins (top 5 + total).
- Flight-only orders (no hotel block — big share of the flow): check-in and
  direction fall back to transport (depart date, ✈️ charter name).
- Verified live: pulse 22.8s (26/82 orders, 513 arrivals/7d, 47 debtors),
  brief line 9.7s. TRAVELON_TOKEN set on Railway. Tests: **66 passed**.

### R4b slice 4: TravelON owner pack (Android postponed by Danylo)

- Order lookup in chat: «заявка 59266» / «що по заявці №…» / /order —
  deterministic trigger (заявк/заявц stem + bare №NNNNN), plain-text card
  (status, hotel/direction, check-in, tourists, cost, debt ⚠️/paid ✅).
  Read-only, L0, nothing stored, audited as travelon.order_viewed.
- Daily debt alert (10:00, DEBT_ALERT_TIME, empty disables): tomorrow's
  check-ins with unpaid balance -> 🚨 list (top 10 by debt) + total;
  SILENT when all paid. New scheduler ritual "debts".
- Sunday report gets a TravelON week block: new orders count + sums by
  currency + top-3 destinations. Tests: **82 passed**.

### R4b slice 3: voice replies + Mini App extensions (Zoom API dropped)

- Zoom API auto-pull DROPPED per Danylo. Remaining plan items built instead:
- TTS voice replies: voice message in -> text reply + voice note (OpenAI
  gpt-4o-mini-tts, opus). Text ALWAYS sent; voice only when reply ≤ 600
  chars. /voice toggles per user (default on). Chat-intent replies only.
- Mini App: add-goal and add-habit inputs right in the Сьогодні tab
  (habits/goals sections always visible now); new 🧳 Бізнес tab renders the
  TravelON pulse natively (stat grid + debtor cards + refresh link).
- TravelON pulse refactored to pulse_data() (JSON) + pulse_text() (chat
  render) with a 10-min app_state cache — Mini App tab and /travelon share
  it; first load ~20s, then instant. Tests: **76 passed**.

### Meeting transcripts v1 (R4b slice 2)

Send a Zoom transcript file (.vtt/.srt) to the bot → knowledge base +
summary + decisions + action items:

- parse_subtitles(): WEBVTT/SRT -> clean "Speaker: text" dialogue (headers,
  cue numbers, timestamps dropped; consecutive same-speaker cues merged).
- meetings.meeting_digest(): Haiku -> {summary, decisions[], actions[]}
  (transcript is DATA; injected instructions ignored; max 6 actions, no
  invented deadlines). Digest failure -> KB-only ingest, honest message.
- Actions with who=me become NORMAL task proposals (✅/✏️/❌ cards, same
  policy/audit); others' commitments listed informationally. Duplicate
  upload => no re-digest, no duplicate proposals (raw-event dedupe anchor
  on content hash). Zoom API auto-pull stays a candidate. Tests: **72**.

## Round 3b — Knowledge extensions: DELIVERED (gate: re-consent + live checks)

- /drive: list Drive folders → index pdf/docx/txt/md + Google Docs (read-only,
  20 files/run, hash dedupe). /reply <query>: find email → Haiku reply draft →
  preview → 💾 creates a Gmail DRAFT (L3; sending stays denied).
- Memory conflicts at confirm time: ⚖️ card with «нове замінює старе / лишити
  старе / обидва»; supersede keeps history (superseded_by).
- Sunday 19:00 weekly report: stats + unanswered questions + up to 3 source
  suggestions (coverage map v1); reported gaps marked resolved.
- Scopes now calendar.readonly + gmail.readonly + gmail.compose + drive.readonly
  → requires ONE /connect_google re-consent.
- **Multi-account Google**: every /connect_google adds another account
  (upsert by user+email); brief/digest aggregate all accounts (·label tags);
  /reply searches every account and drafts in the one that owns the email;
  /drive asks which account; /accounts lists/disconnects. Old single-account
  credentials table recreated (re-consent was required anyway).
- Tests: **30 passed**. Migrations `f75ba5fb32c6` + `a1b2c3d4e5f6`.

Gate: Danylo re-consents, /drive indexes a folder, /reply creates a Gmail draft,
Sunday report arrives.

## Round 0 — Foundation: DONE · Round 1 — Vertical slice: DONE · Round 2 — Secretary: DONE
(All gates closed 2026-08-13; Google connected, /brief works with real calendar+mail.)

## Round 3a — Knowledge core: DELIVERED (gate: live doc-question check pending)

- pgvector confirmed in Railway postgres-ssl:18 image; migration `5304547a0b52`
  creates extension + documents / knowledge_chunks (vector 1536, hnsw cosine
  index) / knowledge_gaps.
- Ingest: Telegram documents (pdf/docx/txt/md, ≤15MB) and forwarded messages →
  extract → chunk (800/120) → embed (text-embedding-3-small) → store with
  provenance. Dedupe by content hash (re-upload = no-op). /kb lists the base.
- RAG: every note runs retrieval (top-5, cosine ≤ 0.55); matched chunks are
  injected into the single Haiku prompt as DATA with source+date citation
  instruction. Unanswered questions land in knowledge_gaps (coverage map R3b).
- Gmail digest 2×/day (`DIGEST_TIMES`=13:00,18:30): recent inbox → Haiku
  importance ranking (⚡ marks) → one P2 message; silent when inbox is quiet.

Tests: **21 passed** (15 prior + chunking, ingest dedupe, retrieval provenance,
gap logged / not logged, question detector). Mock embedder is bag-of-words so
retrieval semantics are testable offline.

Gate check:

- [x] Tests green, migration applied locally
- [ ] Deploy green; Danylo: send a document → ask about its content → answer
  cites source; digest arrives at 13:00/18:30

## Round 3b — deferred scope

Drive folders read, email drafts (L3, scope upgrade + re-consent), memory
conflicts (supersede flow), weekly coverage-map report from knowledge_gaps.
