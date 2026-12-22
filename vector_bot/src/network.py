"""Which Hyperliquid network this process uses. Fixed at start; no implicit production endpoint."""
import os

URLS = {"mainnet": "https://api.hyperliquid.xyz", "testnet": "https://api.hyperliquid-testnet.xyz"}
NETWORK = os.environ.get("VECTOR_NETWORK", "disabled").strip().lower()
if NETWORK != "disabled" and NETWORK not in URLS:
    raise SystemExit(f"STOP | VECTOR_NETWORK must be one of {sorted(URLS)}")
# An explicit non-HTTP scheme prevents SDK defaults from resolving to production.
API_URL = URLS.get(NETWORK, "disabled://set-VECTOR_NETWORK")


def require_network():
    if NETWORK not in URLS:
        raise SystemExit("STOP | set VECTOR_NETWORK explicitly")
    return NETWORK


IS_TESTNET = NETWORK == "testnet"
