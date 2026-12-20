# DAN.OS watch face — fenix 7 (R18)

Connect IQ watch face, product `fenix7` (fenix 7 / 7 Solar / 7 Sapphire Solar).

- Ring colour + word: the day's training verdict from DAN.OS
  (green МОЖНА / yellow ЛЕГКО / red ПАУЗА; grey = no data or older than 2 h).
- BB: live Body Battery from the watch; РАНОК = this morning's value.
- ЗАЯВКИ: Travelon sales today so far (Kyiv day), `+N` against the same time
  a week ago, ≈ EUR.
- Bottom: time of the data (Kyiv) and the watch battery; `КОД 123456` while
  pairing; `НЕМА ТЕЛЕФОНУ` when the phone is out of reach.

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
