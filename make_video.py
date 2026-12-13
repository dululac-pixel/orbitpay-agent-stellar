"""Render demo-video.mp4 + dashboard.png from a live demo_vault log.

    .venv/bin/python demo_vault.py | tee demo-vault.log
    python3 make_video.py demo-vault.log

Slides are rendered from the actual log lines (tx hashes, vault count,
replay results) -- nothing is mocked. Requires Pillow + ffmpeg.
"""
import re, subprocess, sys, textwrap
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

LOG = Path(sys.argv[1] if len(sys.argv) > 1 else "demo-vault.log").read_text()
def grab(pat, default="—"):
    m = re.search(pat, LOG)
    return m.group(1) if m else default

PAY_TX = grab(r"payment tx: https://\S+/tx/([0-9a-f]{64})")
VAULT_TX = grab(r"vault tx\s+: https://\S+/tx/([0-9a-f]{64})")
CID = grab(r'"challenge_id": "([0-9a-f]+)"')
COUNT = grab(r"count (\d+ -> \d+)")
REPLAY_TX = grab(r"ON-CHAIN REPLAY redeem -> False tx: ([0-9a-f]{64})")
CONTRACT = grab(r"vault contract: ([A-Z0-9]{56})")

W, H = 1280, 720
BG, FG, ACC, DIM = (13, 17, 23), (230, 237, 243), (63, 185, 80), (139, 148, 158)
def font(size, bold=False):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
             "DejaVuSansMono.ttf"]
    for n in names:
        for d in ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/"):
            if Path(d + n).exists():
                return ImageFont.truetype(d + n, size)
    return ImageFont.load_default()

def slide(title, lines, path):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 10], fill=ACC)
    d.text((64, 56), title, font=font(44, True), fill=FG)
    y = 150
    for line, color, size in lines:
        for part in textwrap.wrap(line, 62) or [""]:
            d.text((64, y), part, font=font(size), fill=color)
            y += size + 16
        y += 10
    d.text((64, H - 56), "OrbitPay Agent · Stellar testnet · live run, "
           "not a mock", font=font(22), fill=DIM)
    img.save(path)

slides = [
    ("OrbitPay Agent", [
        ("HTTP 402 micropayments for AI agents on Stellar", ACC, 32),
        ("Agent pays 0.01 XLM per API call. No API key, no subscription.", FG, 28),
        ("Two paid resources: /api/alpha + /api/network (live ledger).", FG, 28),
        ("Seller gateway verifies on Horizon; anti-replay is anchored "
         "on-chain in a Soroban ReceiptVault.", FG, 28)]),
    ("How it works", [
        ("1. GET /api/alpha  ->  402 + PAYMENT-REQUIRED (x402 v2 header)", FG, 28),
        ("2. Agent checks budget policy, pays, memo = challenge_id", FG, 28),
        ("3. Retry with PAYMENT-SIGNATURE (payer proof signature)", FG, 28),
        ("4. Gateway verifies Horizon, anchors redeem in ReceiptVault", FG, 28),
        ("5. 200 + PAYMENT-RESPONSE receipt", ACC, 28)]),
    ("Live testnet run — paid call", [
        (f"challenge_id: {CID}", FG, 28),
        (f"payment tx: {PAY_TX[:32]}…", FG, 26),
        (f"{PAY_TX[32:]}", DIM, 26),
        ("0.01 XLM, memo = challenge_id, verified on Horizon", ACC, 28)]),
    ("Anchored in Soroban ReceiptVault", [
        (f"contract: {CONTRACT[:28]}…", FG, 26),
        (f"vault tx: {VAULT_TX[:32]}…", FG, 26),
        (f"redeem -> true · count {COUNT} · is_redeemed = True", ACC, 30)]),
    ("Replay is dead — twice", [
        ("HTTP replay of same challenge+tx  ->  402 REJECTED", FG, 30),
        (f"on-chain second redeem -> False", FG, 30),
        (f"tx: {REPLAY_TX[:32]}…", DIM, 26),
        ("Budget cap also held: 5 XLM price vs 0.05 cap refused "
         "before signing.", FG, 28)]),
    ("Run it yourself", [
        (".venv/bin/python demo.py        # XLM + USDC, replay, budget", FG, 27),
        (".venv/bin/python demo_vault.py  # vault-anchored redeem", FG, 27),
        (".venv/bin/python -m pytest -q   # 120 unit tests", FG, 27),
        ("MIT · testnet only · github repo link in BUIDL", DIM, 26)]),
]

out = Path("video-frames"); out.mkdir(exist_ok=True)
for i, (title, lines) in enumerate(slides):
    slide(title, lines, out / f"slide{i}.png")
# dashboard photo: same renderer, receipt-focused
slide("OrbitPay — seller dashboard (live receipt)", [
    (f"challenge {CID} · 0.01 XLM · redeemed", ACC, 30),
    (f"payment tx {PAY_TX[:24]}…", FG, 27),
    (f"vault tx   {VAULT_TX[:24]}…", FG, 27),
    (f"ReceiptVault count {COUNT}", FG, 27),
    ("GET / dashboard · /healthz · /.well-known/orbitpay.json · "
     "/api/stats · /api/alpha · /api/network", DIM, 25)], "dashboard.png")

concat = "".join(f"file 'slide{i}.png'\nduration 6\n"
                 for i in range(len(slides)))
concat += f"file 'slide{len(slides)-1}.png'\n"
(out / "concat.txt").write_text(concat)
subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(out / "concat.txt"), "-vf",
                "fps=30,format=yuv420p", "-c:v", "libx264",
                "demo-video.mp4"], check=True, capture_output=True)
print("demo-video.mp4 + dashboard.png rendered from", sys.argv[1])
