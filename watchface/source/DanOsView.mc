import Toybox.Activity;
import Toybox.ActivityMonitor;
import Toybox.Application;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.Math;
import Toybox.SensorHistory;
import Toybox.System;
import Toybox.Time;
import Toybox.Time.Gregorian;
import Toybox.WatchUi;
import Toybox.Weather;

const STALE_SEC = 2 * 60 * 60;
const ARC_GAP = 8;                       // degrees left free at 12 and 6 o'clock
const ARC_SPAN = 180 - 2 * ARC_GAP;

// Layout, top to bottom (v3):
//   an unread alert (only while there is one): topic word, red = critical
//   left half-ring   Body Battery (length), health tier (colour)
//   right half-ring  Travelon sales today against the day's plan, a white
//                    tick where the day should be by now
//   date + weather, time, verdict word, heart rate + steps,
//   BB | sales plan-fact, Kyiv time (when away) + watch battery.
class DanOsView extends WatchUi.WatchFace {

    function initialize() {
        WatchFace.initialize();
    }

    function onLayout(dc as Graphics.Dc) as Void {
    }

    function onUpdate(dc as Graphics.Dc) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();
        var cx = w / 2;
        var cy = h / 2;
        var mid = Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER;
        var left = Graphics.TEXT_JUSTIFY_LEFT | Graphics.TEXT_JUSTIFY_VCENTER;
        dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_BLACK);
        dc.clear();
        if (dc has :setAntiAlias) {
            dc.setAntiAlias(true);
        }

        var raw = Application.Storage.getValue("face");
        var face = null as Dictionary?;
        if (raw instanceof Dictionary) {
            face = raw as Dictionary;
        }
        var faceAt = Application.Storage.getValue("faceAt");
        var stale = faceAt == null || Time.now().value() - (faceAt as Number) > STALE_SEC;
        var fresh = (face != null && !stale) ? face : null;

        var tier = num(fresh, "tier");
        var hl = num(fresh, "hl");
        if (hl == null) { hl = tier; }
        var flags = num(fresh, "fl");
        var wake = num(fresh, "bb");
        var n = num(fresh, "n");
        var prev = num(fresh, "prev");
        var eur = num(fresh, "eur");
        var plan = num(fresh, "sp");
        var expected = num(fresh, "se");
        var bb = bodyBattery();

        // 1. the two half-rings
        var r = cx - 5;
        dc.setPenWidth(8);
        dc.setColor(Graphics.COLOR_DK_GRAY, Graphics.COLOR_TRANSPARENT);
        dc.drawArc(cx, cy, r, Graphics.ARC_CLOCKWISE, 270 - ARC_GAP, 90 + ARC_GAP);
        dc.drawArc(cx, cy, r, Graphics.ARC_COUNTER_CLOCKWISE, 270 + ARC_GAP, 90 - ARC_GAP);
        var healthColor = hl != null ? tierColor(hl) : bbColor(bb);
        if (bb != null && bb > 0) {
            var degBb = ARC_SPAN * (bb > 100 ? 100 : bb) / 100;
            if (degBb < 2) { degBb = 2; }
            dc.setColor(healthColor, Graphics.COLOR_TRANSPARENT);
            dc.drawArc(cx, cy, r, Graphics.ARC_CLOCKWISE, 270 - ARC_GAP, 270 - ARC_GAP - degBb);
        }
        if (n != null && plan != null && plan > 0) {
            var degN = ARC_SPAN * n / plan;
            if (degN > ARC_SPAN) { degN = ARC_SPAN; }
            if (degN >= 2) {
                dc.setColor(paceColor(n, expected), Graphics.COLOR_TRANSPARENT);
                dc.drawArc(cx, cy, r, Graphics.ARC_COUNTER_CLOCKWISE, 270 + ARC_GAP,
                           (270 + ARC_GAP + degN) % 360);
            }
            if (expected != null && expected > 0 && expected < plan) {
                var a = Math.toRadians(270 + ARC_GAP + ARC_SPAN * expected / plan);
                dc.setPenWidth(3);
                dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
                dc.drawLine(cx + (r - 7) * Math.cos(a), cy - (r - 7) * Math.sin(a),
                            cx + (r + 5) * Math.cos(a), cy - (r + 5) * Math.sin(a));
            }
        }
        dc.setPenWidth(1);

        // 1a. an unread alert, in the free arc above the date
        var al = num(fresh, "al");
        var topic = fresh != null ? fresh["ak"] : null;
        if (al != null && topic instanceof String) {
            drawAlert(dc, cx, (h * 0.075).toNumber(), topic as String, num(fresh, "ac"),
                      al == 0 ? Graphics.COLOR_RED : Graphics.COLOR_ORANGE);
        }

        // 2. date + weather
        var now = Gregorian.info(Time.now(), Time.FORMAT_MEDIUM);
        var dateStr = Lang.format("$1$ $2$", [now.day_of_week, now.day]);
        var yTop = h * 0.155;
        var temp = temperature();
        if (temp == null) {
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(cx, yTop, Graphics.FONT_TINY, dateStr, mid);
        } else {
            var tempStr = temp.toString() + "°";
            var wd = dc.getTextWidthInPixels(dateStr, Graphics.FONT_TINY);
            var wt = dc.getTextWidthInPixels(tempStr, Graphics.FONT_TINY);
            var x0 = cx - (wd + 36 + wt) / 2;
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(x0, yTop, Graphics.FONT_TINY, dateStr, left);
            drawWeather(dc, x0 + wd + 20, yTop.toNumber(), weatherGroup(), now.hour < 6 || now.hour >= 19);
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
            dc.drawText(x0 + wd + 36, yTop, Graphics.FONT_TINY, tempStr, left);
        }

        // 3. time (the device's 12/24 h setting)
        var hour = now.hour;
        if (!System.getDeviceSettings().is24Hour) {
            hour = hour % 12;
            if (hour == 0) { hour = 12; }
        }
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.335, Graphics.FONT_NUMBER_HOT,
                    Lang.format("$1$:$2$", [hour.format("%02d"), now.min.format("%02d")]), mid);

        // 4. the verdict word
        var word = "--";
        var wordColor = Graphics.COLOR_LT_GRAY;
        if (tier != null) {
            wordColor = tierColor(tier);
            word = tier == 0 ? "МОЖНА" : (tier == 1 ? "ЛЕГКО" : "ПАУЗА");
        }
        dc.setColor(wordColor, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.49, Graphics.FONT_SMALL, word, mid);

        // 5. heart rate | steps
        var lx = cx - w * 0.18;
        var rx = cx + w * 0.18;
        var yRow = h * 0.59;
        var hr = heartRate();
        var hrStr = hr == null ? "--" : hr.toString();
        var wHr = dc.getTextWidthInPixels(hrStr, Graphics.FONT_TINY);
        var xHr = lx - (wHr + 22) / 2;
        drawHeart(dc, (xHr + 8).toNumber(), yRow.toNumber());
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(xHr + 22, yRow, Graphics.FONT_TINY, hrStr, left);

        var info = ActivityMonitor.getInfo();
        var steps = info.steps;
        var goal = info.stepGoal;
        if (SAMPLE) { steps = 8420; goal = 10000; }
        var stepStr = steps == null ? "--" : steps.toString();
        var wSt = dc.getTextWidthInPixels(stepStr, Graphics.FONT_TINY);
        var xSt = rx - (wSt + 22) / 2;
        drawShoe(dc, (xSt + 8).toNumber(), yRow.toNumber());
        dc.setColor((steps != null && goal != null && goal > 0 && steps >= goal)
                    ? Graphics.COLOR_GREEN : Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(xSt + 22, yRow, Graphics.FONT_TINY, stepStr, left);

        // 6. two columns: Body Battery | sales, plan-fact
        var y0 = h * 0.67;
        var y1 = h * 0.745;
        var y2 = h * 0.82;
        dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
        dc.drawText(lx, y0, Graphics.FONT_XTINY, "BB", mid);
        dc.drawText(rx, y0, Graphics.FONT_XTINY, "ЗАЯВКИ", mid);

        dc.setColor(bbColor(bb), Graphics.COLOR_TRANSPARENT);
        dc.drawText(lx, y1, Graphics.FONT_MEDIUM, bb == null ? "--" : bb.toString(), mid);
        if (flags != null && flags > 0) {
            dc.setColor(healthColor, Graphics.COLOR_TRANSPARENT);
            dc.drawText(lx, y2, Graphics.FONT_XTINY, "ЛІКАР " + flags.toString(), mid);
        } else if (wake != null) {
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(lx, y2, Graphics.FONT_XTINY, "РАНОК " + wake.toString(), mid);
        }

        var nStr = n == null ? "--" : n.toString();
        if (n != null && plan != null) {
            var planStr = "/" + plan.toString();
            var wN = dc.getTextWidthInPixels(nStr, Graphics.FONT_MEDIUM);
            var wP = dc.getTextWidthInPixels(planStr, Graphics.FONT_TINY);
            var xN = rx - (wN + wP) / 2;
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
            dc.drawText(xN, y1, Graphics.FONT_MEDIUM, nStr, left);
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(xN + wN + 1, y1 + 3, Graphics.FONT_TINY, planStr, left);
        } else {
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
            dc.drawText(rx, y1, Graphics.FONT_MEDIUM, nStr, mid);
        }
        if (n != null) {
            var parts = "";
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            if (prev != null) {
                var d = n - prev;
                parts = (d >= 0 ? "+" : "") + d.toString();
                dc.setColor(d >= 0 ? Graphics.COLOR_GREEN : Graphics.COLOR_RED, Graphics.COLOR_TRANSPARENT);
            }
            if (eur != null) {
                parts = parts + (parts.length() > 0 ? "  " : "") + kilo(eur) + "€";
            }
            dc.drawText(rx, y2, Graphics.FONT_XTINY, parts, mid);
        }

        // 7. bottom: pairing code, an error, or Kyiv time / data time + battery
        var pair = Application.Storage.getValue("pair");
        var err = Application.Storage.getValue("err");
        var bottom;
        var bottomColor = Graphics.COLOR_LT_GRAY;
        if (pair != null) {
            bottom = "КОД " + pair.toString();
            bottomColor = Graphics.COLOR_ORANGE;
        } else if (err != null && fresh == null) {
            bottom = errText(err as Number);
            bottomColor = Graphics.COLOR_ORANGE;
        } else {
            var koff = num(face, "koff");
            var at = face != null ? face["at"] : null;
            bottom = "";
            if (koff != null && koff != System.getClockTime().timeZoneOffset) {
                var t = (Time.now().value() + koff) % 86400;
                bottom = "КИЇВ " + (t / 3600).format("%02d") + ":" + ((t % 3600) / 60).format("%02d") + "  ";
            } else if (at != null) {
                bottom = at.toString() + "  ";
            }
            bottom = bottom + System.getSystemStats().battery.toNumber().toString() + "%";
        }
        dc.setColor(bottomColor, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.895, Graphics.FONT_XTINY, bottom, mid);
    }

    // ---------- data from the watch ----------

    function num(d as Dictionary?, key as String) as Number? {
        if (d == null) { return null; }
        var v = d[key];
        if (v instanceof Number) { return v; }
        if (v instanceof Float) { return v.toNumber(); }
        return null;
    }

    function bodyBattery() as Number? {
        if ((Toybox has :SensorHistory) && (SensorHistory has :getBodyBatteryHistory)) {
            var it = SensorHistory.getBodyBatteryHistory({:period => 1});
            if (it != null) {
                var s = it.next();
                if (s != null && s.data != null) {
                    return s.data.toNumber();
                }
            }
        }
        return null;
    }

    function heartRate() as Number? {
        var info = Activity.getActivityInfo();
        if (info != null && info.currentHeartRate != null) {
            return info.currentHeartRate;
        }
        var it = ActivityMonitor.getHeartRateHistory(1, true);
        var s = it.next();
        if (s != null && s.heartRate != null && s.heartRate != ActivityMonitor.INVALID_HR_SAMPLE) {
            return s.heartRate;
        }
        return SAMPLE ? 62 : null;
    }

    // Outside temperature from Garmin's own weather (the phone's location).
    function temperature() as Number? {
        var t = null;
        var cc = Weather.getCurrentConditions();
        if (cc != null && cc.temperature != null) {
            t = cc.temperature.toNumber();
        } else if (SAMPLE) {
            t = 31;
        }
        if (t != null && System.getDeviceSettings().temperatureUnits == System.UNIT_STATUTE) {
            t = t * 9 / 5 + 32;
        }
        return t;
    }

    // 0 clear, 1 partly cloudy, 2 cloudy, 3 rain, 4 thunderstorm, 5 snow
    function weatherGroup() as Number {
        var cc = Weather.getCurrentConditions();
        if (cc == null || cc.condition == null) { return 1; }
        var c = cc.condition;
        if (c == Weather.CONDITION_CLEAR || c == Weather.CONDITION_MOSTLY_CLEAR
                || c == Weather.CONDITION_FAIR) { return 0; }
        if (c == Weather.CONDITION_PARTLY_CLOUDY || c == Weather.CONDITION_PARTLY_CLEAR
                || c == Weather.CONDITION_THIN_CLOUDS) { return 1; }
        if (c == Weather.CONDITION_THUNDERSTORMS || c == Weather.CONDITION_SCATTERED_THUNDERSTORMS
                || c == Weather.CONDITION_CHANCE_OF_THUNDERSTORMS) { return 4; }
        if (c == Weather.CONDITION_RAIN || c == Weather.CONDITION_LIGHT_RAIN
                || c == Weather.CONDITION_HEAVY_RAIN || c == Weather.CONDITION_SCATTERED_SHOWERS
                || c == Weather.CONDITION_LIGHT_SHOWERS || c == Weather.CONDITION_SHOWERS
                || c == Weather.CONDITION_HEAVY_SHOWERS || c == Weather.CONDITION_CHANCE_OF_SHOWERS
                || c == Weather.CONDITION_DRIZZLE || c == Weather.CONDITION_CLOUDY_CHANCE_OF_RAIN
                || c == Weather.CONDITION_FREEZING_RAIN || c == Weather.CONDITION_HAIL
                || c == Weather.CONDITION_UNKNOWN_PRECIPITATION) { return 3; }
        if (c == Weather.CONDITION_SNOW || c == Weather.CONDITION_LIGHT_SNOW
                || c == Weather.CONDITION_HEAVY_SNOW || c == Weather.CONDITION_WINTRY_MIX
                || c == Weather.CONDITION_RAIN_SNOW || c == Weather.CONDITION_LIGHT_RAIN_SNOW
                || c == Weather.CONDITION_HEAVY_RAIN_SNOW || c == Weather.CONDITION_CHANCE_OF_SNOW
                || c == Weather.CONDITION_FLURRIES || c == Weather.CONDITION_SLEET
                || c == Weather.CONDITION_ICE_SNOW || c == Weather.CONDITION_ICE) { return 5; }
        return 2;
    }

    // ---------- colours ----------

    function tierColor(tier as Number) as Number {
        if (tier == 0) { return Graphics.COLOR_GREEN; }
        if (tier == 1) { return Graphics.COLOR_YELLOW; }
        return Graphics.COLOR_RED;
    }

    function bbColor(bb as Number?) as Number {
        if (bb == null) { return Graphics.COLOR_LT_GRAY; }
        if (bb >= 50) { return Graphics.COLOR_GREEN; }
        if (bb >= 25) { return Graphics.COLOR_YELLOW; }
        return Graphics.COLOR_RED;
    }

    // Sales against where the day should be by now: on pace / up to 20 % behind / worse.
    function paceColor(n as Number, expected as Number?) as Number {
        if (expected == null) { return Graphics.COLOR_BLUE; }
        if (n >= expected) { return Graphics.COLOR_GREEN; }
        if (n * 5 >= expected * 4) { return Graphics.COLOR_YELLOW; }
        return Graphics.COLOR_RED;
    }

    // ---------- icons (drawn, no bitmaps) ----------

    // «▲ ЗАЯВКА», with «+N» for the others waiting behind it.
    function drawAlert(dc as Graphics.Dc, cx as Number, y as Number, topic as String,
                       count as Number?, color as Number) as Void {
        var text = topic;
        if (count != null && count > 1) {
            text = text + " +" + (count > 9 ? 9 : count - 1).toString();
        }
        var wText = dc.getTextWidthInPixels(text, Graphics.FONT_XTINY);
        var x = cx - (wText + 15) / 2;
        dc.setColor(color, Graphics.COLOR_TRANSPARENT);
        dc.fillPolygon([[x, y + 5], [x + 12, y + 5], [x + 6, y - 6]]);
        dc.drawText(x + 15, y, Graphics.FONT_XTINY, text,
                    Graphics.TEXT_JUSTIFY_LEFT | Graphics.TEXT_JUSTIFY_VCENTER);
    }

    function drawHeart(dc as Graphics.Dc, x as Number, y as Number) as Void {
        dc.setColor(Graphics.COLOR_RED, Graphics.COLOR_TRANSPARENT);
        dc.fillCircle(x - 4, y - 2, 4);
        dc.fillCircle(x + 4, y - 2, 4);
        dc.fillPolygon([[x - 8, y], [x + 8, y], [x, y + 8]]);
    }

    function drawShoe(dc as Graphics.Dc, x as Number, y as Number) as Void {
        dc.setColor(Graphics.COLOR_BLUE, Graphics.COLOR_TRANSPARENT);
        dc.fillPolygon([[x - 8, y + 6], [x + 8, y + 6], [x + 8, y + 2], [x + 2, y],
                        [x - 1, y - 5], [x - 6, y - 5]]);
    }

    function drawCloud(dc as Graphics.Dc, x as Number, y as Number) as Void {
        dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
        dc.fillCircle(x - 4, y + 1, 4);
        dc.fillCircle(x + 1, y - 2, 5);
        dc.fillCircle(x + 6, y + 1, 4);
        dc.fillRectangle(x - 4, y + 1, 11, 5);
    }

    function drawSun(dc as Graphics.Dc, x as Number, y as Number, r as Number) as Void {
        dc.setColor(Graphics.COLOR_YELLOW, Graphics.COLOR_TRANSPARENT);
        dc.fillCircle(x, y, r);
        for (var k = 0; k < 8; k++) {
            var a = k * Math.PI / 4;
            dc.drawLine(x + (r + 2) * Math.cos(a), y + (r + 2) * Math.sin(a),
                        x + (r + 4) * Math.cos(a), y + (r + 4) * Math.sin(a));
        }
    }

    function drawWeather(dc as Graphics.Dc, x as Number, y as Number, group as Number,
                         night as Boolean) as Void {
        if (group == 0) {
            if (night) {
                dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
                dc.fillCircle(x, y, 6);
                dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_TRANSPARENT);
                dc.fillCircle(x + 3, y - 2, 5);
            } else {
                drawSun(dc, x, y, 5);
            }
            return;
        }
        if (group == 1) {
            if (!night) { drawSun(dc, x - 3, y - 3, 4); }
            drawCloud(dc, x + 1, y + 2);
            return;
        }
        if (group == 2) {
            drawCloud(dc, x, y);
            return;
        }
        drawCloud(dc, x, y - 3);
        if (group == 3) {
            dc.setColor(Graphics.COLOR_BLUE, Graphics.COLOR_TRANSPARENT);
            dc.setPenWidth(2);
            dc.drawLine(x - 4, y + 5, x - 6, y + 9);
            dc.drawLine(x + 1, y + 5, x - 1, y + 9);
            dc.drawLine(x + 6, y + 5, x + 4, y + 9);
            dc.setPenWidth(1);
        } else if (group == 4) {
            dc.setColor(Graphics.COLOR_YELLOW, Graphics.COLOR_TRANSPARENT);
            dc.fillPolygon([[x + 2, y + 3], [x - 2, y + 8], [x + 1, y + 8], [x - 1, y + 12],
                            [x + 5, y + 6], [x + 2, y + 6], [x + 4, y + 3]]);
        } else {
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
            dc.fillCircle(x - 4, y + 8, 1);
            dc.fillCircle(x + 1, y + 8, 1);
            dc.fillCircle(x + 6, y + 8, 1);
        }
    }

    // ---------- text helpers ----------

    function kilo(v as Number) as String {
        if (v >= 1000) {
            return (v / 1000).toString() + "K";
        }
        return v.toString();
    }

    function errText(code as Number) as String {
        if (code == -104 || code == -2) { return "НЕМА ТЕЛЕФОНУ"; }
        if (code == 401) { return "КЛЮЧ?"; }
        if (code == -1) { return "СТАРТ..."; }
        return "ПОМИЛКА " + code.toString();
    }
}
