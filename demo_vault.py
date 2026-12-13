"""Live testnet demo: gateway redeem anchored in Soroban ReceiptVault.

    .venv/bin/python demo_vault.py

Flow: throwaway seller+agent accounts (Friendbot) -> agent pays 0.01 XLM
for one API call -> gateway verifies on Horizon -> gateway records the
challenge on-chain via ReceiptVault.redeem(challenge_id, payer) -> API
opens with the vault tx in the receipt. Then: HTTP replay gets 402, and a
second on-chain redeem of the same challenge returns false.

Vault signer (admin-only on-chain), pick one:
- ORBITPAY_VAULT_IDENTITY=<stellar-cli alias>  (default
  "orbitpay-vault-admin", the admin of the deployed testnet vault; the
  secret stays inside the Stellar CLI identity store)
- ORBITPAY_VAULT_SECRET=<secret> + ORBITPAY_VAULT_CONTRACT=<C...>
  (your own deployed vault, signed in-process via the Python SDK;
  the secret is read from the environment and never printed)
Testnet only; no real funds.
"""
import json, os, shutil, urllib.request, urllib.error
from pathlib import Path
from stellar_sdk import Keypair
from orbitpay import (Agent, Gateway, ReceiptVault, VAULT_CONTRACT_ID,
                      fund, make_redeem_proof, serve)

cli = os.environ.get("ORBITPAY_STELLAR_CLI") or shutil.which("stellar") \
    or str(Path.home() / ".local/bin/stellar")
if os.environ.get("ORBITPAY_VAULT_SECRET"):
    vault = ReceiptVault(
        contract_id=os.environ.get("ORBITPAY_VAULT_CONTRACT",
                                   VAULT_CONTRACT_ID),
        secret=os.environ["ORBITPAY_VAULT_SECRET"])
    signer = "python-sdk (env secret)"
else:
    vault = ReceiptVault(
        cli_identity=os.environ.get("ORBITPAY_VAULT_IDENTITY",
                                    "orbitpay-vault-admin"),
        stellar_cli=cli)
    signer = f"stellar-cli identity {vault.cli_identity}"

print("vault contract:", vault.contract_id)
print("vault admin   :", vault.admin_public_key, f"({signer})")
count_before = vault.count()
print("vault count before:", count_before)

seller, buyer = Keypair.random(), Keypair.random()
print("seller:", seller.public_key)
print("agent :", buyer.public_key)
print("funding via Friendbot...")
fund(seller.public_key)
fund(buyer.public_key)

gw = Gateway(seller.public_key, price="0.01", asset_code="XLM", vault=vault)
httpd, port = serve(gw)
url = f"http://127.0.0.1:{port}/api/alpha"
print(f"dashboard: http://127.0.0.1:{port}/")
agent = Agent(buyer.secret, max_per_call="0.05", daily_cap="1.0",
              allowed_destinations={seller.public_key})

result = agent.fetch(url)
print("\nPAID CALL OK (XLM + vault-anchored):",
      json.dumps(result, indent=2, default=str))
receipt = result["receipt"]
cid = receipt["challenge_id"]
print("payment tx: https://stellar.expert/explorer/testnet/tx/"
      + result["tx_hash"])
print("vault tx  : https://stellar.expert/explorer/testnet/tx/"
      + str(receipt["vault_tx"]))
assert receipt["payer"] == buyer.public_key
assert vault.is_redeemed(cid) is True
count_after = vault.count()
print(f"vault is_redeemed({cid}) = True; count {count_before} -> {count_after}")
assert count_after == count_before + 1

# HTTP replay of the same challenge+tx -> 402
req = urllib.request.Request(url, headers={
    "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": result["tx_hash"],
    "X-OrbitPay-Proof": make_redeem_proof(buyer.secret, cid,
                                          result["tx_hash"],
                                          seller.public_key)})
try:
    urllib.request.urlopen(req, timeout=30)
    raise SystemExit("REPLAY: FAIL (accepted)")
except urllib.error.HTTPError as e:
    print("REPLAY REJECTED (HTTP):", e.code)
    assert e.code == 402

# On-chain replay: second redeem of the same challenge -> false
again = vault.redeem(cid, buyer.public_key)
print("ON-CHAIN REPLAY redeem ->", again["redeemed"],
      "tx:", again["vault_tx"])
assert again["redeemed"] is False
assert vault.count() == count_after

print("\nDEMO VAULT DONE — gateway redeem anchored on-chain, replay dead "
      "at HTTP and Soroban layers (testnet)")
