"""Reminder notifications from Vercel, so they ring while the PC is off (owner approved 17/12/2026).

Same content rule as core/longevity/push.py: the message holds only the reminder's time. No title, no health data.

POST /api/push  {"op": ...}  with "Authorization: Bearer <LGV_CLOUD_CODE>" (the phone's access code)
  key | subscribe {endpoint, keys} | unsubscribe {endpoint} | status {endpoint} | test {endpoint}
  schedule {moments: ["2026-12-17T06:30:00+07:00", ...]}   the phone's coming reminder moments (times only)
GET  /api/push?tick  with "Authorization: Bearer <LGV_TICK_CODE>": called every 5 minutes by Upstash QStash.

Environment (typed by the owner in Vercel, never in this code): LGV_CLOUD_CODE, LGV_TICK_CODE, LGV_VAPID_PRIVATE,
LGV_VAPID_PUBLIC, and the Upstash Redis variables (see _cloud/kv.py). Storage: lgv:dev:* (subscriptions),
lgv:sched (moments), lgv:sent:* (one per moment and device, written BEFORE sending so a moment never rings twice).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cloud.kv import Kv, Missing  # noqa: E402

VN = timezone(timedelta(hours=7))
MIN_CODE = 20
MAX_DEVICES = 10
MAX_MOMENTS = 200
LATE = timedelta(minutes=30)           # a moment older than this is not sent (same as the PC)
TTL = 30 * 60
SUB = "mailto:lucid-lite@example.com"  # VAPID contact: deliberately not a real address
HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com")
HOST_SUFFIXES = (".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")
_ENDPOINT = re.compile(r"https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::443)?/[A-Za-z0-9._~%!$&'()*+,;=:@/?-]*")
_B64 = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+07:00")
P = "lgv:"


def _unb64(s):
    if not isinstance(s, str) or not _B64.fullmatch(s):
        raise ValueError("base64")
    s = s.rstrip("=")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def valid_endpoint(url):
    m = _ENDPOINT.fullmatch(url) if isinstance(url, str) and len(url) <= 1500 else None
    return bool(m) and (m[1] in HOSTS or m[1].endswith(HOST_SUFFIXES))


def valid_keys(keys):
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        point, secret = _unb64(keys.get("p256dh")), _unb64(keys.get("auth"))
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except (ValueError, AttributeError, TypeError):
        return False
    return len(point) == 65 and point[0] == 4 and len(secret) == 16


def device_id(endpoint):
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:32]


def _same(given, code):
    return hmac.compare_digest((given or "").encode("utf-8"), f"Bearer {code}".encode("utf-8"))


def _code_ok(code):
    return len(code) >= MIN_CODE and code.isascii()


def _iso(t):
    return t.astimezone(VN).isoformat(timespec="seconds")


def _hm(iso):
    return iso[11:16]


# ---------- sending (pywebpush, imported only when needed) ----------
def send_webpush(subscription, payload, env, kv):
    """One POST to the push service; returns its status code. The signed header is reused for 50 minutes
    (Apple refuses a new token more often than about once an hour)."""
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush
    audience = "https://" + urlsplit(subscription["endpoint"]).hostname
    cache = P + "vapid:" + hashlib.sha256(audience.encode()).hexdigest()[:16]
    raw = kv.one("GET", cache)
    headers = json.loads(raw) if raw else None
    if not headers:
        claims = {"sub": SUB, "aud": audience, "exp": int(datetime.now(timezone.utc).timestamp()) + 12 * 3600}
        headers = Vapid.from_string(env["LGV_VAPID_PRIVATE"].strip()).sign(claims)
        kv.one("SET", cache, json.dumps(headers), "EX", 3000)
    try:
        return webpush(subscription, data=payload, ttl=TTL, timeout=10, headers={"Urgency": "high", **headers}).status_code
    except WebPushException as e:
        if e.response is None:
            raise
        return e.status_code


sender = send_webpush   # replaced by tests


def _attempt(kv, env, dev, body, now):
    """'sent' | 'gone' | 'retry' | 'failed'. Records the result on the device; errors never hold the address."""
    payload = json.dumps({"title": "LUCID", "body": body}, ensure_ascii=False)
    try:
        status = sender({"endpoint": dev["endpoint"], "keys": dev["keys"]}, payload, env, kv)
        error = None if 200 <= status <= 202 else f"Máy chủ thông báo trả mã {status}"
    except Exception as e:
        status, error = 0, f"Lỗi khi gửi ({type(e).__name__})"
    did = device_id(dev["endpoint"])
    if status in (404, 410):
        kv.run(("DEL", P + "dev:" + did), ("SREM", P + "devs", did))
        return "gone"
    if error is None:
        dev["last_sent_at"] = _iso(now)
    else:
        dev["last_error"], dev["last_error_at"] = error, _iso(now)
    kv.one("SET", P + "dev:" + did, json.dumps(dev))
    if error is None:
        return "sent"
    return "retry" if status == 429 or status >= 500 else "failed"


def _devices(kv):
    ids = kv.one("SMEMBERS", P + "devs") or []
    if not ids:
        return []
    raws = kv.run(*[("GET", P + "dev:" + i) for i in ids])
    return [json.loads(r) for r in raws if r]


# ---------- the timer ----------
def tick(kv, env, now):
    """Send every moment that fell due in the last 30 minutes, once per device. Returns how many were sent."""
    kv.one("SET", P + "last_tick", _iso(now))
    moments = json.loads(kv.one("GET", P + "sched") or "[]")
    due = [m for m in moments if now - LATE < datetime.fromisoformat(m) <= now]
    if not due:
        return 0
    sent = 0
    for dev in _devices(kv):
        did = device_id(dev["endpoint"])
        for m in due:
            mark = P + f"sent:{m}:{did}"
            if kv.one("SET", mark, "1", "NX", "EX", 2 * 86400) != "OK":
                continue                                   # already sent (or being sent) by an earlier tick
            result = _attempt(kv, env, dev, f"Nhắc lúc {_hm(m)}", now)
            if result == "retry":
                kv.one("DEL", mark)                        # the service clearly did not take it: next tick tries again
            sent += result == "sent"
            if result == "gone":
                break
    return sent


# ---------- the phone's calls ----------
def phone(op, body, kv, env, now):
    if op == "key":
        return 200, {"key": env.get("LGV_VAPID_PUBLIC", "").strip()}
    if op == "schedule":
        moments = body.get("moments")
        if not isinstance(moments, list) or len(moments) > MAX_MOMENTS or not all(isinstance(m, str) and _MOMENT.fullmatch(m) for m in moments):
            return 400, {"error": "Giờ mốc không hợp lệ."}
        kv.one("SET", P + "sched", json.dumps(sorted(set(moments))), "EX", 3 * 86400)
        return 200, {"ok": True, "count": len(set(moments))}
    endpoint = body.get("endpoint") or ""
    if not valid_endpoint(endpoint):
        return 400, {"error": "Địa chỉ nhận thông báo không hợp lệ."}
    did = device_id(endpoint)
    if op == "subscribe":
        keys = body.get("keys") or {}
        if not valid_keys(keys):
            return 400, {"error": "Khoá nhận thông báo không hợp lệ."}
        if not kv.one("SISMEMBER", P + "devs", did) and (kv.one("SCARD", P + "devs") or 0) >= MAX_DEVICES:
            return 400, {"error": f"Đã có {MAX_DEVICES} máy nhận thông báo. Tắt bớt trên máy cũ."}
        dev = {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}, "created_at": _iso(now)}
        kv.run(("SET", P + "dev:" + did, json.dumps(dev)), ("SADD", P + "devs", did))
        return 200, {"ok": True}
    if op == "unsubscribe":
        kv.run(("DEL", P + "dev:" + did), ("SREM", P + "devs", did))
        return 200, {"ok": True}
    raw = kv.one("GET", P + "dev:" + did)
    dev = json.loads(raw) if raw else None
    if op == "status":
        last = kv.one("GET", P + "last_tick")
        stalled = not last or now - datetime.fromisoformat(last) > timedelta(minutes=15)
        return 200, {"available": True, "timer": bool(last), "stalled": bool(last) and stalled, "last_tick_at": last,
                     "registered": dev is not None, "devices": kv.one("SCARD", P + "devs") or 0,
                     "last_sent_at": dev and dev.get("last_sent_at"), "last_error": dev and dev.get("last_error"),
                     "last_error_at": dev and dev.get("last_error_at")}
    if op == "test":
        if dev is None:
            return 404, {"error": "Máy này chưa bật thông báo."}
        result = _attempt(kv, env, dev, f"Thử nhắc lúc {_iso(now)[11:16]}", now)
        if result == "sent":
            return 200, {"ok": True}
        return 502, {"error": "Máy chủ thông báo không nhận, bấm Tắt rồi Bật lại." if result == "gone" else "Chưa gửi được, thử lại sau."}
    return 400, {"error": "unknown_op"}


def answer(method, auth, query, raw_body, env, kv_factory=Kv, now=None):
    """(status, body). Never echoes the codes, the keys or a subscription address."""
    now = now or datetime.now(VN)
    code, tick_code = (env.get("LGV_CLOUD_CODE") or "").strip(), (env.get("LGV_TICK_CODE") or "").strip()
    if not _code_ok(code) or not _code_ok(tick_code) or not env.get("LGV_VAPID_PRIVATE") or not env.get("LGV_VAPID_PUBLIC"):
        return 503, {"error": "not_configured"}
    is_tick = method == "GET" and "tick" in query
    if not _same(auth, tick_code if is_tick else code):
        return 403, {"error": "bad_code"}
    try:
        kv = kv_factory(env)
    except Missing:
        return 503, {"error": "no_storage"}
    if is_tick:
        return 200, {"sent": tick(kv, env, now)}
    if method != "POST":
        return 405, {"error": "method"}
    try:
        body = json.loads(raw_body or b"{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return 400, {"error": "json"}
    return phone(str(body.get("op")), body, kv, env, now)


class handler(BaseHTTPRequestHandler):
    def _go(self, method):
        n = min(int(self.headers.get("Content-Length") or 0), 16384)
        raw_in = self.rfile.read(n) if n else b""
        query = urlsplit(self.path).query
        try:
            status, body = answer(method, self.headers.get("Authorization"), query, raw_in, os.environ)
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
