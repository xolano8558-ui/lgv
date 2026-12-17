"""Upstash Redis over its REST API (owner approved 17/12/2026; free plan, attached through the Vercel Marketplace).

The Marketplace puts the address and tokens in the project's environment: KV_REST_API_URL, KV_REST_API_TOKEN and
KV_REST_API_READ_ONLY_TOKEN (older names UPSTASH_REDIS_REST_URL / _TOKEN also work). Nothing here logs a value.
"""
import httpx

PREFIX = "lgv:"


class Missing(Exception):
    """Redis is not attached to this project."""


class Kv:
    def __init__(self, env, read_only=False, client=None):
        url = (env.get("KV_REST_API_URL") or env.get("UPSTASH_REDIS_REST_URL") or "").strip().rstrip("/")
        name = "KV_REST_API_READ_ONLY_TOKEN" if read_only else "KV_REST_API_TOKEN"
        token = (env.get(name) or (None if read_only else env.get("UPSTASH_REDIS_REST_TOKEN")) or "").strip()
        if not url.startswith("https://") or not token:
            raise Missing()
        self._url, self._client = url, client or httpx.Client(timeout=10, follow_redirects=False)
        self._headers = {"Authorization": f"Bearer {token}"}

    def run(self, *commands):
        """Run commands in one round trip; returns their results in order. Keys get the lgv: prefix by the caller."""
        r = self._client.post(self._url + "/pipeline", headers=self._headers, json=[list(map(str, c)) for c in commands])
        r.raise_for_status()
        out = r.json()
        for item in out:
            if "error" in item:
                raise RuntimeError("redis")
        return [item.get("result") for item in out]

    def one(self, *command):
        return self.run(command)[0]
