# Hosted demo deploy package (prepared 13 Dec 2026, not yet deployed)

Status: entrypoint verified locally (120/120 tests, `smoke_hosted.py`
10/10 PASS). No public URL yet — deployment needs a hosting account
signup + GitHub OAuth in a browser (see Blocker). Nothing here needs a
credit card, KYC, or fee.

## Blocker (exact, checked 13 Dec 2026)
- Vercel connector: `not_connected` (no config). Cloudflare connector:
  `not_connected`. No saved login for Render/Fly/Railway/HuggingFace.
- `gh` CLI: not logged in. Docker: not installed on the build VM, so the
  image itself was not built locally — the identical entrypoint
  (`server.py`, same env contract) was smoke-tested directly.
- Creating a new hosting account + authorizing GitHub OAuth is a browser
  signup step for the operator; it was not done from automation.

## Recommended path: Render free (Docker)
Per Render docs (render.com/docs/your-first-deploy, render.com/hosting/docker,
crawled 13 Dec 2026): free web service from a Dockerfile, no credit card,
750 instance-hours/month, TLS on `*.onrender.com`, spins down after
15 min idle, wakes in ~1 min.

One-time steps (operator, browser, ~3 min):
1. Sign up at render.com with the GitHub account that owns this repo.
2. New -> Blueprint -> connect `orbitpay-agent-stellar` -> Render reads
   `render.yaml` in the repo root.
3. When prompted, set `ORBITPAY_DESTINATION` to a **funded Stellar
   testnet** seller address (create one + Friendbot-fund it; never a
   mainnet wallet, never a secret — only the public `G...` address).
4. Apply. Wait for Live, then verify:
   `python3 smoke_hosted.py https://<service>.onrender.com`
   (first hit may take ~1 min while the free instance wakes).
5. Put the URL in README "Honest scope" + the DoraHacks submission.

## Equivalent one-command local/Docker run
```bash
docker build -t orbitpay . && docker run -p 8000:8000 \
  -e ORBITPAY_DESTINATION=G... orbitpay
python3 smoke_hosted.py http://127.0.0.1:8000
```

## Env contract
| Var | Required | Default | Notes |
|---|---|---|---|
| `ORBITPAY_DESTINATION` | yes | — | funded testnet `G...` seller |
| `PORT` | host-injected | 8000 | Render injects; server binds it |
| `HOST` | no | 0.0.0.0 | |
| `ORBITPAY_PRICE` | no | 0.01 | `/api/alpha` XLM per call |
| `ORBITPAY_NETWORK_PRICE` | no | 0.02 | `/api/network`; `off` disables |
| `ORBITPAY_RATE_LIMIT` | no | 30 | challenge issuances/min/client |
| `ORBITPAY_BIND_CLIENT` | no | off | `1` = redeem from issuing IP |

Health: `GET /healthz` -> `{"status":"ok","network":"stellar-testnet"}`.

## Safety of the public demo
Testnet only; no secret in env or image (secret scan of tracked files:
clean 13 Dec 2026); no vault signer in the hosted instance, so nothing
on the host can sign anything; prices are fixed 0.01/0.02 testnet XLM;
rate limit 30/min/client + per-client open-challenge quota; payer-proof
required to redeem. Worst case abuse costs the operator nothing real —
payments flow *to* the seller testnet account.
