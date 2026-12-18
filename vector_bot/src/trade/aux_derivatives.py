"""Public cross-market context for Vector. Never used to price orders."""
from concurrent.futures import ThreadPoolExecutor
from math import isfinite
import time

import requests

BITGET = "https://api.bitget.com/api/v2/mix/market/"
GECKO = "https://api.coingecko.com/api/v3/simple/price"
ASSETS = {"BTC": ("BTCUSDT", "bitcoin"), "ETH": ("ETHUSDT", "ethereum")}


def _get(url, **params):
    response = requests.get(url, params=params, timeout=(3, 5))
    response.raise_for_status()
    return response.json()


def _positive(value):
    number = float(value)
    if not isfinite(number) or number <= 0:
        raise ValueError("invalid input")
    return number


def _fresh(timestamp, max_age):
    if not -30 <= time.time() - float(timestamp) <= max_age:
        raise ValueError("stale timestamp")


def _closed(endpoint, symbol, bucket):
    data = _get(BITGET + endpoint, symbol=symbol, period="15m")
    if data["code"] != "00000":
        raise ValueError("Bitget error")
    for row in data["data"]:
        if int(row["ts"]) == bucket:
            return row
    raise ValueError("missing last closed interval")


def _accounts(symbol, bucket):
    return _positive(_closed("long-short", symbol, bucket)["longShortRatio"])


def _takers(symbol, bucket):
    row = _closed("taker-buy-sell", symbol, bucket)
    buy = float(row["buyVolume"])
    if buy < 0:
        raise ValueError("negative volume")
    return buy / _positive(row["sellVolume"])


def _oi_share(asset, oi, mark):
    data = _get(GECKO, ids=asset, vs_currencies="usd", include_market_cap="true",
                include_last_updated_at="true")[asset]
    _fresh(data["last_updated_at"], 1800)
    return _positive(oi) * _positive(mark) / _positive(data["usd_market_cap"])


def enrich(coin, deriv):
    """Update optional ratios once per plan, leaving unavailable values missing."""
    if coin not in ASSETS:
        return
    symbol, asset = ASSETS[coin]
    bucket = (int(time.time()) // 900 - 1) * 900000
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {
            "long_short_ratio": pool.submit(_accounts, symbol, bucket),
            "taker_buy_sell": pool.submit(_takers, symbol, bucket),
            "oi_over_mcap": pool.submit(_oi_share, asset, deriv.get("open_interest"),
                                        deriv.get("hl_mark_usd")),
        }
        for key, job in jobs.items():
            try:
                value = job.result()
                if not isfinite(value):
                    raise ValueError("nonfinite ratio")
                deriv[key] = value
            except (requests.RequestException, ValueError, KeyError, TypeError,
                    IndexError, OverflowError) as exc:
                deriv[key] = None
                print(f"AUX_WARN {coin} {key} error={type(exc).__name__}", flush=True)
    values = " ".join(f"{key}={deriv[key]}" for key in jobs)
    print(f"AUX {coin} ratios=Bitget_15m start_ms={bucket} "
          f"oi=Hyperliquid cap=CoinGecko {values}", flush=True)
