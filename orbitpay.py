"""OrbitPay Agent — HTTP 402 micropayments for AI agents on Stellar testnet.

Seller gateway: unpaid request -> 402 {challenge_id, destination, amount,
asset, memo, expires_at}. Agent client: validates the terms (network,
destination, asset, amount) against its local budget policy, pays on Stellar
testnet with memo=challenge_id, retries with the tx hash plus a payer
signature proof. Gateway verifies the tx on Horizon (successful, text memo,
asset, destination, amount, freshness) and enforces anti-replay: one
challenge, one use, 5-minute expiry. The challenge is *claimed* under the
lock, but Horizon/vault I/O runs outside the lock so a slow redeem never
blocks challenge issuance or other redeems.

Bearer binding: challenge_id + tx hash are public on Horizon (memo + hash),
so on their own they are bearer credentials anyone could front-run. By
default (`Gateway(require_payer_proof=True)`) redeem therefore also requires
a signature by the payment's payer key over
``orbitpay-redeem:v1:<challenge_id>:<tx_hash>:<destination>`` (base64 in the
``X-OrbitPay-Proof`` header; see `make_redeem_proof`). Only the payer can
redeem. Limitation: this assumes the payment source account's key signs
directly — multisig/muxed payers may need `require_payer_proof=False`,
which reverts to bearer semantics and must be treated as such.

Assets: native XLM, or a credit asset such as USDC (asset_code + issuer are
pinned in the terms and checked on Horizon — a junk asset with the same code
from another issuer is rejected).

Anti-replay can also be anchored on-chain: when a ReceiptVault (Soroban)
client is wired into the gateway, a Horizon-verified payment is recorded
via `redeem(challenge_id, payer)` on the vault contract and the API only
opens if the vault returns true (first redemption ever, across restarts
and replicas) — or returns false but `payer_of(challenge_id)` shows this
same payer already anchored it (idempotent recovery of a lost response).
Vault/Horizon failure is fail-closed: no data, challenge stays open for
retry with the same challenge + tx + proof.
"""
import base64, collections, html, json, math, os, re, secrets, subprocess
import threading, time
import urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone, date
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from stellar_sdk import (Keypair, Network, Server, SorobanServer,
                         TransactionBuilder, Asset, StrKey, scval, xdr)

HORIZON = "https://horizon-testnet.stellar.org"
SOROBAN_RPC = "https://soroban-testnet.stellar.org"
# ReceiptVault deployed on Stellar testnet (see contracts/receipt-vault/DEPLOY.md)
VAULT_CONTRACT_ID = "CDFA4TDULUOEVU3CHVJ576YVEV4PRAAMGILLIL7GUPES4FSQVDF775KN"
FRIENDBOT = "https://friendbot.stellar.org"
NETWORK_NAME = "stellar-testnet"
CHALLENGE_TTL = 300          # seconds a challenge stays redeemable
MAX_CHALLENGES = 1000        # hard cap on the in-memory challenge store
MAX_RECEIPTS = 1000          # receipt log kept for the dashboard
# Stellar amounts are int64 stroops: 7 decimal places, max ~9.2e11 units.
STROOP = Decimal("0.0000001")
MAX_AMOUNT = Decimal("922337203685.4775807")   # int64 max stroops, in units
_AMOUNT_RE = re.compile(r"(0|[1-9][0-9]*)(\.[0-9]{1,7})?")
_TX_HASH_RE = re.compile(r"[0-9a-f]{64}")
# Circle USDC on Stellar testnet (production issuer is configurable).
USDC_TESTNET_ISSUER = "GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5"

# x402 v2 header surface (PAYMENT-REQUIRED / PAYMENT-SIGNATURE /
# PAYMENT-RESPONSE, base64 JSON, CAIP-2 "stellar:testnet"). Honest scope:
# header- and shape-compatible with x402 v2, but the payment scheme is
# OrbitPay's own memo-bound Horizon settlement ("orbitpay-memo"), NOT the
# facilitator "exact" SEP-41 authorization scheme -- an off-the-shelf
# @x402/stellar client cannot pay this gateway yet. See README.
X402_VERSION = 2
X402_NETWORK = "stellar:testnet"     # CAIP-2
X402_SCHEME = "orbitpay-memo"
_MAX_HEADER_B64 = 8192               # refuse oversized payment headers


def _b64_json(obj) -> str:
    return base64.b64encode(
        json.dumps(obj, separators=(",", ":")).encode()).decode()


def _unb64_json(value):
    """Strict base64-JSON header decode; raises ValueError on anything
    oversized, non-base64, non-JSON, or not a JSON object."""
    if not isinstance(value, str) or not value or len(value) > _MAX_HEADER_B64:
        raise ValueError("payment header missing or oversized")
    try:
        raw = base64.b64decode(value, validate=True)
        obj = json.loads(raw.decode())
    except Exception as e:
        raise ValueError("payment header is not base64 JSON") from e
    if not isinstance(obj, dict):
        raise ValueError("payment header JSON is not an object")
    return obj


def x402_payment_required(terms: dict, resource_url: str = "/api/alpha") -> dict:
    """x402 v2 PaymentRequired object for OrbitPay challenge terms.
    `amount` is atomic units (stroops, 7 decimals) per x402 convention;
    the decimal form rides in extra so clients never re-derive it."""
    atomic = str(int(parse_amount(terms["amount"]) / STROOP))
    asset = "native" if terms["asset_code"] == "XLM" else \
        f"{terms['asset_code']}:{terms['asset_issuer']}"
    return {
        "x402Version": X402_VERSION,
        "error": "payment required",
        "resource": {"url": resource_url,
                     "description": "OrbitPay paid API call (Stellar testnet)",
                     "mimeType": "application/json"},
        "accepts": [{
            "scheme": X402_SCHEME, "network": X402_NETWORK,
            "amount": atomic, "asset": asset, "payTo": terms["destination"],
            "maxTimeoutSeconds": max(1, int(terms["expires_at"] - time.time())),
            "extra": {"challenge_id": terms["challenge_id"],
                      "memo": terms["memo"],
                      "expires_at": terms["expires_at"],
                      "amount_decimal": terms["amount"],
                      "resource": terms.get("resource", "alpha"),
                      "asset_code": terms["asset_code"],
                      "asset_issuer": terms.get("asset_issuer"),
                      "require_payer_proof": terms.get("require_payer_proof", True),
                      "decimals": 7},
        }],
    }


def x402_terms_from_header(value: str) -> dict:
    """Parse a PAYMENT-REQUIRED header back into OrbitPay terms, refusing
    any version/scheme/network/amount inconsistency before signing."""
    obj = _unb64_json(value)
    if obj.get("x402Version") != X402_VERSION:
        raise PermissionError("policy: x402Version != 2")
    accepts = obj.get("accepts")
    if not isinstance(accepts, list) or len(accepts) != 1 \
            or not isinstance(accepts[0], dict):
        raise PermissionError("policy: x402 accepts must hold one option")
    a = accepts[0]
    if a.get("scheme") != X402_SCHEME or a.get("network") != X402_NETWORK:
        raise PermissionError("policy: unsupported x402 scheme/network")
    extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
    try:
        decimal = canonical_amount(extra.get("amount_decimal"))
        atomic = a.get("amount")
        if not isinstance(atomic, str) or not atomic.isdigit() \
                or int(atomic) != int(parse_amount(decimal) / STROOP):
            raise ValueError("atomic/decimal amount mismatch")
    except Exception as e:
        raise PermissionError(f"policy: x402 amount inconsistent: {e}")
    asset_code, issuer = extra.get("asset_code"), extra.get("asset_issuer")
    want_asset = "native" if asset_code == "XLM" else f"{asset_code}:{issuer}"
    if a.get("asset") != want_asset:
        raise PermissionError("policy: x402 asset inconsistent with extra")
    return {"challenge_id": extra.get("challenge_id"),
            "resource": extra.get("resource", "alpha"),
            "destination": a.get("payTo"), "amount": decimal,
            "asset_code": asset_code, "asset_issuer": issuer,
            "memo": extra.get("memo"), "network": NETWORK_NAME,
            "expires_at": extra.get("expires_at"),
            "require_payer_proof": extra.get("require_payer_proof", True)}


def x402_payment_signature(challenge_id, tx_hash, proof) -> str:
    return _b64_json({"x402Version": X402_VERSION,
                      "accepted": {"scheme": X402_SCHEME,
                                   "network": X402_NETWORK},
                      "payload": {"challenge_id": challenge_id,
                                  "tx_hash": tx_hash, "proof": proof}})


def parse_x402_payment_signature(value: str) -> tuple:
    """(challenge_id, tx_hash, proof) from PAYMENT-SIGNATURE; ValueError
    on any malformed/wrong-version/wrong-scheme payload."""
    obj = _unb64_json(value)
    accepted = obj.get("accepted") if isinstance(obj.get("accepted"), dict) else {}
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    if obj.get("x402Version") != X402_VERSION \
            or accepted.get("scheme") != X402_SCHEME \
            or accepted.get("network") != X402_NETWORK:
        raise ValueError("unsupported x402 payment signature")
    cid, txh, proof = (payload.get("challenge_id"), payload.get("tx_hash"),
                       payload.get("proof"))
    if not isinstance(cid, str) or not cid or not isinstance(txh, str) \
            or not _TX_HASH_RE.fullmatch(txh.strip().lower()) \
            or (proof is not None and not isinstance(proof, str)):
        raise ValueError("malformed x402 payment payload")
    return cid, txh.strip().lower(), proof


def x402_payment_response(receipt: dict) -> str:
    return _b64_json({"success": True, "network": X402_NETWORK,
                      "transaction": receipt.get("tx_hash"),
                      "payer": receipt.get("payer"),
                      "challenge_id": receipt.get("challenge_id"),
                      "vault_tx": receipt.get("vault_tx")})



class ChallengeStoreFull(RuntimeError):
    """Challenge store (or per-client quota) is full of unexpired
    challenges. Raised instead of evicting an unexpired — possibly
    already paid — challenge to make room."""


class RateLimited(ChallengeStoreFull):
    """Per-client challenge-issuance rate limit hit (HTTP 429).
    `retry_after` is seconds until the oldest issuance in the window
    ages out. Subclasses ChallengeStoreFull so existing callers that
    treat 'cannot issue now' uniformly keep working."""

    def __init__(self, message, retry_after: int = 1):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


_RESOURCE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def _validate_asset(asset_code, issuer):
    if not isinstance(asset_code, str) \
            or not re.fullmatch(r"[A-Za-z0-9]{1,12}", asset_code):
        raise ValueError(f"invalid asset_code: {asset_code!r}")
    if asset_code == "XLM":
        if issuer is not None:
            raise ValueError("native XLM takes no issuer")
    elif not valid_destination(issuer or ""):
        raise ValueError("credit asset needs a valid issuer")


def network_snapshot() -> dict:
    """Real data behind the paid /api/network resource: the latest
    Stellar testnet ledger from Horizon. Raises RuntimeError on any
    Horizon/parse failure — the handler fetches this *before* redeeming
    so a data outage never burns a paid challenge."""
    req = urllib.request.Request(
        f"{HORIZON}/ledgers?order=desc&limit=1",
        headers={"User-Agent": "orbitpay-agent/0.4"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
        rec = data["_embedded"]["records"][0]
        seq = rec["sequence"]
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            raise ValueError("bad ledger sequence")
        return {"network": NETWORK_NAME, "latest_ledger": seq,
                "closed_at": rec.get("closed_at"),
                "successful_tx_count":
                    rec.get("successful_transaction_count"),
                "failed_tx_count": rec.get("failed_transaction_count"),
                "operation_count": rec.get("operation_count"),
                "source": "horizon-testnet"}
    except Exception as e:
        raise RuntimeError(f"network snapshot unavailable: {e}") from e


def _parse_amount(value, *, allow_zero: bool) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid amount: {value!r}")
    if isinstance(value, Decimal):
        text = format(value, "f") if value.is_finite() else ""
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = repr(value) if math.isfinite(value) else ""
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"invalid amount: {value!r}")
    # Canonical decimal only: no exponent/underscore/sign/whitespace forms
    # Decimal() would otherwise accept, and at most 7 places (1 stroop).
    if not _AMOUNT_RE.fullmatch(text):
        raise ValueError(f"invalid amount: {value!r}")
    amount = Decimal(text)
    if amount > MAX_AMOUNT or amount < 0 \
            or (amount == 0 and not allow_zero):
        raise ValueError(f"invalid amount: {value!r}")
    return amount


def parse_amount(value) -> Decimal:
    """Parse a money amount strictly: canonical decimal string (or int /
    finite float / Decimal), > 0, at most 7 decimal places (stroop
    precision), within the int64-stroop maximum. Rejects NaN/inf/<=0,
    sub-stroop values like 0.00000001, and exponent/underscore forms."""
    return _parse_amount(value, allow_zero=False)


def canonical_amount(value) -> str:
    """Canonical string for a valid amount ('0.0100000' -> '0.01')."""
    text = format(parse_amount(value), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def redeem_proof_message(challenge_id: str, tx_hash: str,
                         destination: str) -> bytes:
    return (f"orbitpay-redeem:v1:{challenge_id}:"
            f"{str(tx_hash).strip().lower()}:{destination}").encode()


def make_redeem_proof(secret: str, challenge_id: str, tx_hash: str,
                      destination: str) -> str:
    """Base64 payer signature binding a redeem to the paying key, so the
    public challenge_id + tx hash alone cannot be front-run."""
    sig = Keypair.from_secret(secret).sign(
        redeem_proof_message(challenge_id, tx_hash, destination))
    return base64.b64encode(sig).decode()


def verify_redeem_proof(payer, challenge_id, tx_hash, destination,
                        proof) -> bool:
    if not valid_destination(payer) or not isinstance(proof, (str, bytes)) \
            or len(proof) > 200:
        return False
    try:
        sig = base64.b64decode(proof, validate=True) \
            if isinstance(proof, str) else proof
        if len(sig) != 64:
            return False
        Keypair.from_public_key(payer).verify(
            redeem_proof_message(challenge_id, tx_hash, destination), sig)
        return True
    except Exception:
        return False


def valid_destination(dest) -> bool:
    return isinstance(dest, str) and StrKey.is_valid_ed25519_public_key(dest)


def fund(public_key: str) -> dict:
    if not valid_destination(public_key):
        raise ValueError(f"invalid public key: {public_key!r}")
    query = urllib.parse.urlencode({"addr": public_key})
    req = urllib.request.Request(f"{FRIENDBOT}/?{query}",
                                 headers={"User-Agent": "orbitpay-agent/0.3"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except Exception as fund_error:
        # Friendbot sometimes funds the account but the response is lost
        # (observed live 2026-12-13: RemoteDisconnected, account funded).
        # Funding is idempotent in effect -- check Horizon before failing
        # or retrying, so a lost response does not kill the demo.
        try:
            Server(HORIZON).load_account(public_key)
            return {"funded": True, "note": "friendbot response lost; "
                    "account verified on Horizon"}
        except Exception:
            raise fund_error


def _asset(asset_code: str, issuer: str | None) -> Asset:
    return Asset.native() if asset_code == "XLM" else Asset(asset_code, issuer)


def pay(secret: str, destination: str, amount: str, memo: str,
        asset_code: str = "XLM", issuer: str | None = None) -> str:
    if not valid_destination(destination):
        raise ValueError(f"invalid destination: {destination!r}")
    amount = canonical_amount(amount)   # stroop-precision, canonical form
    if not isinstance(memo, str) or len(memo.encode()) > 28:
        raise ValueError("memo must be a string of at most 28 bytes")
    if asset_code != "XLM" and not valid_destination(issuer or ""):
        raise ValueError("credit asset needs a valid issuer")
    kp = Keypair.from_secret(secret)
    server = Server(HORIZON)
    acct = server.load_account(kp.public_key)
    tx = (TransactionBuilder(acct, Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
          .append_payment_op(destination, _asset(asset_code, issuer), amount)
          .add_text_memo(memo).set_timeout(60).build())
    tx.sign(kp)
    return server.submit_transaction(tx)["hash"]


def pay_xlm(secret: str, destination: str, amount: str, memo: str) -> str:
    return pay(secret, destination, amount, memo, "XLM")


def add_trustline(secret: str, asset_code: str, issuer: str) -> str:
    kp = Keypair.from_secret(secret)
    server = Server(HORIZON)
    acct = server.load_account(kp.public_key)
    tx = (TransactionBuilder(acct, Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
          .append_change_trust_op(Asset(asset_code, issuer))
          .set_timeout(60).build())
    tx.sign(kp)
    return server.submit_transaction(tx)["hash"]


def verify_payment_payer(tx_hash: str, destination: str, amount: str,
                         memo: str, asset_code: str = "XLM",
                         issuer: str | None = None,
                         issued_at: float | None = None,
                         expires_at: float | None = None) -> str | None:
    """Payer address only if tx is successful, carries the text memo, and
    contains a payment of >= amount of the exact asset (native, or
    code+issuer) to the destination, created inside the challenge window.
    Otherwise None. Fail-closed: any Horizon error or malformed Horizon
    response (tx, operations, timestamps, amounts) returns None instead
    of raising — the caller keeps the challenge open for retry."""
    try:
        want = parse_amount(amount)
        for bound in (issued_at, expires_at):
            if bound is not None and (isinstance(bound, bool)
                                      or not isinstance(bound, (int, float))
                                      or not math.isfinite(bound)):
                return None
        server = Server(HORIZON)
        tx = server.transactions().transaction(tx_hash).call()
        if not isinstance(tx, dict) or not tx.get("successful"):
            return None
        if tx.get("hash") is not None and str(tx["hash"]).lower() \
                != str(tx_hash).strip().lower():
            return None
        if tx.get("memo_type") != "text" or tx.get("memo") != memo:
            return None
        if issued_at is not None:
            if not tx.get("created_at"):
                return None
            created = datetime.strptime(tx["created_at"],
                                        "%Y-%m-%dT%H:%M:%SZ") \
                .replace(tzinfo=timezone.utc).timestamp()
            # clock-skew slack before issue; must land before expiry+slack
            if created < issued_at - 120:
                return None
            if expires_at is not None and created > expires_at + 120:
                return None
        # A Stellar tx holds at most 100 operations; 200 covers all.
        ops = server.operations().for_transaction(tx_hash).limit(200).call() \
            ["_embedded"]["records"]
        if not isinstance(ops, list):
            return None
        for o in ops:
            if not isinstance(o, dict) or o.get("type") != "payment" \
                    or o.get("to") != destination \
                    or o.get("transaction_successful") is False:
                continue
            if asset_code == "XLM":
                if o.get("asset_type") != "native":
                    continue
            else:
                if o.get("asset_type") == "native" \
                        or o.get("asset_code") != asset_code \
                        or o.get("asset_issuer") != issuer:
                    continue
            try:
                paid = _parse_amount(o.get("amount"), allow_zero=True)
            except ValueError:
                continue
            if paid >= want and valid_destination(o.get("from")):
                return o["from"]
        return None
    except Exception:
        return None


def verify_payment(*args, **kwargs) -> bool:
    return verify_payment_payer(*args, **kwargs) is not None


def _tx_return_value(result_meta_xdr: str):
    meta = xdr.TransactionMeta.from_xdr(result_meta_xdr)
    body = meta.v4 or meta.v3
    return scval.to_native(body.soroban_meta.return_value)


class _CurlRpcForwarder:
    """Local JSON-RPC forwarder for the Stellar CLI on machines where all
    egress must go through an HTTP proxy: curl honors the proxy env, the
    CLI does not. Forwards each POST to the real Soroban RPC via curl."""

    def __init__(self, target: str = SOROBAN_RPC):
        forwarder = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                out = subprocess.run(
                    ["curl", "-sS", "--max-time", "60", "-X", "POST", target,
                     "-H", "Content-Type: application/json",
                     "--data-binary", "@-"],
                    input=body, capture_output=True, timeout=90)
                payload = out.stdout or b'{"jsonrpc":"2.0","id":null,' \
                    b'"error":{"code":-32000,"message":"rpc forwarder failed"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"


class ReceiptVault:
    """Client for the Soroban ReceiptVault anti-replay registry.

    `redeem(challenge_id, payer)` is admin-only on-chain. Two signer modes,
    exactly one required for redeem:
    - secret=...        sign in-process with the Python Stellar SDK
                        (operator's own vault; secret stays in memory,
                        never logged or returned).
    - cli_identity=...  sign via `stellar contract invoke --source <alias>`;
                        the secret never leaves the Stellar CLI identity
                        store and never enters this process.
    Reads (is_redeemed/count) simulate via Soroban RPC, no signature.
    Testnet only.
    """

    def __init__(self, contract_id: str = VAULT_CONTRACT_ID,
                 secret: str | None = None, cli_identity: str | None = None,
                 rpc_url: str = SOROBAN_RPC, stellar_cli: str = "stellar"):
        if not StrKey.is_valid_contract(contract_id):
            raise ValueError(f"invalid contract id: {contract_id!r}")
        if bool(secret) == bool(cli_identity):
            raise ValueError("exactly one of secret= / cli_identity= required")
        self.contract_id, self.rpc_url = contract_id, rpc_url
        self._secret, self.cli_identity = secret, cli_identity
        self.stellar_cli = stellar_cli
        self._admin_pub: str | None = None
        self._forwarder: _CurlRpcForwarder | None = None

    @property
    def admin_public_key(self) -> str:
        if self._admin_pub is None:
            if self._secret:
                self._admin_pub = Keypair.from_secret(self._secret).public_key
            else:
                out = subprocess.run(
                    [self.stellar_cli, "keys", "public-key", self.cli_identity],
                    capture_output=True, text=True, timeout=30)
                pub = out.stdout.strip()
                if out.returncode != 0 or not valid_destination(pub):
                    raise RuntimeError("cannot resolve CLI identity public key")
                self._admin_pub = pub
        return self._admin_pub

    def _simulate(self, function: str, params: list):
        rpc = SorobanServer(self.rpc_url)
        acct = rpc.load_account(self.admin_public_key)
        tx = (TransactionBuilder(acct, Network.TESTNET_NETWORK_PASSPHRASE,
                                 base_fee=100)
              .append_invoke_contract_function_op(self.contract_id, function,
                                                  params)
              .set_timeout(30).build())
        sim = rpc.simulate_transaction(tx)
        if sim.error or not sim.results:
            raise RuntimeError(f"vault {function} simulation failed")
        return scval.to_native(xdr.SCVal.from_xdr(sim.results[0].xdr))

    def is_redeemed(self, challenge_id: str) -> bool:
        return bool(self._simulate("is_redeemed",
                                   [scval.to_string(challenge_id)]))

    def payer_of(self, challenge_id: str) -> str | None:
        """Payer recorded on-chain for `challenge_id`, or None if the
        challenge was never redeemed. Lets the gateway distinguish a
        replay by someone else from this same payer recovering a redeem
        whose response was lost after the vault anchored it."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", challenge_id or ""):
            raise ValueError(f"invalid challenge_id: {challenge_id!r}")
        result = self._simulate("payer_of", [scval.to_string(challenge_id)])
        if result is None:
            return None
        payer = result if isinstance(result, str) \
            else getattr(result, "address", None)
        if not valid_destination(payer):
            raise RuntimeError("vault payer_of returned an invalid address")
        return payer

    def count(self) -> int:
        return int(self._simulate("count", []))

    def redeem(self, challenge_id: str, payer: str) -> dict:
        """Record challenge on-chain. Returns {redeemed: bool (true only on
        first redemption ever), vault_tx, contract_id}."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", challenge_id or ""):
            raise ValueError(f"invalid challenge_id: {challenge_id!r}")
        if not valid_destination(payer):
            raise ValueError(f"invalid payer: {payer!r}")
        if self._secret:
            redeemed, tx_hash = self._redeem_sdk(challenge_id, payer)
        else:
            redeemed, tx_hash = self._redeem_cli(challenge_id, payer)
        return {"redeemed": redeemed, "vault_tx": tx_hash,
                "contract_id": self.contract_id}

    def _redeem_sdk(self, challenge_id: str, payer: str) -> tuple[bool, str]:
        kp = Keypair.from_secret(self._secret)
        rpc = SorobanServer(self.rpc_url)
        acct = rpc.load_account(kp.public_key)
        tx = (TransactionBuilder(acct, Network.TESTNET_NETWORK_PASSPHRASE,
                                 base_fee=10000)
              .append_invoke_contract_function_op(
                  self.contract_id, "redeem",
                  [scval.to_string(challenge_id),
                   scval.to_address(payer)])
              .set_timeout(60).build())
        prepared = rpc.prepare_transaction(tx)
        prepared.sign(kp)
        sent = rpc.send_transaction(prepared)
        if sent.status.value == "ERROR":
            raise RuntimeError("vault redeem submission rejected")
        for _ in range(30):
            got = rpc.get_transaction(sent.hash)
            if got.status.value == "SUCCESS":
                return bool(_tx_return_value(got.result_meta_xdr)), sent.hash
            if got.status.value == "FAILED":
                raise RuntimeError("vault redeem transaction failed")
            time.sleep(2)
        raise RuntimeError("vault redeem not confirmed in time")

    def _cli_rpc_args(self) -> list[str]:
        # Behind an egress proxy the CLI cannot reach the public RPC
        # directly; route it through the local curl forwarder.
        if self.rpc_url == SOROBAN_RPC and (
                os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")):
            if self._forwarder is None:
                self._forwarder = _CurlRpcForwarder()
            return ["--rpc-url", self._forwarder.url,
                    "--network-passphrase",
                    Network.TESTNET_NETWORK_PASSPHRASE]
        return ["--network", "testnet"]

    def _redeem_cli(self, challenge_id: str, payer: str) -> tuple[bool, str | None]:
        cmd = [self.stellar_cli, "contract", "invoke",
               "--id", self.contract_id, "--source", self.cli_identity,
               "--send=yes", *self._cli_rpc_args(), "--", "redeem",
               "--challenge_id", challenge_id, "--payer", payer]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if out.returncode != 0:
            raise RuntimeError("vault redeem via stellar CLI failed: "
                               + (out.stderr or out.stdout)[-300:])
        result = json.loads(out.stdout.strip().splitlines()[-1])
        hashes = re.findall(r"\b[0-9a-f]{64}\b", out.stderr)
        return bool(result), (hashes[-1] if hashes else None)


class Gateway:
    """Paid API: one resource, priced in XLM or a pinned credit asset
    (USDC), expiring single-use challenges, receipt log for the UI.

    Redeem is claim-then-verify: the challenge is claimed under the lock
    (exactly one concurrent redeem proceeds; duplicates fail fast and may
    retry the same challenge+tx+proof), Horizon/vault I/O runs *outside*
    the lock, and the result is finalized under the lock. A slow Horizon
    or vault therefore never blocks challenge issuance or other redeems.

    The challenge store never evicts an unexpired challenge to make room
    (it might already be paid): when full — globally or for one client —
    `challenge()` raises ChallengeStoreFull and the HTTP layer answers
    503. Only expired, unclaimed challenges are evicted.
    """
    def __init__(self, destination: str, price: str = "0.01",
                 asset_code: str = "XLM", issuer: str | None = None,
                 ttl: int = CHALLENGE_TTL, max_challenges: int = MAX_CHALLENGES,
                 vault: ReceiptVault | None = None,
                 require_payer_proof: bool = True,
                 per_client_max_challenges: int | None = None,
                 extra_resources: dict | None = None,
                 challenge_rate_limit: int | None = 30,
                 challenge_rate_window: float = 60,
                 bind_client: bool = False):
        if not valid_destination(destination):
            raise ValueError(f"invalid destination: {destination!r}")
        price = canonical_amount(price)
        _validate_asset(asset_code, issuer)
        # Paid resources: "alpha" is the primary (price/asset above);
        # extra_resources adds more, each with its own price/asset, e.g.
        # {"network": {"price": "0.02"}}. A challenge is bound to the
        # resource (and its price/asset snapshot) it was issued for, so
        # a cheap resource's payment can never open an expensive one.
        self.resources = {"alpha": {"price": price,
                                    "asset_code": asset_code,
                                    "issuer": issuer}}
        if extra_resources is not None:
            if not isinstance(extra_resources, dict):
                raise ValueError("extra_resources must be a dict")
            for name, spec in extra_resources.items():
                if not isinstance(name, str) \
                        or not _RESOURCE_RE.fullmatch(name) \
                        or name in ("alpha", "stats"):
                    raise ValueError(f"invalid resource name: {name!r}")
                if not isinstance(spec, dict) or "price" not in spec:
                    raise ValueError(
                        f"resource {name!r} needs a price: {spec!r}")
                r_asset = spec.get("asset_code", asset_code)
                r_issuer = spec.get("issuer", issuer
                                    if r_asset == asset_code else None)
                _validate_asset(r_asset, r_issuer)
                self.resources[name] = {
                    "price": canonical_amount(spec["price"]),
                    "asset_code": r_asset, "issuer": r_issuer}
        if challenge_rate_limit is not None and (
                isinstance(challenge_rate_limit, bool)
                or not isinstance(challenge_rate_limit, int)
                or not 1 <= challenge_rate_limit <= 100_000):
            raise ValueError("challenge_rate_limit must be an int >= 1 "
                             f"or None: {challenge_rate_limit!r}")
        if isinstance(challenge_rate_window, bool) \
                or not isinstance(challenge_rate_window, (int, float)) \
                or not math.isfinite(challenge_rate_window) \
                or not 1 <= challenge_rate_window <= 86_400:
            raise ValueError("challenge_rate_window must be in "
                             f"[1, 86400]: {challenge_rate_window!r}")
        self.challenge_rate_limit = challenge_rate_limit
        self.challenge_rate_window = float(challenge_rate_window)
        # bind_client: redeem must come from the issuing client_key
        # (source IP over HTTP). Opt-in: IP binding breaks agents whose
        # egress IP changes mid-flow; payer proof is the real binding.
        self.bind_client = bool(bind_client)
        self._rate: dict[str, collections.deque] = {}
        if isinstance(ttl, bool) or not isinstance(ttl, int) \
                or not 1 <= ttl <= 3600:
            raise ValueError(f"ttl must be an int in [1, 3600]: {ttl!r}")
        if isinstance(max_challenges, bool) \
                or not isinstance(max_challenges, int) \
                or not 1 <= max_challenges <= 1_000_000:
            raise ValueError(
                f"max_challenges must be an int >= 1: {max_challenges!r}")
        if per_client_max_challenges is None:
            per_client_max_challenges = min(100, max_challenges)
        if isinstance(per_client_max_challenges, bool) \
                or not isinstance(per_client_max_challenges, int) \
                or per_client_max_challenges < 1:
            raise ValueError("per_client_max_challenges must be an int >= 1 "
                             f"or None: {per_client_max_challenges!r}")
        self.destination, self.price = destination, price
        self.asset_code, self.issuer = asset_code, issuer
        self.ttl, self.max_challenges = ttl, max_challenges
        self.per_client_max_challenges = per_client_max_challenges
        self.require_payer_proof = require_payer_proof
        self.vault = vault            # optional Soroban anti-replay registry
        self.last_vault_error: str | None = None
        # cid -> {issued_at, expires_at, state: open|redeeming, claim, client}
        self.challenges: dict[str, dict] = {}
        self.redeemed: set[str] = set()
        self.receipts: list[dict] = []
        self.issued_count = 0
        self.redeemed_total = 0   # receipts list is capped; this is not
        self._lock = threading.Lock()

    # legacy alias
    @property
    def price_xlm(self):
        return self.price

    def _evict_locked(self, now: float):
        # Only expired *unclaimed* challenges go. An unexpired challenge
        # may already be paid; a claimed one is mid-redeem. Neither is
        # ever evicted to make room for new issuance.
        expired = [c for c, v in self.challenges.items()
                   if v["expires_at"] < now and v["state"] == "open"]
        for c in expired:
            del self.challenges[c]
        # Bound auxiliary memory. Pruning `redeemed` is safe: a redeemed
        # challenge is already gone from `challenges`, so a replay still
        # finds nothing to redeem.
        while len(self.redeemed) > max(MAX_RECEIPTS, self.max_challenges):
            self.redeemed.pop()
        if len(self.receipts) > MAX_RECEIPTS:
            del self.receipts[:len(self.receipts) - MAX_RECEIPTS]

    def challenge(self, client_key: str | None = None,
                  resource: str = "alpha") -> dict:
        spec = self.resources.get(resource) \
            if isinstance(resource, str) else None
        if spec is None:
            raise ValueError(f"unknown resource: {resource!r}")
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            # Issuance rate limit (sliding window per client): stops one
            # client minting challenges to fill the store / starve the
            # per-client quota accounting. Only successful issuance
            # counts; a refused request does not extend its own ban.
            rate_q = None
            if client_key is not None \
                    and self.challenge_rate_limit is not None:
                if len(self._rate) > 10_000:   # bound client-key memory
                    cutoff = now - self.challenge_rate_window
                    self._rate = {k: q for k, q in self._rate.items()
                                  if q and q[-1] > cutoff}
                rate_q = self._rate.setdefault(
                    client_key, collections.deque())
                cutoff = now - self.challenge_rate_window
                while rate_q and rate_q[0] <= cutoff:
                    rate_q.popleft()
                if len(rate_q) >= self.challenge_rate_limit:
                    raise RateLimited(
                        "challenge issuance rate limit reached; "
                        "retry later",
                        retry_after=math.ceil(
                            rate_q[0] + self.challenge_rate_window - now))
            if len(self.challenges) >= self.max_challenges:
                raise ChallengeStoreFull(
                    "challenge store full of unexpired challenges; "
                    "retry after some expire")
            if client_key is not None:
                mine = sum(1 for v in self.challenges.values()
                           if v.get("client") == client_key)
                if mine >= self.per_client_max_challenges:
                    raise ChallengeStoreFull(
                        "per-client open-challenge quota reached; "
                        "redeem or let challenges expire first")
            cid = secrets.token_hex(8)  # 16 chars, fits text memo (28 bytes)
            while cid in self.challenges or cid in self.redeemed:
                cid = secrets.token_hex(8)
            # Bind the challenge to its resource + price/asset snapshot:
            # redeem verifies against this snapshot, never against
            # whatever resource the redeem request happens to name.
            self.challenges[cid] = {"issued_at": now,
                                    "expires_at": now + self.ttl,
                                    "state": "open", "claim": None,
                                    "client": client_key,
                                    "resource": resource,
                                    "price": spec["price"],
                                    "asset_code": spec["asset_code"],
                                    "issuer": spec["issuer"]}
            self.issued_count += 1
            if rate_q is not None:
                rate_q.append(now)
        terms = {"challenge_id": cid, "resource": resource,
                 "destination": self.destination,
                 "amount": spec["price"],
                 "asset_code": spec["asset_code"],
                 "memo": cid, "network": NETWORK_NAME,
                 "expires_at": int(now + self.ttl),
                 "require_payer_proof": self.require_payer_proof}
        if spec["asset_code"] == "XLM":
            terms["amount_xlm"] = spec["price"]
        else:
            terms["asset_issuer"] = spec["issuer"]
        return terms

    def _release_claim(self, cid: str, claim: str):
        """Return a claimed challenge to open (redeem failed transiently
        or was rejected; the paid call may retry the same challenge)."""
        with self._lock:
            entry = self.challenges.get(cid)
            if entry is not None and entry.get("claim") == claim:
                entry["state"], entry["claim"] = "open", None

    def _finalize_locked(self, cid: str, claim: str,
                         receipt: dict | None) -> bool:
        entry = self.challenges.get(cid)
        if entry is None or entry.get("claim") != claim:
            return False
        self.redeemed.add(cid)
        del self.challenges[cid]
        if receipt is not None:
            self.redeemed_total += 1
            self.receipts.append(receipt)
            if len(self.receipts) > MAX_RECEIPTS:
                del self.receipts[:len(self.receipts) - MAX_RECEIPTS]
        return receipt is not None

    def redeem(self, cid: str, tx_hash: str, proof: str | None = None,
               client_key: str | None = None,
               resource: str | None = None) -> bool:
        """Redeem a paid challenge exactly once. `proof` is the payer
        signature from `make_redeem_proof` (required unless the gateway
        was built with require_payer_proof=False). Any failure leaves the
        challenge open for retry, except a vault-confirmed replay by a
        different payer, which kills it. Returns True only when the API
        may open."""
        if not isinstance(cid, str) or not isinstance(tx_hash, str):
            return False
        tx_hash = tx_hash.strip().lower()
        if not _TX_HASH_RE.fullmatch(tx_hash):
            return False
        claim = secrets.token_hex(8)
        with self._lock:                       # claim (no I/O under lock)
            entry = self.challenges.get(cid)
            if entry is None or cid in self.redeemed \
                    or entry["state"] != "open":
                return False                   # unknown/replayed/in-flight
            if time.time() > entry["expires_at"]:
                del self.challenges[cid]
                return False
            # Resource binding: a challenge issued for one resource
            # cannot be redeemed at another (cheaper -> expensive).
            # Client binding (opt-in): redeem must come from the
            # issuing client. Neither mismatch burns the challenge.
            if resource is not None \
                    and entry.get("resource", "alpha") != resource:
                return False
            if self.bind_client and entry.get("client") is not None \
                    and client_key != entry["client"]:
                return False
            entry["state"], entry["claim"] = "redeeming", claim
            issued_at, expires_at = entry["issued_at"], entry["expires_at"]
            snap = {k: entry.get(k) for k in
                    ("resource", "price", "asset_code", "issuer")}
            snap = {"resource": snap["resource"] or "alpha",
                    "price": snap["price"] or self.price,
                    "asset_code": snap["asset_code"] or self.asset_code,
                    "issuer": snap["issuer"]}
        try:                                   # I/O outside the lock
            payer = verify_payment_payer(
                tx_hash, self.destination, snap["price"], cid,
                snap["asset_code"], snap["issuer"], issued_at, expires_at)
            if payer is None:
                self._release_claim(cid, claim)
                return False
            if self.require_payer_proof and not verify_redeem_proof(
                    payer, cid, tx_hash, self.destination, proof):
                # Bearer front-run / wrong signer: do not burn the
                # challenge; the real payer can still redeem it.
                self._release_claim(cid, claim)
                return False
            receipt = {"challenge_id": cid, "tx_hash": tx_hash,
                       "resource": snap["resource"],
                       "amount": snap["price"],
                       "asset_code": snap["asset_code"],
                       "payer": payer, "at": int(time.time())}
            if self.vault is not None:
                anchored = self._anchor_in_vault(cid, payer, receipt)
                if anchored is None:           # transient: retryable
                    self._release_claim(cid, claim)
                    return False
                if anchored is False:          # replay by someone else
                    with self._lock:
                        self._finalize_locked(cid, claim, None)
                    return False
            with self._lock:
                return self._finalize_locked(cid, claim, receipt)
        except Exception:
            # Unexpected verification/vault error: fail closed, keep the
            # challenge redeemable by its payer.
            self._release_claim(cid, claim)
            return False

    def _anchor_in_vault(self, cid: str, payer: str, receipt: dict):
        """True: anchored (or already anchored by this same payer).
        False: anchored by a different payer (replay; kill challenge).
        None: vault unreachable/undecidable (fail closed, retryable)."""
        try:
            anchored = self.vault.redeem(cid, payer)
        except Exception as e:
            self.last_vault_error = f"{type(e).__name__}: {e}"[:200]
            return None
        receipt["vault_contract"] = anchored["contract_id"]
        receipt["vault_tx"] = anchored["vault_tx"]
        if anchored["redeemed"]:
            return True
        # Vault says already redeemed. If this same payer anchored it
        # earlier (response lost / gateway restarted mid-redeem), this is
        # idempotent recovery, not a replay. Only a different (or no)
        # recorded payer is a replay. Without payer_of we cannot tell,
        # so keep the old strict behaviour.
        payer_of = getattr(self.vault, "payer_of", None)
        if not callable(payer_of):
            return False
        try:
            recorded = payer_of(cid)
        except Exception as e:
            self.last_vault_error = f"{type(e).__name__}: {e}"[:200]
            return None
        if recorded == payer:
            receipt["vault_recovered"] = True
            return True
        return False

    def discovery(self) -> dict:
        """Machine-readable service discovery (/.well-known/orbitpay.json):
        price, network, endpoints, x402 surface, vault -- no challenge is
        issued and no secret is exposed."""
        return {"service": "OrbitPay Agent", "version": "0.4",
                "network": NETWORK_NAME, "caip2_network": X402_NETWORK,
                "destination": self.destination, "price": self.price,
                "asset_code": self.asset_code, "asset_issuer": self.issuer,
                "paid_resources": [
                    {"resource": name, "path": f"/api/{name}",
                     "price": s["price"], "asset_code": s["asset_code"],
                     "asset_issuer": s["issuer"]}
                    for name, s in self.resources.items()],
                "challenge_ttl_seconds": self.ttl,
                "challenge_rate_limit": self.challenge_rate_limit,
                "challenge_rate_window_seconds":
                    self.challenge_rate_window,
                "bind_client": self.bind_client,
                "require_payer_proof": self.require_payer_proof,
                "vault_contract": self.vault.contract_id if self.vault else None,
                "x402": {"version": X402_VERSION, "scheme": X402_SCHEME,
                         "headers": ["PAYMENT-REQUIRED", "PAYMENT-SIGNATURE",
                                     "PAYMENT-RESPONSE"],
                         "facilitator_exact_compatible": False},
                "endpoints": {"dashboard": "GET /", "health": "GET /healthz",
                              "discovery": "GET /.well-known/orbitpay.json",
                              "stats": "GET /api/stats",
                              "paid_resource": "GET /api/alpha",
                              "paid_resources": {
                                  name: f"GET /api/{name}"
                                  for name in self.resources}}}

    def receipt_for(self, cid: str) -> dict | None:
        with self._lock:
            for r in reversed(self.receipts):
                if r["challenge_id"] == cid:
                    return dict(r)
        return None

    def stats(self) -> dict:
        with self._lock:
            redeeming = sum(1 for v in self.challenges.values()
                            if v["state"] == "redeeming")
            return {"destination": self.destination, "price": self.price,
                    "asset_code": self.asset_code, "asset_issuer": self.issuer,
                    "resources": {n: dict(s)
                                  for n, s in self.resources.items()},
                    "network": NETWORK_NAME, "challenges_issued": self.issued_count,
                    "challenges_open": len(self.challenges) - redeeming,
                    "challenges_redeeming": redeeming,
                    "require_payer_proof": self.require_payer_proof,
                    "redeemed": self.redeemed_total,
                    "vault_contract": self.vault.contract_id if self.vault else None,
                    "last_vault_error": self.last_vault_error,
                    "receipts": list(self.receipts[-10:])}


def _dashboard(gw: Gateway) -> bytes:
    s = gw.stats()
    def _tx_cell(h):
        return (f"<a href='https://stellar.expert/explorer/testnet/tx/"
                f"{html.escape(h)}'>{html.escape(h[:10])}…{html.escape(h[-6:])}</a>") if h else "<span class=muted>—</span>"
    rows = "".join(
        f"<tr><td><code>{html.escape(r['challenge_id'][:18])}…</code></td>"
        f"<td><span class=pill>GET /api/{html.escape(r.get('resource', 'alpha'))}</span></td>"
        f"<td class=amt>{html.escape(r['amount'])} {html.escape(r['asset_code'])}</td>"
        f"<td>{_tx_cell(r['tx_hash'])}</td>"
        f"<td>{_tx_cell(r.get('vault_tx'))}</td></tr>"
        for r in reversed(s["receipts"])) or \
        ("<tr><td colspan=5 class=empty>No payments yet — an agent's first "
         "paid call will land here as a receipt.</td></tr>")
    desc = {"alpha": "Alpha signal feed for trading agents",
            "network": "Live Stellar ledger snapshot from Horizon"}
    cards = "".join(
        f"<article class=card><div class=cardtop><span class=method>GET</span>"
        f"<code>/api/{html.escape(name)}</code><span class=live>● LIVE</span></div>"
        f"<p>{html.escape(desc.get(name, 'Paid API resource'))}</p>"
        f"<div class=price>{html.escape(spec['price'])} "
        f"<small>{html.escape(spec['asset_code'])} / call</small></div>"
        f"<div class=cardfoot>402 until paid · single-use challenge · "
        f"payer-proof redeem</div></article>"
        for name, spec in s["resources"].items())
    vault = (f"<div class=vault><span>ReceiptVault · Soroban anti-replay</span>"
             f"<code>{html.escape(s['vault_contract'])}</code></div>"
             if s["vault_contract"] else
             "<div class=vault><span>Anti-replay</span><code>Horizon-verified · "
             "in-memory single-use (vault anchoring in demo_vault.py)</code></div>")
    page = f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>OrbitPay Agent — HTTP 402 micropayments on Stellar</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;font-family:Inter,system-ui,-apple-system,'Segoe UI',sans-serif;background:#070b16;color:#e8ecf6}}
a{{color:#7dd3fc;text-decoration:none}}a:hover{{text-decoration:underline}}
.wrap{{max-width:72rem;margin:0 auto;padding:2.5rem 1.25rem 3rem}}
header{{display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap}}
.logo{{font-size:1.35rem;font-weight:800;letter-spacing:-.02em}}.logo b{{color:#38bdf8}}
.badge{{border:1px solid #1e3a5f;background:#0b1c33;color:#7dd3fc;border-radius:999px;padding:.35rem .8rem;font-size:.8rem;font-weight:600}}
.hero{{margin:3rem 0 2rem;max-width:46rem}}
.hero h1{{font-size:clamp(2rem,5vw,3.4rem);line-height:1.05;margin:0 0 1rem;letter-spacing:-.03em}}
.hero h1 span{{background:linear-gradient(90deg,#38bdf8,#a78bfa);-webkit-background-clip:text;background-clip:text;color:transparent}}
.hero p{{color:#9fb0c9;font-size:1.08rem;line-height:1.6;margin:0}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(10rem,1fr));gap:1rem;margin:2rem 0}}
.stat{{background:#0c1326;border:1px solid #1c2947;border-radius:1rem;padding:1.1rem 1.25rem}}
.stat b{{font-size:1.9rem;display:block}}.stat span{{color:#8fa3c4;font-size:.82rem;text-transform:uppercase;letter-spacing:.08em}}
h2{{font-size:1.25rem;margin:2.4rem 0 1rem;letter-spacing:-.01em}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(17rem,1fr));gap:1rem}}
.card{{background:linear-gradient(160deg,#0e1730,#0a1020);border:1px solid #22345c;border-radius:1.25rem;padding:1.4rem}}
.cardtop{{display:flex;align-items:center;gap:.6rem}}.method{{background:#0369a1;color:#e0f2fe;font-weight:700;font-size:.72rem;border-radius:.4rem;padding:.2rem .5rem}}
.card code{{font-size:1.05rem;font-weight:700}}.live{{margin-left:auto;color:#34d399;font-size:.75rem;font-weight:700}}
.card p{{color:#9fb0c9;line-height:1.55;min-height:2.6em}}
.price{{font-size:2.2rem;font-weight:800}}.price small{{font-size:.9rem;color:#8fa3c4;font-weight:600}}
.cardfoot{{color:#64748b;font-size:.82rem;margin-top:.7rem;border-top:1px solid #1c2947;padding-top:.8rem}}
.flow{{display:grid;grid-template-columns:repeat(auto-fit,minmax(13rem,1fr));gap:1rem}}
.step{{background:#0c1326;border:1px solid #1c2947;border-radius:1rem;padding:1.2rem}}
.step i{{display:grid;place-items:center;width:2rem;height:2rem;border-radius:50%;background:#0ea5e9;color:#fff;font-style:normal;font-weight:800;margin-bottom:.7rem}}
.step b{{display:block;margin-bottom:.35rem}}.step p{{color:#9fb0c9;margin:0;line-height:1.55;font-size:.93rem}}
.seller{{background:#0c1326;border:1px solid #1c2947;border-radius:1rem;padding:1.2rem 1.4rem;display:grid;gap:.8rem}}
.seller span{{color:#8fa3c4;font-size:.82rem;text-transform:uppercase;letter-spacing:.08em;display:block;margin-bottom:.3rem}}
.seller code,.vault code{{word-break:break-all;color:#bae6fd}}
table{{width:100%;border-collapse:collapse;background:#0c1326;border:1px solid #1c2947;border-radius:1rem;overflow:hidden}}
th,td{{text-align:left;padding:.85rem 1rem;border-bottom:1px solid #16223d;font-size:.93rem}}
th{{color:#8fa3c4;text-transform:uppercase;font-size:.75rem;letter-spacing:.08em}}
.pill{{background:#172554;color:#93c5fd;border-radius:999px;padding:.2rem .6rem;font-size:.8rem;font-weight:600}}
.amt{{font-weight:700}}.muted,.empty{{color:#64748b}}
footer{{color:#64748b;margin-top:2.5rem;line-height:1.6;font-size:.9rem}}
@media(max-width:640px){{th:nth-child(1),td:nth-child(1){{display:none}}}}
</style></head><body><div class=wrap>
<header><div class=logo>◎ Orbit<b>Pay</b> Agent</div>
<span class=badge>● Stellar testnet · seller dashboard</span></header>
<section class=hero><h1>APIs that charge agents <span>per call, in XLM.</span></h1>
<p>HTTP 402 micropayments for AI agents on Stellar. No accounts, no API keys,
no subscriptions — an agent pays a fraction of a cent, proves it, and the
data opens. Every challenge is single-use and bound to its resource.</p></section>
<section class=stats>
<div class=stat><b>{s['challenges_issued']}</b><span>Challenges issued</span></div>
<div class=stat><b>{s['challenges_open']}</b><span>Open now</span></div>
<div class=stat><b>{s['redeemed']}</b><span>Paid &amp; redeemed</span></div>
<div class=stat><b>{len(s['resources'])}</b><span>Paid resources</span></div>
</section>
<h2>Paid resources</h2><section class=cards>{cards}</section>
<h2>How an agent pays</h2><section class=flow>
<div class=step><i>1</i><b>Call the API</b><p>Agent requests a resource and gets <b>402 Payment Required</b> with price, destination and a single-use challenge.</p></div>
<div class=step><i>2</i><b>Pay on Stellar</b><p>Agent sends the exact amount with memo = challenge_id. Settlement in seconds, fees a fraction of a cent.</p></div>
<div class=step><i>3</i><b>Prove &amp; redeem</b><p>Agent retries with the tx hash plus a payer signature proof. Replay, wrong asset and wrong amount are rejected.</p></div>
<div class=step><i>4</i><b>Data opens</b><p>Payment verified on Horizon, challenge burned, resource served — receipt anchored below.</p></div>
</section>
<h2>Seller</h2><section class=seller>
<div><span>Destination (testnet)</span><code>{html.escape(s['destination'])}</code></div>
{vault}</section>
<h2>Recent receipts</h2>
<table><tr><th>Challenge</th><th>Resource</th><th>Paid</th><th>Payment tx</th><th>Vault tx</th></tr>
{rows}</table>
<footer>Unpaid calls receive 402 + payment terms (x402-style headers ride
alongside). Challenges expire quickly and can never be redeemed twice.
Discovery: <code>/.well-known/orbitpay.json</code> · Health: <code>/healthz</code></footer>
</div></body></html>"""
    return page.encode()


def make_handler(gw: Gateway):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, body: bytes, ctype="application/json",
                  extra_headers=None):
            self.send_response(code); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        def _json(self, code, obj, extra_headers=None):
            self._send(code, json.dumps(obj).encode(),
                       extra_headers=extra_headers)
        def do_GET(self):
            try:
                # Route on the path only: query strings must not 404 a
                # valid resource (e.g. /api/alpha?utm_source=agent).
                path = urllib.parse.urlparse(self.path).path
                if path in ("/", "/dashboard"):
                    return self._send(200, _dashboard(gw),
                                      "text/html; charset=utf-8",
                                      {"Content-Security-Policy":
                                       "default-src 'none'; style-src "
                                       "'unsafe-inline'; base-uri 'none'"})
                if path == "/healthz":
                    return self._json(200, {"status": "ok",
                                            "network": NETWORK_NAME})
                if path == "/.well-known/orbitpay.json":
                    return self._json(200, gw.discovery())
                if path == "/api/stats":
                    return self._json(200, gw.stats())
                resource = path[len("/api/"):] \
                    if path.startswith("/api/") else None
                if resource not in gw.resources:
                    return self._json(404, {"error": "not found"})
                cid = self.headers.get("X-OrbitPay-Challenge")
                txh = self.headers.get("X-OrbitPay-Tx")
                proof = self.headers.get("X-OrbitPay-Proof")
                sig_header = self.headers.get("PAYMENT-SIGNATURE")
                if sig_header:
                    try:
                        x_cid, x_txh, x_proof = \
                            parse_x402_payment_signature(sig_header)
                    except ValueError:
                        return self._json(402, {
                            "error": "malformed PAYMENT-SIGNATURE; retry "
                                     "the same challenge, do not pay again"})
                    # Legacy and x402 headers must agree if both sent --
                    # a mismatch is never resolved by picking one.
                    if (cid and cid != x_cid) or (txh and txh.lower() != x_txh) \
                            or (proof and x_proof and proof != x_proof):
                        return self._json(402, {
                            "error": "payment headers disagree; retry the "
                                     "same challenge, do not pay again"})
                    cid, txh, proof = x_cid, x_txh, x_proof or proof
                if cid or txh or proof or sig_header:
                    # Fetch real data BEFORE redeeming: if the data
                    # source is down, answer 502 with the paid challenge
                    # still open instead of burning it for nothing.
                    data = None
                    if resource == "network" and cid and txh:
                        try:
                            data = network_snapshot()
                        except RuntimeError:
                            return self._json(502, {
                                "error": "data source unavailable; "
                                         "retry the same challenge, "
                                         "do not pay again"})
                    if cid and txh and gw.redeem(
                            cid, txh, proof,
                            client_key=self.client_address[0],
                            resource=resource):
                        receipt = gw.receipt_for(cid) or \
                            {"challenge_id": cid, "tx_hash": txh}
                        if data is None:
                            data = ("market-alpha: Stellar payments "
                                    "settle in ~5s" if resource == "alpha"
                                    else f"{resource}: paid resource "
                                         "delivered")
                        return self._json(200, {
                            "data": data, "resource": resource,
                            "receipt": receipt},
                            {"PAYMENT-RESPONSE":
                             x402_payment_response(receipt)})
                    # Do not issue a fresh challenge on a failed redeem:
                    # an auto-paying client could pay twice. Retry the
                    # same challenge+tx+proof, or request a new challenge
                    # with no payment headers.
                    return self._json(402, {
                        "error": "payment not accepted; retry the same "
                                 "challenge_id + tx + payer proof, or "
                                 "request a new challenge without "
                                 "payment headers"})
                try:
                    terms = gw.challenge(
                        client_key=self.client_address[0],
                        resource=resource)
                except RateLimited as e:
                    return self._json(
                        429, {"error": str(e),
                              "retry_after_seconds": e.retry_after},
                        {"Retry-After": str(e.retry_after)})
                except ChallengeStoreFull as e:
                    return self._json(
                        503, {"error": str(e),
                              "retry_after_seconds": gw.ttl},
                        {"Retry-After": str(gw.ttl)})
                self._json(402, {"error": "payment required", **terms},
                           {"PAYMENT-REQUIRED": _b64_json(
                               x402_payment_required(terms, path))})
            except Exception:
                # Fail closed with a JSON 500 instead of dropping the
                # connection; never serve paid data on an error path.
                try:
                    self._json(500, {"error": "internal error"})
                except Exception:
                    pass
        def _method_not_allowed(self):
            self._json(405, {"error": "method not allowed; use GET"},
                       {"Allow": "GET"})
        def do_HEAD(self):
            # 405 without a body (HEAD responses must not carry one).
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.end_headers()
        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = \
            _method_not_allowed
    return H


def _asset_key_str(key) -> str:
    code, issuer = key
    return code if issuer is None else f"{code}:{issuer}"


def _parse_asset_key_str(text):
    if not isinstance(text, str) or not text:
        raise ValueError(f"invalid asset key: {text!r}")
    if ":" in text:
        code, issuer = text.split(":", 1)
    else:
        code, issuer = text, None
    _validate_asset(code, issuer)
    return (code, issuer)


class Agent:
    """Buyer agent with a hard budget policy — validates server terms before
    signing: network, destination (optional allowlist), asset, amount,
    expiry. Budgets are per asset: XLM spend never eats the USDC cap and
    vice versa. Pass asset_budgets={("XLM", None): {"max_per_call": ...,
    "daily_cap": ...}, ("USDC", issuer): {...}} for separate caps; the
    legacy max_per_call/daily_cap apply per asset as a fallback. A corrupt
    spend file fails closed (raises) instead of silently resetting the
    daily budget to zero."""
    def __init__(self, secret: str, max_per_call="0.05", daily_cap="1.0",
                 allowed_destinations: set[str] | None = None,
                 allowed_assets: set[tuple[str, str | None]] | None = None,
                 spend_file: str | None = None,
                 asset_budgets: dict | None = None,
                 # legacy kwargs
                 max_xlm_per_call=None, daily_cap_xlm=None):
        self.secret = secret
        self.max_per_call = parse_amount(
            max_xlm_per_call if max_xlm_per_call is not None else max_per_call)
        self.daily_cap = parse_amount(
            daily_cap_xlm if daily_cap_xlm is not None else daily_cap)
        self.asset_budgets = None
        if asset_budgets is not None:
            if not isinstance(asset_budgets, dict) or not asset_budgets:
                raise ValueError("asset_budgets must be a non-empty dict")
            parsed = {}
            for key, spec in asset_budgets.items():
                akey = _parse_asset_key_str(key) if isinstance(key, str) \
                    else key
                if not (isinstance(akey, tuple) and len(akey) == 2):
                    raise ValueError(f"invalid asset budget key: {key!r}")
                _validate_asset(akey[0], akey[1])
                if isinstance(spec, dict):
                    per_call, cap = spec.get("max_per_call"), \
                        spec.get("daily_cap")
                elif isinstance(spec, (tuple, list)) and len(spec) == 2:
                    per_call, cap = spec
                else:
                    raise ValueError(
                        f"asset budget {key!r} needs max_per_call + "
                        f"daily_cap: {spec!r}")
                parsed[akey] = (parse_amount(per_call), parse_amount(cap))
            self.asset_budgets = parsed
        self.allowed_destinations = allowed_destinations
        # {(code, issuer)}; None = XLM only, or exactly the budgeted
        # assets when asset_budgets is given (a budget is an allowlist).
        self.allowed_assets = allowed_assets if allowed_assets is not None \
            else (set(self.asset_budgets) if self.asset_budgets else None)
        self.spend_file = Path(spend_file) if spend_file else None
        if self.spend_file is not None \
                and not self.spend_file.parent.is_dir():
            # Fail before any payment, not after: a spend file that can
            # never be written would silently lose the budget record.
            raise ValueError(
                f"spend_file directory does not exist: "
                f"{self.spend_file.parent}")
        self._budget_lock = threading.Lock()
        self._spent_by_asset: dict[tuple, Decimal] = self._load_spent()

    # -- per-asset spend buckets (legacy .spent = the XLM bucket) --
    @property
    def spent(self) -> Decimal:
        return self._spent_by_asset.get(("XLM", None), Decimal("0"))

    @spent.setter
    def spent(self, value):
        self._spent_by_asset[("XLM", None)] = \
            _parse_amount(value, allow_zero=True)

    @property
    def spent_by_asset(self) -> dict:
        return dict(self._spent_by_asset)

    def spent_snapshot(self) -> dict:
        """JSON-friendly {"XLM": "0.01", "USDC:G...": "0.02"}."""
        return {_asset_key_str(k): format(v, "f")
                for k, v in sorted(self._spent_by_asset.items(),
                                   key=lambda kv: _asset_key_str(kv[0]))}

    def budget_for(self, asset_key):
        """(max_per_call, daily_cap) for an asset, or None if the asset
        has no budget (asset_budgets given but asset absent = refuse)."""
        if self.asset_budgets is not None:
            return self.asset_budgets.get(asset_key)
        return (self.max_per_call, self.daily_cap)

    def _reserve(self, asset_key, amount: Decimal):
        """Atomically check + book spend before paying, so concurrent
        fetches cannot both pass validation and overspend the cap.
        Released by _release_reservation if payment never happens."""
        budget = self.budget_for(asset_key)
        if budget is None:
            raise PermissionError(
                f"budget policy: no budget for asset "
                f"{_asset_key_str(asset_key)}")
        per_call, cap = budget
        with self._budget_lock:
            spent = self._spent_by_asset.get(asset_key, Decimal("0"))
            if amount > per_call or spent + amount > cap:
                raise PermissionError(
                    f"budget policy: {amount} "
                    f"{_asset_key_str(asset_key)} exceeds cap "
                    f"(per-call {per_call}, spent {spent}/{cap})")
            self._spent_by_asset[asset_key] = spent + amount

    def _release_reservation(self, asset_key, amount: Decimal):
        with self._budget_lock:
            left = self._spent_by_asset.get(asset_key, Decimal("0")) \
                - amount
            self._spent_by_asset[asset_key] = \
                left if left > 0 else Decimal("0")

    def _load_spent(self) -> dict:
        if not self.spend_file or not self.spend_file.exists():
            return {}
        # Fail closed on anything malformed: silently treating a corrupt
        # file (NaN/negative/garbage spent) as 0 would reset the budget.
        # v2 format: {"date", "spent_by_asset": {"XLM": .., "USDC:G..": ..}}
        # v1 format {"date", "spent"} loads as the XLM bucket (migration).
        try:
            data = json.loads(self.spend_file.read_text())
            if not isinstance(data, dict):
                raise ValueError("spend file is not a JSON object")
            raw_date = data.get("date")
            if not isinstance(raw_date, str):
                raise ValueError("spend file needs a date")
            spent_date = date.fromisoformat(raw_date)
            if spent_date.isoformat() != raw_date:
                raise ValueError("spend file date is not YYYY-MM-DD")
            has_v1, has_v2 = "spent" in data, "spent_by_asset" in data
            if has_v1 == has_v2:
                raise ValueError(
                    "spend file needs exactly one of spent / "
                    "spent_by_asset")
            if has_v1:
                buckets = {("XLM", None):
                           _parse_amount(data["spent"], allow_zero=True)}
            else:
                raw = data["spent_by_asset"]
                if not isinstance(raw, dict) or not raw:
                    raise ValueError("spent_by_asset must be a "
                                     "non-empty object")
                buckets = {_parse_asset_key_str(k):
                           _parse_amount(v, allow_zero=True)
                           for k, v in raw.items()}
        except Exception as e:
            raise ValueError(
                f"invalid spend file {self.spend_file}: {e}; refusing "
                f"to reset the daily budget — fix or remove it") from e
        if spent_date > date.today():
            raise ValueError(
                f"spend file {self.spend_file} is dated in the future "
                f"({raw_date}); refusing to reset the daily budget")
        return buckets if spent_date == date.today() else {}

    def _save_spent(self):
        if not self.spend_file:
            return
        # Atomic replace so a crash mid-write cannot leave a torn file
        # that the next run would (correctly) refuse to load.
        tmp = self.spend_file.with_name(
            f".{self.spend_file.name}.tmp-{os.getpid()}")
        try:
            snapshot = self.spent_snapshot() or {"XLM": "0"}
            tmp.write_text(json.dumps(
                {"date": date.today().isoformat(),
                 "spent_by_asset": snapshot}))
            os.replace(tmp, self.spend_file)
        finally:
            tmp.unlink(missing_ok=True)

    def validate_terms(self, terms: dict) -> Decimal:
        if not isinstance(terms, dict):
            raise PermissionError("policy: terms are not an object")
        if terms.get("network") != NETWORK_NAME:
            raise PermissionError(f"policy: network {terms.get('network')!r} "
                                  f"!= {NETWORK_NAME}")
        dest = terms.get("destination")
        if not valid_destination(dest):
            raise PermissionError(f"policy: invalid destination {dest!r}")
        if self.allowed_destinations is not None \
                and dest not in self.allowed_destinations:
            raise PermissionError("policy: destination not in allowlist")
        cid, memo = terms.get("challenge_id"), terms.get("memo")
        if not isinstance(cid, str) or not cid or memo != cid \
                or len(memo.encode()) > 28:
            raise PermissionError("policy: memo must equal challenge_id (<=28 bytes)")
        asset_code = terms.get("asset_code", "XLM")
        issuer = terms.get("asset_issuer")
        allowed = self.allowed_assets if self.allowed_assets is not None \
            else {("XLM", None)}
        if (asset_code, issuer) not in allowed:
            raise PermissionError(f"policy: asset {asset_code}/{issuer} not allowed")
        resource = terms.get("resource")
        if resource is not None and (not isinstance(resource, str)
                                     or not _RESOURCE_RE.fullmatch(resource)):
            raise PermissionError(f"policy: invalid resource {resource!r}")
        # Expiry is required and must be a finite number: NaN comparisons
        # are always False (a NaN expiry would never look expired), inf
        # never expires, and a missing/string expiry is malformed terms.
        expires = terms.get("expires_at")
        if isinstance(expires, bool) \
                or not isinstance(expires, (int, float)) \
                or not math.isfinite(expires):
            raise PermissionError(f"policy: invalid expires_at {expires!r}")
        now = time.time()
        if now > expires:
            raise PermissionError("policy: challenge already expired")
        if expires > now + 3600:
            raise PermissionError("policy: expires_at implausibly far ahead")
        # amount_xlm is a legacy XLM-only mirror; never let it price a
        # credit-asset call.
        raw_amount = terms.get("amount")
        if raw_amount is None and asset_code == "XLM":
            raw_amount = terms.get("amount_xlm")
        try:
            amount = parse_amount(raw_amount)
        except ValueError as e:
            raise PermissionError(f"policy: {e}")
        asset_key = (asset_code, issuer)
        budget = self.budget_for(asset_key)
        if budget is None:
            raise PermissionError(
                f"budget policy: no budget for asset "
                f"{_asset_key_str(asset_key)}")
        per_call, cap = budget
        spent = self._spent_by_asset.get(asset_key, Decimal("0"))
        if amount > per_call or spent + amount > cap:
            raise PermissionError(
                f"budget policy: {amount} {asset_code} exceeds cap "
                f"(per-call {per_call}, spent {spent}/{cap})")
        return amount

    def fetch(self, url: str) -> dict:
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 402: raise
            terms = json.load(e)
            header = e.headers.get("PAYMENT-REQUIRED") if e.headers else None
            if header:
                # x402 v2 terms ride in the header; the JSON body is a
                # legacy mirror. If both exist they must agree exactly
                # on what will be paid -- never sign on a disagreement.
                x_terms = x402_terms_from_header(header)
                for key in ("challenge_id", "destination", "amount",
                            "asset_code", "memo", "expires_at"):
                    if str(terms.get(key)) != str(x_terms.get(key)):
                        raise PermissionError(
                            f"policy: PAYMENT-REQUIRED header disagrees "
                            f"with 402 body on {key}")
                if (terms.get("asset_issuer") or None) != \
                        (x_terms.get("asset_issuer") or None):
                    raise PermissionError(
                        "policy: PAYMENT-REQUIRED header disagrees with "
                        "402 body on asset_issuer")
                if terms.get("resource") is not None and \
                        terms["resource"] != x_terms.get("resource"):
                    raise PermissionError(
                        "policy: PAYMENT-REQUIRED header disagrees with "
                        "402 body on resource")
                terms = x_terms
        # The terms must price the resource actually requested: a seller
        # answering /api/alpha with terms bound to another resource is
        # refused before signing.
        want_resource = urllib.parse.urlparse(url).path.rstrip("/") \
            .rsplit("/", 1)[-1]
        if terms.get("resource") is not None \
                and terms["resource"] != want_resource:
            raise PermissionError(
                f"policy: terms resource {terms['resource']!r} != "
                f"requested {want_resource!r}")
        amount = self.validate_terms(terms)
        asset_key = (terms.get("asset_code", "XLM"),
                     terms.get("asset_issuer"))
        # Book the spend before paying (atomic under the budget lock):
        # concurrent fetches cannot overspend, and a payment that lands
        # but whose redeem fails still counts — the money is gone.
        self._reserve(asset_key, amount)
        try:
            tx_hash = pay(self.secret, terms["destination"],
                          canonical_amount(amount), terms["memo"],
                          asset_key[0], asset_key[1])
        except Exception:
            self._release_reservation(asset_key, amount)
            raise
        persist_error = None
        try:
            self._save_spent()
        except Exception as e:
            # Already paid: still redeem (in-memory spent counts), but
            # surface that the budget record did not persist.
            persist_error = f"{type(e).__name__}: {e}"[:200]
        proof = make_redeem_proof(self.secret, terms["challenge_id"],
                                  tx_hash, terms["destination"])
        req = urllib.request.Request(url, headers={
            "X-OrbitPay-Challenge": terms["challenge_id"],
            "X-OrbitPay-Tx": tx_hash,
            "X-OrbitPay-Proof": proof,
            "PAYMENT-SIGNATURE": x402_payment_signature(
                terms["challenge_id"], tx_hash, proof)})
        with urllib.request.urlopen(req, timeout=30) as r:
            result = json.load(r)
        result["paid"] = str(amount)
        result["paid_xlm"] = float(amount) if terms.get("asset_code", "XLM") == "XLM" else None
        result["asset_code"] = terms.get("asset_code", "XLM")
        result["spent_by_asset"] = self.spent_snapshot()
        result["tx_hash"] = tx_hash
        if persist_error:
            result["spend_persist_error"] = persist_error
        return result


def serve(gw: Gateway, port: int = 0, host: str = "127.0.0.1"):
    httpd = ThreadingHTTPServer((host, port), make_handler(gw))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]
