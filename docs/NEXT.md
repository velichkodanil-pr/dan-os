# NEXT — the one authorized round

## Round 20 — reliable alerts (CURRENT)

1. After deploy, Railway logs: no `attention: … failed`; now and then
   `attention: send failed (…)` followed by `… delivered after N failed
   attempts` is the retry working.
2. `bookings: N order(s) alerted, M left to the digest` shows how much the
   pager was relieved. Too quiet / too loud → `BOOKINGS_ALERT_BIG_EUR`,
   `BOOKINGS_ALERT_GROUP`, `BOOKINGS_ALERT_CANCEL_EUR` in Railway.
3. Copy the new `DanOS.prg` (release `watchface-build`) over the old one in
   `GARMIN/APPS/`. `/alerts test` → within 15 min «▲ ТЕСТ» above the date;
   ✅ under the message removes it at the next fetch, else it goes after 3 h.
4. Postgres → Backups in Railway: Daily and Weekly are on.
5. Still open from R16: the pager group must show notifications on the phone.
   From R12: the Ajax hub has never reached the receiver (`/ajax_setup`).

## Round 19 — money from monobank

Owner steps:

1. api.monobank.ua → sign in with the QR from the mono app → copy the token.
   Railway → dan-os → Variables: `MONO_TOKEN` = that token (never in chat).
   Optional: `MONEY_MCP_KEY` = a random string ≥ 24 chars (1Password
   generator) to turn on the MCP endpoint for Claude.
2. Within ~1 min Railway logs: `money: accounts refreshed (N)`, then
   `money: webhook registered`; over the next minutes `money: statement
   stored …` (90 days, one request a minute: ~3 per card).
3. `/money` → balances, month by category, last operations, «✅ миттєво
   (вебхук)». `/money budget 60000` sets the month budget.
4. A purchase ≥ 5 000 ₴ → «💳 −… · …» on the pager (watch); ≥ 10 000 ₴ in →
   «💰 +…»; a new place ≥ 2 000 ₴, 4 debits in 15 min, crypto / betting →
   «⚠️ Перевір» (P0, rings at night). Tune with `MONO_*_UAH` or 🔕 / ⏸.
5. Next morning the brief has «💳 Гроші»: yesterday, month to date against
   the same days of last month, budget, balances.
6. Ask the bot «скільки я витратив на ресторани в грудні» (domain personal).
7. Claude: Settings → Connectors → Add custom connector → URL
   `https://dan-os-production.up.railway.app/mcp/money/<MONEY_MCP_KEY>`.
8. Logs: no `money: … failed`; `money: 429` now and then is normal.

## Round 18.1 — watch face v2

1. Railway logs after deploy: `watch_face: plan curve refreshed (N days)`
   within ~15 min of the watch's first request; no `watch_face: plan curve
   failed`.
2. `/watch plan` → «План заявок на сьогодні: N (типовий <день> за 4 тижні …)»
   and where the day should be by now; `/watch plan 35`, `/watch plan +15%`,
   `/watch plan auto` change it.
3. Copy the new `DanOS.prg` (release `watchface-build`) over the old one in
   `GARMIN/APPS/`. If the bottom shows «КОД …» again → `/watch <code>`.
4. On the watch: left half-ring = Body Battery in the health colour, right
   half-ring = sales / plan with a white pace tick, ♥ pulse, steps, date +
   weather icon + temperature, «КИЇВ hh:mm» at the bottom while abroad.

## Round 18 — fenix 7 watch face

1. Railway logs after deploy: no `watch_face:` errors; `GET /watch/face`
   without a key → 401.
2. Download `DanOS.prg` from the GitHub release `watchface-build`, connect the
   fenix 7 by USB, copy it to `GARMIN/APPS/`, unplug; choose the face
   «DAN.OS» (hold UP → Watch Face).
3. Within ~5 min the bottom of the face shows «КОД 123456» → send
   `/watch 123456` to the bot → «✅ Годинник підключено».
4. Within ~5–15 min: the ring takes the verdict colour (once last night has
   synced), ЗАЯВКИ shows today's sales with «+N» against a week ago, BB is
   live, the bottom line shows the time of the data.
5. «НЕМА ТЕЛЕФОНУ» at the bottom = no Bluetooth to the phone / Garmin Connect
   closed; the ring turns grey after 2 h without data.

## Round 17c — Doctor

1. `/doctor` → signals now, last labs, the screening list with 🔴 / 🟢.
2. Send a lab PDF (or a photo of the form) with the caption `/lab` →
   «🧪 Аналізи від …» with out-of-range values and a plain reading; it is NOT
   added to the knowledge base. `/doctor` then shows it, blood work turns 🟢.
3. `/checkup dentist 2026-11-15` → «✅ Записав».
4. fenix 7: Settings → Health & Wellness → Pulse Ox → During Sleep, so night
   SpO2 lands (`/health` days carry spo2 in the chat tool).
5. 1 January after 10:00: «📈 Місяць: грудень 2026».
6. Logs: no `doctor: tick failed`; `doctor: lab report stored (N values)`.

## Round 17b — Trainer

1. `/plan new` → this week's remaining sessions (on Sunday: next week) with
   zones and why; ✅ → «поставив N тренувань»; Garmin Connect calendar shows
   «DAN.OS dd.mm …» workouts; after a watch sync they are on the fenix
   (Training → Workouts / the day's suggested workout).
2. Next morning the card ends with «🟢/🟡/🔴 Тренування: …» against the plan.
3. After a recorded activity (≤ 1 h after the watch syncs): a silent
   «✅ біг 45 хв · …» note.
4. Sunday 19:30: next week's plan arrives with ✅ / ❌.
5. Logs: no `trainer: tick failed`; `trainer: workout upload failed` means Garmin
   refused a workout JSON — check the sport type / steps.

## Round 17a — Coach data from Garmin (DEPLOYED 2026-12-20)

1. Railway logs within ~1 h of deploy: `fitness: synced (N activities, M weigh-ins)`;
   no `fitness: sync failed`.
2. `/coach` → profile (age, height, weight, VO2max, fitness age, LTHR), training
   status and loads, last 28 / 90 days of training; `/coach sync` forces a pull.
3. Answer the questions with `/coach_note …` (goal, health, labs, time, style).
4. Next: R17b (day verdict, weekly plan, structured workouts pushed to the fenix)
   and R17c (early-warning flags, lab PDFs, screening calendar) — see DECISIONS.

## Round 16 — Garmin + attention bus (CURRENT)

Owner steps, in this order:

1. Railway → dan-os → Variables: `GARMIN_EMAIL`, `GARMIN_PASSWORD`
   (or `GARMIN_TOKENS` from `scripts/garmin_tokens.py` if Garmin refuses the
   server login), `RAILWAY_API_TOKEN` (account token, Workspace = No
   workspace — the one in 1Password `railway-account`).
2. Telegram: create a group «⌚ DAN.OS», add the bot, send `/pager_here`.
   Phone: mute the private bot chat and the ⚡ group; keep the pager group
   with sound; Android → long-press the group → Priority conversation (P0
   passes Do Not Disturb). Garmin Connect → fenix 7 → Notifications →
   Telegram on. The fenix's own Sleep mode / DND still silences the watch.
3. `/alerts test` → the watch vibrates once with «🧪 Перевірка пейджера».
4. `/garmin` → «Ночей у базі» grows; if Garmin asked for a code →
   `/garmin_code 123456`. Logs: `garmin:` lines, never values.
5. Next morning: the brief has «🏠 Особисте · ⌚ Готовність …» (or the card
   comes right after the brief once the watch syncs). `/health today`.
6. After ~14 days: `/health` shows «Закономірності»; Mini App → ⌚.
7. Railway logs: `fleet: watching N services` within 5 min of deploy.
8. Tune: 🔕 / ⏸ on any page, `/alerts`, `/alerts set power.grid 1` if
   outages should reach the watch, `/alerts quiet 23:00-07:30`.

## Round 15 — Power widget endpoint (pushed 2026-12-19)

1. `curl https://<railway domain>/widget/power` → JSON with `"v": 1`, both
   stations, no SN / ids / coordinates.
2. The Android widget «Світло Яблунівка» (Claude app artifact) shows the same
   figures as `/power`; it refreshes about every 15 min.
3. To close it: Railway variable `WIDGET_POWER_PUBLIC=false` → 404.

## Round 14 — Smart charging of Дом (CURRENT, pushed)

0. R14.7 + R14.8 (10.12): smart charging stays enabled from 05.12. Within an
   hour of the R14.8 deploy the logs must show «deye /order/... order N sent»,
   «smartcharge: order status shape …», «smartcharge: grid charge N A (step
   2) confirmed» and «smartcharge: TOU confirmed (night target N%)»; no
   more «TOU floor refused». Deye app: TOU 07/11/15/19/21 at 60 %, 23:00 at
   N %, Grid Charge ≈ 6 kW in amperes.
1. `/smartcharge` → read the preview (current TOU table, max charge
   current) → ✅. Within ~5 min logs: «smartcharge: grid charge → 115 A
   (step 2…)», «order status shape …», «TOU confirmed». Deye app: Grid
   Charge ≈ 6 kW in amperes, TOU slots 07/11/15/19/21 at 60 %, 23:00 slot.
2. 22:30 push «🌙 Нічний заряд Дом … до N%», 22:50 «night target written».
3. Next outage: Grid Charge drops to ~38 A; after the return 38 → ~77 → ~115 A
   at +30 / +60 min (check the logs and the Deye app).

## Round 13 — Phases of Дом: neighbour bill + Google Sheet (CURRENT, pushed)

0. `/phases_sheet` → «🔐 Дозволити Google Таблиці» (reconnect the personal
   account, all boxes) → `/phases_sheet` again → ✅. If the bot answers with
   an «Enable Sheets API» link — press Enable, retry. Within ~5 min the
   sheet has every computed day (from 1.11); move it into «Мій диск/Claude».

1. Railway logs: `deye device/history` — first/last frame time (local
   «00:0x … 23:5x» or epoch) and item shape; `phases: backfilled`.
2. Within ~1 h after deploy: «🧾 Фази · Дом · листопад 2026» + Excel in the
   dashboard chat (last month, once) — text + link to the sheet, no file. Check the neighbour's kWh against the
   Deye app (device → LoadPowerL2 curve).
3. Card: line «🏘 Фази Дом: 👤 Сусід … · 🏡 Будинок … кВт».
4. `/phases`, buttons «📊 Google Таблиця» / last month; 21:00 report has the block.

## Round 10 — Grid money by zone + monthly report (CURRENT, pushed)

1. 21:00 report: «з мережі (день / ніч)», «Куплено з мережі … разом», saved vs
   «без станції».
2. `/energy prev` — the October/November story on demand; automatic on the 1st
   at 10:00.
3. Owner confirmed 29.11.2026: two-zone meter — night 2.16 UAH/kWh stays.

## Round 9 — Token & cost meter (pushed)

1. After deploy: `/usage` — empty at first, fills with every model call.
2. After a day: `/usage 1` — which feature costs what; tune CHAT_MODEL /
   context window if the chat dominates.
3. USAGE_ALERT_USD_DAY (default 5) — one alert a day above it.

## Round 8.2 — Energy (pushed)

1. Check Railway logs for `deye shape` lines — every endpoint's real field
   names; fix the mapping if one differs from the swagger.
2. In Telegram: the pinned card now has 🔋 lines with «запас/вистачить».
3. `/energy` now, `/energy month`; the automatic report comes at 21:00.
4. `/precharge 1` on a day with grid — check the preview (slots, times), press
   ✅, confirm in the Deye app that grid charge is on, and that the table is
   restored after an hour.
5. Open the Mini App in the personal domain → ⚡ Дім.
6. Open question for the owner: outage queue (черга) and operator, so
   pre-charge can be PROPOSED automatically before scheduled outages.

## Round 7.1 — Rituals cannot be lost to markup (pushed)

Out-of-round hotfix asked for on 2026-11-23 after the 2026-11-22 brief was
lost; rebased onto R8.1 (`ba7f6e1`) before the push. No migration, no new env.

1. (done — reviewed and pushed on the owner's «Так, пуш у main»)
2. `/health/live` must report `r8.1.1`.
3. In Telegram: `/brief`. It must arrive even when the inbox holds a
   «Name <address>» sender (that is the 22.11 case); the address shows as text.
4. Next morning the 07:30 brief arrives by itself. In the Railway log a failing
   ritual now reads «failed (attempt N of 5); next try after …», never a
   wall of identical tracebacks.

### Known limits (deliberate)

- A message that needed the plain-text fallback loses its bold headers — it
  arrives readable, not pretty. The source escaping makes this rare.
- Command replies and chat answers are unchanged: they already escaped their
  content; only rituals, reminders and owner alerts use `send_html()`. The R8
  power card keeps its own send/edit path.
- `test_r61d` still has its two date-dependent failures (see STATUS).
- `requirements.txt` has no upper pins: production built `aiogram 3.31.0` on
  2026-11-04, while today's `aiogram 3.34` does not import on Python 3.12.0.
  Railway's Python is newer, so builds are expected to be fine, but pinning is
  worth a decision.

## Round 8.1 — TravelON booking digest + alerts (DEPLOYED 2026-11-23; owner check open)

Owner request 23.11.2026. No migration, no new env required.

1. (done — deployed; production reported `r8.1` before R7.1 landed)
2. (done 23.11 16:33 — `/bookings` matched the CRM list exactly: 43 created,
   40 sales + 2 tests + 1 rebooking, 97 tourists, 72 036 EUR, +74% vs 16.11)
3. (off since 30.12.2026, owner's request — see DECISIONS) r8.1.2: digests arrive at 12:00, 15:00, 18:00, 21:00 and 00:00 Kyiv
   (`BOOKINGS_DIGEST_TIMES`), each «since the previous slot» + the day so far.
   A slot found more than 50 min late (deploy, outage) is skipped, not replayed.
   First live check: the 18:00 digest on 23.11.
4. Alerts: every 10 min from 08:00 to 22:00 — only big amounts, big groups,
   last-minute departures, new agencies, big cancellations. The «new agency»
   rule switches on by itself a few minutes after the first poll (history scan).
5. Tune after a week: `BOOKINGS_ALERT_BIG_EUR` (5000), `BOOKINGS_ALERT_GROUP`
   (8), `BOOKINGS_ALERT_LASTMINUTE_DAYS` (3), `BOOKINGS_ALERT_CANCEL_EUR`
   (3000), `BOOKINGS_ALERT_HOURS` (08:00-22:00), `BOOKINGS_ALERT_INTERVAL_MIN`
   (10; 0 disables).

## Round 8 — Home power status (DEPLOYED 2026-11-23; owner check open)

1. (done — deployed; no migration, state is one `app_state` row)
2. Within ~2 min a card appears in the DAN.OS chat and is pinned. It needs a
   Google account assigned to 🏠 Особисте that receives Deye mail
   (`/accounts`).
3. `/power` — the same card + 7-day total.
4. Optional stage 2: create an app at developer.deyecloud.com, then set Railway
   variables DEYE_APP_ID, DEYE_APP_SECRET, DEYE_EMAIL, DEYE_PASSWORD_SHA256
   (sha256 hex of the Deye Cloud password). Battery / PV / load lines appear
   on the next refresh. Field names were checked against the official
   swagger (eu1-developer.deyecloud.com/v2/api-docs, 23.11.2026):
   station/list → id, name, batterySOC, generationPower, connectionStatus
   (NORMAL / ALL_OFFLINE / PARTIAL_OFFLINE / NO_DEVICE), lastUpdateTime;
   station/latest → batterySOC, generationPower, consumptionPower,
   wirePower, gridPower, batteryPower, lastUpdateTime (date-time).
5. Tunables: POWER_POLL_SECONDS (120), POWER_DEBOUNCE_MINUTES (3),
   POWER_PUSH (true), POWER_MAIL_FROM (empty disables).

## Round 7 — English coach (DEPLOYED; owner check still open)

In production since at least 2026-09-06. The owner walk-through below has not
happened yet:

1. (done — deployed)
2. (done — migration `c9d3e4f5a6b7` ran in production)
3. Optional env: `ENGLISH_TIME` (default `20:00`) — the evening nudge. Empty
   disables it. Nothing else to configure; the coach uses `CHAT_MODEL`.
4. In Telegram: `/domain personal`, then `/english`.
5. Press ▶️ Сесія. First session is all new phrases (nothing is due yet) —
   ~8 cards. Then 💬 Розмова: write English, the coach answers in English and
   corrects in a batch every third turn. Voice works too and comes back as
   voice. Close with /english_stop.
6. Come back tomorrow: the queue now holds yesterday's phrases plus anything
   the conversation corrected. That is the whole point of the round.
7. 📈 Прогрес shows streak, accuracy and the phrases that keep breaking;
   📚 План shows all 12 weeks.

### Known limits (deliberate, not bugs)

- The plan is 12 weeks; after week 12 the position stops advancing and sessions
  become review + conversation. Extending the curriculum is a later round.
- No listening-comprehension content beyond voice replies, and no pronunciation
  scoring — the model hears a transcript, not audio.
- Level is fixed at B1 and minutes at 12 until he asks otherwise; both are
  columns, so changing them is an UPDATE, not a migration.

## Round 6.1D — Order aggregates (DEPLOYED; owner check still open)

Deployed; the nightly sync runs every day. Remaining owner steps:

1. (done — production reports `r7`)
2. (done — the commit is on `main`)
3. Optionally run `/travelon_sync` to pre-warm; not required — the bot fills
   any window it needs on demand the first time it is asked.
4. Ask in Telegram: «скільки туристів у Туреччину з приймаючою Gepard за
   серпень» — expect 627 заявок / 1 610 туристів, basis «дата заїзду». The
   first such question takes ~40 s while it fetches; the next is instant.
5. Try «а за датою створення» and «на яку суму» — both are supported.
6. From then on the cache also refreshes itself nightly at 04:30.

### Deferred out of this round (deliberately — do NOT start)

- **Supplier cabinets.** Owner decision: we ask only our own system. Logging
  into Kalanit / TOCO / E.Line to cross-check volumes is NOT in scope.
- Margin / profitability reporting. Turnover per currency IS included; margin
  needs net-vs-gross semantics reviewed before it can be trusted.
- Nightly PRE-warm beyond ‑30 days; deep history is reachable on demand but is
  archive.

## Round 6.2 — Wiki revisions & durable compile queue (later, separate round)

- immutable page revisions (history + rollback) instead of in-place overwrite;
- normalized fact/source tables so provenance is per-fact, not per-page;
- a durable compile queue with retries, replacing best-effort inline calls;
- a full section compiler for oversized sources — this is what turns R6.1A's
  honest `deferred_large` status into an actually-complete compilation.

## Round 6.3 — Confirmed save-answer flow (later, separate round)

R6.1A removed `wiki_save_answer`: the model can no longer write to long-term
memory on its own initiative. The capability itself is still worth having, but
as a user-confirmed action — a preview card («зберегти цю відповідь як сторінку
архіву?») with an explicit button, the same pattern as calendar and drafts, and
the secret gate on the way in. `wiki.save_archive()` already exists in core and
already passes the gate; only the confirmation flow is missing.

## Immediately after deploying R6.1A (owner actions, not code)

1. Deploy the reviewed commit.
2. Run `/kb_security_scan` and keep the counts-only result.
3. Rotate any credentials that could have been in indexed sources.
4. Verify: a password question returns the safe «не зберігаю» answer; an
   ordinary business document still indexes and is findable.
5. Leave `AUTO_WIKI_COMPILE_ENABLED=false` until the scan result is reviewed.

## Idea backlog (NOT authorized)

Monthly TravelON analytics, task auto-carryover proposals, /reply v2 (thread
context), memory browser in the Mini App, a vault/password-manager connector
(explicitly out of scope for R6.1A).

2026-11-23 architecture proposal «for the whole life» (owner page:
https://claude.ai/artifact/JfMw3byL9A2VEiTB4Cd9T8), awaiting the owner's four
decisions (finance/health domains, what MCP may write, owner-only vs family,
order). Proposed order (round numbers to be assigned — R8 / R8.1 are now
power status and the booking digest): attention budget (P0–P3, daily cap,
👍/👎) → DAN.OS as an MCP server for Claude → module contract → deadlines +
tech-ops → life graph → commitments + meeting prep → journal, reviews,
decision log → travel → money (own domain). None of it is authorized until
he picks it.

## Out of scope

WhatsApp/Instagram, crypto, payments, email send; Zoom API integration
(dropped by Danylo); Android (postponed); editing/deleting existing calendar
events.
