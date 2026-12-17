"""Daily brief for the owner's Claude assistant (owner approved 17/12/2026, AGENTS.md rule 4 (e)).

POST /api/brief with "Authorization: Bearer <LGV_CLOUD_CODE>": the phone stores today's short brief. Kept 14 days
in Upstash Redis (lgv:brief:<day>). This project never answers a read; the assistant reads through the separate,
Vercel-Authentication-protected project in cloud-brief/ with a read-only Redis token.
Only the fields below are kept; anything else in the request is dropped. Nothing is logged.
"""
import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cloud.kv import Kv, Missing  # noqa: E402

KEEP_SECONDS = 15 * 86400          # 14 full days plus today
MAX_BYTES = 8000
MIN_CODE = 20
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
FIELDS = {"day", "made_at", "reminders_left", "level", "level_label", "trained", "ran_km", "steps", "sleep_h",
          "sleep_score", "body_battery_high", "body_battery_low", "garmin_synced", "todo"}


def clean(brief):
    if not isinstance(brief, dict) or not _DAY.fullmatch(str(brief.get("day", ""))):
        return None
    out = {k: v for k, v in brief.items() if k in FIELDS}
    raw = json.dumps(out, ensure_ascii=False)
    return out if len(raw.encode("utf-8")) <= MAX_BYTES else None


def answer(method, auth, raw_body, env, kv_factory=Kv):
    code = (env.get("LGV_CLOUD_CODE") or "").strip()
    if len(code) < MIN_CODE or not code.isascii():
        return 503, {"error": "not_configured"}
    if not hmac.compare_digest((auth or "").encode("utf-8"), f"Bearer {code}".encode("utf-8")):
        return 403, {"error": "bad_code"}
    if method != "POST":
        return 405, {"error": "method"}
    try:
        brief = clean(json.loads(raw_body or b"{}"))
    except ValueError:
        brief = None
    if brief is None:
        return 400, {"error": "Bản tóm tắt không hợp lệ."}
    try:
        kv = kv_factory(env)
    except Missing:
        return 503, {"error": "no_storage"}
    kv.one("SET", f"lgv:brief:{brief['day']}", json.dumps(brief, ensure_ascii=False), "EX", KEEP_SECONDS)
    return 200, {"ok": True}


class handler(BaseHTTPRequestHandler):
    def _go(self, method):
        n = min(int(self.headers.get("Content-Length") or 0), MAX_BYTES * 2)
        raw_in = self.rfile.read(n) if n else b""
        try:
            status, body = answer(method, self.headers.get("Authorization"), raw_in, os.environ)
        except Exception:
            status, body = 502, {"error": "server"}
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")

    def log_message(self, *args):
        pass
