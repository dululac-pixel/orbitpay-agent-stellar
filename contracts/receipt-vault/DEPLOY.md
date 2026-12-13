# ReceiptVault — Soroban deploy record (Stellar testnet)

> **ARSIP / ARCHIVE — historical deploy record (2026-12-13).** The
> deployment facts below (contract ID, tx hashes, toolchain, rebuild steps)
> are a point-in-time record. Statements about the gateway's *current*
> state in the early sections are stale: the gateway has since been wired
> to this vault (`Gateway(vault=ReceiptVault(...))`, payer-proof redeem,
> `payer_of` recovery) — see the repo README and the final section of this
> file for the current state. Do not treat this file as live status.

Status: **deployed + verified live on testnet**, 2026-12-13 ~05:28 WIB
(2026-12-12T22:28Z). Nothing pushed/submitted anywhere; no secret keys in
this repo (identities live only in `~/.config/stellar/identity/`, outside
the workspace).

## What it is

On-chain anti-replay registry for OrbitPay's HTTP 402 gateway. The gateway
issues `challenge_id` (16 hex chars, also the payment memo) and, at deploy
time, kept the redeemed set only in memory *(stale: gateway→vault wiring
landed later the same day — see archive note above)*; ReceiptVault records
redeemed challenges
on-chain so a challenge can be redeemed exactly once, across restarts and
gateway replicas.

Functions (`src/lib.rs`, soroban-sdk 29):

| Function | Behavior |
|---|---|
| `init(admin: Address)` | One-time; panics if already initialized. `admin` = gateway identity, must `require_auth`. |
| `redeem(challenge_id: String, payer: Address) -> bool` | Admin-only (`admin.require_auth()`). `true` on first redemption (stores payer, `count += 1`, emits `redeemed` event); `false` on replay, state unchanged. |
| `is_redeemed(challenge_id: String) -> bool` | Public read. |
| `payer_of(challenge_id: String) -> Option<Address>` | Recorded payer, if redeemed. |
| `count() -> u64` | Total redeemed challenges. |
| `admin() -> Address` | Current admin. |

Storage: admin+count in instance storage, `challenge_id -> payer` in
persistent storage, TTL extended (~30 days) on every write.

## Live deployment (testnet, protocol 30)

- **Contract ID:** `CDFA4TDULUOEVU3CHVJ576YVEV4PRAAMGILLIL7GUPES4FSQVDF775KN`
  - https://lab.stellar.org/r/testnet/contract/CDFA4TDULUOEVU3CHVJ576YVEV4PRAAMGILLIL7GUPES4FSQVDF775KN
- **WASM hash (sha256):** `ad7fdb8da24d626d584ca5f51db8da000768ae4a2f097827d3ecde0ed44cd1b4`
  (2,552 bytes optimized; copy kept as `receipt_vault.wasm` next to this file)
- **Admin / gateway (throwaway):** `GBEZD5LBZO5RXZRQT756G6EAZNQZAT4AHP4ZBMQ2HHQ4ISDHHJALFDS3`
  (identity alias `orbitpay-vault-admin`, friendbot-funded)
- **Example payer (throwaway):** `GDYDNZYF7JISGQU3WZGVHBS6V46ZQVKOZ5EIYDUXKXVAOMPUGC6V3D3E`
  (identity alias `orbitpay-vault-payer`, friendbot-funded)

### Transactions (all `successful: true` on Horizon testnet)

| Step | Tx hash | Ledger |
|---|---|---|
| Friendbot fund admin | `e7cea27e7ca8c1d049bfa0ee712cb6dbc39710e978cb55048b945c7a1b49ed7c` | — |
| Upload WASM | `6acb0b6f6bd9b1753aa9d8a20cdbba91293fc3603bcce5ed23fafbcb639d082f` | — |
| Deploy contract | `4ab5088573c087aec12f7b82b6740a5ff6b4d0a229c91d0bb85c1d6e75ce47be` | 6218166 |
| `init(admin)` | `3d4665037e89dea0ac9b25b0a83f562d6ba671fee5cc6608b42d73d78e7b06ba` | — |
| `redeem("80aed30ff1f2b68c", payer)` → `true` | `a112ed1e02e5df2b4d4353efdbcaffa61a6212d6762d7ac483be237f0b9d4b7c` | 6218173 |
| `redeem("80aed30ff1f2b68c", payer)` again → `false` (replay rejected) | `80c387e20ff19c07cc5c0c7e6937cc20c00cdb57627577974ce8993da8b2457b` | 6218177 |

Explorer: `https://stellar.expert/explorer/testnet/tx/<hash>`

### Live verification performed

```
is_redeemed("80aed30ff1f2b68c")  -> false   (before)
redeem("80aed30ff1f2b68c", payer) -> true
is_redeemed("80aed30ff1f2b68c")  -> true    (after)
count()                          -> 1
redeem("80aed30ff1f2b68c", payer) -> false   (replay, state unchanged)
count()                          -> 1
payer_of("80aed30ff1f2b68c")     -> "GDYDNZYF7JISGQU3WZGVHBS6V46ZQVKOZ5EIYDUXKXVAOMPUGC6V3D3E"
redeem(...) signed by non-admin  -> rejected: "Missing signing key for account GBEZ...DS3"
                                    (admin.require_auth enforced; challenge not recorded)
```

Unit tests: `cargo test` → 3 passed (redeem-once-then-replay,
distinct challenges count up, double-init panics).

## Toolchain used

- Rust: pre-existing rustup install at `~/.cargo/bin` (not on PATH).
  Default toolchain 1.90.0 is too old for soroban-sdk 29 (needs ≥1.91);
  built with `RUSTUP_TOOLCHAIN=stable` (rustc 1.100.1) without changing
  the machine default. Target: `wasm32v1-none`.
- Stellar CLI 30.0.1, installed with the official script
  (`https://github.com/stellar/stellar-cli/raw/main/install.sh --user`)
  into `~/.local/bin/stellar`.
- Project layout/version pin follows `stellar contract init` scaffold
  (soroban-sdk = "29"); this crate is standalone (own `[workspace]`) so
  the OrbitPay Python project root is untouched.

## Rebuild / redeploy / invoke

```bash
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
export RUSTUP_TOOLCHAIN=stable          # rustc >= 1.91 required
rustup target add wasm32v1-none         # once per toolchain
cd contracts/receipt-vault

cargo test                              # unit tests
stellar contract build                  # -> target/wasm32v1-none/release/receipt_vault.wasm

# Throwaway testnet identity + friendbot funding
stellar keys generate orbitpay-vault-admin --network testnet --fund
# (if CLI funding fails: curl "https://friendbot.stellar.org/?addr=$(stellar keys public-key orbitpay-vault-admin)")

stellar contract deploy \
  --wasm target/wasm32v1-none/release/receipt_vault.wasm \
  --source orbitpay-vault-admin --network testnet --alias receipt-vault
# stdout = contract ID

CID=<contract-id>
ADMIN=$(stellar keys public-key orbitpay-vault-admin)
stellar contract invoke --id $CID --source orbitpay-vault-admin --network testnet \
  -- init --admin $ADMIN
stellar contract invoke --id $CID --source orbitpay-vault-admin --network testnet \
  -- redeem --challenge_id 80aed30ff1f2b68c --payer <payer-G-address>
stellar contract invoke --id $CID --source orbitpay-vault-admin --network testnet \
  -- is_redeemed --challenge_id 80aed30ff1f2b68c
stellar contract invoke --id $CID --source orbitpay-vault-admin --network testnet \
  -- count
```

### Machine-specific network note (this VM only)

On this VM all egress goes through an HTTP proxy (`https_proxy` env).
`curl` honors it; the Stellar CLI does not, so direct CLI calls fail with
`error: client error (Connect)` (also broke `keys generate --fund`).
Workaround used for the deploy above: a tiny local JSON-RPC forwarder on
`127.0.0.1:18923` that re-issues each RPC POST to
`https://soroban-testnet.stellar.org` via `curl` (which uses the proxy),
then:

```bash
export STELLAR_RPC_URL=http://127.0.0.1:18923/
export STELLAR_NETWORK_PASSPHRASE='Test SDF Network ; September 2015'
# ...same deploy/invoke commands, without --network testnet
```

(Python `urllib` forwarding hit intermittent empty `405`/`301` responses
from the egress path on `simulateTransaction`; forwarding via `curl`
worked first try.) On a normal machine none of this is needed — plain
`--network testnet` works.

## Notes / limits

- `init` is a separate call after deploy; call it immediately (anyone
  could otherwise front-run init and become admin). A `__constructor`
  would close that window but the specified interface was `init(admin)`.
- Testnet resets wipe accounts/contracts a few times a year; this
  deployment is a proof, not durable infrastructure.
- Gateway integration is now wired and verified live (13 Dec 2026):
  `Gateway(vault=ReceiptVault(cli_identity="orbitpay-vault-admin"))` in
  `orbitpay.py`, demo `demo_vault.py`. Payment tx
  `60032f46fa4a809a381f81a4b33c1eb1f456f0a4b2eff10ebb4af92246e10add` ->
  vault redeem tx
  `4bafc1fc3397cf603601c85dc7518fae927750ee48ae4dbaae483073a224b080`
  (true, count 2->3); on-chain replay tx
  `b3f7d503340f48262f9bc5d4977b3ad374076b5c2d2c51eb7778776a486973d6`
  (false). Signer via Stellar CLI identity, so the admin secret never
  entered Python or logs; an SDK-secret signer mode also exists for
  operators running their own vault.
