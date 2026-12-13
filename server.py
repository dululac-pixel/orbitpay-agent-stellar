"""Hosted demo entrypoint: run the OrbitPay seller gateway as a service.

    ORBITPAY_DESTINATION=G... .venv/bin/python server.py
    # or: docker build -t orbitpay . && docker run -p 8000:8000 \
    #       -e ORBITPAY_DESTINATION=G... orbitpay
    # local smoke check (no payment): .venv/bin/python smoke_hosted.py

Environment (testnet only; no real funds):
  ORBITPAY_DESTINATION  seller Stellar testnet address (required)
  ORBITPAY_PRICE        /api/alpha price per call (default "0.01")
  ORBITPAY_NETWORK_PRICE /api/network price (default "0.02"; "off" disables
                        the second paid resource, which serves the latest
                        Stellar testnet ledger from Horizon)
  ORBITPAY_ASSET        "XLM" (default) or e.g. "USDC" (+ ORBITPAY_ISSUER)
  ORBITPAY_ISSUER       issuer for a credit asset
  ORBITPAY_RATE_LIMIT   challenge issuances per client per minute
                        (default 30; "off" disables)
  ORBITPAY_BIND_CLIENT  "1" = redeem must come from the issuing client IP
  HOST / PORT           bind address (default 0.0.0.0:8000; hosts like
                        Render/Fly inject PORT)
  ORBITPAY_VAULT_IDENTITY  optional Stellar CLI identity alias; when set,
                        redeems are anchored in the Soroban ReceiptVault

Endpoints: GET / (dashboard), /healthz, /.well-known/orbitpay.json,
/api/stats, /api/alpha + /api/network (402 until paid). Put it behind
HTTPS in production -- payment terms over plain HTTP can be tampered
with in transit (the agent's allowlist/budget policy is the second line).
"""
import os
import threading

from orbitpay import Gateway, ReceiptVault, serve, valid_destination


def _env_price(name, default):
    raw = os.environ.get(name, default)
    return None if raw.strip().lower() in ("off", "0", "") else raw


def main():
    destination = os.environ.get("ORBITPAY_DESTINATION", "")
    if not valid_destination(destination):
        raise SystemExit(
            "ORBITPAY_DESTINATION must be a Stellar testnet G... address "
            "(the seller that receives payments)")
    asset = os.environ.get("ORBITPAY_ASSET", "XLM")
    vault = None
    identity = os.environ.get("ORBITPAY_VAULT_IDENTITY")
    if identity:
        vault = ReceiptVault(cli_identity=identity)
    network_price = _env_price("ORBITPAY_NETWORK_PRICE", "0.02")
    extra = {"network": {"price": network_price}} if network_price else None
    rate_raw = os.environ.get("ORBITPAY_RATE_LIMIT", "30")
    rate_limit = None if rate_raw.strip().lower() == "off" \
        else int(rate_raw)
    gw = Gateway(destination,
                 price=os.environ.get("ORBITPAY_PRICE", "0.01"),
                 asset_code=asset,
                 issuer=os.environ.get("ORBITPAY_ISSUER") or None,
                 vault=vault, extra_resources=extra,
                 challenge_rate_limit=rate_limit,
                 bind_client=os.environ.get("ORBITPAY_BIND_CLIENT") == "1")
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # serve() already runs serve_forever on its own thread; just wait.
    httpd, bound = serve(gw, port=port, host=host)
    resources = ", ".join(f"/api/{n} {s['price']} {s['asset_code']}"
                          for n, s in gw.resources.items())
    print(f"OrbitPay gateway on http://{host}:{bound}/ "
          f"({resources} -> {destination}, stellar:testnet"
          f"{', vault-anchored' if vault else ''})", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
