"""Smoke-check a running hosted OrbitPay gateway (no payment made).

    ORBITPAY_DESTINATION=G... PORT=8000 .venv/bin/python server.py &
    .venv/bin/python smoke_hosted.py http://127.0.0.1:8000

Checks: /healthz, discovery (both paid resources + rate limit),
/api/alpha + /api/network 402 terms with distinct prices and
PAYMENT-REQUIRED headers, /api/stats, dashboard, 404, 405.
Exits non-zero on the first failed check.
"""
import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1
        else "http://127.0.0.1:8000").rstrip("/")


def get(path, method="GET"):
    # Explicit empty body for non-GET: some proxies (Railway edge) hold a
    # POST with no Content-Length open instead of forwarding it.
    req = urllib.request.Request(
        BASE + path, method=method,
        data=b"" if method != "GET" else None)
    # Header names are case-insensitive and proxies (e.g. Railway) may
    # lowercase them, so normalize keys before lookup.
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, \
                r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, \
            e.read()


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {detail}" if detail else ""))
    if not cond:
        raise SystemExit(1)


code, _, body = get("/healthz")
check("healthz", code == 200 and json.loads(body)["status"] == "ok")

code, _, body = get("/.well-known/orbitpay.json")
disc = json.loads(body)
paths = {r["path"]: r for r in disc["paid_resources"]}
check("discovery", code == 200 and "/api/alpha" in paths
      and "/api/network" in paths,
      f"resources={sorted(paths)} rate_limit="
      f"{disc['challenge_rate_limit']}/"
      f"{disc['challenge_rate_window_seconds']:.0f}s")

terms = {}
for path in ("/api/alpha", "/api/network"):
    code, headers, body = get(path)
    terms[path] = json.loads(body)
    check(f"402 {path}", code == 402
          and terms[path]["challenge_id"]
          and headers.get("payment-required"),
          f"{terms[path]['amount']} {terms[path]['asset_code']} "
          f"resource={terms[path]['resource']}")
check("distinct prices", terms["/api/alpha"]["amount"]
      != terms["/api/network"]["amount"])
check("distinct challenges", terms["/api/alpha"]["challenge_id"]
      != terms["/api/network"]["challenge_id"])

code, _, body = get("/api/stats")
stats = json.loads(body)
check("stats", code == 200 and stats["challenges_issued"] >= 2,
      f"issued={stats['challenges_issued']} "
      f"redeemed={stats['redeemed']}")

code, _, body = get("/")
check("dashboard", code == 200 and b"/api/network" in body)
check("404 unknown", get("/api/nope")[0] == 404)
check("405 POST", get("/api/alpha", method="POST")[0] == 405)
print("SMOKE OK — hosted gateway surface verified, no payment made")
