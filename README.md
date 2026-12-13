# OrbitPay Agent

**HTTP 402 micropayments for AI agents on Stellar.** An agent pays 0.01 XLM
(or 0.01 USDC) per API call — no credit card, no subscription, no API key.
The seller gateway verifies the payment on Stellar Horizon and enforces
anti-replay; the agent enforces a hard budget policy before it ever signs.
The wire surface is x402 v2-shaped (`PAYMENT-REQUIRED` /
`PAYMENT-SIGNATURE` / `PAYMENT-RESPONSE` base64-JSON headers, CAIP-2
`stellar:testnet`) with an OrbitPay memo-bound settlement scheme — see
"Honest scope" for exactly what that does and does not claim.

Built for **Stellar Hacks: Full Orbit** (Dec 2026), connecting two 2026
tracks: *agents got wallets* (x402/MPP agent payments) × *payments at scale*.

**Live hosted demo (Stellar testnet):**
<https://orbitpay-agent-stellar-production.up.railway.app/> — seller
dashboard at `/`, health at
[`/healthz`](https://orbitpay-agent-stellar-production.up.railway.app/healthz),
discovery at
[`/.well-known/orbitpay.json`](https://orbitpay-agent-stellar-production.up.railway.app/.well-known/orbitpay.json),
paid resources `GET /api/alpha` (0.01 XLM) and `GET /api/network`
(0.02 XLM) answering `402` until paid. Verify with no payment:
`.venv/bin/python smoke_hosted.py https://orbitpay-agent-stellar-production.up.railway.app`.
Hosted on a Railway trial, so it may sleep when idle or expire with the
trial; the same entrypoint runs anywhere via `server.py`/`Dockerfile`
(see [DEPLOY-HOSTED.md](DEPLOY-HOSTED.md)).

▶ Demo video (42s MP4) and dashboard screenshot are attached to the
DoraHacks submission (binaries are not kept in this repo); the video is
rendered from a live vault testnet run log (`demo-vault.log`,
regenerate locally: `python3 make_video.py demo-vault.log`).

## Who it is for
- **API sellers** who want per-call revenue from agents without billing
  infrastructure.
- **Agent builders** who need a spending cap they can prove: per-call max +
  daily cap, checked locally before signing.

## How it works
1. Agent `GET /api/alpha` → gateway replies `402` with
   `{challenge_id, destination, amount, asset_code, asset_issuer?, memo,
   network, expires_at}`.
2. Agent validates the terms (network pinned, destination valid + optional
   allowlist, asset allowlist, Decimal amount > 0, memo = challenge,
   not expired) and its budget policy — refuses before signing if anything
   is off.
3. Agent pays on Stellar testnet, memo = `challenge_id`.
4. Agent retries with `X-OrbitPay-Challenge` + `X-OrbitPay-Tx` +
   `X-OrbitPay-Proof` headers, where the proof is the payer key's signature
   over `orbitpay-redeem:v1:<challenge_id>:<tx_hash>:<destination>`.
5. Gateway verifies on Horizon: successful tx, text memo match, payment of
   the **exact asset** (native XLM, or USDC code **and issuer**) to the
   seller ≥ price, created inside the challenge window. Challenge is
   single-use and expires in 5 minutes — replay gets a fresh `402`.
6. If a ReceiptVault is wired in, the gateway then records the challenge
   on-chain — Soroban `redeem(challenge_id, payer)` — and only opens the
   API if the vault returns `true` (first redemption ever, across gateway
   restarts/replicas), or returns `false` but `payer_of(challenge_id)`
   shows this same payer already anchored it (idempotent recovery when a
   redeem response was lost). Vault/Horizon unreachable = fail-closed
   `402`, challenge stays open for retry with the same challenge + tx +
   proof; vault `false` for a different payer = replay, rejected.

Two paid resources: `GET /api/alpha` (0.01 XLM, market-alpha data) and
`GET /api/network` (0.02 XLM, the latest Stellar testnet ledger fetched
live from Horizon — sequence, close time, tx counts). Each resource has
its own price/asset, and a challenge is **bound to the resource** (plus
price/asset snapshot) it was issued for: a cheap resource's payment
cannot open an expensive one, and a data-source outage answers `502`
*before* redeeming so a paid challenge is never burned for nothing.
Seller dashboard UI at `GET /` (resources, challenges, recent receipts
with payment + vault explorer links); machine stats at `GET /api/stats`;
health at `GET /healthz`; machine-readable discovery (resources, prices,
network, endpoints, rate limit, x402 surface, vault contract — no
challenge issued, no secret exposed) at `GET /.well-known/orbitpay.json`. The `402` also carries an
x402 v2 `PAYMENT-REQUIRED` header and a successful redeem returns
`PAYMENT-RESPONSE`; the agent sends `PAYMENT-SIGNATURE` alongside the
legacy `X-OrbitPay-*` headers, and if header and body ever disagree on
what will be paid, the agent refuses to sign.

## Security (hardened after internal audits)
- **Bearer binding:** challenge_id + tx hash are public on Horizon, so they
  alone are bearer credentials. Redeem requires the payer's signature proof
  by default (`require_payer_proof=True`); a wrong/missing proof does not
  burn the challenge. Multisig/muxed payers whose source key cannot sign
  directly may need `require_payer_proof=False` — that is bearer semantics,
  documented as such.
- Asset check on Horizon: junk-asset or wrong-issuer payments are rejected
  (a same-code token from another issuer does not open the API).
- Challenge expiry (300s) + bounded store (1,000). A full store answers
  `503` (plus a per-client open-challenge quota) instead of evicting an
  unexpired — possibly already paid — challenge; only expired, unclaimed
  challenges are evicted.
- Redeem claims the challenge under the lock, then runs Horizon/vault I/O
  *outside* the lock: a slow redeem never blocks issuance or other
  redeems, and exactly one concurrent redeem wins. A failed redeem does
  not issue a fresh challenge (no double-pay bait for auto-paying clients).
- Amounts are canonical stroop-precision decimals (≤7 places, int64-stroop
  max); `NaN`/`inf`/negative/zero/sub-stroop/exponent forms refused on
  both sides. `expires_at` must be a finite number — NaN/inf/missing terms
  are refused before signing.
- Agent-side term validation: network, destination format + allowlist,
  asset allowlist, memo binding, resource binding (terms must price the
  resource actually requested), expiry. **Budgets are per asset**
  (`asset_budgets={("XLM", None): {...}, ("USDC", issuer): {...}}`):
  XLM spend never eats the USDC cap, an asset with no budget entry is
  refused, and spend is reserved atomically before paying so concurrent
  fetches cannot overspend (released if payment never lands). Daily
  spend persists per asset to a dated JSON file (`spend_file=`, atomic
  replace, v1 files migrate into the XLM bucket); a
  corrupt/negative/NaN/future/ambiguous spend file fails closed instead
  of resetting the budget.
- Challenge issuance is **rate-limited per client** (sliding window,
  default 30/min → `429` + `Retry-After`; only successful issuance
  counts) on top of the per-client open-challenge quota. Optional
  `bind_client=True` additionally requires redeem from the issuing
  client IP (off by default: payer proof is the real binding, IP
  binding breaks agents whose egress IP changes).
- Horizon/vault errors and malformed Horizon responses fail closed: no
  data served, challenge stays redeemable by its payer.
- Routes match on path only, so query strings (`/api/alpha?x=1`) work.

## How to run
Requires **Python ≥ 3.10** (developed/tested on 3.12; `stellar-sdk` 17.x).

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python demo.py        # one command: XLM + USDC, replay, budget
.venv/bin/python demo_vault.py  # gateway redeem anchored in ReceiptVault
.venv/bin/python -m pytest -q   # 120 unit tests (no network)
```

Hosted seller gateway (testnet; put it behind HTTPS in production —
payment terms over plain HTTP can be tampered with in transit, the
agent's allowlist/budget policy is the second line):

```bash
ORBITPAY_DESTINATION=G... .venv/bin/python server.py   # PORT/HOST env ok
.venv/bin/python smoke_hosted.py http://127.0.0.1:8000  # no-payment check
# live demo: .venv/bin/python smoke_hosted.py \
#   https://orbitpay-agent-stellar-production.up.railway.app
# or: docker build -t orbitpay . && docker run -p 8000:8000 \
#       -e ORBITPAY_DESTINATION=G... orbitpay
```
No environment variables or secrets needed. Demo creates throwaway testnet
accounts and funds them via Friendbot. The USDC leg uses a demo issuer on
testnet; production pins the Circle issuer
(`GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5` on testnet) —
the gateway checks code + issuer either way. `demo_vault.py` signs the
vault redeem either via a Stellar CLI identity alias
(`ORBITPAY_VAULT_IDENTITY`, default `orbitpay-vault-admin` — the secret
never leaves the CLI identity store) or, for your own deployed vault, via
`ORBITPAY_VAULT_SECRET` + `ORBITPAY_VAULT_CONTRACT` (Python SDK signer,
secret read from env, never printed).

## Verified on Stellar testnet (13 Dec 2026)

- Fresh run 13 Dec 2026 ~08:10 WIB (second resource + per-asset budgets
  + rate limit): `/api/alpha` XLM tx
  [`bf41ffcd438302899e77e6faec8ee4f7b03c3db85ff6fc4a3fd24ba12d26a017`](https://stellar.expert/explorer/testnet/tx/bf41ffcd438302899e77e6faec8ee4f7b03c3db85ff6fc4a3fd24ba12d26a017),
  USDC tx
  [`d21a301d0e95e776b4550ac26f24841a60296964076225bb1a743db8319bfbe1`](https://stellar.expert/explorer/testnet/tx/d21a301d0e95e776b4550ac26f24841a60296964076225bb1a743db8319bfbe1)
  (per-asset buckets: USDC 0.01, XLM untouched), `/api/network` 0.02 XLM
  tx
  [`0e82b19327785803e47a1234bf75430484ec7f31d96f699ec80b5467094c73d7`](https://stellar.expert/explorer/testnet/tx/0e82b19327785803e47a1234bf75430484ec7f31d96f699ec80b5467094c73d7)
  returning live ledger 6220143; replay `402`, budget cap held.
  Vault-wired run same morning: payment tx
  [`787ed0f949195b16e78ba6c79df6d1c9cec01ed7fc317d0f9568b5644899db69`](https://stellar.expert/explorer/testnet/tx/787ed0f949195b16e78ba6c79df6d1c9cec01ed7fc317d0f9568b5644899db69)
  (challenge `0966aaa1e37b12d2`) -> vault tx
  [`6aecdd27e31b2f4e54c62c78955a35e53cfb940c76767720de2b28341165248f`](https://stellar.expert/explorer/testnet/tx/6aecdd27e31b2f4e54c62c78955a35e53cfb940c76767720de2b28341165248f)
  (`redeem` -> `true`, count 4 -> 5); HTTP replay -> `402`; on-chain replay
  -> `false`, tx `dffb6f00d6cc3d2a6fe94e3ebf42de6f550922db4189e2074c2bfc1f2dd8bbd9`.
  All six tx independently re-checked `successful: true` on Horizon,
  memos matching challenges. Hosted gateway smoke-tested locally
  (`smoke_hosted.py`: health/discovery/both 402s/stats/dashboard/404/405
  PASS; rate limit 3/min -> `402,402,402,429,429`).
- XLM paid call tx
  [`1d7c47d590d0fc31dc65a02555bd2d791252396b9f66fea16995042b5592c9fb`](https://stellar.expert/explorer/testnet/tx/1d7c47d590d0fc31dc65a02555bd2d791252396b9f66fea16995042b5592c9fb)
  — 0.01 XLM, memo = challenge id
- USDC paid call tx
  [`ff6083cbcc0662ab47193b1f0b45457a59479756a7bb24eb69af9190c751f80a`](https://stellar.expert/explorer/testnet/tx/ff6083cbcc0662ab47193b1f0b45457a59479756a7bb24eb69af9190c751f80a)
  — 0.01 USDC (demo issuer), memo = challenge id
- Replay of same challenge+tx → `402` rejected. Price 5 XLM vs 0.05 cap →
  agent refused before signing.
- Vault-wired paid call (`demo_vault.py`): payment tx
  [`60032f46fa4a809a381f81a4b33c1eb1f456f0a4b2eff10ebb4af92246e10add`](https://stellar.expert/explorer/testnet/tx/60032f46fa4a809a381f81a4b33c1eb1f456f0a4b2eff10ebb4af92246e10add)
  → gateway anchored redeem on-chain, vault tx
  [`4bafc1fc3397cf603601c85dc7518fae927750ee48ae4dbaae483073a224b080`](https://stellar.expert/explorer/testnet/tx/4bafc1fc3397cf603601c85dc7518fae927750ee48ae4dbaae483073a224b080)
  (`redeem` → `true`, count 2 → 3, `is_redeemed` → `true`); HTTP replay →
  `402`; second on-chain redeem → `false`, tx
  [`b3f7d503340f48262f9bc5d4977b3ad374076b5c2d2c51eb7778776a486973d6`](https://stellar.expert/explorer/testnet/tx/b3f7d503340f48262f9bc5d4977b3ad374076b5c2d2c51eb7778776a486973d6).

- Fresh run 13 Dec 2026 ~07:58 WIB (after x402/hosted hardening):
  vault-wired payment tx
  [`4ea94a7ed0d88ca5dfa53e884b36431e4053be7d06f6e2247f24ae1d1c439d78`](https://stellar.expert/explorer/testnet/tx/4ea94a7ed0d88ca5dfa53e884b36431e4053be7d06f6e2247f24ae1d1c439d78)
  (challenge `c64f86fe7e91312b`) → vault tx
  [`cd34396f9a9d3974703828a3293e74ad2ba0372f37e12a12c0460655452901ef`](https://stellar.expert/explorer/testnet/tx/cd34396f9a9d3974703828a3293e74ad2ba0372f37e12a12c0460655452901ef)
  (`redeem` → `true`, count 3 → 4); HTTP replay → `402`; on-chain replay
  → `false`, tx `59e7c3955faf5ea5e3cdd46fb28b4d4b62a6ede4536012b90cfb687ed338f9be`.
  Same morning: XLM tx `63434e42eb547951813731a12bc45c7c3e5fd3624de07544160d820d141f1303`,
  USDC tx `a00b0e1c8546d867e3df2f818500217a4d821a75df6c2cb9a4ef263bd36c8d70`,
  replay `402`, budget cap held. All five tx independently re-checked
  `successful: true` on Horizon.

## Soroban ReceiptVault (deployed, testnet)
On-chain anti-replay registry: admin-only `redeem(challenge_id, payer)`
records each challenge once; a second redeem returns `false`.
- Contract ID:
  [`CDFA4TDULUOEVU3CHVJ576YVEV4PRAAMGILLIL7GUPES4FSQVDF775KN`](https://lab.stellar.org/r/testnet/contract/CDFA4TDULUOEVU3CHVJ576YVEV4PRAAMGILLIL7GUPES4FSQVDF775KN)
- Deploy tx `4ab5088573c087aec12f7b82b6740a5ff6b4d0a229c91d0bb85c1d6e75ce47be`,
  redeem tx `a112ed1e02e5df2b4d4353efdbcaffa61a6212d6762d7ac483be237f0b9d4b7c`,
  replay-rejected tx
  `80c387e20ff19c07cc5c0c7e6937cc20c00cdb57627577974ce8993da8b2457b`
- Source + build/deploy/invoke notes:
  [`contracts/receipt-vault/`](contracts/receipt-vault/DEPLOY.md)
  (3/3 contract unit tests pass)
- **Gateway wiring is live**: `Gateway(..., vault=ReceiptVault(...))` in
  `orbitpay.py`; after Horizon verification the gateway calls
  `redeem(challenge_id, payer)` (payer taken from the payment op) and
  fails closed on vault error/replay. Signer modes: Stellar CLI identity
  (secret stays in the CLI store) or Python SDK secret from env. Reads
  (`is_redeemed`/`count`) simulate via Soroban RPC.

## Honest scope
Working: gateway, agent client, budget policy, Horizon verification,
payer-proof bearer binding, anti-replay (in-memory + on-chain
ReceiptVault), XLM + USDC pricing, dashboard UI, discovery/health
endpoints, hosted-gateway entrypoint (`server.py` + `Dockerfile`),
x402 v2 header surface, live testnet settlement, gateway→vault wiring
verified end-to-end on testnet. Known limits: challenges live in memory,
so a gateway restart before redeem loses a paid challenge (the vault is
the durable redeemed-set, not a challenge store); per-client quota and rate limit key
on source IP, so many agents behind one NAT share them; payer proof
assumes the payment source key signs directly; the x402 scheme is
`orbitpay-memo` (memo-bound Horizon settlement), **not** the facilitator
`exact` SEP-41 authorization scheme — an off-the-shelf `@x402/stellar`
client cannot pay this gateway yet. The gateway is deployed at a public
testnet URL (Railway trial, link above; may sleep when idle or expire
with the trial, and the hosted instance has no vault signer, so hosted
redeems are Horizon-verified with in-memory anti-replay only). Not yet:
mainnet mode, persistent challenge store, facilitator/MPP interop, real
users. Those are the roadmap, not mocked claims.

## Roadmap
Facilitator `exact`/MPP interop → per-agent spend reports → mainnet
mode with pinned Circle USDC issuer.

## License
MIT — see [LICENSE](LICENSE).
