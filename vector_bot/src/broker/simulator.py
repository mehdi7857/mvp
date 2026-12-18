"""Single-position paper ledger. The atomic snapshot is authoritative."""
import json
import math
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4


def _positive(value):
    if not math.isfinite(value) or value <= 0:
        raise ValueError("expected finite positive price or notional")
    return value


class PaperLedger:
    def __init__(self, path, journal, bot, symbol, entry_rate=0.00045, exit_rate=0.00045):
        self.path = Path(path)
        self.journal = Path(journal)
        self.bot, self.symbol = bot, symbol
        self.entry_rate, self.exit_rate = float(entry_rate), float(exit_rate)
        if not all(0 <= rate < 1 for rate in (self.entry_rate, self.exit_rate)):
            raise ValueError("invalid fee rate")
        self.data = dict(mode="paper", bot=bot, symbol=symbol, position=None,
                         closed=0, wins=0, gross_usd=0.0, fees_usd=0.0,
                         realized_net_usd=0.0, last_trade_ms=None, last_bar=None)
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if any(saved.get(k) != self.data[k] for k in ("mode", "symbol", "bot")):
                raise ValueError(f"unrecognized paper state: {self.path}")
            self.data = saved

    @property
    def position(self):
        return self.data["position"]

    def _record(self, data, event):
        ts = time.time()
        data["last_trade_ms"] = int(ts * 1000)
        event.update(mode="paper", bot=self.bot, symbol=self.symbol, ts=ts,
                     ts_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
                     cumulative_net_usd=data["realized_net_usd"])
        data["last_event"] = event
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as f:
            json.dump(data, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.path)
        self.data = data
        line = json.dumps(event, allow_nan=False)
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with self.journal.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(f"PAPER_{event['event']} {line}", flush=True)
        return event

    def enter(self, side, price, notional, sl, tp, bar=None):
        if self.position or (bar is not None and bar == self.data["last_bar"]):
            return None
        for x in (price, notional, sl, tp):
            _positive(x)
        if not ((side == "LONG" and sl < price < tp) or (side == "SHORT" and tp < price < sl)):
            raise ValueError("invalid direction or bracket")
        fee = notional * self.entry_rate
        p = dict(trade_id=uuid4().hex, side=side, entry=price, size=notional / price,
                 notional_usd=notional, sl=sl, tp=tp, opened_ms=int(time.time()*1000),
                 entry_fee_usd=fee, exit_rate=self.exit_rate, entry_rate=self.entry_rate)
        data = dict(self.data, position=p, fees_usd=self.data["fees_usd"] + fee, last_bar=bar)
        return self._record(data, dict(p, event="ENTRY"))

    def valuation(self, price):
        p = self.position
        sign = 1 if p["side"] == "LONG" else -1
        gross = sign * (_positive(price) - p["entry"]) * p["size"]
        exit_fee = price * p["size"] * p["exit_rate"]
        fees = p["entry_fee_usd"] + exit_fee
        return dict(gross_usd=gross, exit_fee_usd=exit_fee, fees_usd=fees, net_usd=gross-fees)

    def update(self, price, bar=None):
        p = self.position
        if not p:
            return None
        _positive(price)
        long = p["side"] == "LONG"
        stop = price <= p["sl"] if long else price >= p["sl"]
        target = price >= p["tp"] if long else price <= p["tp"]
        if not (stop or target):
            return None
        pnl = self.valuation(price)
        data = dict(self.data, position=None, last_bar=bar)
        data["closed"] += 1
        data["wins"] += int(pnl["net_usd"] > 0)
        data["gross_usd"] += pnl["gross_usd"]
        data["fees_usd"] += pnl["exit_fee_usd"]
        data["realized_net_usd"] += pnl["net_usd"]
        return self._record(data, dict(p, **pnl, event="EXIT", exit=price,
                                       reason="SL" if stop else "TP"))

    def summary(self, price):
        d = self.data
        side = self.position["side"] if self.position else "FLAT"
        unrealized = self.valuation(price)["net_usd"] if self.position else 0
        return (f"side={side} closed={d['closed']} wins={d['wins']} "
                f"gross_usd={d['gross_usd']:.6f} fees_paid_usd={d['fees_usd']:.6f} "
                f"realized_net_usd={d['realized_net_usd']:.6f} est_open_net_usd={unrealized:.6f}")
