import Toybox.Application;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.SensorHistory;
import Toybox.System;
import Toybox.Time;
import Toybox.Time.Gregorian;
import Toybox.WatchUi;

const STALE_SEC = 2 * 60 * 60;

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
        dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_BLACK);
        dc.clear();

        var raw = Application.Storage.getValue("face");
        var face = null as Dictionary?;
        if (raw instanceof Dictionary) {
            face = raw as Dictionary;
        }
        var faceAt = Application.Storage.getValue("faceAt");
        var stale = faceAt == null || Time.now().value() - (faceAt as Number) > STALE_SEC;
        var fresh = (face != null && !stale) ? face : null;
        var tier = fresh != null ? fresh["tier"] : null;

        // 1. the verdict ring
        var ring = Graphics.COLOR_DK_GRAY;
        var word = "--";
        if (tier != null && !stale) {
            if (tier == 0) { ring = Graphics.COLOR_GREEN; word = "МОЖНА"; }
            else if (tier == 1) { ring = Graphics.COLOR_YELLOW; word = "ЛЕГКО"; }
            else { ring = Graphics.COLOR_RED; word = "ПАУЗА"; }
        }
        dc.setPenWidth(7);
        dc.setColor(ring, Graphics.COLOR_TRANSPARENT);
        dc.drawCircle(cx, cy, cx - 4);
        dc.setPenWidth(1);

        // 2. date and time (device language and 12/24 h setting)
        var now = Gregorian.info(Time.now(), Time.FORMAT_MEDIUM);
        dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.16, Graphics.FONT_TINY,
                    Lang.format("$1$ $2$", [now.day_of_week, now.day]),
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        var hour = now.hour;
        if (!System.getDeviceSettings().is24Hour) {
            hour = hour % 12;
            if (hour == 0) { hour = 12; }
        }
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.37, Graphics.FONT_NUMBER_HOT,
                    Lang.format("$1$:$2$", [hour.format("%02d"), now.min.format("%02d")]),
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);

        // 3. the verdict word
        dc.setColor(ring == Graphics.COLOR_DK_GRAY ? Graphics.COLOR_LT_GRAY : ring,
                    Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.555, Graphics.FONT_SMALL, word,
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);

        // 4. two columns: Body Battery (live) | Travelon sales today
        var lx = cx - w * 0.18;
        var rx = cx + w * 0.18;
        var y0 = h * 0.645;
        var y1 = h * 0.72;
        var y2 = h * 0.795;
        dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
        dc.drawText(lx, y0, Graphics.FONT_XTINY, "BB", Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        dc.drawText(rx, y0, Graphics.FONT_XTINY, "ЗАЯВКИ", Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);

        var bb = bodyBattery();
        dc.setColor(bbColor(bb), Graphics.COLOR_TRANSPARENT);
        dc.drawText(lx, y1, Graphics.FONT_MEDIUM, bb == null ? "--" : bb.toString(),
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        var wake = fresh != null ? fresh["bb"] : null;
        if (wake != null) {
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(lx, y2, Graphics.FONT_XTINY, "РАНОК " + wake.toString(),
                        Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        }

        var n = fresh != null ? fresh["n"] : null;
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(rx, y1, Graphics.FONT_MEDIUM, n == null ? "--" : n.toString(),
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        if (fresh != null && n != null) {
            var prev = fresh["prev"];
            var eur = fresh["eur"];
            var parts = "";
            if (prev != null) {
                var d = (n as Number) - (prev as Number);
                parts = (d >= 0 ? "+" : "") + d.toString();
                dc.setColor(d >= 0 ? Graphics.COLOR_GREEN : Graphics.COLOR_RED, Graphics.COLOR_TRANSPARENT);
            }
            if (eur != null) {
                parts = parts + (parts.length() > 0 ? "  " : "") + kilo(eur as Number) + "€";
            }
            dc.drawText(rx, y2, Graphics.FONT_XTINY, parts,
                        Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        }

        // 5. bottom: pairing code, an error, or the time of the data + watch battery
        var pair = Application.Storage.getValue("pair");
        var err = Application.Storage.getValue("err");
        var bottom;
        var bottomColor = Graphics.COLOR_DK_GRAY;
        if (pair != null) {
            bottom = "КОД " + pair.toString();
            bottomColor = Graphics.COLOR_ORANGE;
        } else if (err != null && (face == null || stale)) {
            bottom = errText(err as Number);
            bottomColor = Graphics.COLOR_ORANGE;
        } else {
            var bat = System.getSystemStats().battery.toNumber();
            var at = face != null ? face["at"] : null;
            bottom = (at == null ? "" : at.toString() + "  ") + bat.toString() + "%";
        }
        dc.setColor(bottomColor, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h * 0.9, Graphics.FONT_XTINY, bottom,
                    Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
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

    function bbColor(bb as Number?) as Number {
        if (bb == null) { return Graphics.COLOR_LT_GRAY; }
        if (bb >= 50) { return Graphics.COLOR_GREEN; }
        if (bb >= 25) { return Graphics.COLOR_YELLOW; }
        return Graphics.COLOR_RED;
    }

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
