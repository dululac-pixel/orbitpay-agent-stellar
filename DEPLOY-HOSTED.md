# Hosted demo (live on Railway, Stellar testnet)

**Live URL: <https://orbitpay-agent-stellar-production.up.railway.app/>**
(deployed 13 Dec 2026 from this repo's `Dockerfile`; seller dashboard at
`/`, `GET /healthz` → `{"status":"ok","network":"stellar-testnet"}`,
unpaid `GET /api/alpha` → `402` at 0.01 XLM, `GET /api/network` → `402`
at 0.02 XLM).

Verify any time, no payment made:

```bash
.venv/bin/python smoke_hosted.py https://orbitpay-agent-stellar-production.up.railway.app
```

Honest limits of the hosted instance: it runs on a Railway trial, so it
may sleep when idle (first hit wakes it) or expire with the trial;
challenges live in memory, so a restart before redeem loses a paid
challenge; no vault signer is configured on the host, so hosted redeems
are Horizon-verified with in-memory anti-replay only (vault anchoring is
proven by `demo_vault.py`, signer never leaves the operator machine).

## Redeploy anywhere (Docker)

The same entrypoint runs on any Docker host (Railway, Render — a
`render.yaml` Blueprint is included — Fly, a VPS):

```bash
docker build -t orbitpay . && docker run -p 8000:8000 \
  -e ORBITPAY_DESTINATION=G... orbitpay
python3 smoke_hosted.py http://127.0.0.1:8000
```

Set `ORBITPAY_DESTINATION` to a **funded Stellar testnet** seller
address (create one + Friendbot-fund it; never a mainnet wallet, never
a secret — only the public `G...` address). Put the service behind
HTTPS in production: payment terms over plain HTTP can be tampered with
in transit (the agent's allowlist/budget policy is the second line).

## Env contract
| Var | Required | Default | Notes |
|---|---|---|---|
| `ORBITPAY_DESTINATION` | yes | — | funded testnet `G...` seller |
| `PORT` | host-injected | 8000 | Railway/Render inject; server binds it |
| `HOST` | no | 0.0.0.0 | |
| `ORBITPAY_PRICE` | no | 0.01 | `/api/alpha` per call |
| `ORBITPAY_NETWORK_PRICE` | no | 0.02 | `/api/network`; `off` disables |
| `ORBITPAY_ASSET` | no | XLM | e.g. `USDC` (+ `ORBITPAY_ISSUER`) |
| `ORBITPAY_ISSUER` | no | — | issuer for a credit asset |
| `ORBITPAY_RATE_LIMIT` | no | 30 | challenge issuances/min/client; `off` disables |
| `ORBITPAY_BIND_CLIENT` | no | off | `1` = redeem from issuing IP |
| `ORBITPAY_VAULT_IDENTITY` | no | — | Stellar CLI identity alias; anchors redeems in the ReceiptVault (not set on the public demo) |

Health: `GET /healthz` -> `{"status":"ok","network":"stellar-testnet"}`.

## Safety of the public demo
Testnet only; no secret in env or image; no vault signer in the hosted
instance, so nothing on the host can sign anything; prices are fixed
0.01/0.02 testnet XLM; rate limit 30/min/client + per-client
open-challenge quota; payer-proof required to redeem. Worst case abuse
costs the operator nothing real — payments flow *to* the seller testnet
account.
