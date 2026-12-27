// DAN.OS watch face for the fenix 7 Solar (R18).
// The background service fetches /watch/face through the phone every 15 min;
// the view draws the time, the day's verdict, a health / Body Battery
// half-ring, a sales plan-fact half-ring, heart rate, steps and the weather.

import Toybox.Application;
import Toybox.Background;
import Toybox.Cryptography;
import Toybox.Lang;
import Toybox.StringUtil;
import Toybox.System;
import Toybox.Time;
import Toybox.WatchUi;

const URL = "https://dan-os-production.up.railway.app/watch/face";
const EVERY_SEC = 15 * 60;
const PAIRING_EVERY_SEC = 5 * 60;   // the shortest period Connect IQ allows
const SAMPLE = false;               // CI flips it for the simulator screenshot only

(:background)
class DanOsApp extends Application.AppBase {

    function initialize() {
        AppBase.initialize();
    }

    function getInitialView() {
        if (SAMPLE) {
            Application.Storage.setValue("face", {"v" => 3, "at" => "15:40", "koff" => 7200,
                "tier" => 1, "plan" => "easy", "bb" => 77, "hl" => 1, "fl" => 0,
                "n" => 23, "prev" => 19, "eur" => 41200, "sp" => 30, "se" => 21,
                "al" => 1, "ak" => "ЗАЯВКА", "ac" => 2});
            Application.Storage.setValue("faceAt", Time.now().value());
            Application.Storage.deleteValue("pair");
            return [new DanOsView()];      // the screenshot build never calls the server
        }
        ensureKey();
        schedule();
        return [new DanOsView()];
    }

    function getServiceDelegate() {
        return [new DanOsService()];
    }

    // The watch's own random key: made once, kept in storage, never shown.
    function ensureKey() as Void {
        var key = Application.Storage.getValue("key");
        if (key == null) {
            var bytes = Cryptography.randomBytes(16);
            key = StringUtil.convertEncodedString(bytes, {
                :fromRepresentation => StringUtil.REPRESENTATION_BYTE_ARRAY,
                :toRepresentation => StringUtil.REPRESENTATION_STRING_HEX
            });
            Application.Storage.setValue("key", key);
        }
    }

    function schedule() as Void {
        var period = Application.Storage.getValue("pair") != null ? PAIRING_EVERY_SEC : EVERY_SEC;
        if (Application.Storage.getValue("face") == null && Application.Storage.getValue("pair") == null) {
            period = PAIRING_EVERY_SEC;
        }
        Background.registerForTemporalEvent(new Time.Duration(period));
    }

    function onBackgroundData(data) as Void {
        if (data instanceof Dictionary) {
            if (data.hasKey("pair")) {
                Application.Storage.setValue("pair", data["pair"]);
            } else {
                Application.Storage.setValue("face", data);
                Application.Storage.setValue("faceAt", Time.now().value());
                Application.Storage.deleteValue("pair");
            }
            Application.Storage.deleteValue("err");
        } else if (data instanceof Number) {
            Application.Storage.setValue("err", data);
            if (data == 401) {
                Application.Storage.deleteValue("face");
            }
        }
        schedule();
        WatchUi.requestUpdate();
    }
}
