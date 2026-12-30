# DECISIONS

Approved decisions on top of `docs/product/DAN_OS_Plan_v1.1.md`. Newest first.

## 2026-12-30 — Scheduled booking digests off

- Owner request (30.12): the bot must not send the work digests («📊 Заявки …
  12:00–15:00», «📈 За день»); he sees them in the dashboards.
- `BOOKINGS_DIGEST_TIMES` is empty by default. The digest code, `/bookings`
  on demand and the order alerts (big sum, group, big cancellation) stay.
  Orders that R20 «left to the digest» (departure within 3 days, an agency's
  first order) are now seen only in `/bookings` and the dashboards.
- Back on without a commit: `BOOKINGS_DIGEST_TIMES=12:00,15:00,18:00,21:00,00:00`.

## 2026-12-27 — R20 reliable alerts

- Owner choice (27.12, «Надійні сповіщення») after a week's review: backups,
  no lost alerts, fewer order pages, alerts on the watch face.
- Duplicate over loss: an event is committed as `pending` before the send, so
  a crash or a timeout can repeat a message but not swallow it. Undelivered
  after 24 h → `failed` (logged). Bodies of undelivered events stay in memory
  only; the table keeps titles, as before.
- 40 of 43 real pages in the week were orders. The pager keeps a big sum, a
  big group and a big cancellation; a departure within 3 days and an agency's
  first order are digest lines (and labels on an order that pages anyway).
- The face shows a topic word from a fixed list, a level and a count, never
  the alert's text: the payload stays free of order numbers and names.
  Unread = not pressed in Telegram and younger than 3 h (P1) / 12 h (P0).

## 2026-12-21 — Chat engine on Claude Opus 5.6

Owner request (21.12, «вийшли Опус і Сонет 5.6 … давай поміняємо»):
`CHAT_MODEL=claude-opus-5-6` in Railway and as the code default (was
`claude-opus-5-5`).

- Same price ($4/$20, cache read $0.20) and same request surface: always
  adaptive thinking, `THINKING_HEADROOM` stays. `CHAT_EFFORT` stays `high`.
- Opus 5.6 is served only to organizations with 30-day data retention.
- Rollback without a commit: `CHAT_MODEL=claude-opus-5-5`.

## 2026-12-21 — R18.2 watch orders = dashboard «Заявки»

- Owner report (21.12): watch 32, dashboard 23 + 6 cancellations. One number
  for «orders» across DAN.OS surfaces that he compares side by side: the
  dashboard's. The watch now counts booked orders with a hotel country
  (dashboard-travelon `analytics.agg`); the R8.1 digest keeps its own wider
  «new sales» definition for now (it lists cancellations separately).
- Not confirmed is read from the current status only (the report has no
  status history); cancellations use `cancellation-date`.

## 2026-12-21 — R19 money (monobank)

- Owner ask (21.12, «так, давай розробляй»): of five ideas — 1 money in the
  morning brief, 2 pager alerts on the watch, 5 «own MCP to mono». Deferred:
  budget on the watch face (3), receipts → Kasa Travelon (4).
- Personal domain only. Source: monobank's open personal API with the
  owner's token in `MONO_TOKEN` (Railway only; never stored, logged or
  shown). One table `mono_transactions` keyed by monobank's id; no IBAN,
  EDRPOU or full card number is stored, only the last 4 digits of a card.
- monobank allows one personal call a minute, so the tick makes at most one
  call per 61 s from a queue (accounts → webhook → rates → statement windows).
  The webhook is primary; a statement catch-up every `MONO_SYNC_MIN` covers
  lost deliveries. The webhook URL's secret is derived from the server's own
  secret (no new variable); secret paths are redacted from the access log.
- Categories are a fixed MCC map (no model). Own-account moves (by monobank's
  text, or a debit/credit pair of the same UAH amount within 3 min) are
  «internal» and never count as spend or income. Refunds count as income.
- Alerts are rules: a debit ≥ `MONO_BIG_UAH` (P1), income ≥
  `MONO_INCOME_UAH` (P1), «перевір» (P0) for risky MCC (crypto, betting),
  a burst of debits, or a first operation at a merchant ≥
  `MONO_NEW_MERCHANT_UAH`. Only operations younger than 2 h page; the
  back-fill never pages.
- «Own MCP»: a read-only MCP endpoint `/mcp/money/<MONEY_MCP_KEY>`
  (streamable HTTP, JSON answers) with two tools over the same query as the
  bot's `money_mono` chat tool. A secret URL rather than OAuth: one owner,
  read-only data, the key lives only in Railway and in the owner's Claude
  connector settings. Empty or short key → 404. Output passes the secret scan.

## 2026-12-21 — R18.1 watch face v2

- Owner ask (21.12): steps, heart rate, a half-ring whose colour is the
  health state and whose length is Body Battery, sales plan-fact, outside
  temperature; «не стримуйся» for more.
- There is no sales plan anywhere in the system. Default plan for a day =
  the average of the last 4 same weekdays (new sales, the digest's
  definition) × growth (1.0); the owner can fix a number or a growth
  percent with `/watch plan`. «Expected by now» follows the same days'
  hour-by-hour curve, so the colour of the right half-ring means «on pace»,
  not «day finished». Only 24 averaged counts are stored
  (`app_state["watch_face_plan"]`).
- The left half-ring's colour is the health tier, not only the training
  verdict: an active doctor's signal makes it yellow (P2) or red (P1); the
  watch shows only the count («ЛІКАР 2»), the texts stay in `/doctor`.
- Heart rate, steps, weather and Body Battery are read on the watch; the
  server is not asked for anything the watch already knows. Weather is
  Garmin's own (the phone's location), so it follows him when he travels.
- Kyiv time is shown only when the watch's zone differs from Kyiv's; the
  server sends Kyiv's UTC offset (`koff`) because Connect IQ has no tz
  database. The DAN.OS schedule itself stays on Kyiv time.
- The curve refresh is lazy (first watch request of the day) and runs in
  the background: four day-sized report fetches must not delay the answer
  to the watch (Connect IQ's background service has ~30 s).

## 2026-12-20 — R18 fenix 7 watch face

- Owner ask (20.12, «давай зараз»): his own watch face with the day's
  verdict, Body Battery and Travelon sales. Time zone untouched: he is back in
  Turkey on 22.12, the Kyiv-time schedule stays.
- `GET /watch/face` is the one deliberate cross-domain read: two separate
  deterministic queries (personal verdict, travelon sales count) side by
  side, owner-only, numbers only, no model, no writes. No order numbers,
  agencies, hotels, countries or health reasons ever go to the watch.
- Auth is the watch's own random key paired by a 6-digit code typed by the
  owner in the bot — not a key shown in Telegram (settings of a side-loaded
  app cannot be edited in Garmin Connect, and a secret must not pass through
  chat). Only the SHA-256 is stored; ≤ 5 pending codes, 30 min each. An
  unpaired key gets HTTP 200 with only `{"pair": code}` because Connect IQ
  drops the body of a non-200 answer.
- Live Body Battery is read on the watch (SensorHistory), the server sends
  only the morning value.
- Build in GitHub Actions with the community image
  `ghcr.io/matco/connectiq-tester` (SDK 9.3.0 + device files): the cloud
  sandbox cannot reach developer.garmin.com. A throw-away developer key per
  build; side-loading does not need a stable one. Store publishing is not
  planned.

## 2026-12-20 — R17c Doctor

- Signals are rules over the owner's own baselines, not a model; P1 only for
  RHR +10 in a day and repeated low night SpO2, everything else P2. Each
  message says what to do and when a doctor is needed; nothing diagnoses.
- Lab reports are medical data: they bypass ingest (never chunks,
  embeddings, wiki or another domain) and live only in `lab_results`,
  personal. The model sees the report once to extract values; the reference
  range, not the model, decides L / H. A future or pre-1990 date falls back
  to today. A re-sent report updates in place (taken_on + name).
- Screening defaults (adult, editable later): blood count, biochemistry,
  vitamin D, ferritin yearly; lipids 20+, glucose 30+ yearly; TSH 30+ every
  2 y; ECG 35+ yearly; dentist 6 mo; eyes 2 y; skin yearly; colon 45+ every
  10 y; PSA talk (men) 50+ every 2 y.
- SpO2 needs Pulse Ox during sleep on the watch (more battery); without it
  the columns stay empty and no SpO2 signal is raised.

## 2026-12-20 — R17b Trainer

- Owner chose «Так, усі три етапи» (20.12) on the design.
- Day verdict is code, not model: red on readiness tier red, RHR ≥ +7 (or
  ≥ +5 with HRV below corridor), sleep < 5 h, ACWR > 1.5; yellow on middle
  readiness, RHR +3…+4, HRV below corridor, sleep < 6.5 h, a hard session
  yesterday (aerobic TE ≥ 4, anaerobic TE ≥ 2.5 or load ≥ 150), ACWR > 1.3.
  A stale training status (older than yesterday) is not used.
- The weekly plan may come from the model, but `validate` is the authority:
  one session a day, ≤ 6, ≤ 2 hard (tempo / intervals) never on consecutive
  days, weekly minutes ≤ 28-day average × 1.15 + 30 (180 without history).
- Pushing to Garmin is an external write to the owner's OWN calendar: policy
  `workout.schedule` (L3, preview + ✅). Running / cycling go as their sport
  with heart-rate-zone time steps; strength / mobility / walking go as
  `cardio_training` time steps (Garmin strength workouts need exercise ids;
  later). Workouts are not deleted from Garmin by the bot.
- Activities sync hourly (was 6 h) so the after-workout note is timely.

## 2026-12-20 — R17 Doctor + coach (R17a data first)

Owner ask (20.12): «щоб ти як доктор і тренер вів би мій стан здоровʼя і
розвитку»; «ти можеш все взяти з Гарміна?». Design doc:
https://claude.ai/artifact/83P8GecsqvJCU3QkKYQRgK. Stages: R17a data + intake,
R17b coach (day verdict by rules, weekly plan, structured workouts to the
watch via garminconnect upload_workout + schedule_workout behind preview +
button), R17c doctor (early-warning flags, lab PDFs → values, screening
calendar). Not a substitute for a physician: say plainly when to see one.

R17a decisions:
- Read-only Garmin: user-settings (profile), training status, activities by
  date, body composition. Every 6 h after a good wellness sync; activities
  backfill `GARMIN_BACKFILL_DAYS` once, then re-read the last 3 days.
- Activity names are owner free text → not stored; type key + numbers only.
- Profile + status snapshot in app_state `fitness_profile`; per-day weight,
  VO2max, loads, status on health_daily for trends. Age is stored, the birth
  date is not.
- Owner answers (goal, illnesses, meds, injuries, labs) → `/coach_note` →
  app_state `coach_intake` (≤ 40 notes), personal domain only, scanned for
  secrets first. Exposed to the model only via the personal-only
  `health_garmin` tool.

## 2026-12-20 — R16 Garmin fenix 7: readiness, health × workload, attention bus

Owner ask (20.12): «Давай спершу 2-4 роби. Добре подумай та розроби
екосистему сповіщень» — ideas 2 (morning brief from Garmin), 3 (health and
productivity analytics), 4 (critical alerts that vibrate the watch). This
lifts «Health» out of the Out-of-scope list for the personal domain only.

**Attention bus (`app/core/attention.py`).** The fenix vibrates for every
notification of an app Garmin Connect mirrors; it filters by app, not by
chat or Android channel, and a Telegram «silent» message still lands in the
shade. So the watch is tuned chat by chat: ONE pager chat (a group with the
bot, `/pager_here`) stays unmuted, every other DAN.OS chat is muted on the
phone. Producers offer events with a KIND; the bus decides the level:
P0 critical (pager, any hour, repeats every 5 min until ✅, max 2),
P1 important (pager by day; held in quiet hours 23:00–07:30 and flushed as
one summary; above 15 a day demoted to P2), P2 info (never on the pager),
P3 log. Owner tuning without code: 🔕 (one level down for good), ⏸ (kind
silent 24 h; never hides a P0), `/alerts set|reset|quiet|test`. Defaults:
Ajax alarm P0; Ajax trouble / hub offline, inverter & battery alarms,
TravelON big orders / cancellations, Railway bot down, model provider down
P1; grid lost / restored, recoveries, Garmin access, token spend P2; Ajax
arm / disarm P3. Producers keep their own detailed «home» messages; the
pager carries a watch-first line (meaning in the first ~40 chars).
`attention_events` keeps every offer (short title we built, no bodies) —
technical metadata, owner-only, cross-domain like token_usage.

**Garmin (`app/core/garmin.py`).** Community library `garminconnect ≥
0.3.22` (own SSO + DI tokens, garth dropped). Password only in Railway
variables; session tokens Fernet-encrypted in app_state and rewritten after
every sync. Fallback for blocked cloud logins: `scripts/garmin_tokens.py` on
the owner's computer → `GARMIN_TOKENS`. MFA: `/garmin_code 123456` — a
one-time code is not a stored secret; the message is deleted at once and
never logged. Login problems are not retried every 10 min (Garmin locks
accounts; each MFA attempt mails a code): MFA / refused tokens wait a day.
Sync: hourly (today + yesterday), every 10 min in 05:30–11:30 until last
night lands, history backfilled 7 days per run up to 90 days.

**Health × workload (`app/core/health.py`, table `health_daily`).** Personal
domain. Workload columns are deterministic COUNTS read from each domain
separately — meetings and minutes in meetings (union of intervals, declined
and «free» events excluded, no titles stored or read), TravelON orders
created (report by created date), messages to the bot (and after 23:00),
pages per day. This is the only cross-domain join and it carries no content
and no model. Morning card in the brief (or right after it, once): Garmin
Training Readiness, sleep, HRV against its own corridor, Body Battery, RHR
against the 28-day median, today's meetings, ≤ 3 rule-based tips. Analytics:
trends vs the previous period, Spearman ρ with n ≥ 14 and |ρ| ≥ 0.3 shown as
«top vs bottom third» numbers, the most stressful weekday. `/health`, the
Sunday report block, chat tool `health_garmin` (personal only), Mini App
tab ⌚.

**Railway fleet watch (`app/core/fleet.py`).** Account token in
`RAILWAY_API_TOKEN`; one GraphQL query every 5 min; latest deployment
FAILED / CRASHED → one P1 per deployment; recovery → P2. Read-only.

Deferred (not in R16): flight delays of TravelON tourists, payments from
Kasa, a Connect IQ glance/watch face (idea 1), structured workouts (idea 5),
an ntfy channel.

## 2026-12-19 — R15 public power snapshot for the Android Home screen widget

Owner ask (19.12): the Yablunivka inverter's main figures on an Android Home
screen widget (Claude app widget). A widget can neither sign Telegram initData
nor hold a key, so the owner approved a PUBLIC read-only endpoint, knowing
that anyone with the address sees whether the dacha has power and how much it
uses.
- `GET /widget/power` (adapter in `app/webapp/routes.py`, logic in
  `app/core/power_widget.py`): overall + per-station grid on/off and since,
  battery %, charge / discharge W, sun and load W, grid W, battery °C, runtime
  to cut-off, inverter online, today's kWh (sun, load, bought, sold) + UAH
  spent / saved, outage minutes today / 7 days, a 30-min curve of today.
- Never in it: device SN, station id, coordinates, the Ajax security state,
  mail, history beyond 7 days. Pinned by `tests/test_r15_power_widget.py`.
- Snapshot cached 120 s, today's Deye totals + curve 10 min, built under one
  lock — public traffic cannot multiply Deye calls. No writes, no model.
- `WIDGET_POWER_PUBLIC=false` turns it off (404). Default true (owner's yes).

## 2026-12-10 — R14.8 Deye 1106000 «order sent successfully» is an accepted order

R14.7 live (deploy `036c597`, 17:30 UTC): with «HH:MM» times Deye took the
TOU table — 17:48 tou/update answered code 1106000 msg «order sent
successfully», connectionStatus 1, with an orderId; battery/parameter/update
gave the same at 17:32. So 1106000 was never a refusal: every grid-charge
amps order since 05.12 went to the inverter, and the bot dropped the
orderId, never checked GET /order/{id} and re-sent once an hour.
- `deye_api.call` treats 1106000 + orderId as accepted (logs «order N
  sent»); smartcharge / pre-charge then confirm through GET /order/{id} (666).
  1106000 without an orderId stays a refusal.

## 2026-12-10 — R14.7 TOU slot times always «HH:MM»; Deye's refusal reason logged

Owner: «Так, розберись» (weekly check of 10.12 found smart charging never
worked). Railway logs 05.12 20:40 → 10.12: every write refused, nothing ever
confirmed — /order/sys/tou/update 2101015 (101 tries since 06.12, hourly) and
/order/battery/parameter/update 1106000 (hourly). Not an outage, as the
06.12 hotfix assumed.
- 2101015 is the Solarman/Deye OpenAPI code «time format error». The Дом
  inverter reads its slots back from /config/tou as «0700»; R14.2 wrote them
  back in that style, but tou/update takes only «02:00» (swagger: «TimeFormat:
  02:00 … 5-minute intervals»). Now `normalize` / `build_tou` always produce
  «HH:MM», and `deye_api.tou_update` converts any stored «0700» at the
  boundary (the table saved on 05.12 for /smartcharge off holds «0700»).
  Pre-charge (R8.2) writes through the same function and gets the fix too.
- `deye_api.call` now logs Deye's own `msg` (one line, ≤ 160 chars) and
  `connectionStatus` with every refused code. That log showed 1106000 is
  «order sent successfully» — see R14.8.

## 2026-12-06 — R14 hotfix: TOU floor back-off; logs split stdout/stderr

Owner asked to fix what the bot audit of 06.12 found (no new round).
- During an outage Deye refused /order/sys/tou/update (code 2101015) and the
  floor write was re-sent on every power tick (every 2 min). Same rule as the
  grid-charge amps: after 3 refusals — one push, then once an hour
  (`tries.floor`, `floor_last_ms` in the smartcharge state; no migration).
- Logging: INFO to stdout, WARNING+ to stderr (Railway shows every stderr
  line as an error).

## 2026-12-06 — R14.4 battery temperature on the card

Owner: «можеш вивести температуру батарей Дому в телеграм?». The inverter
field «Temperature- Battery» (/device/latest, already fetched for grid
presence — no extra call) goes into the station's card line and /power:
«🔋 Дом 63% · 🌡 12.5°C». ❄️ below 5 °C (LiFePO4 should not charge near
0 °C), 🔥 above 45 °C. Stations whose SOC comes from voltage (Баня — no BMS
link, its sensor reads a flat 25.00 °C) are not shown.
- R14.5 («так, зроби пуш»): a loud push when the battery goes under
  BATTERY_TEMP_COLD (5 °C) or over BATTERY_TEMP_HOT (45 °C), a silent one
  when it is back 2 °C inside the band. A new level must hold ~5 min (two
  readings); each change is announced once.

## 2026-12-05 — R14 smart charging of Дом (floor 60 %, weather, soft start)

Owner: «незнижувальний мінімум батареї — 60%; перші 30 хв — 2 кВт на
зарядку, наступні 30 хв — 4 кВт, потім — 6 кВт» and «графіки заряджень в
залежності від погоди». One standing approval: /smartcharge → preview (the
inverter's current table is shown and kept) → ✅ (policy inverter.control,
L3). Every automatic write is audited (actor dan-os) and must report order
success; 3 failures → a loud push. /smartcharge off writes the original
table back and 6 kW; /smartcharge skip keeps tonight at the floor.
- Floor = TOU: day slots 07/11/15/19/21 with SOC 60 % and grid charge on —
  with grid present the battery never goes below 60 % (below only in an
  outage). Power / voltage / generation / sell copied from the inverter's
  own slot at that time.
- Night slot 23–07: target = 60 % + the share of the battery the day zone
  would use = day-zone consumption (7 finished days) − tomorrow's sun
  (Open-Meteo × own kWh per kWh/m², else kWp × 0.75), rounded up to 5 %,
  ≤ 100 %. Planned 22:30 (silent push with the saving), written 22:50.
  In winter it is ~always 100 %; the weather matters from about March.
- Soft start = Deye GRID_CHARGE_AMPERE (/order/battery/parameter/update),
  kW → A at the measured battery voltage (51.2 V if unknown). The cloud sees
  a return 2–8 min late, so the current is lowered when the grid is LOST
  (2 kW) and raised after the return: 30 min → 4 kW, 30 min → 6 kW. A step
  up waits while any phase is under 207 V. Writes only on a step change.
- A running /precharge owns the table; the night write waits for it.
- Баня (SOC from voltage) is never controlled.

## 2026-12-05 — R13.6 phases sheet: simple tables + dashboard

Owner: «упрости таблиці. Зроби наглядні дашборди та графіки». Same file,
rebuilt in place (layout 2, same link; «Оплачено» carried over by month):
- «📊 Дашборд» first: cards for this month (neighbour kWh + UAH to pay,
  house kWh + UAH, neighbour's share, hours without power), last month's
  bill (to pay / paid / left, left in red), four charts — kWh per day for
  the last 31 days (stacked), average load by hour this month, kWh per
  month, share pie. Chart data: a small grey helper block (columns P–AA).
- «Рахунок сусіда» 6 visible columns; «По днях» 7 (one QUERY, newest
  first); «По місяцях» 7; everything the bot writes lives in the hidden
  «_дані» (zones, UAH, batteries, peaks, 24 hourly kWh per named phase).
- Appends use OVERWRITE (INSERT_ROWS dropped the column formats → dates
  showed as serial numbers).

## 2026-12-05 — R13.4 phases log in Google Sheets (not Excel)

Owner: «давай не в ексель, а веди в гугл таблицях». The .xlsx is gone.
- OAuth adds `drive.file` (only files the bot creates; no write access to
  any other file). The owner reconnects the personal account once.
- `/phases_sheet` → preview (account, tabs, what the bot will write) → ✅.
  Policy «phases.sheet» L3: that one approval covers creating THE file and
  keeping it in sync (changed day rows, new month rows) — nothing else.
  `/phases_sheet stop` ends it; the bot never deletes the file. Create /
  stop are audited; syncs are logged (count only).
- Tabs: Дні (values, date-sorted, permanent history — not bound by the
  40-day state window), Місяці + Рахунок сусіда (SUMIFS formulas, live;
  «Оплачено» / «Дата оплати» are the owner's columns, never written),
  Тарифи, chart sheet. Locale en_GB so API formulas parse with commas.
- The file lands in the Drive root (drive.file cannot write into folders
  the bot did not create); moving it keeps access.
- If the Google project has the Sheets API disabled, the bot replies with
  Google's own «Enable» link.

## 2026-12-05 — R13 per-phase load of Дом (neighbour on L2)

Owner: «Зроби класну інформативну звітність для Телеграма. А також файл щоб
трекать затрати по фазам: L2 — Сусід, L3 — Будинок». Дом's inverter is a
three-phase Deye 20 kW (fields LoadPowerL1..3, GridVoltageL1..3 …); Баня is
single-phase 6 kW — no phases.
- POWER_PHASES «дом:L2=Сусід,L3=Будинок» (default) names the phases; an
  unnamed phase shows only when it consumes.
- Per day and phase: kWh by tariff zone, kWh during outages (from batteries),
  peak, hourly profile — from Deye's device history (/device/history,
  granularity 1, LoadPowerL1..3); fallback: the tick's own /device/latest
  readings (no extra call). Scaled to Deye's daily consumption (R10 rule).
- Money per phase = day kWh × 4.32 + night kWh × 2.16 — the neighbour's bill
  (what the line would cost from the grid). The month report also shows the
  station's real grid purchase split by each phase's share per zone (≈).
- Telegram: card line «🏘 Фази», a block in the 21:00 report with the
  neighbour's month-to-date, `/phases` (now, today, month, per-day table +
  buttons Excel / last month), `/phases prev`; on the 1st (and once after
  deploy for the previous month) the month report + Excel to the dashboard.
- Tracking file: first an .xlsx; replaced the same day by a Google Sheet
  (R13.4).
- Deferred: phase imbalance / voltage-sag pushes, Mini App phase charts.
- Found on the way (r13.2): since 04.12.2026 Deye refuses granularity-1
  history without `endAt` (code 2101006) — /station/history (R10 day/night
  curve) and /device/history now send endAt = the same day; R10 days stored
  without a curve get one recomputation.

## 2026-12-03 — R12 Ajax hub at the dacha via SIA DC-09

Owner chose the recommended path («роби як рекомендуєш»): the hub's
monitoring-station slot points at DAN.OS. A TCP receiver (SIA_PORT 7700,
Railway TCP proxy) speaks SIA DC-09 / SIA-DCS: CRC-16/ARC framing,
AES-CBC zero-IV encryption with a per-install key, ±40/20 s anti-replay,
our account id only; ACK / NAK per the spec. Own implementation (CRC, AES via
`cryptography`, already a dependency) — no new package.
- Account + key generated once, stored Fernet-encrypted (CRED_KEY) in
  app_state; shown only by /ajax_setup in the private chat, message deletes
  itself after 10 min. Never logged.
- Events → status (armed / night / disarmed, hub power) + pushes to the
  power dashboard chat: alarms loud, everything else silent; link tests
  silent and not pushed. One line on the power card; a hub that used to ping
  and goes quiet 30 min → one loud push.
- One-way by design: arming from the bot needs the Ajax Enterprise API.
- Zone names: SIA_ZONES «3:Вхідні двері,…» (Ajax sends numbers only).

## 2026-12-03 — R11 power dashboard in its own group

Owner: «перенеси роботу дашборда інвертера в нову групу, де я доєднав бота —
1166533». Card, pushes (grid, low battery, surplus, alarms, pre-charge) and
daily / monthly reports go to the chat in app_state["power_chat_id"]: set by
`/power_here` in a chat, else resolved from POWER_CHAT_ID (bare digits are
tried as -N and -100N, the one the bot can see is kept), else the owner.
The old card is unpinned and edited to «переїхав». A refused pin (bot not an
admin) never reposts: the card is edited in place, one hint, pin retried.
Groups get only the dashboard — every non-command handler is private-only,
so notes, voice, files and free chat never leak into a group.

## 2026-11-29 — R10 grid money by zone + monthly energy report

Owner: «додай підрахунок витрачених гривень за купівлю електроенергії. В день
та вночі окремо і разом. 1 числа наступного місяця роби цікавий та з
подробицями звіт за прошедший місяць».
- Two-zone meter — confirmed by the owner 29.11 (day 07–23 4.32, night 23–07 2.16 UAH/kWh;
  POWER_TARIFF_NIGHT_UAH = day price makes it single-zone).
- Deye daily totals are authoritative; the intra-day curve (purchasePower,
  consumptionPower, 5-min frames) only decides the day/night shares.
- «Saved» = same consumption priced by zone − grid purchase priced by zone.
  Grid-charging a battery can make it negative; shown as «переплачено».
  Replaces the old (consumption − purchase) × tariff, which showed 0 when the
  battery charged from the grid.
- Per station-day records in power_state["days"] (70 days), marked final
  after the day ends; back-filled 2 per tick for the last 35 days.
- Monthly report on the 1st at 10:00 (once per month): money, energy,
  solar share, best/worst sun day, outages (count, total, longest, time of
  day, clean days), battery capacity, previous-month delta, bot cost.
  `/energy prev` and `/energy month` on demand.

## 2026-11-25 — R9 token & cost meter

Owner: «Додай лічильник токенів для глибокого розуміння вартості роботи».
- Hook in `provider_health.post` (the one door for every Anthropic / OpenAI
  call): after a 2xx, `usage.capture` books one `token_usage` row — provider,
  model, feature (caller module from the stack; relays such as
  `extraction.haiku_text` and `embeddings` are skipped so the cost lands on
  the asker), input / output / cache read / cache write tokens, web
  searches, cost in USD. Numbers only — never prompt, reply or content.
- Explicitly cross-domain, owner-only, deterministic (like /accounts): it is
  a report about the bot, not about a domain's data.
- Prices: Claude API list prices Nov 2026 (Opus 5.5 $4/$20, cache read $0.20,
  write $5; Sonnet 5.5 $2/$10; Haiku 5.5 $0.10/$0.50 ≤100k prompt, $0.50/$2.50
  above; Haiku 4.5 $1/$5), web search $10/1000. OpenAI audio is approximate
  (flag `approx`). Unknown models cost 0 and are flagged ≈.
- The meter never breaks a call (failures logged and swallowed).
- `/usage [days]`; one owner alert a day above USAGE_ALERT_USD_DAY ($5).
- Migration d4e5f6a7b8c9 (idempotent; replay checked).

## 2026-11-23 — R8.2.1 grid presence from the inverter, not only mail

Owner: «Дом не оновлюється, хоча я бачу в додатку Deye». Deye sent «grid
lost» for both stations at 09:08 / 09:10 and no «restored» mail for Дом. The
inverter's own grid voltage (/device/latest, keys matching «grid»+«volt»,
≥150 V present, ≤30 V absent) is now the primary signal when the API is
configured; a reading that contradicts the current status becomes a synthetic
event stamped with the collection time. Offline inverters and unclear
voltages change nothing. Mail stays the fallback and the history source.

## 2026-11-23 — R8.2 energy features

- Battery capacities and the voltage-SOC list live in config
  (POWER_BATTERY_KWH «дом:32,баня:10», POWER_VOLTAGE_SOC «баня»). A station
  without a BMS link is display-only: «≈» SOC, runtime marked ≈, never a
  pre-charge target.
- Savings = (consumption − purchase) × household tariff 4.32 UAH/kWh
  (Cabinet decision kept it through 30.04.2027); grid export is shown, not
  valued — no green-tariff contract is known.
- Surplus is estimated from installed kWp × irradiance, not from actual PV:
  with a full battery the inverter curtails PV, so actual generation hides
  the surplus.
- Pre-charge writes the inverter's time-of-use table — the first L3 write to
  hardware. Preview + button each time; restore on schedule; refuses when TOU
  is off or the table format is unknown. Automatic proposals before scheduled
  outages wait for the owner's queue/operator (later round).
- Alarm text is translated by Haiku (Deye's own reason/solution, scanned
  first); without a model the short known-code hint or the original is shown.
## 2026-11-23 — R8.1.2: booking digest every 3 hours; series, not duplicates

Owner checked the first live `/bookings` («працює») and asked for the digest
to arrive by itself «кожні 3 години з 12 дня до 12 ночі», and for Claude to
verify the numbers against reality.

- **Verified against the CRM list** (travelon.to/book/bundle/index, created
  23.11, all statuses) at 16:33: 43 orders = 40 sales + 2 tests («STAFF
  STAFF», 75033/75036) + 1 rebooking (75019 ← 74998); tourists 97 and sum
  72 036.25 EUR + 61.90 USD to the cent; 16.11 had 23 orders by 16:33 →
  +74%, as shown. Confirmed 17 at 16:33 vs 18 in the CRM ~15 min later — a
  status change, not a counting error. Cancellations (13) not cross-checked:
  the CRM list has no cancellation-date filter.
- **The «Вартість брутто» in the e-mail is NOT the report's gross-cost.** The
  mail shows the client price (75024: 2 595.24); the report and the CRM «Sum»
  column show the agency price (2 257.85, TAT networks −13%). The digest
  follows the CRM, so the label is now «Сума», not «Брутто».
- **Duplicates were false positives.** «Same agency + hotel + check-in +
  amount» flagged 75020/75022/75024, 75027/75028/75030/75031 and 75018/75023;
  every one had different tourists (checked in the CRM). A duplicate now
  means the SAME tourist list (a 16-hex hash of sorted surname+name, computed
  in memory, never the names) in the same hotel and check-in. Same agency +
  hotel + check-in with ≥3 different families is shown as «👥 Серія» — a
  group sale worth seeing as one line.
- Country line: empty country = «без готелю» (insurance/ticket-only), the
  tail = «решта» (was «інше» twice). Cancellation sums are omitted when the
  report gives none (cancelled orders carry 0) instead of printing «—».
- **Schedule**: `BOOKINGS_DIGEST_TIMES=12:00,15:00,18:00,21:00,00:00`, one
  ritual per slot (`bookings_digest_<time>`), each covering «since the
  previous slot» (12:00 covers 00:00–12:00; 00:00 covers 21:00–24:00 and
  closes the previous day) plus «📈 За день» with the week-ago delta. One
  fetch per digest covers the day; no extra report load. Slots more than
  `BOOKINGS_DIGEST_GRACE_MIN` (50) late are skipped — a deploy at 16:40 must
  not fire the 12:00 and 15:00 digests at once. The 00:00 push is the owner's
  explicit choice (the 22:00–08:00 quiet rule is for the agent bot and the
  alerts).

## 2026-11-23 — R7.1: a ritual must arrive, and a failing one must back off

The 2026-11-22 brief was lost to one unescaped «Name <address>» mail sender
and then rebuilt every 30 seconds for six hours. Owner asked to fix it
(out-of-round hotfix, like 2026-09-06 and 2026-09-24) and to push it
(«Так, пуш у main»). It landed on top of R8 / R8.1, which other sessions
shipped the same afternoon; build identity `r8.1.1`.

- **Escape at the source, always.** Builders that emit Telegram HTML escape
  every string they did not write themselves — mail headers, calendar titles,
  his own task/goal/memory text, model output, supplier names. Model output
  counts as external: the coverage prompt itself shows «<що додати>».
- **A fallback, not a second parser.** If Telegram still rejects the markup,
  the message is resent once as plain text with only Telegram's own tags
  removed. We do not try to «repair» HTML; a readable message without bold
  beats a perfect one that never arrives. Applies to rituals (R8.1's booking
  digest and alerts included), reminders and owner alerts — the messages
  nobody asked for, so nobody notices they are missing.
- **Retrying is not free.** A ritual pauses 5/15/60/60 minutes between
  failures and stops after 5 a day, then tells the owner once — name and the
  manual command, never the error (it can quote mail). The state is in
  `app_state`, not memory, so a restart does not reset the count. R8.1's
  interval jobs already claim before running, so they keep their own rule.
- **No pins changed.** Production built `aiogram 3.31.0`; the current release
  does not import on Python 3.12.0 (local only). Recorded in NEXT as a
  decision for the owner, not silently pinned in a hotfix.

## 2026-11-23 — R8.1 TravelON booking feed: digest + exception alerts

Owner: every new order sends «Ваше бронювання № … готове!» to info@ (~40 a
day, 43 on 20.11); he follows what is booked but will not read each e-mail.
Agreed scheme («Давай», «Роби все»): a daily digest in Telegram plus alerts on
exceptions only. Out-of-round owner request, like the 2026-09-24 hotfixes; no
schema change (state lives in `app_state`).

- **Source is the report, not the mailbox.** The e-mail is a rendering of the
  order; the report also has cancellations, rebookings and the agency id. The
  Gmail filter that already archives these mails stays as is.
- **Digest** (`app/core/bookings.py`, ritual `bookings_digest`, default 20:30
  Kyiv, last 24 h; `/bookings` = today so far, `/bookings 24` = 24 h). New
  orders = created in the window minus tests minus rebooking copies, ANY
  current status — the week-ago window is counted the same way, so the % is
  fair. Lines: count + tourists, gross per currency + confirmed share, top
  countries, agencies (top 3), new agencies, booking depth (90+ days / 14
  days), biggest order, possible duplicates (same agency + hotel + check-in +
  amount), cancellations with dictionary reasons, and what was excluded.
- **Alerts** (interval job, every 10 min, 08:00–22:00 Kyiv — the standing
  quiet-hours rule): orders whose last change is since the previous poll
  (30-min overlap). Once per order per kind (new / cancel): gross ≥ 5000 EUR,
  group ≥ 8 tourists, departure within 3 days, first order of an agency in
  120 days, cancellation ≥ 3000 EUR. Thresholds compare an APPROXIMATE EUR
  value (EUR; USD × 0.86); UAH orders never trigger them. All in env.
- **Test orders** = every tourist «STAFF STAFF» (seen live on 23.11: 75033,
  75036) or reason «Тестова». **Rebookings**: copies (`rebooked-from`) are not
  sales; the cancelled original (`rebooked-to` or reason «Перебронювання») is
  not a loss. This implements the 2026-11-04 decision for the new feed only;
  pulse / brief / cache are unchanged.
- **New agency** needs history: on the first poll a background scan of 120
  days of created orders seeds `app_state.bookings_agencies` (agency id → first
  seen). Until it succeeds the rule is off rather than calling everyone new.
- **Time windows**: the report reads URL datetimes as fixed UTC+3; windows
  are converted explicitly, padded by an hour and cut in code on
  create-date/create-hour (Kyiv local).
- Deterministic, no LLM. Store-minimum: names are read only to recognise
  «STAFF STAFF»; app_state keeps order numbers, agency ids and dates.
- Deferred (owner may ask later): plan-vs-fact against «Main Budget» sheets,
  margin in the digest (needs net/gross review, as in R6.1D), weekly trend.
- Known, unrelated: `tests/test_r61d.py` test_15 and test_26a fail on clean
  `main` too (cache stats return 0 instead of 9) — to look at separately.

## 2026-11-23 — R8 home power status from Deye mails

- Source of truth for «є світло» = Deye Cloud's own grid lost / restored mails
  (event-driven, already arriving), not polling the inverter. The OpenAPI is
  an optional enrichment (SOC / PV / load / offline detection), never the
  grid-state source — it is the one path that can tell «inverter offline»
  from «all quiet».
- Personal domain only; no model ever sees the mails; station names are
  escaped before rendering.
- State in `app_state` JSON (no new table): it is a single small document per
  owner and the history is capped at 35 days.
- Push policy (owner-approved default): pinned card edited silently on every
  change; ONE silent push when the overall state has held ≥3 min.
- The Gmail side (filter: skip inbox + label «Deye» for connection mails only;
  alarms such as Grid_Phase_Wrong stay in the inbox) keeps them out of the
  digest and brief, which read `in:inbox` only.
- Telegram commands cannot be Cyrillic, so the command is `/power`.

## 2026-11-04 — TravelON report: cancellation details and rebooking (scope for a later round)

Proxymo added to the order report (verified on prod 04.11.2026): on Canceled
orders `cancelled-by` (agent | staff | supplier | system), `cancelled-by-user`,
`cancel-reason` (requested, subject, text, reason, admin-reason); on every
order `rebooked-from` / `rebooked-to` (nil when absent) and `status-history` /
`status-change[]` (no backfill: the earliest entry is 03.11.2026 19:06). The
CRM got a «rebook» action: the old order is cancelled with reason
«Перебронювання» and a copy is created. Reason dictionary: 1 Попереднє
бронювання, 2 Відмова агента, 3 Відмова по готелю, 4 Відмова по квиткам,
5 Відмова по рекламнику, 6 Перебронювання, 7 Тестова, 8 Предбронь. `/all/1`
now also returns status-only changes (auto-annulment, supplier refusal).

Nothing in DAN.OS breaks (the parser reads single child tags). Owner asked
(«роби все») to stop counting test orders and rebookings as lost sales; the
other Travelon services were changed the same day (dashboard, franch-pulse,
agent bot, audit registry). For DAN.OS this is NEW SCOPE — not in R7, to be
implemented in a later round:

- «Анульовано сьогодні» (pulse / brief) and order aggregates skip cancelled
  orders whose dictionary reason is Тестова or Перебронювання, or that have
  `rebooked-to`; optionally split the rest by `cancelled-by`.
- Store only the dictionary reason, `cancelled-by` and the rebooking ids.
  Never the free texts (`text` of the agent, `admin-reason` of staff) or
  `cancelled-by-user` / `status-change/user` (names) — same privacy rule as
  tourist data.
- If the parser ever maps repeated tags to lists, `status-change` is one.

## 2026-11-02 — TravelON report: ask for every status explicitly

Proxymo documented the report API (02.11.2026): a period WITHOUT a status
segment returns confirmed orders only (status ids 2, 3). The pulse therefore
undercounted new orders (30.10.2026: 28 shown of 51 created) and never saw a
cancellation, and the local order cache kept orders that were cancelled after
caching as «Confirmed». Owner asked to fix all consumers of the report.

- Pulse / weekly / brief: created days are fetched with `/all`; «Нові заявки»
  counts every non-cancelled status, with the confirmed share in brackets.
  New line «Анульовано сьогодні» from `/{today}/{today}/cancelled/1` (orders
  whose last change is today, kept when cancellation-date is today).
- Arrivals and the debt alert keep the confirmed default: those answer «who
  really travels».
- Order cache sync fetches `/all`, so a later cancellation overwrites the
  cached status. `stats` now counts CONFIRMED orders by default (the same set
  the cache held before); `include_cancelled=True` counts every status.
- `_period_url` rejects unknown status words: the server silently treats them
  as «confirmed».

## 2026-09-24 — Chat engine on Claude Opus 5.5

Owner decision after the bot audit («D. так»): `CHAT_MODEL=claude-opus-5-5` in
Railway and as the code default (was `claude-opus-5`). Opus 5.5 is cheaper
($4/$20 vs $5/$25 per MTok) and newer.

- **Opus 5.5 always thinks** (adaptive; `disabled` and budget-style both 400),
  and thinking counts against `max_tokens`. Chat and the English coach now add
  `THINKING_HEADROOM` (4000) on top of their reply budgets so a long think
  cannot eat the visible answer. `thinking_params` is unchanged: 5-gen models
  already got adaptive + `output_config.effort`.
- Extraction/digest stay on Haiku 4.5 (`MODEL_EXTRACT`), untouched.

## 2026-09-24 — Provider calls retry blips and alert the owner on outages

Between 2026-09-12 and 2026-09-23 the OpenAI balance ran out. Voice, TTS and
semantic search failed for days with nothing but a line in the Railway log;
the owner found out from an audit. Owner asked for protection («зроби захист»).
Out-of-round hotfix, like the 2026-09-06 log fix — no schema change.

- **Every LLM/STT/TTS/embedding call goes through `provider_health.post`**
  (`app/core/provider_health.py`). Nine call sites, no other behaviour change:
  callers still get the raw response and keep their own error handling.
- **Transient → retry.** 408/429/5xx/529 get up to two retries (1.5 s, 3 s, or
  `Retry-After` capped at 20 s). The 2026-09-12 burst was a rate limit, not
  money, and would have been absorbed.
- **Fatal → alert, never retry.** OpenAI `insufficient_quota`, Anthropic «credit
  balance is too low», 402 and 401 send ONE Telegram message to the owner per
  provider/problem per 6 h, and one «знову відповідає» when the provider
  recovers. Cooldown state is in-memory on purpose: a restart re-alerting once
  is cheaper than a table, and the log-only failure mode is what we are fixing.
- **Core stays adapter-free.** The Telegram sender is injected at startup
  (`set_alert_sink`), like the scheduler's `send_message`. Alert text carries
  the provider, the HTTP status and which env var to check — never response
  bodies, keys or URLs.

## 2026-09-06 — `httpx`/`httpcore` log at WARNING, never INFO

Their INFO request lines printed the full TravelON report URL — token included — into the Railway log, so both loggers are pinned to WARNING in `app/main.py`.

## 2026-08-21 — R7: the English coach is a system, not a prompt

Seven prompt templates were on the table. They were not adopted as-is, with
the owner's blessing («можеш її не притримуватись, якщо можна краще»).

- **State beats prompting.** A one-shot «act as a language teacher» produces a
  good lesson and forgets it. Progress, spaced repetition and a mistake log are
  the whole difference between a lesson and a habit — so the plan position,
  the memory items and the session log live in Postgres, not in a prompt.
- **The system chooses, he answers.** The daily session is assembled from what
  is due plus what the week owes. Choosing what to study is the friction that
  ends daily habits.
- **Twelve minutes is a hard constraint, not a suggestion.** The queue is
  built to the minute budget; a thin day is filled with new material rather
  than ending early, and a large backlog is capped rather than dumped.
- **Correct in batches, never inside the sentence.** Fluency dies under
  constant repair. Corrections arrive every third turn and immediately become
  review cards — the fix he needed is the card he gets tomorrow.
- **The coach gets no tools.** It is a separate model call with no access to
  the knowledge base, mail or TravelON. Speaking practice has no reason to
  touch business data, and a coach that could would be a new egress path.
- **Personal domain only**, and practice is never written to `ChatLog`. This is
  the exact mirror of TravelON tools being travelon-only: learning data must
  not become context for a business answer, in either direction.
- **The streak counts days, not taps.** Two sessions in one day are one day.
  A progress number that can be farmed is worse than no progress number.
- **A dead coach closes the practice.** If the model cannot answer, the session
  ends and the message goes to ordinary chat — silently swallowing his English
  into the assistant would be the confusing failure.

## 2026-08-20 — R6.1D: aggregates come from our own mirrored data

«Скільки туристів з приймаючою Kalanit» had no tool, so the model answered
from QA chat logs — a sample presented next to an honest caveat, but still not
the number asked for.

- **Ask only our own system.** Owner decision: supplier cabinets are not
  queried to answer "how many did WE book". Our booking system is the source of
  truth for our own volumes; a cabinet answers a different question (what the
  supplier thinks we owe) and belongs to a separate round.
- **Mirror, because the source is too slow.** The period report times out on a
  six-week window, so an aggregate cannot be computed live. Orders are cached
  locally and warmed nightly; the cache is a derived index, never a second
  source of truth.
- **Coverage is data, not an assumption.** A day with zero orders and a day
  never fetched must be distinguishable, or a partial window gets reported as a
  confident total. This failed for real during the round: an August figure was
  quoted from a cache that held only the first 19 days. Hence a per-day,
  per-basis coverage table.
- **Gaps are filled, not merely reported.** A question about an uncovered
  period fetches it once (bounded to a quarter) and remembers it — flexibility
  the owner should not have to prepare for. A window beyond the bound is
  refused with a reason rather than silently truncated.
- **A cache must confess its coverage.** Every aggregate returns what it
  counted (дата заїзду), the filters applied, and the span the cache actually
  holds. An empty cache asks for a sync; a period outside the span is flagged.
  A confident number over partial data is the failure mode being designed out.
- **Store-minimum survives the cache.** It holds a tourist COUNT, never names,
  passports or document links. Aggregates need arithmetic, not passengers.
- **Default window is forward.** «Скільки заброньовано» is operational — who is
  still coming — not a historical total. Past dates are available on request.
- **Fetch on demand, then remember.** A question about an uncovered period
  fetches it (bounded to a quarter) instead of returning a caveat. Anything
  larger is refused with a reason: a silently truncated window reads as a
  complete answer, which is the worst possible failure for a number.
- **"No orders" ≠ "never looked".** Coverage is recorded per day and per basis.
  Without that distinction the bot either re-fetches forever or reports a
  confident zero for a period it never opened.
- **Two bases, never conflated.** Check-in answers "who travels then", create
  date answers "what we sold then". Same rows, different questions, separate
  coverage.

## 2026-08-20 — R6.1C: deterministic shortcuts must not answer questions

A forwarded insurance letter was answered with «заявку №3490138 не знайшов».
The number was a POLICY number; the real order number sat later in the same
text; and the three questions the letter actually asked never reached the model.

- **A deterministic shortcut is a convenience, not a parser.** The order-card
  shortcut now fires only for a SHORT message that is essentially just a
  lookup. Any longer text goes to the agent — answering a letter with an order
  card is a wrong answer even when the number is right.
- **Labelled beats bare, ambiguity never guesses.** «заявка №N» wins over a
  bare «№N» (policies, invoices and contracts are written with № too). Two
  bare candidates produce no shortcut at all.
- **A failed lookup is not an answer.** A miss falls through to the agent
  instead of terminating the turn, so a wrong guess can no longer bury the
  question.
- **Document URLs are secrets.** Order documents carry the full-access
  TravelON token in the URL. The token stays inside `travelon.py`: tools
  return document KINDS and extracted TEXT, never a URL, and the text passes
  the same output scan as every other tool result.
- **Detail is parsed only for an order the owner named.** The bulk/period path
  stays store-minimum (no names, no documents) — a period fetch covers
  hundreds of orders and has no business touching passports.
- **Never truncate serialised JSON.** Slicing `json.dumps(...)[:N]` produced an
  unterminated string for any oversized tool result. Truncate a field, mark
  `truncated`, and keep the envelope parseable.
- **Opus 5 for conversation.** The code default had drifted to
  `claude-sonnet-5` while production ran `claude-opus-4-5`; both now say
  `claude-opus-5`. Owner decision: quality over token cost for the chat path.

## 2026-08-16 — R6.1B: domains as real isolation boundaries

`domain` existed on most tables since earlier rounds but was inert: retrieval,
wiki, chat context and Google accounts all mixed domains freely. R6.1B makes
`personal` / `travelon` / `tech` genuine security/context boundaries.

- **Three fixed domains, fail-closed parsing.** Only `personal`, `travelon`,
  `tech`. `parse_domain` rejects empty, unknown or model-generated values with a
  `DomainError` — it never falls back to "personal". Case and surrounding
  whitespace are tolerated at entry (normalised), but the *value* is never
  guessed. The only place a missing value becomes personal is bootstrap
  (`get_active_domain` for a user who has never switched) and the migration
  backfill — both documented, neither is "parsing".

- **Active domain is a server-side request snapshot.** It is read once, at the
  start of a request (from `UserState.active_domain`), and passed down as an
  immutable value. It is NEVER taken from model output, tool arguments, callback
  data or client JSON. A `/domain` switch that lands mid-request does not change
  the request in flight, and a background job (wiki compile, Drive index) carries
  the domain it was launched with.

- **The model cannot choose the domain.** `domain` is not a property in any
  tool's input schema, so the model physically cannot write `{"domain":
  "travelon"}`. `run_tool` injects the server-side domain positionally. TravelON
  tools are hidden from the model outside the travelon domain AND refused at
  dispatch with zero network calls — two independent layers, matching the
  defence-in-depth style of the secret gates.

- **No `domain="all"`, no cross-domain model context.** No code path builds an
  LLM prompt from more than one domain's raw RAG/wiki/memory/chat. The only
  cross-domain operations are deterministic, owner-only and documented: the
  security scan (global by design, findings grouped by domain), `/accounts`,
  `/domain_audit`, and the scheduled rituals — and those rituals are assembled
  from SEPARATE per-domain queries under explicit domain headers, never mixed.

- **Google accounts are domain-scoped and never guessed.** An account belongs to
  exactly one domain, or is unassigned (NULL). Domain-scoped tools use only the
  active domain's accounts, with no "all accounts" fallback; if none is assigned
  they say so honestly. OAuth carries the active domain inside HMAC-signed state;
  a new account binds to that signed domain; a reconnect refreshes tokens but
  never moves an account between domains. The owner assigns/changes domains
  explicitly in `/accounts`.

- **No automatic semantic legacy classification.** The migration backfills only
  from a TRUSTED PARENT (chunk←document, reminder←task, habit_log←habit);
  anything without a trusted parent goes to personal; Google credentials go to
  NULL. It never reads content, titles, tags, email addresses or model output to
  decide a domain. A legacy row in the wrong domain is fixed by a conscious
  re-upload, not by a guess — surfaced (counts only) by `/domain_audit`.

- **Unique constraints are per-domain.** The same document hash, wiki slug or
  dedupe key may exist independently in each domain (they are isolated, so
  collisions across domains are not conflicts). Global uniques were replaced by
  `(user_id, domain, …)` scoped ones in the same migration.

## 2026-08-15 — R6.1A.1: secret boundary hardening (independent audit)

An independent audit of R6.1A found that the gate was real but its perimeter
was not. Four classes of gap, all fixed here; passwords stay searchable per
the owner decision above — this round is about WHERE the scan runs and HOW
well it sees, not about re-litigating that.

- **Scanner v2.** v1 could not see a Cyrillic password («пароль: Секретний»
  was rejected as prose because it rejected ALL-Cyrillic values), a PIN or any
  repeated-digit value (`0000` looked like masking), a value starting with
  `$ % {` (it treated the first character as a placeholder marker), a
  comma-separated credential table, a column value more than 60 rows below its
  header, or a plain numeric recovery-code list. Placeholders are now matched
  EXACTLY (`<PASSWORD>`, `${TOKEN}`, `%TOKEN%`, `[REDACTED]`, `YOUR_API_KEY`,
  `***`) instead of by first character, and table detection runs over the whole
  document rather than per 20k window. `SCANNER_VERSION` 1 → 2, so the previous
  scan-complete marker no longer satisfies the gate.
- **Recursive envelope scan.** A resource is more than its body: a filename, a
  `source_ref` URL with a token in the query string, and a free-form `meta`
  dict all get persisted, logged and shown. `scan_envelope()` walks strings,
  dicts and lists (bounded depth and node count); a blocked title is replaced
  with a generic safe title, blocked meta keys are dropped whole rather than
  partially redacted, and no unsafe title reaches the audit log.
- **No raw fingerprint of a blocked body.** `content_hash` was a plain SHA-256
  of the document text — for a short credential that is reversible in practice,
  which re-created the leak inside the row meant to contain it. Quarantined
  rows now use a keyed HMAC (`quarantine_fingerprint`) under a key that never
  leaves the deployment: same dedupe behaviour, useless to a reader of the table.
- **Provider ARGUMENTS are input too.** The gate only checked what came back.
  A RAG query goes to OpenAI verbatim; tool arguments go to Gmail and Calendar;
  a goal title is written from two different adapters. Scans now sit in
  `rag.retrieve`, `chat_tools.run_tool` (before the executor), `/admin/search`,
  the Gmail reply-draft search, and `coach.create_goal/create_habit` — in core,
  so Telegram and the Mini App share one gate instead of each having their own.
- **Model OUTPUT is scanned before it becomes anything.** Extractor output,
  the final chat reply, the meeting digest and the composed draft body are all
  checked before persistence, before the Telegram reply, before TTS and before
  a Gmail draft. A blocked reply is dropped whole and its turn is marked
  `provider_eligible=False` so it can never replay into a later prompt. The
  read path re-scans stored turns for the same reason.
- **Voice STT exception, stated honestly.** DAN.OS cannot scan speech before
  transcribing it: the audio reaches the STT provider first, by construction.
  This round does not pretend otherwise — it scans the transcript before the
  Telegram echo, RawEvent, ChatLog and the chat model, and warns in `/start`
  not to dictate keys. A local STT model is the only real fix; it is recorded
  in NEXT.md, not claimed here.

## 2026-08-15 — R6.1A.1: passwords allowed, hard tokens still blocked (Danylo)

After R6.1A deployed and `/kb_security_scan` ran, the quarantine list showed
what was actually being held: 29 of 37 documents were partner-portal
password tables (operator cabinets, agent mailboxes) — the exact data the bot
is meant to retrieve («який логін/пароль до ТОКО»). Danylo's call: don't
rotate, just keep the technical tokens quarantined and unblock the passwords.

- Only HARD technical secrets block the knowledge base now: API keys,
  OAuth/bearer tokens, private keys, session cookies, recovery codes, seed
  phrases. A password (including a whole «Пароль» spreadsheet column) is
  searchable business data.
- This is a deliberate, owner-scoped relaxation of the R6.1A contract for a
  single-owner bot. The trade-off is explicit and accepted: partner passwords
  are now indexed, returned in answers (i.e. sent to the model provider) and
  compiled into wiki pages. Hard tokens never are — those genuinely have no
  place in a knowledge base and are re-issued at their source, not stored.
- Implemented as one setting, `QUARANTINE_PASSWORDS` (default false).
  `secret_policy` blocks only `HARD_SECRET_CATEGORIES`; set the flag true to
  restore the strict R6.1A behaviour without a code change.
- `/kb_security_scan` now reconciles both ways: it RELEASES quarantined
  content that no longer trips (password docs regain their chunks and become
  searchable; findings resolve) and keeps token content contained. A document
  quarantined at ingest (no stored chunks) is not auto-released — it needs
  re-ingesting.
- A mixed document (password + token) still quarantines, on the token; the
  password inside it is simply not what caused the block.

## 2026-08-14 — R6.1A: DAN.OS is not a password manager

The R3–R6 pursuit of «який логін до ТОКО Україна?» was treated as a retrieval
defect and fixed five times (truncation, translit, ranking, xlsx dimensions,
per-sheet ingest). It was not a retrieval defect. Storing and returning a
credential violates the plan's own contract — «жодного SQL/shell/URL у LLM»,
«журнал дій без тіл повідомлень і секретів», «the LLM never gets … secrets».
The right fix was to stop trying to answer the question.

- **Hard secrets never reach persistence, embeddings, the compiler, chat
  context or tool output.** Passwords, API keys, OAuth/bearer tokens, private
  keys, session cookies, recovery-code lists and seed phrases are classified
  by deterministic local code (`app/core/secret_policy.py`) — no LLM, no
  embeddings, no network. The scanner sits in `app/core`, ahead of every
  provider call, because a check that lives in a Telegram handler protects one
  door out of six.
- **The scanner's API is value-free.** It returns categories and counts and
  nothing else — no excerpt, no reversible encoding, no hash (a hash of a short
  credential is brute-forceable, i.e. reversible). Same rule for findings,
  audit rows, log lines, exception text, Telegram replies and scan reports.
- **Identity is not a secret.** Usernames, e-mail addresses, URLs, phone
  numbers, IBAN/ЄДРПОУ/ІПН, invoice and order numbers and ordinary bank
  requisites stay indexable and searchable. A false positive costs Danylo a
  real business answer, so every value rule is guarded by a concreteness check
  and placeholders (`<PASSWORD>`, `${TOKEN}`, `***`, `[REDACTED]`) never trip.
  «Яка політика паролів?» must keep working; «який пароль до X?» must not.
- **Quarantine is containment, not deletion.** Affected rows are marked
  (`Document.status`, `WikiPage.status`, `MemoryItem.status`,
  `ChatLog.provider_eligible`) and disappear from retrieval, compilation and
  model context. Nothing is deleted by code in this round — Danylo decides
  that, after seeing the counts. Raw events stay immutable: a finding is
  recorded against them, their payload is untouched.
- **Autonomous writes to long-term memory are gone.** `wiki_save_answer` let
  the model decide what to remember forever; that is how a credential
  spreadsheet became five permanent pages. It returns in R6.3 as a confirmed
  action with a preview card. Automatic compilation is off by default
  (`AUTO_WIKI_COMPILE_ENABLED=false`) and additionally gated on a completed
  local scan.
- **Honest compilation status.** `pending | succeeded | empty_valid | failed |
  deferred_large | quarantined` with compiler version, source/processed chars
  and an error CODE (never a body). An oversized source that only had its
  first 12k characters read reports `deferred_large` and stays in the queue —
  «done» must not mean «we read the beginning».
- The password-manager connector stays out. DAN.OS points at the vault; it
  does not become one.

## 2026-08-14 — R6: compiled knowledge layer («LLM Wiki»)

Adopted from Karpathy's LLM-Wiki idea and its Ukrainian implementation
(github.com/BogdanovychA/llm-wiki, dou.ua/forums/topic/60484), after our own
painful lesson: 6k+ raw chunks of flattened spreadsheets could not answer
«який логін до ТОКО Україна?» — pure RAG re-discovers, never accumulates.

What we took (and how it differs here):

- **Pages, not just chunks.** `wiki_pages`: entity | concept | archive. A page
  answers «what do we KNOW about X», merged from many sources over time.
  Raw chunks stay as the second layer for exact quotes.
- **Merge-vs-create.** A new source about a known partner MERGES into that
  page (LLM merge, facts preserved; on merge failure facts are APPENDED, never
  lost) and appends provenance instead of creating a disconnected duplicate.
- **Aliases as first-class.** Every page carries all spellings seen in sources
  (Toco UA / ТОКО / toco-tour.com.ua); lookup is translit- and case-insensitive
  (к↔k↔c). This is the structural fix for the Toco failure.
- **Contradictions section** on the page (llm-wiki's «Суперечності»), surfaced
  by lint and in the Sunday report — instead of two silently conflicting chunks.
- **Query archiving.** A synthesized answer can be saved as an archive page, so
  the next identical question is instant and knowledge compounds (the «Гепард»
  answer becomes permanent). _Superseded by R6.1A:_ the autonomous tool
  (`wiki_save_answer`) was removed; `wiki.save_archive()` stays in core and
  returns as a user-confirmed action in R6.3.
- **Index first.** `wiki_index` is a compact map of everything known; the
  agentic chat is instructed to consult wiki BEFORE raw search.
- **Lint workflow.** Thin/orphan/no-source/duplicate/conflicting pages →
  /wiki_lint and a block in the Sunday report (llm-wiki's linter skill).

What we deliberately did NOT copy: files-in-git + Obsidian storage (we keep
Postgres — the bot needs server-side access, and provenance/audit already
exist), and per-file subagents (our ingest is already one-document-at-a-time).
Policy: wiki.read L0, wiki.write / wiki.archive L1 (internal, audited,
reversible) — no confirmation cards for internal knowledge.

## 2026-08-13 — Calendar RSVP (Danylo: «він мав скасувати мою участь»)

- First L3 calendar write, scoped to the SMALLEST useful action: change OWN
  attendance (decline/accept/tentative) on an existing event. Creating,
  editing and deleting events remain denied (calendar.write) — next candidate
  for R4b with its own preview flow.
- Same safety pattern as email drafts: model only PROPOSES (PendingCalAction),
  a preview card states the side effect («організатора буде повідомлено»),
  the button press is the L3 confirmation, everything audited, idempotent.
- sendUpdates=all on the PATCH — mirrors what pressing «Ні» in Google
  Calendar does; hiding the decline from the organizer would be dishonest.
- Scope calendar.events added next to calendar.readonly (calendarList needs
  readonly; events PATCH needs events) → one more re-consent with a new
  checkbox for every connected account.

## 2026-08-13 — Round 4 (Mini App, coach, TravelON)

- Mini App = one self-contained HTML served by the same FastAPI service
  (no separate frontend build/deploy); Telegram theme variables for native look;
  every API call re-validates initData (HMAC per Telegram spec, auth_date
  freshness 1h, owner-only). Actions go through the SAME orchestrator methods
  as chat buttons — no parallel business logic. Memory conflicts stay a chat
  flow (Mini App shows an alert and defers to the bot).
- Coach is deterministic (no LLM): goals lifecycle active→done|dropped;
  habits with one log row per local day, toggle deletes the row (reversible,
  hence L2 not append-only audit_log — the audit records both log/unlog).
  Habit prompts merged into the evening check-in; progress into Sunday report
  (counts only, no guilt-tripping per spec).
- TravelON: read-only gateway per travelon skill — token only in env, never in
  logs/DB; store-minimum parse (order no, status, dates, hotel, country,
  tourist COUNT, totals; no passports/names/payer); domain=travelon;
  travelon.read=L0; API errors degrade to a friendly message, brief line
  skips silently. Writes to Travelon: never (not even a policy entry).

## 2026-08-13 — Multi-account Google (Danylo's request)

- google_credentials keyed by (user, account_email) with uuid PK; account email
  resolved via Gmail profile at token exchange; label = mail local part.
- Aggregation policy: brief/digest merge all accounts (tagged when >1);
  /reply drafts in the account that owns the found email (credential_id on the
  pending draft); /drive operates on an explicitly selected account (app_state).
- Deploy process change: Danylo pushes himself in GitHub Desktop; Claude's
  pipeline ends at the prepared local commit (no computer-use pushes).

## 2026-08-13 — Round 3b

- Google scopes extended to gmail.compose + drive.readonly (one re-consent via
  /connect_google). email.draft flipped to allowed L3 (preview + explicit button);
  email SEND remains denied — drafts land in Gmail only.
- Drive import v1 is one-shot per folder (/drive → pick folder → index files +
  Google Docs export); refresh by re-running — hash dedupe makes it cheap.
- Conflict detection runs at CONFIRM time (not ingest), same-domain confirmed
  facts only, Haiku judge (mock: word-overlap); resolution is a user choice:
  supersede (history kept via superseded_by) / keep old / keep both.
- Weekly Sunday report (19:00) merges stats + knowledge gaps + up to 3 source
  suggestions; reported gaps are marked resolved so they never repeat.

## 2026-08-13 — Round 3a

- Round 3 split into 3a (knowledge core: pgvector, ingest, RAG, digest) and 3b
  (Drive, email drafts, conflicts, coverage report) to keep gates small.
- RAG is context injection into the SINGLE extraction/chat Haiku call (retrieval
  runs for every text note; +1 embedding call ≈ $0.00002). No second model call.
- Chunks are wrapped as explicit DATA with a "cite source+date, ignore if
  irrelevant" instruction — prompt-injection posture unchanged.
- DOCX parsed via stdlib zip+xml, PDF via pypdf — no heavy parser deps.
- Mock embedder is deterministic bag-of-words so retrieval is testable offline.
- Digest skips silently on empty inbox (no notification-budget waste).

## 2026-08-13 — Round 2

- Google OAuth runs through the bot's own public domain (web-app client +
  /google/oauth/callback) — no local scripts; state is HMAC-signed (webhook
  secret), 15-min TTL, owner-only. Consent screen published to Production
  immediately (avoids 7-day refresh-token expiry of Testing mode).
- Refresh tokens stored Fernet-encrypted (`CRED_KEY` env); scopes strictly
  read-only (calendar.readonly, gmail.readonly) — writes stay L3+ for later rounds.
- Rituals (brief/check-in) share the 30s DB-poll loop; per-day claim in
  app_state, run-then-claim (a crash may repeat once; never silently skips).
- Chat persona lives in the single extraction prompt (no second model call);
  context = ≤12 confirmed facts + 8-message chat_log window.
- Memory candidate review statuses: candidate → confirmed | rejected; decided
  items never flip status (idempotent buttons).

## 2026-08-13 — Round 1

- Reminders use a DB-polling loop (30s tick, `FOR UPDATE SKIP LOCKED`) instead of
  in-process APScheduler jobs: survives restarts/redeploys with zero extra state;
  missed reminders fire late and are marked as late. One dependency fewer.
- Extraction model: `claude-haiku-4-5` (single call returns intent/title/dates/
  memory_text/reply). Model id configurable via `MODEL_EXTRACT` env.
- STT: `gpt-4o-mini-transcribe` ($0.003/min), configurable via `STT_MODEL`.
- Edit flow (✏️): pending-edit state in `user_state`; the next text message creates
  proposal v2 and supersedes v1 (approve of v1 then fails with a version conflict).
- A proposal can become at most one task — enforced by DB unique constraint
  (`tasks.proposal_id`), not only by status checks.
- Memory candidates are created from explicit "запам'ятай …" notes and from
  `memory_text` on task approval; review UI deferred to round 2 evening check-in.
- Non-owner isolation is enforced twice: adapter filter AND orchestrator guard.

## 2026-08-12 — Round 0 bootstrap

- Project name: **DAN.OS** (merges "AI Companion" v1.0 plan with the parallel DAN.OS spec; see Plan v1.1 section 13 for what was adopted/deferred/rejected).
- One Python service on Railway with logical modules in `app/core/` — no microservice monorepo at this stage.
- Telegram webhook (secret-token guarded) is the production contract; the app boots without a bot token in health-only mode so deploys never block on secrets.
- Owner allowlist via `OWNER_TELEGRAM_ID`; before it is set, `/start` prints the caller's ID to let the owner claim the bot; everyone else gets silence.
- Lightweight rounds with stop gates instead of the R0–R7 ceremony; status files (`STATUS.md`, `NEXT.md`, `DECISIONS.md`) are the session-to-session baseline.
- Models: Claude Haiku 4.5 for routine, Claude Sonnet 5 for complex reasoning, behind provider-neutral interfaces (round 1).
- Channels order: Telegram (R1) → Calendar + Gmail read (R2) → Drive/RAG (R3) → Mini App + Travelon read-only (R4). Android and Zoom later, same core API.
