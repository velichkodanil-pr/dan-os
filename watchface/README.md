# DAN.OS watch face — fenix 7 (R18)

Connect IQ watch face, product `fenix7` (fenix 7 / 7 Solar / 7 Sapphire Solar).

- Left half-ring: Body Battery (length) in the colour of the health tier
  (training verdict + doctor's signals).
- Right half-ring: Travelon sales today against the day's plan; the white
  tick is where the day should be by now (green on pace, yellow up to 20 %
  behind, red worse, blue = pace unknown).
- Above the date, only while there is one: an unread alert, «▲ ЗАЯВКА +1»
  (red = critical, orange = important; the text is in Telegram). Goes away on
  ✅ in Telegram or after 3 h (critical: 12 h).
- Top: date, weather icon and outside temperature (Garmin's weather).
- Word under the time: the day's training verdict (МОЖНА / ЛЕГКО / ПАУЗА).
- ♥ heart rate, steps (green at the daily goal).
- BB: live Body Battery; РАНОК = this morning's value, or ЛІКАР N when the
  doctor has N active signals (`/doctor`).
- ЗАЯВКИ: sales today / plan, `+N` against the same time a week ago, ≈ EUR.
- Bottom: Kyiv time when the watch is in another time zone (else the time
  of the data) and the watch battery; `КОД 123456` while pairing;
  `НЕМА ТЕЛЕФОНУ` when the phone is out of reach.

Data: `GET https://dan-os-production.up.railway.app/watch/face`, fetched by
the background service through Garmin Connect on the phone every 15 min.

## Build

Push to `watchface/**` (or run the `watchface` workflow by hand) → release
`watchface-build` gets `DanOS.prg`, `simulator.png` and the compiler log.

## Install (side-load)

1. Download `DanOS.prg` from the release.
2. fenix 7 → USB cable → computer. On Windows it shows up as a drive
   ("GARMIN"); on macOS install Android File Transfer or OpenMTP first.
3. Copy `DanOS.prg` into `GARMIN/APPS/`. Unplug.
4. On the watch: hold UP (MENU) → Watch Face → DAN.OS → Apply.
5. The bottom line shows `КОД 123456` within ~5 min → send `/watch 123456`
   to the DAN.OS bot. Data appears within 5–15 min.

To remove: delete the file from `GARMIN/APPS/` (or pick another face).
`/watch off` cuts the watch off on the server side.
