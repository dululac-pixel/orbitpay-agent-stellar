"""Unit tests (no network): every audit fix has a test that would have
failed on the pre-audit code."""
import io, json, threading, time, urllib.error, urllib.request
import pytest
import orbitpay
from orbitpay import Gateway, Agent, parse_amount, verify_payment

SELLER = "GDZWDVNNYHV6DMSBIFYRKLPIJOCTDDZW4YQISMCYSGZH2VC56IAOPOKG"
ISSUER = "GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5"
JUNK_ISSUER = "GAHRJDXWXPUO5WBAV7NM7T7FBK6BYT2AQQBFE24IKR5MSOQKIRWZ7O3B"
TX = "a" * 64  # well-formed tx hash for redeem-path tests


def fake_horizon(monkeypatch, tx, ops):
    ops = [{"from": JUNK_ISSUER, **o} for o in ops]
    class Call:
        def __init__(self, v): self.v = v
        def call(self): return self.v
    class TxQ:
        def transaction(self, h): return Call(tx)
    class OpsQ:
        def for_transaction(self, h): return self
        def limit(self, n): return self
        def call(self): return {"_embedded": {"records": ops}}
    class FakeServer:
        def __init__(self, *a, **k): pass
        def transactions(self): return TxQ()
        def operations(self): return OpsQ()
    monkeypatch.setattr(orbitpay, "Server", FakeServer)


def good_tx(memo="a" * 16):
    return {"successful": True, "memo_type": "text", "memo": memo,
            "created_at": "2026-12-13T00:00:00Z"}


# --- challenge shape / expiry / store cap (audit #2) ---
def test_challenge_shape_and_expiry():
    c = Gateway(SELLER, "0.01").challenge()
    assert c["amount"] == "0.01" and c["amount_xlm"] == "0.01"
    assert c["memo"] == c["challenge_id"] and len(c["memo"]) <= 28
    assert c["asset_code"] == "XLM" and c["network"] == "stellar-testnet"
    assert c["expires_at"] > time.time()


def test_expired_challenge_cannot_redeem(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    gw.challenges[cid]["expires_at"] = time.time() - 1  # already expired
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: SELLER)
    assert gw.redeem(cid, TX) is False
    assert cid not in gw.challenges


def test_challenge_store_is_capped_without_evicting_unexpired():
    # Full store refuses new challenges instead of evicting the oldest
    # unexpired (possibly already paid) one.
    gw = Gateway(SELLER, "0.01", max_challenges=10)
    first = gw.challenge()["challenge_id"]
    for _ in range(9):
        gw.challenge()
    with pytest.raises(orbitpay.ChallengeStoreFull):
        gw.challenge()
    assert len(gw.challenges) == 10 and first in gw.challenges


def test_redeem_unknown_and_replay():
    gw = Gateway(SELLER)
    assert gw.redeem("nope", TX) is False
    cid = gw.challenge()["challenge_id"]
    gw.redeemed.add(cid)
    assert gw.redeem(cid, TX) is False


def test_redeem_is_atomic_under_concurrency(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    def slow_verify(*a, **k):
        time.sleep(0.05); return SELLER
    monkeypatch.setattr(orbitpay, "verify_payment_payer", slow_verify)
    results = []
    threads = [threading.Thread(target=lambda: results.append(gw.redeem(cid, TX)))
               for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results.count(True) == 1  # exactly one winner


# --- asset verification (audit #1: junk asset must not open the API) ---
def test_junk_asset_rejected_for_xlm_price(monkeypatch):
    ops = [{"type": "payment", "to": SELLER, "amount": "0.01",
            "asset_type": "credit_alphanum4", "asset_code": "JUNK",
            "asset_issuer": JUNK_ISSUER}]
    fake_horizon(monkeypatch, good_tx(), ops)
    assert verify_payment("h", SELLER, "0.01", "a" * 16) is False


def test_native_payment_accepted(monkeypatch):
    ops = [{"type": "payment", "to": SELLER, "amount": "0.01",
            "asset_type": "native"}]
    fake_horizon(monkeypatch, good_tx(), ops)
    assert verify_payment("h", SELLER, "0.01", "a" * 16) is True


def test_usdc_wrong_issuer_rejected_right_issuer_accepted(monkeypatch):
    base = {"type": "payment", "to": SELLER, "amount": "0.01",
            "asset_type": "credit_alphanum4", "asset_code": "USDC"}
    fake_horizon(monkeypatch, good_tx(), [{**base, "asset_issuer": JUNK_ISSUER}])
    assert verify_payment("h", SELLER, "0.01", "a" * 16, "USDC", ISSUER) is False
    fake_horizon(monkeypatch, good_tx(), [{**base, "asset_issuer": ISSUER}])
    assert verify_payment("h", SELLER, "0.01", "a" * 16, "USDC", ISSUER) is True


def test_memo_type_and_amount_and_destination_checked(monkeypatch):
    ops = [{"type": "payment", "to": SELLER, "amount": "0.001",
            "asset_type": "native"}]
    fake_horizon(monkeypatch, {**good_tx(), "memo_type": "hash"}, ops)
    assert verify_payment("h", SELLER, "0.01", "a" * 16) is False
    fake_horizon(monkeypatch, good_tx(), ops)  # underpaid
    assert verify_payment("h", SELLER, "0.01", "a" * 16) is False
    fake_horizon(monkeypatch, good_tx(),
                 [{**ops[0], "amount": "0.01", "to": JUNK_ISSUER}])
    assert verify_payment("h", SELLER, "0.01", "a" * 16) is False


# --- agent term validation (audit #3) ---
def terms(**over):
    t = {"challenge_id": "x" * 16, "destination": SELLER, "amount": "0.01",
         "amount_xlm": "0.01", "asset_code": "XLM", "memo": "x" * 16,
         "network": "stellar-testnet", "expires_at": int(time.time()) + 300}
    t.update(over); return t


@pytest.mark.parametrize("bad", ["NaN", "inf", "-5", "0", "abc", None])
def test_parse_amount_rejects_bad(bad):
    with pytest.raises(ValueError):
        parse_amount(bad)


@pytest.mark.parametrize("over", [
    {"amount": "NaN"}, {"amount": "-5"}, {"amount": "0"},
    {"destination": "GSELLER"}, {"destination": None},
    {"network": "stellar-mainnet"}, {"memo": "different"},
    {"asset_code": "USDC", "asset_issuer": ISSUER},       # not allowed by default
    {"expires_at": int(time.time()) - 10},
    {"amount": "5"},                                       # above per-call cap
])
def test_agent_refuses_bad_terms(over):
    with pytest.raises(PermissionError):
        Agent("SFAKE", max_per_call="0.05").validate_terms(terms(**over))


def test_agent_allowlist_and_usdc_opt_in():
    agent = Agent("SFAKE", max_per_call="0.05",
                  allowed_destinations={SELLER},
                  allowed_assets={("XLM", None), ("USDC", ISSUER)})
    assert str(agent.validate_terms(terms())) == "0.01"
    assert str(agent.validate_terms(
        terms(asset_code="USDC", asset_issuer=ISSUER))) == "0.01"
    with pytest.raises(PermissionError):
        agent.validate_terms(terms(destination=JUNK_ISSUER))


def test_budget_refuses_above_cap_via_fetch(monkeypatch):
    err = urllib.error.HTTPError("u", 402, "pay", {},
                                 io.BytesIO(json.dumps(terms(amount="5")).encode()))
    monkeypatch.setattr(orbitpay.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(PermissionError):
        Agent("SFAKE", max_per_call="0.05").fetch("http://x/api/alpha")


def test_gateway_rejects_bad_config():
    with pytest.raises(ValueError):
        Gateway("GSELLER")
    with pytest.raises(ValueError):
        Gateway(SELLER, "NaN")
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.01", asset_code="USDC")  # issuer required


def test_spend_persists_with_date(tmp_path):
    f = tmp_path / "spend.json"
    a = Agent("SFAKE", spend_file=str(f)); a.spent = parse_amount("0.03")
    a._save_spent()
    assert Agent("SFAKE", spend_file=str(f)).spent == parse_amount("0.03")

# --- ReceiptVault wiring (gateway redeem anchored on-chain) ---
from orbitpay import ReceiptVault, VAULT_CONTRACT_ID, verify_payment_payer


class FakeVault:
    contract_id = VAULT_CONTRACT_ID

    def __init__(self, result=True, raises=False):
        self.result, self.raises, self.calls = result, raises, []

    def redeem(self, cid, payer):
        self.calls.append((cid, payer))
        if self.raises:
            raise RuntimeError("rpc down")
        return {"redeemed": self.result, "vault_tx": "v" * 64,
                "contract_id": self.contract_id}


def test_payer_extracted_from_payment_op(monkeypatch):
    ops = [{"type": "payment", "to": SELLER, "amount": "0.01",
            "asset_type": "native", "from": ISSUER}]
    fake_horizon(monkeypatch, good_tx(), ops)
    assert verify_payment_payer("h", SELLER, "0.01", "a" * 16) == ISSUER


def test_gateway_anchors_redeem_in_vault(monkeypatch):
    vault = FakeVault(result=True)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is True
    assert vault.calls == [(cid, ISSUER)]          # cid + real payer
    receipt = gw.receipt_for(cid)
    assert receipt["vault_tx"] == "v" * 64
    assert receipt["vault_contract"] == VAULT_CONTRACT_ID
    assert receipt["payer"] == ISSUER
    assert gw.stats()["vault_contract"] == VAULT_CONTRACT_ID
    assert gw.redeem(cid, TX) is False          # local replay still dead


def test_vault_replay_false_rejects_and_kills_challenge(monkeypatch):
    # Challenge already redeemed on-chain (e.g. by another replica):
    # paid Horizon tx must NOT open the API a second time.
    vault = FakeVault(result=False)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is False
    assert cid not in gw.challenges and cid in gw.redeemed
    assert gw.receipts == []


def test_vault_error_fails_closed_but_keeps_challenge(monkeypatch):
    vault = FakeVault(raises=True)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is False          # no data on vault error
    assert cid in gw.challenges                    # retry stays possible
    assert "rpc down" in gw.last_vault_error
    vault.raises = False
    assert gw.redeem(cid, TX) is True           # retry succeeds


def test_vault_client_requires_exactly_one_signer():
    with pytest.raises(ValueError):
        ReceiptVault()
    with pytest.raises(ValueError):
        ReceiptVault(secret="SFAKE", cli_identity="x")
    with pytest.raises(ValueError):
        ReceiptVault(contract_id="CINVALID", cli_identity="x")


def test_vault_cli_redeem_args_and_parsing(monkeypatch):
    seen = {}

    class Out:
        returncode = 0
        stdout = "true\n"
        stderr = "signing " + "a" * 64 + "\nsubmitting\n"

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return Out()

    monkeypatch.setattr(orbitpay.subprocess, "run", fake_run)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    vault = ReceiptVault(cli_identity="orbitpay-vault-admin",
                         stellar_cli="stellar")
    result = vault.redeem("a" * 16, SELLER)
    assert result == {"redeemed": True, "vault_tx": "a" * 64,
                      "contract_id": VAULT_CONTRACT_ID}
    cmd = seen["cmd"]
    assert cmd[:3] == ["stellar", "contract", "invoke"]
    assert "--source" in cmd and "orbitpay-vault-admin" in cmd
    assert cmd[cmd.index("--challenge_id") + 1] == "a" * 16
    assert cmd[cmd.index("--payer") + 1] == SELLER
    assert not any(len(a) == 56 and a.startswith("S") for a in cmd)  # no secret


def test_vault_redeem_validates_inputs():
    vault = ReceiptVault(cli_identity="x")
    with pytest.raises(ValueError):
        vault.redeem("bad;rm -rf", SELLER)
    with pytest.raises(ValueError):
        vault.redeem("a" * 16, "GINVALID")


def test_vault_sdk_redeem_flow(monkeypatch):
    from stellar_sdk import Account, Keypair
    kp = Keypair.random()  # throwaway test key, never funded/used live

    class Status:
        def __init__(self, v): self.value = v

    class FakeRpc:
        def __init__(self, url): pass
        def load_account(self, pub): return Account(pub, 1)
        def prepare_transaction(self, tx):
            self.prepared = tx
            return tx
        def send_transaction(self, tx):
            assert tx.signatures, "tx must be signed before send"
            return type("S", (), {"status": Status("PENDING"),
                                  "hash": "c" * 64})()
        def get_transaction(self, h):
            return type("G", (), {"status": Status("SUCCESS"),
                                  "result_meta_xdr": "meta"})()

    monkeypatch.setattr(orbitpay, "SorobanServer", FakeRpc)
    monkeypatch.setattr(orbitpay, "_tx_return_value", lambda meta: True)
    vault = ReceiptVault(secret=kp.secret)
    assert vault.admin_public_key == kp.public_key
    result = vault.redeem("b" * 16, SELLER)
    assert result == {"redeemed": True, "vault_tx": "c" * 64,
                      "contract_id": VAULT_CONTRACT_ID}


# --- regression: redeem I/O must not hold the gateway lock ---
def test_redeem_io_does_not_block_gateway(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    entered, release = threading.Event(), threading.Event()

    def blocking_verify(*a, **k):
        entered.set()
        assert release.wait(5)
        return SELLER

    monkeypatch.setattr(orbitpay, "verify_payment_payer", blocking_verify)
    result = []
    t = threading.Thread(target=lambda: result.append(gw.redeem(cid, TX)))
    t.start()
    assert entered.wait(5)
    # While Horizon verification is in flight, issuance + stats proceed,
    # and a duplicate redeem of the claimed challenge fails fast.
    started = time.time()
    other = gw.challenge()["challenge_id"]
    assert other != cid and gw.stats()["challenges_redeeming"] == 1
    assert gw.redeem(cid, TX) is False
    assert time.time() - started < 2
    release.set(); t.join(5)
    assert result == [True]
    assert gw.redeem(cid, TX) is False          # replay after finalize


def test_redeem_verify_exception_releases_claim(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert gw.redeem(cid, TX) is False          # fail closed, no raise
    assert gw.challenges[cid]["state"] == "open"  # retryable
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: SELLER)
    assert gw.redeem(cid, TX) is True


# --- regression: eviction / rate limit never evicts a paid challenge ---
def test_full_store_keeps_oldest_paid_challenge_redeemable(monkeypatch):
    gw = Gateway(SELLER, "0.01", max_challenges=3, require_payer_proof=False)
    paid = gw.challenge()["challenge_id"]
    gw.challenge(); gw.challenge()
    for _ in range(20):                          # flood of new requests
        with pytest.raises(orbitpay.ChallengeStoreFull):
            gw.challenge()
    assert paid in gw.challenges                 # never evicted
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: SELLER)
    assert gw.redeem(paid, TX) is True


def test_per_client_quota_does_not_starve_others():
    gw = Gateway(SELLER, "0.01", max_challenges=100,
                 per_client_max_challenges=2)
    gw.challenge(client_key="1.2.3.4"); gw.challenge(client_key="1.2.3.4")
    with pytest.raises(orbitpay.ChallengeStoreFull):
        gw.challenge(client_key="1.2.3.4")
    assert gw.challenge(client_key="5.6.7.8")["challenge_id"]


def test_expired_challenges_free_store_space():
    gw = Gateway(SELLER, "0.01", max_challenges=2)
    a = gw.challenge()["challenge_id"]; gw.challenge()
    gw.challenges[a]["expires_at"] = time.time() - 1
    assert gw.challenge()["challenge_id"]        # expired slot reused
    assert a not in gw.challenges and len(gw.challenges) == 2


@pytest.mark.parametrize("kw", [{"max_challenges": 0},
                                {"max_challenges": -1},
                                {"max_challenges": True},
                                {"max_challenges": 1.5},
                                {"ttl": 0}, {"ttl": -1},
                                {"ttl": float("nan")},
                                {"per_client_max_challenges": 0}])
def test_gateway_rejects_bad_limits(kw):
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.01", **kw)


# --- regression: bearer binding via payer proof ---
def test_redeem_requires_payer_proof_by_default(monkeypatch):
    from stellar_sdk import Keypair
    payer, attacker = Keypair.random(), Keypair.random()
    gw = Gateway(SELLER, "0.01")                 # proof required (default)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: payer.public_key)
    # Public cid + tx hash alone (bearer) must not open the API...
    assert gw.redeem(cid, TX) is False
    # ...nor a proof from a different key, nor for a different tx...
    assert gw.redeem(cid, TX, orbitpay.make_redeem_proof(
        attacker.secret, cid, TX, SELLER)) is False
    assert gw.redeem(cid, TX, orbitpay.make_redeem_proof(
        payer.secret, cid, "b" * 64, SELLER)) is False
    assert gw.challenges[cid]["state"] == "open"  # not burned by attacks
    # ...only the payer's proof for this cid+tx+destination does.
    assert gw.redeem(cid, TX, orbitpay.make_redeem_proof(
        payer.secret, cid, TX, SELLER)) is True
    assert gw.receipt_for(cid)["payer"] == payer.public_key


def test_agent_fetch_sends_payer_proof(monkeypatch):
    from stellar_sdk import Keypair
    buyer = Keypair.random()
    seen = {}
    err = urllib.error.HTTPError("u", 402, "pay", {},
                                 io.BytesIO(json.dumps(terms()).encode()))
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise err
        seen.update(req.headers)
        return io.BytesIO(json.dumps({"data": "ok"}).encode())

    monkeypatch.setattr(orbitpay.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(orbitpay, "pay", lambda *a, **k: TX)
    Agent(buyer.secret).fetch("http://x/api/alpha")
    headers = {k.lower(): v for k, v in seen.items()}
    assert orbitpay.verify_redeem_proof(
        buyer.public_key, "x" * 16, TX, SELLER,
        headers["x-orbitpay-proof"]) is True


# --- regression: vault false + payer_of recovery ---
class PayerOfVault(FakeVault):
    def __init__(self, recorded, payer_of_raises=False):
        super().__init__(result=False)
        self.recorded, self.payer_of_raises = recorded, payer_of_raises

    def payer_of(self, cid):
        if self.payer_of_raises:
            raise RuntimeError("rpc down")
        return self.recorded


def test_vault_false_same_payer_recovers(monkeypatch):
    # Anchored earlier by this payer, response lost: retry must succeed.
    vault = PayerOfVault(recorded=ISSUER)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is True
    assert gw.receipt_for(cid)["vault_recovered"] is True


@pytest.mark.parametrize("recorded", [SELLER, None])
def test_vault_false_other_or_no_payer_is_replay(monkeypatch, recorded):
    vault = PayerOfVault(recorded=recorded)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is False
    assert cid not in gw.challenges and gw.receipts == []


def test_vault_payer_of_error_fails_closed_and_retries(monkeypatch):
    vault = PayerOfVault(recorded=ISSUER, payer_of_raises=True)
    gw = Gateway(SELLER, "0.01", vault=vault, require_payer_proof=False)
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer", lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX) is False
    assert cid in gw.challenges and "rpc down" in gw.last_vault_error
    vault.payer_of_raises = False
    assert gw.redeem(cid, TX) is True


def test_receipt_vault_payer_of_client(monkeypatch):
    vault = ReceiptVault(cli_identity="x")
    monkeypatch.setattr(vault, "_simulate", lambda fn, params: SELLER)
    assert vault.payer_of("a" * 16) == SELLER
    monkeypatch.setattr(vault, "_simulate", lambda fn, params: None)
    assert vault.payer_of("a" * 16) is None
    monkeypatch.setattr(vault, "_simulate", lambda fn, params: "junk")
    with pytest.raises(RuntimeError):
        vault.payer_of("a" * 16)


# --- regression: spend file validation (fail closed, never reset) ---
@pytest.mark.parametrize("content", [
    "not json", "[]", "{}", '{"date": "2026-13-40", "spent": "0.01"}',
    '{"spent": "0.01"}', '{"date": "%s"}',
    '{"date": "%s", "spent": "NaN"}', '{"date": "%s", "spent": "inf"}',
    '{"date": "%s", "spent": "-5"}', '{"date": "%s", "spent": "0.00000001"}',
    '{"date": "%s", "spent": true}', '{"date": "%s", "spent": "1e30"}',
])
def test_corrupt_spend_file_fails_closed(tmp_path, content):
    from datetime import date
    f = tmp_path / "spend.json"
    f.write_text(content % date.today().isoformat()
                 if "%s" in content else content)
    with pytest.raises(ValueError):
        Agent("SFAKE", spend_file=str(f))


def test_spend_file_future_date_and_missing_dir_fail_closed(tmp_path):
    from datetime import date, timedelta
    f = tmp_path / "spend.json"
    f.write_text(json.dumps(
        {"date": (date.today() + timedelta(days=1)).isoformat(),
         "spent": "0"}))
    with pytest.raises(ValueError):
        Agent("SFAKE", spend_file=str(f))
    with pytest.raises(ValueError):
        Agent("SFAKE", spend_file=str(tmp_path / "nope" / "spend.json"))


def test_spend_file_old_date_resets_and_save_is_atomic(tmp_path):
    from datetime import date, timedelta
    f = tmp_path / "spend.json"
    f.write_text(json.dumps(
        {"date": (date.today() - timedelta(days=1)).isoformat(),
         "spent": "0.99"}))
    agent = Agent("SFAKE", spend_file=str(f))
    assert agent.spent == 0                      # new day, valid file
    agent.spent = parse_amount("0.02"); agent._save_spent()
    assert Agent("SFAKE", spend_file=str(f)).spent == parse_amount("0.02")
    assert list(tmp_path.glob("*.tmp-*")) == []  # no torn temp left


# --- regression: expires_at NaN / inf / malformed ---
@pytest.mark.parametrize("expires", [float("nan"), float("inf"),
                                     float("-inf"), "tomorrow", None,
                                     True, int(time.time()) + 10_000])
def test_agent_refuses_bad_expires_at(expires):
    with pytest.raises(PermissionError):
        Agent("SFAKE").validate_terms(terms(expires_at=expires))


def test_agent_refuses_missing_expires_at():
    t = terms(); del t["expires_at"]
    with pytest.raises(PermissionError):
        Agent("SFAKE").validate_terms(t)


# --- regression: stroop-precision amounts ---
@pytest.mark.parametrize("bad", ["0.00000001", "0.00000009", "1e-2",
                                 "1_0", "+1", " 1", ".01", "01.0",
                                 "922337203685.4775808", "1000000000000"])
def test_parse_amount_rejects_sub_stroop_and_noncanonical(bad):
    with pytest.raises(ValueError):
        parse_amount(bad)


def test_parse_amount_accepts_stroop_bounds():
    assert str(parse_amount("0.0000001")) == "1E-7"
    assert parse_amount("922337203685.4775807") == orbitpay.MAX_AMOUNT
    assert orbitpay.canonical_amount("0.0100000") == "0.01"
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.00000001")            # sub-stroop price
    with pytest.raises(PermissionError):
        Agent("SFAKE").validate_terms(terms(amount="0.00000001"))


# --- regression: Horizon errors / malformed responses fail closed ---
def test_horizon_ops_error_fails_closed(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): pass
        def transactions(self):
            class Q:
                def transaction(self, h):
                    class C:
                        def call(self): return good_tx()
                    return C()
            return Q()
        def operations(self):
            raise RuntimeError("horizon 500")
    monkeypatch.setattr(orbitpay, "Server", Boom)
    assert verify_payment(TX, SELLER, "0.01", "a" * 16) is False


@pytest.mark.parametrize("tx,ops", [
    ({**good_tx(), "created_at": "not-a-date"},
     [{"type": "payment", "to": SELLER, "amount": "0.01",
       "asset_type": "native"}]),
    ({**good_tx(), "hash": "b" * 64},
     [{"type": "payment", "to": SELLER, "amount": "0.01",
       "asset_type": "native"}]),
    (good_tx(), [{"type": "payment", "to": SELLER, "amount": "NaN",
                  "asset_type": "native"}]),
    (good_tx(), [{"type": "payment", "to": SELLER, "amount": "0.01",
                  "asset_type": "native", "from": "GINVALID"}]),
    ("not-a-dict", []),
])
def test_horizon_malformed_fails_closed(monkeypatch, tx, ops):
    fake_horizon(monkeypatch, tx, ops)
    from datetime import datetime, timezone
    # Window centred on good_tx()'s created_at so the malformed field,
    # not the freshness window, is what rejects.
    issued = datetime(2026, 12, 13, tzinfo=timezone.utc).timestamp()
    assert verify_payment(TX, SELLER, "0.01", "a" * 16,
                          issued_at=issued - 60,
                          expires_at=issued + 300) is False


# --- regression: query-string routing + HTTP failure shapes ---
def _get(port, path, headers=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body or b"{}")
        except Exception:
            return e.code, {"raw": body.decode(errors="replace")}


def test_query_string_routes():
    gw = Gateway(SELLER, "0.01")
    httpd, port = orbitpay.serve(gw)
    try:
        code, body = _get(port, "/api/alpha?utm_source=agent&x=1")
        assert code == 402 and body["challenge_id"]
        assert _get(port, "/api/stats?verbose=1")[0] == 200
        req = urllib.request.Request(f"http://127.0.0.1:{port}/?ref=x")
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200 and b"OrbitPay" in r.read()
        assert _get(port, "/nope?x=1")[0] == 404
    finally:
        httpd.shutdown()


def test_http_full_store_503_and_failed_redeem_issues_no_challenge():
    gw = Gateway(SELLER, "0.01", max_challenges=1)
    httpd, port = orbitpay.serve(gw)
    try:
        code, body = _get(port, "/api/alpha")
        assert code == 402
        cid = body["challenge_id"]
        assert _get(port, "/api/alpha")[0] == 503   # full: no eviction
        assert cid in gw.challenges
        issued = gw.issued_count
        code, body = _get(port, "/api/alpha", {
            "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": TX})
        assert code == 402 and "challenge_id" not in body
        assert gw.issued_count == issued            # no double-pay bait
        assert cid in gw.challenges                 # still retryable
    finally:
        httpd.shutdown()


# --- x402 v2 header surface / discovery / hosted endpoints ---
def _get_full(port, path, headers=None, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_x402_payment_required_shape_and_roundtrip():
    terms = Gateway(SELLER, "0.01").challenge()
    obj = orbitpay.x402_payment_required(terms)
    assert obj["x402Version"] == 2
    a = obj["accepts"][0]
    assert a["network"] == "stellar:testnet" and a["amount"] == "100000"
    assert a["asset"] == "native" and a["payTo"] == SELLER
    back = orbitpay.x402_terms_from_header(orbitpay._b64_json(obj))
    assert back["challenge_id"] == terms["challenge_id"]
    assert back["amount"] == "0.01" and back["destination"] == SELLER


def test_x402_header_tampering_refused():
    terms = Gateway(SELLER, "0.01").challenge()
    obj = orbitpay.x402_payment_required(terms)
    obj["accepts"][0]["amount"] = "1"          # atomic != decimal
    with pytest.raises(PermissionError):
        orbitpay.x402_terms_from_header(orbitpay._b64_json(obj))
    obj = orbitpay.x402_payment_required(terms)
    obj["accepts"][0]["network"] = "stellar:pubnet"
    with pytest.raises(PermissionError):
        orbitpay.x402_terms_from_header(orbitpay._b64_json(obj))
    with pytest.raises(ValueError):
        orbitpay._unb64_json("!!!not-base64!!!")
    with pytest.raises(ValueError):
        orbitpay._unb64_json("A" * 9000)       # oversized


def test_http_402_carries_payment_required_header():
    httpd, port = orbitpay.serve(Gateway(SELLER, "0.01"))
    try:
        code, headers, body = _get_full(port, "/api/alpha")
        assert code == 402
        terms = orbitpay.x402_terms_from_header(headers["PAYMENT-REQUIRED"])
        assert terms["challenge_id"] == json.loads(body)["challenge_id"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"
    finally:
        httpd.shutdown()


def test_http_payment_signature_redeem_and_response_header(monkeypatch):
    from stellar_sdk import Keypair
    payer = Keypair.random()
    gw = Gateway(SELLER, "0.01")
    cid = gw.challenge()["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: payer.public_key)
    proof = orbitpay.make_redeem_proof(payer.secret, cid, TX, SELLER)
    httpd, port = orbitpay.serve(gw)
    try:
        code, headers, body = _get_full(port, "/api/alpha", {
            "PAYMENT-SIGNATURE": orbitpay.x402_payment_signature(cid, TX, proof)})
        assert code == 200 and json.loads(body)["receipt"]["payer"] == payer.public_key
        resp = orbitpay._unb64_json(headers["PAYMENT-RESPONSE"])
        assert resp["success"] is True and resp["transaction"] == TX
        # replay via x402 header: dead
        code, _, _ = _get_full(port, "/api/alpha", {
            "PAYMENT-SIGNATURE": orbitpay.x402_payment_signature(cid, TX, proof)})
        assert code == 402
    finally:
        httpd.shutdown()


def test_http_malformed_or_disagreeing_payment_headers_no_burn():
    gw = Gateway(SELLER, "0.01")
    cid = gw.challenge()["challenge_id"]
    httpd, port = orbitpay.serve(gw)
    try:
        assert _get_full(port, "/api/alpha",
                         {"PAYMENT-SIGNATURE": "garbage"})[0] == 402
        sig = orbitpay.x402_payment_signature(cid, TX, "x")
        assert _get_full(port, "/api/alpha", {
            "PAYMENT-SIGNATURE": sig,
            "X-OrbitPay-Challenge": "different"})[0] == 402
        assert cid in gw.challenges and gw.challenges[cid]["state"] == "open"
    finally:
        httpd.shutdown()


def test_health_discovery_and_method_not_allowed():
    gw = Gateway(SELLER, "0.01", asset_code="USDC", issuer=ISSUER)
    httpd, port = orbitpay.serve(gw)
    try:
        code, _, body = _get_full(port, "/healthz")
        assert code == 200 and json.loads(body)["status"] == "ok"
        assert gw.issued_count == 0            # health issues no challenge
        code, _, body = _get_full(port, "/.well-known/orbitpay.json")
        d = json.loads(body)
        assert code == 200 and d["caip2_network"] == "stellar:testnet"
        assert d["x402"]["facilitator_exact_compatible"] is False
        assert d["endpoints"]["paid_resource"] == "GET /api/alpha"
        code, headers, _ = _get_full(port, "/api/alpha", method="POST")
        assert code == 405 and headers["Allow"] == "GET"
        assert gw.issued_count == 0
    finally:
        httpd.shutdown()


def test_fund_lost_response_verified_on_horizon(monkeypatch):
    def boom(*a, **k):
        raise ConnectionResetError("response lost")
    monkeypatch.setattr(orbitpay.urllib.request, "urlopen", boom)
    class FakeServer:
        def __init__(self, *a, **k): pass
        def load_account(self, pk): return object()
    monkeypatch.setattr(orbitpay, "Server", FakeServer)
    out = orbitpay.fund(SELLER)
    assert out["funded"] is True
    class DeadServer:
        def __init__(self, *a, **k): pass
        def load_account(self, pk): raise RuntimeError("not found")
    monkeypatch.setattr(orbitpay, "Server", DeadServer)
    with pytest.raises(ConnectionResetError):
        orbitpay.fund(SELLER)


# --- second paid resource + challenge binding (resource/price/client) ---
def test_second_resource_own_price_and_terms():
    gw = Gateway(SELLER, "0.01",
                 extra_resources={"network": {"price": "0.02"}})
    a = gw.challenge(resource="alpha")
    n = gw.challenge(resource="network")
    assert a["amount"] == "0.01" and a["resource"] == "alpha"
    assert n["amount"] == "0.02" and n["resource"] == "network"
    assert gw.discovery()["paid_resources"][1]["path"] == "/api/network"
    with pytest.raises(ValueError):
        gw.challenge(resource="nope")
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.01", extra_resources={"alpha": {"price": "1"}})
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.01", extra_resources={"Bad Name": {"price": "1"}})
    with pytest.raises(ValueError):
        Gateway(SELLER, "0.01",
                extra_resources={"network": {"price": "NaN"}})


def test_challenge_bound_to_resource_no_cross_redeem(monkeypatch):
    # A payment for the cheap alpha challenge must not open network,
    # and the failed cross-redeem must not burn the challenge.
    gw = Gateway(SELLER, "0.01", require_payer_proof=False,
                 extra_resources={"network": {"price": "0.02"}})
    cid = gw.challenge(resource="alpha")["challenge_id"]
    seen = {}
    def fake_verify(tx, dest, amount, memo, code, issuer, iat, eat):
        seen["amount"] = amount
        return ISSUER
    monkeypatch.setattr(orbitpay, "verify_payment_payer", fake_verify)
    assert gw.redeem(cid, TX, resource="network") is False
    assert cid in gw.challenges
    assert gw.redeem(cid, TX, resource="alpha") is True
    assert seen["amount"] == "0.01"          # snapshot price verified
    assert gw.receipt_for(cid)["resource"] == "alpha"
    assert gw.stats()["redeemed"] == 1


def test_network_challenge_verifies_at_network_price(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False,
                 extra_resources={"network": {"price": "0.02"}})
    cid = gw.challenge(resource="network")["challenge_id"]
    seen = {}
    monkeypatch.setattr(
        orbitpay, "verify_payment_payer",
        lambda tx, d, amount, m, c, i, a, e: seen.update(amount=amount)
        or ISSUER)
    assert gw.redeem(cid, TX, resource="network") is True
    assert seen["amount"] == "0.02"


def test_http_network_endpoint_402_and_paid_data(monkeypatch):
    from stellar_sdk import Keypair
    payer = Keypair.random()
    gw = Gateway(SELLER, "0.01",
                 extra_resources={"network": {"price": "0.02"}})
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: payer.public_key)
    monkeypatch.setattr(orbitpay, "network_snapshot", lambda: {
        "network": "stellar-testnet", "latest_ledger": 12345,
        "closed_at": "2026-12-13T00:00:00Z"})
    httpd, port = orbitpay.serve(gw)
    try:
        code, _, body = _get_full(port, "/api/network")
        terms = json.loads(body)
        assert code == 402 and terms["amount"] == "0.02"
        assert terms["resource"] == "network"
        cid = terms["challenge_id"]
        proof = orbitpay.make_redeem_proof(payer.secret, cid, TX, SELLER)
        code, _, body = _get_full(port, "/api/network", {
            "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": TX,
            "X-OrbitPay-Proof": proof})
        out = json.loads(body)
        assert code == 200 and out["data"]["latest_ledger"] == 12345
        assert out["receipt"]["amount"] == "0.02"
        assert _get_full(port, "/api/unknown")[0] == 404
    finally:
        httpd.shutdown()


def test_http_network_data_outage_502_does_not_burn(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False,
                 extra_resources={"network": {"price": "0.02"}})
    cid = gw.challenge(resource="network")["challenge_id"]
    def boom():
        raise RuntimeError("horizon down")
    monkeypatch.setattr(orbitpay, "network_snapshot", boom)
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: ISSUER)
    httpd, port = orbitpay.serve(gw)
    try:
        code, _, _ = _get_full(port, "/api/network", {
            "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": TX})
        assert code == 502 and cid in gw.challenges  # paid, not burned
        monkeypatch.setattr(orbitpay, "network_snapshot",
                            lambda: {"latest_ledger": 7})
        code, _, _ = _get_full(port, "/api/network", {
            "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": TX})
        assert code == 200
    finally:
        httpd.shutdown()


def test_bind_client_redeem_must_match_issuer(monkeypatch):
    gw = Gateway(SELLER, "0.01", require_payer_proof=False,
                 bind_client=True)
    cid = gw.challenge(client_key="1.2.3.4")["challenge_id"]
    monkeypatch.setattr(orbitpay, "verify_payment_payer",
                        lambda *a, **k: ISSUER)
    assert gw.redeem(cid, TX, client_key="9.9.9.9") is False
    assert cid in gw.challenges               # not burned
    assert gw.redeem(cid, TX, client_key="1.2.3.4") is True


# --- issuance rate limit ---
def test_challenge_rate_limit_sliding_window():
    gw = Gateway(SELLER, "0.01", challenge_rate_limit=3,
                 challenge_rate_window=60)
    for _ in range(3):
        gw.challenge(client_key="1.1.1.1")
    with pytest.raises(orbitpay.RateLimited) as exc:
        gw.challenge(client_key="1.1.1.1")
    assert 1 <= exc.value.retry_after <= 60
    gw.challenge(client_key="2.2.2.2")        # other client unaffected
    gw.challenge()                            # no client key: unmetered
    # Window slides: backdate the bucket, issuance works again.
    gw._rate["1.1.1.1"] = orbitpay.collections.deque(
        [time.time() - 61] * 3)
    gw.challenge(client_key="1.1.1.1")


def test_http_rate_limit_429_with_retry_after():
    gw = Gateway(SELLER, "0.01", challenge_rate_limit=2,
                 challenge_rate_window=60)
    httpd, port = orbitpay.serve(gw)
    try:
        assert _get_full(port, "/api/alpha")[0] == 402
        assert _get_full(port, "/api/alpha")[0] == 402
        code, headers, body = _get_full(port, "/api/alpha")
        assert code == 429 and int(headers["Retry-After"]) >= 1
        assert json.loads(body)["retry_after_seconds"] >= 1
        assert gw.issued_count == 2           # refused != issued
    finally:
        httpd.shutdown()


def test_gateway_rejects_bad_rate_config():
    for kw in ({"challenge_rate_limit": 0},
               {"challenge_rate_limit": True},
               {"challenge_rate_window": 0},
               {"challenge_rate_window": float("inf")}):
        with pytest.raises(ValueError):
            Gateway(SELLER, "0.01", **kw)


# --- per-asset budgets (XLM bucket never eats USDC cap) ---
def _budgeted_agent(**kw):
    return Agent("SFAKE", asset_budgets={
        ("XLM", None): {"max_per_call": "0.05", "daily_cap": "0.05"},
        ("USDC", ISSUER): {"max_per_call": "0.02", "daily_cap": "0.03"}},
        **kw)


def test_per_asset_budgets_are_separate():
    agent = _budgeted_agent()
    # XLM daily cap fully used: USDC budget untouched.
    agent.spent = parse_amount("0.05")
    with pytest.raises(PermissionError):
        agent.validate_terms(terms())
    assert str(agent.validate_terms(
        terms(asset_code="USDC", asset_issuer=ISSUER))) == "0.01"
    # USDC per-call cap is its own (0.02), stricter than XLM's 0.05.
    with pytest.raises(PermissionError):
        agent.validate_terms(terms(asset_code="USDC",
                                   asset_issuer=ISSUER, amount="0.03"))
    # Asset with no budget entry is refused even if allowlisted.
    agent2 = Agent("SFAKE", allowed_assets={("XLM", None),
                                            ("USDC", ISSUER)},
                   asset_budgets={("XLM", None): ("0.05", "1.0")})
    with pytest.raises(PermissionError):
        agent2.validate_terms(terms(asset_code="USDC",
                                    asset_issuer=ISSUER))


def test_per_asset_spend_file_v2_and_v1_migration(tmp_path):
    f = tmp_path / "spend.json"
    agent = _budgeted_agent(spend_file=str(f))
    agent._reserve(("XLM", None), parse_amount("0.01"))
    agent._reserve(("USDC", ISSUER), parse_amount("0.02"))
    agent._save_spent()
    raw = json.loads(f.read_text())
    assert raw["spent_by_asset"]["XLM"] == "0.01"
    assert raw["spent_by_asset"][f"USDC:{ISSUER}"] == "0.02"
    again = _budgeted_agent(spend_file=str(f))
    assert again.spent == parse_amount("0.01")
    assert again.spent_by_asset[("USDC", ISSUER)] == parse_amount("0.02")
    # v1 file migrates into the XLM bucket only.
    from datetime import date
    f.write_text(json.dumps({"date": date.today().isoformat(),
                             "spent": "0.04"}))
    migrated = _budgeted_agent(spend_file=str(f))
    assert migrated.spent == parse_amount("0.04")
    assert ("USDC", ISSUER) not in migrated.spent_by_asset
    # Ambiguous/corrupt v2 fails closed.
    for bad in ({"date": date.today().isoformat(), "spent": "0.01",
                 "spent_by_asset": {"XLM": "0.01"}},
                {"date": date.today().isoformat(),
                 "spent_by_asset": {"USDC:NOTANISSUER": "0.01"}},
                {"date": date.today().isoformat(),
                 "spent_by_asset": {"XLM": "NaN"}},
                {"date": date.today().isoformat(),
                 "spent_by_asset": {}}):
        f.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            _budgeted_agent(spend_file=str(f))


def test_fetch_reservation_released_on_pay_failure(monkeypatch):
    from stellar_sdk import Keypair
    buyer = Keypair.random()
    err = urllib.error.HTTPError("u", 402, "pay", {},
                                 io.BytesIO(json.dumps(terms()).encode()))
    monkeypatch.setattr(orbitpay.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(err))
    def boom(*a, **k):
        raise RuntimeError("horizon submit failed")
    monkeypatch.setattr(orbitpay, "pay", boom)
    agent = Agent(buyer.secret)
    with pytest.raises(RuntimeError):
        agent.fetch("http://x/api/alpha")
    assert agent.spent == 0                   # reservation released


def test_concurrent_reserve_cannot_overspend():
    agent = Agent("SFAKE", max_per_call="0.05", daily_cap="0.05")
    results = []
    def grab():
        try:
            agent._reserve(("XLM", None), parse_amount("0.05"))
            results.append(True)
        except PermissionError:
            results.append(False)
    threads = [threading.Thread(target=grab) for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results.count(True) == 1
    assert agent.spent == parse_amount("0.05")


def test_agent_refuses_terms_for_wrong_resource(monkeypatch):
    err = urllib.error.HTTPError(
        "u", 402, "pay", {},
        io.BytesIO(json.dumps(terms(resource="network")).encode()))
    monkeypatch.setattr(orbitpay.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(PermissionError):
        Agent("SFAKE").fetch("http://x/api/alpha")


def test_head_and_options_are_405():
    httpd, port = orbitpay.serve(Gateway(SELLER, "0.01"))
    try:
        assert _get_full(port, "/api/alpha", method="OPTIONS")[0] == 405
        code, headers, body = _get_full(port, "/api/alpha", method="HEAD")
        assert code == 405 and body == b""
    finally:
        httpd.shutdown()
