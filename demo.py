"""One-command demo: python demo.py
Creates seller+agent testnet accounts, funds via Friendbot, then:
 1. agent pays 0.01 XLM for one API call, gateway verifies on Horizon
 2. replay of the same challenge+tx is rejected (402)
 3. price above the agent's budget cap is refused before signing
 4. same flow priced in USDC (demo issuer on testnet; production pins the
    Circle issuer — gateway checks asset code AND issuer on Horizon),
    with per-asset budgets: the USDC bucket is separate from XLM
 5. second paid resource /api/network (0.02 XLM) serving the latest
    Stellar testnet ledger from Horizon — challenge bound to resource
Dashboard UI is served at http://127.0.0.1:<port>/ while the demo runs.
"""
import json, urllib.request, urllib.error
from stellar_sdk import Keypair
from orbitpay import (Gateway, Agent, fund, serve, pay, add_trustline,
                      make_redeem_proof)

seller, buyer = Keypair.random(), Keypair.random()
print("seller:", seller.public_key); print("agent :", buyer.public_key)
print("funding via Friendbot...")
fund(seller.public_key); fund(buyer.public_key)

# --- 1. XLM-priced call ---
gw = Gateway(seller.public_key, price="0.01", asset_code="XLM")
httpd, port = serve(gw)
url = f"http://127.0.0.1:{port}/api/alpha"
print(f"dashboard: http://127.0.0.1:{port}/")
agent = Agent(buyer.secret, max_per_call="0.05", daily_cap="1.0",
              allowed_destinations={seller.public_key})

result = agent.fetch(url)
print("\nPAID CALL OK (XLM):", json.dumps(result, indent=2, default=str))
print("explorer: https://stellar.expert/explorer/testnet/tx/" + result["tx_hash"])

# --- 2. Anti-replay ---
cid = result["receipt"]["challenge_id"]
# Replay with the payer's own valid proof: anti-replay itself must reject.
req = urllib.request.Request(url, headers={
    "X-OrbitPay-Challenge": cid, "X-OrbitPay-Tx": result["tx_hash"],
    "X-OrbitPay-Proof": make_redeem_proof(buyer.secret, cid,
                                          result["tx_hash"],
                                          seller.public_key)})
try:
    urllib.request.urlopen(req, timeout=30); print("REPLAY: FAIL (accepted)")
except urllib.error.HTTPError as e:
    print("REPLAY REJECTED:", e.code)

# --- 3. Budget policy ---
gw2 = Gateway(seller.public_key, price="5")
httpd2, port2 = serve(gw2)
try:
    agent.fetch(f"http://127.0.0.1:{port2}/api/alpha"); print("BUDGET: FAIL")
except PermissionError as e:
    print("BUDGET CAP HELD:", e)

# --- 4. USDC-priced call (demo issuer; asset+issuer pinned in terms) ---
issuer = Keypair.random()
fund(issuer.public_key)
add_trustline(seller.secret, "USDC", issuer.public_key)
add_trustline(buyer.secret, "USDC", issuer.public_key)
pay(issuer.secret, buyer.public_key, "1", "demo-usdc-fund", "USDC", issuer.public_key)
gw3 = Gateway(seller.public_key, price="0.01", asset_code="USDC",
              issuer=issuer.public_key)
httpd3, port3 = serve(gw3)
agent_usdc = Agent(buyer.secret,
                   allowed_destinations={seller.public_key},
                   asset_budgets={
                       ("XLM", None): {"max_per_call": "0.05",
                                       "daily_cap": "1.0"},
                       ("USDC", issuer.public_key):
                           {"max_per_call": "0.02", "daily_cap": "0.10"}})
result3 = agent_usdc.fetch(f"http://127.0.0.1:{port3}/api/alpha")
print("\nPAID CALL OK (USDC, demo issuer):", json.dumps(result3, indent=2, default=str))
print("explorer: https://stellar.expert/explorer/testnet/tx/" + result3["tx_hash"])
print("dashboard stats:", json.dumps(gw3.stats(), default=str))

print("per-asset buckets (USDC agent):", agent_usdc.spent_snapshot())

# --- 5. Second paid resource: /api/network (real Horizon ledger data) ---
gw4 = Gateway(seller.public_key, price="0.01", asset_code="XLM",
              extra_resources={"network": {"price": "0.02"}})
httpd4, port4 = serve(gw4)
result4 = agent.fetch(f"http://127.0.0.1:{port4}/api/network")
print("\nPAID CALL OK (/api/network 0.02 XLM):",
      json.dumps(result4, indent=2, default=str))
print("explorer: https://stellar.expert/explorer/testnet/tx/"
      + result4["tx_hash"])
assert result4["data"]["latest_ledger"] > 0
assert result4["receipt"]["resource"] == "network"

print("\nDEMO DONE — XLM agent buckets", agent.spent_snapshot(),
      "+ USDC agent buckets", agent_usdc.spent_snapshot(), "(testnet)")
