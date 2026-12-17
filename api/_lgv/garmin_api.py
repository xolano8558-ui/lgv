"""Pull the owner's own data from the official Garmin Connect Personal API into SQLite.

Endpoints and the key -> bearer-token exchange follow Garmin's official client
(github.com/garmin/connect-personal-api-python, Apache-2.0); this is a small independent
re-implementation on httpx so no new package is installed.

- The API key is read only from data/secrets/garmin_key.bin (DPAPI, this Windows account);
  it is never logged, printed or written anywhere else. A fresh bearer token is requested each
  run and kept in memory only.
- Read only. Raw JSON is kept per day and kind (api_daily) so nothing is lost when Garmin field
  names differ from what is parsed here; parsed numbers go to `sample` with source='garmin_api'.
- Activities: the original FIT file is downloaded and passed to the existing FIT importer, which
  de-duplicates by file hash and by (start_time, sport), so a run already copied over USB is not
  counted twice.
- Retries 429/5xx with backoff; one failing data set does not stop the others.

Usage: python -m longevity.garmin_api [--days N] [--check]
"""
from __future__ import annotations

import ctypes
import io
import json
import sqlite3
import sys
import time
import zipfile
from ctypes import wintypes
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import fit_import

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
KEY_FILE = DATA / "secrets" / "garmin_key.bin"

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_daily(day TEXT, kind TEXT, json TEXT, fetched_at TEXT, PRIMARY KEY(day, kind));
CREATE TABLE IF NOT EXISTS api_run(started_at TEXT PRIMARY KEY, ok INTEGER, summary TEXT);
"""


# ---------------------------------------------------------------- key (DPAPI)
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_encrypt(data: bytes) -> bytes:
    """Same as PowerShell ProtectedData.Protect(CurrentUser): only this Windows account can read it back."""
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise RuntimeError("Không mã hóa được khóa")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_decrypt(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0,
                                                     ctypes.byref(blob_out)):
        raise RuntimeError("Không giải mã được khóa (khóa tạo ở tài khoản Windows khác?)")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def load_key(path: Path | None = None) -> str | None:
    """Server: environment LGV_GARMIN_KEY or data/secrets/garmin_key.secret. PC: the DPAPI file, as before."""
    if path is None:
        from . import secret_store
        if secret_store.has("garmin_key", KEY_FILE.parent):
            return secret_store.get("garmin_key", KEY_FILE.parent)
        path = KEY_FILE
    if not path.exists():
        return None
    return _dpapi_decrypt(path.read_bytes()).decode("utf-8").strip()


def has_key() -> bool:
    from . import secret_store
    return secret_store.has("garmin_key", KEY_FILE.parent) or KEY_FILE.exists()


# ---------------------------------------------------------------- HTTP
class Api:
    def __init__(self, key: str, client: httpx.Client | None = None):
        self._c = client or httpx.Client(base_url=BASE_URL, timeout=30.0)
        r = self._request("POST", TOKEN_PATH, headers={"Accept": "*/*", "Authorization": f"ApiKey {key}"})
        self._auth = {"Authorization": f"Bearer {r.text.strip()}"}

    def _request(self, method, path, **kw):
        for attempt in range(4):
            try:
                r = self._c.request(method, path, **kw)
            except httpx.TransportError:
                # network not up yet (e.g. PC just woke from sleep): wait and retry
                if attempt == 3:
                    raise RuntimeError(f"{method} {path.split('?')[0]} -> không có mạng sau 4 lần thử")
                time.sleep(15 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt * 2)
                continue
            if r.status_code >= 400:
                # never echo request headers (they hold the key or token)
                raise RuntimeError(f"{method} {path.split('?')[0]} -> HTTP {r.status_code}")
            return r
        raise RuntimeError("unreachable")

    def get(self, path, params=None, accept="application/json"):
        r = self._request("GET", path, params=params, headers={**self._auth, "Accept": accept})
        if accept != "application/json":
            return r.content
        return r.json() if r.content else None

    def close(self):
        self._c.close()


# ---------------------------------------------------------------- parsing (defensive)
def _first(d, *keys):
    """First present key, also looking one level into dicts (Garmin nests some summaries)."""
    if not isinstance(d, dict):
        return None
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    for v in d.values():
        if isinstance(v, dict):
            for k in keys:
                if v.get(k) is not None:
                    return v[k]
    return None


def extract(kind: str, day: str, payload) -> list[tuple[str, float, str]]:
    """Return (metric, value, unit) rows for one day. Unknown shapes return []."""
    out = []
    if kind == "maxmet":
        # /metrics-service/metrics/maxmet/daily: list of {generic: {calendarDate, vo2MaxPreciseValue, fitnessAge}}
        for r in payload if isinstance(payload, list) else []:
            g = r.get("generic") if isinstance(r, dict) else None
            if not isinstance(g, dict) or str(g.get("calendarDate", ""))[:10] != day:
                continue
            v = g.get("vo2MaxPreciseValue") or g.get("vo2MaxValue")
            if isinstance(v, (int, float)) and 15 <= v <= 90:
                out.append(("vo2max", float(v), "ml/kg/min"))
            fa = g.get("fitnessAge")
            if isinstance(fa, (int, float)) and 10 <= fa <= 110:
                out.append(("fitness_age", float(fa), "years"))
        return out
    if kind == "summary":
        rows = payload.get("data", []) if isinstance(payload, dict) else (payload or [])
        for r in rows if isinstance(rows, list) else []:
            if str(r.get("calendarDate", day))[:10] != day:
                continue
            # Real Personal API shape (seen 26/11/2026): nested groups, e.g. heartRate.restingValue
            def at(*path):
                v = r
                for p in path:
                    v = v.get(p) if isinstance(v, dict) else None
                return v
            for metric, path, unit in (("resting_hr", ("heartRate", "restingValue"), "bpm"),
                                       ("hr_min_day", ("heartRate", "minValue"), "bpm"),
                                       ("steps_total", ("movement", "steps", "value"), "steps"),
                                       ("stress_avg", ("stress", "avgLevel"), "score"),
                                       ("body_battery_high", ("bodyBattery", "maxValue"), "score"),
                                       ("body_battery_low", ("bodyBattery", "minValue"), "score"),
                                       ("resp_avg", ("respiration", "avgValue"), "brpm"),
                                       ("intensity_moderate_min", ("intensityMinutes", "moderate"), "min"),
                                       ("intensity_vigorous_min", ("intensityMinutes", "vigorous"), "min"),
                                       ("hr_max_day", ("heartRate", "maxValue"), "bpm"),
                                       ("steps_distance_m", ("movement", "steps", "distanceInMeters"), "m"),
                                       ("floors_up", ("movement", "floorsAscended", "value"), "floors"),
                                       ("calories_total", ("calories", "burnedTotal"), "kcal"),
                                       ("calories_active", ("calories", "burnedActive"), "kcal"),
                                       ("calories_resting", ("calories", "burnedResting"), "kcal"),
                                       ("stress_max", ("stress", "maxLevel"), "score"),
                                       ("bb_charged", ("bodyBattery", "chargedValue"), "score"),
                                       ("bb_drained", ("bodyBattery", "drainedValue"), "score"),
                                       ("hydration_ml", ("hydration", "consumedInMl"), "ml"),
                                       ("hydration_goal_ml", ("hydration", "goalInMl"), "ml"),
                                       ("resp_min", ("respiration", "minValue"), "brpm"),
                                       ("resp_max", ("respiration", "maxValue"), "brpm")):
                v = at(*path)
                if v is None:   # older flat names, kept as a fallback
                    v = _first(r, {"resting_hr": "restingHeartRate", "steps_total": "totalSteps",
                                   "stress_avg": "averageStressLevel"}.get(metric, "_none_"))
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    out.append((metric, float(v), unit))
            # hours of the day the summary covers: under 24 means the watch has not synced the rest of the day yet,
            # so day totals (calories, steps) are partial
            cov = at("wellnessChronology", "totalDurationInMillis")
            if isinstance(cov, (int, float)) and cov > 0:
                out.append(("day_coverage_h", round(cov / 3.6e6, 1), "h"))
            # time spent in each stress band (Garmin: rest 0-25, low 26-50, medium 51-75, high 76-100)
            for metric, key in (("stress_rest_min", "restDurationInMillis"), ("stress_low_min", "lowStressDurationInMillis"),
                                ("stress_med_min", "mediumStressDurationInMillis"), ("stress_high_min", "highStressDurationInMillis")):
                v = at("stress", key)
                if isinstance(v, (int, float)) and v >= 0:
                    out.append((metric, round(v / 60000), "min"))
    elif kind == "sleep":
        v = _first(payload, "sleepTimeSeconds")
        if isinstance(v, (int, float)) and v > 0:
            out.append(("sleep_seconds", float(v), "s"))
        for metric, key in (("sleep_deep_s", "deepSleepSeconds"), ("sleep_rem_s", "remSleepSeconds"),
                            ("sleep_light_s", "lightSleepSeconds"), ("sleep_awake_s", "awakeSleepSeconds")):
            v = _first(payload, key)
            if isinstance(v, (int, float)) and v >= 0:
                out.append((metric, float(v), "s"))
        if isinstance(payload, dict) and payload.get("sleepTimeSeconds"):   # only for a recorded night
            for metric, key, unit in (("sleep_hr_avg", "avgHeartRate", "bpm"), ("sleep_stress_avg", "avgSleepStress", "score"),
                                      ("sleep_resp_avg", "averageRespirationValue", "brpm"), ("sleep_awake_count", "awakeCount", "count")):
                v = payload.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    out.append((metric, float(v), unit))
            out.extend(_sleep_factors(payload))
        score = _first(payload, "overallSleepScore", "sleepScore")
        if score is None:
            scores = _first(payload, "sleepScores")          # Garmin Connect shape: sleepScores.overall.value
            score = scores.get("overall") if isinstance(scores, dict) else None
        if isinstance(score, dict):
            score = score.get("value")
        if isinstance(score, (int, float)):
            out.append(("sleep_score", float(score), "score"))
    elif kind == "hrv":
        v = _first(payload, "lastNightAvg")
        if isinstance(v, (int, float)) and v > 0:
            out.append(("hrv_night_avg", float(v), "ms"))
    return out


QUAL = {"EXCELLENT": 4, "GOOD": 3, "FAIR": 2, "POOR": 1}   # Garmin sleep-score factor ratings as numbers


def _sleep_factors(p: dict) -> list:
    """Garmin's sleep-score breakdown (what the Garmin Connect sleep page shows): each factor's rating,
    stage percentages with Garmin's recommended range, sleep need, and bed/wake clock times."""
    out = []
    sc = p.get("sleepScores") if isinstance(p.get("sleepScores"), dict) else {}
    for name, key in (("duration", "totalDuration"), ("stress", "stress"), ("awake", "awakeCount"), ("rem", "remPercentage"),
                      ("light", "lightPercentage"), ("deep", "deepPercentage"), ("restless", "restlessness")):
        f = sc.get(key)
        if not isinstance(f, dict):
            continue
        q = QUAL.get(str(f.get("qualifierKey", "")).upper())
        if q:
            out.append((f"sleep_q_{name}", float(q), "rating"))
        if name in ("rem", "light", "deep"):
            for metric, k in ((f"sleep_pct_{name}", "value"), (f"sleep_rng_{name}_lo", "optimalStart"), (f"sleep_rng_{name}_hi", "optimalEnd")):
                v = f.get(k)
                if isinstance(v, (int, float)) and 0 <= v <= 100:
                    out.append((metric, float(v), "%"))
    need = p.get("sleepNeed") if isinstance(p.get("sleepNeed"), dict) else {}
    if isinstance(need.get("actual"), (int, float)) and 240 <= need["actual"] <= 720:
        out.append(("sleep_need_min", float(need["actual"]), "min"))
    for metric, key in (("sleep_start_min", "sleepStartTimestampLocal"), ("sleep_end_min", "sleepEndTimestampLocal")):
        v = p.get(key)    # "local" epoch ms: local clock time written as if it were UTC
        if isinstance(v, (int, float)) and v > 0:
            out.append((metric, float(round((v / 1000 % 86400) / 60)), "min_of_day"))
    return out


# Every per-day metric the app reads back (API, export to the phone, phone shim keep the same list).
DAILY_METRICS = ("resting_hr", "hr_min_day", "hr_max_day", "steps_total", "steps_distance_m", "floors_up",
                 "calories_total", "calories_active", "calories_resting", "stress_avg", "stress_max",
                 "stress_rest_min", "stress_low_min", "stress_med_min", "stress_high_min",
                 "body_battery_high", "body_battery_low", "bb_charged", "bb_drained", "hydration_ml",
                 "resp_avg", "resp_min", "resp_max", "intensity_moderate_min", "intensity_vigorous_min",
                 "sleep_seconds", "sleep_score", "sleep_deep_s", "sleep_rem_s", "sleep_light_s", "sleep_awake_s",
                 "sleep_hr_avg", "sleep_stress_avg", "sleep_resp_avg", "sleep_awake_count",
                 "sleep_q_duration", "sleep_q_stress", "sleep_q_awake", "sleep_q_rem", "sleep_q_light", "sleep_q_deep", "sleep_q_restless",
                 "sleep_pct_rem", "sleep_pct_light", "sleep_pct_deep", "sleep_rng_rem_lo", "sleep_rng_rem_hi",
                 "sleep_rng_light_lo", "sleep_rng_light_hi", "sleep_rng_deep_lo", "sleep_rng_deep_hi",
                 "sleep_need_min", "sleep_start_min", "sleep_end_min", "hydration_goal_ml", "day_coverage_h",
                 "hrv_night_avg", "vo2max", "fitness_age")


def reextract(con: sqlite3.Connection) -> int:
    """Re-read the stored API answers (api_daily) after extract() learned new fields. No network."""
    n = 0
    for day, kind, js in con.execute("SELECT day, kind, json FROM api_daily").fetchall():
        for metric, value, unit in extract(kind, day, json.loads(js)):
            con.execute("INSERT OR REPLACE INTO sample VALUES(?,?,?,?,?,?,?)",
                        (f"{day}T12:00:00+07:00", metric, value, unit, "garmin_api", "measured", None))
            n += 1
    con.commit()
    return n


# ---------------------------------------------------------------- sync
def sync(api: Api, con: sqlite3.Connection, days: int = 3, today: date | None = None,
         raw_dir: Path | None = None) -> dict:
    today = today or date.today()
    start = today - timedelta(days=days - 1)
    con.executescript(SCHEMA + fit_import.SCHEMA)
    now = datetime.now(timezone.utc).isoformat()
    report = {"days": days, "samples": 0, "activities": 0, "errors": []}

    def keep(day, kind, payload):
        con.execute("INSERT OR REPLACE INTO api_daily VALUES(?,?,?,?)", (day, kind, json.dumps(payload), now))
        for metric, value, unit in extract(kind, day, payload):
            ts = f"{day}T12:00:00+07:00"   # daily value: stamped at local noon, one row per day
            con.execute("INSERT OR REPLACE INTO sample VALUES(?,?,?,?,?,?,?)",
                        (ts, metric, value, unit, "garmin_api", "measured", None))
            report["samples"] += 1

    try:
        summ = api.get("/usersummary-service/v2/dailysummaries",
                       {"startDate": start.isoformat(), "endDate": today.isoformat()})
        for i in range(days):
            keep((start + timedelta(days=i)).isoformat(), "summary", summ)
    except Exception as e:
        report["errors"].append(f"summary: {e}")
    try:   # VO2max / fitness age: Garmin only has these after outdoor runs with GPS + HR
        mm = api.get(f"/metrics-service/metrics/maxmet/daily/{start.isoformat()}/{today.isoformat()}")
        for i in range(days):
            keep((start + timedelta(days=i)).isoformat(), "maxmet", mm)
    except Exception as e:
        if "HTTP 404" not in str(e):   # watches/days without VO2max return 404, not a sync failure
            report["errors"].append(f"maxmet: {e}")
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        for kind, path, params in (("sleep", "/sleep-service/sleep/dailySleep", {"date": d}),
                                   ("hrv", f"/hrv-service/hrv/{d}", None)):
            try:
                keep(d, kind, api.get(path, params))
            except Exception as e:
                if not (kind == "hrv" and "HTTP 404" in str(e)):   # watches without HRV Status (e.g. FR245) return 404
                    report["errors"].append(f"{kind} {d}: {e}")

    try:
        acts = api.get("/activitylist-service/activities/search/activities",
                       {"start": 0, "limit": 50, "startDate": start.isoformat(), "endDate": today.isoformat()}) or []
        raw_dir = raw_dir or DATA / "raw" / "garmin_api"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for a in acts if isinstance(acts, list) else []:
            aid = a.get("activityId")
            if not aid:
                continue
            target = raw_dir / f"{aid}.fit"
            if not target.exists():
                blob = api.get(f"/download-service/files/activity/{aid}",
                               accept="application/zip, application/x-zip-compressed, application/octet-stream")
                try:
                    with zipfile.ZipFile(io.BytesIO(blob)) as z:
                        name = next(n for n in z.namelist() if n.lower().endswith(".fit"))
                        target.write_bytes(z.read(name))
                except zipfile.BadZipFile:
                    target.write_bytes(blob)
            res = fit_import.import_file(con, target)
            report["activities"] += res.get("activities", 0)
    except Exception as e:
        report["errors"].append(f"activities: {e}")

    con.execute("INSERT OR REPLACE INTO api_run VALUES(?,?,?)",
                (now, int(not report["errors"]), json.dumps(report, ensure_ascii=False)))
    con.commit()
    return report


def main(argv: list[str]) -> int:
    key = load_key()
    if key is None:
        print("Chưa có khóa Garmin. Chạy set_garmin_key.ps1 để nhập khóa.")
        return 0          # not an error: the scheduled task simply has nothing to do yet
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 3
    try:
        api = Api(key)
    except Exception as e:      # record the failure so the app shows it instead of silence
        con = sqlite3.connect(DATA / "health.db")
        try:
            con.executescript(SCHEMA)
            con.execute("INSERT OR REPLACE INTO api_run VALUES(?,?,?)", (datetime.now(timezone.utc).isoformat(), 0,
                        json.dumps({"errors": [f"token: {e}"]}, ensure_ascii=False)))
            con.commit()
        finally:
            con.close()
        print(f"Lỗi: {e}")
        return 1
    del key
    try:
        if "--check" in argv:
            prof = api.get("/userprofile-service/userprofile/settings")
            print("Kết nối Garmin Personal API: OK" if prof is not None else "Kết nối được nhưng không có dữ liệu hồ sơ")
            days = 7
        con = sqlite3.connect(DATA / "health.db")
        try:
            rep = sync(api, con, days)
        finally:
            con.close()
    finally:
        api.close()
    print(json.dumps(rep, ensure_ascii=False))
    return 0 if not rep["errors"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
