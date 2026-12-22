#!/usr/bin/env bash
# Hyperliquid TESTNET helper for macOS and Linux: set up, check, then an optional smoke trade.
# Usage: bash testnet.sh 0xACCOUNT_ADDRESS
# The API wallet key is typed hidden, lives only in this process and is never written to disk.
set -euo pipefail
cd "$(dirname "$0")"
address="${1:-}"
[[ "$address" =~ ^0x[0-9a-fA-F]{40}$ ]] || { echo "Usage: bash testnet.sh 0xACCOUNT_ADDRESS (40 characters after 0x)"; exit 2; }

python=""
for p in python3.12 python3.11 python3.13 python3.10 python3.9 python3; do
  if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then python="$p"; break; fi
done
[ -n "$python" ] || { echo "Python 3.9 or newer is needed: https://www.python.org/downloads/"; exit 2; }

echo "[1/3] Installing packages (first run only takes longer)"
[ -x .venv/bin/python ] || "$python" -m venv .venv
.venv/bin/python -m pip install -q --disable-pip-version-check python-dotenv==1.0.1 requests==2.32.3 hyperliquid-python-sdk==0.24.1

echo "[2/3] Paste the API wallet PRIVATE KEY and press Enter. Nothing will be shown."
IFS= read -rs key; echo
key="${key//[[:space:]]/}"
if [[ "$key" =~ ^(0x)?[0-9a-fA-F]{40}$ ]]; then echo "STOP: that is an address, not a private key."; exit 2; fi
[[ "$key" =~ ^(0x)?[0-9a-fA-F]{64}$ ]] || { echo "STOP: a private key has 64 characters after 0x."; exit 2; }

unset HL_ADDRESS HL_PRIVATE_KEY HYPERLIQUID_ADDRESS HYPERLIQUID_PRIVATE_KEY
export HL_TESTNET_ADDRESS="$address" VECTOR_TESTNET_DAILY_LOSS_LIMIT="${VECTOR_TESTNET_DAILY_LOSS_LIMIT:-0.01}"
mkdir -p logs
log="logs/testnet_$(date +%Y%m%d_%H%M%S).log"
bot() { HL_TESTNET_PRIVATE_KEY="$key" .venv/bin/python -u -m run_testnet "$@" 2>&1 | tee -a "$log"; }

echo "[3/3] Read-only check"
bot check
echo
echo "Check passed. The smoke test opens and closes one trade of about 20 USD of TEST money."
read -r -p "Type yes to run it: " answer
if [ "$answer" = "yes" ]; then bot smoke; fi
echo "Log (contains no key): $PWD/$log"
