"""Cloud door for the phone app (owner approved 16/12/2026): fetch the owner's last days from Garmin and hand
them straight to the owner's phone, so it works while the PC is off. Nothing is stored or logged on the server.

Two environment variables, typed by the owner in the Vercel dashboard (never in this code):
  LGV_GARMIN_KEY  Garmin Personal API key
  LGV_CLOUD_CODE  access code, at least 20 printable ASCII characters; the phone sends it as a Bearer header
Missing or too short -> the door stays shut (503).

deploy_phone.ps1 copies core/longevity/garmin_api.py into api/_lgv/ of the published folder.
"""
import hmac
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from _lgv import garmin_api as G          # published folder
except ImportError:
    from longevity import garmin_api as G     # this repo (tests)

MIN_CODE = 20
DAYS = 7
VN = timezone(timedelta(hours=7))


def collect(api, today, days=DAYS):
    """({day: {metric: value}}, [names of the data sets that failed]) - same day shape as /api/export."""
    start = today - timedelta(days=days - 1)
    all_days = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    wanted = set(G.DAILY_METRICS)
    out, failed = {}, []

    def keep(day, kind, payload):
        for metric, value, _unit in G.extract(kind, day, payload):
            if metric in wanted:
                out.setdefault(day, {"source": "garmin_api", "kind": "measured"})[metric] = value

    def take(name, for_days, kind, path, params=None, optional=False):
        try:
            payload = api.get(path, params)
            for d in for_days:
                keep(d, kind, payload)
        except Exception as e:
            if not (optional and "HTTP 404" in str(e)):   # watches without VO2max / HRV answer 404
                failed.append(name)

    span = (start.isoformat(), today.isoformat())
    take("summary", all_days, "summary", "/usersummary-service/v2/dailysummaries",
         {"startDate": span[0], "endDate": span[1]})
    take("maxmet", all_days, "maxmet", f"/metrics-service/metrics/maxmet/daily/{span[0]}/{span[1]}", optional=True)
    for d in all_days:
        take("sleep", [d], "sleep", "/sleep-service/sleep/dailySleep", {"date": d})
        take("hrv", [d], "hrv", f"/hrv-service/hrv/{d}", optional=True)
    return out, sorted(set(failed))


def answer(auth, env, make_api=None, today=None):
    """(status, body). Never returns the key, the code or anything about the request headers."""
    key, code = (env.get("LGV_GARMIN_KEY") or "").strip(), (env.get("LGV_CLOUD_CODE") or "").strip()
    if not key or len(code) < MIN_CODE or not code.isascii():
        return 503, {"error": "not_configured"}
    # 403, not 401: the PC build of the app reloads the page on a 401 from its own /api/
    if not hmac.compare_digest((auth or "").encode("utf-8"), f"Bearer {code}".encode("utf-8")):
        return 403, {"error": "bad_code"}
    try:
        api = (make_api or G.Api)(key)
    except Exception:
        return 502, {"error": "garmin_key"}
    try:
        days, failed = collect(api, today or datetime.now(VN).date())
    finally:
        api.close()
    if not days and failed:
        return 502, {"error": "garmin_data", "failed": failed}
    return 200, {"app": "longevity-local", "version": 1, "days": days, "failed": failed}


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = answer(self.headers.get("Authorization"), os.environ)
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass
