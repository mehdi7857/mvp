"""Which Hyperliquid network this process uses. Fixed at start; mainnet unless VECTOR_NETWORK says so."""
import os

URLS = {"mainnet": "https://api.hyperliquid.xyz", "testnet": "https://api.hyperliquid-testnet.xyz"}
NETWORK = os.environ.get("VECTOR_NETWORK", "mainnet").strip().lower()
if NETWORK not in URLS:
    raise SystemExit(f"STOP | VECTOR_NETWORK must be one of {sorted(URLS)}")
API_URL = URLS[NETWORK]
IS_TESTNET = NETWORK == "testnet"
