"""Live trade lifecycle: FLAT -> ENTRY_PENDING -> OPEN -> EXIT_PENDING -> FLAT.

Rules:
- Intent (client order id, stop, target) is saved before the entry is sent.
- An unknown order outcome is never treated as flat. A position that shows up while our
  entry is unresolved is protected at once, whatever the order endpoint says.
- The stop rests on the exchange. The local check is a second line.
- A stop is cancelled only after its replacement is confirmed active.
- FLAT needs the exchange to agree: position gone and none of our stops left.
- step() does bounded work, so one failing endpoint cannot freeze the loop.
"""
from __future__ import annotations

import time
from dataclasses import replace
from uuid import uuid4

from src.trade.alerts import alert
from src.trade.exit_manager import check_exit
from src.trade.risk import day_start, entry_refusal
from src.trade.state_store import (ENTRY_PENDING, EXIT_PENDING, FLAT, OPEN, PositionState,
                                   load_state, save_state)

BAR_MS = 900_000
ORDER_TTL_MS = 10_000        # the exchange refuses to accept the order after this
SETTLE_MS = 30_000           # allowance for queries that lag behind the exchange
EXIT_RETRY_MS = 2_000        # added to the order deadline when nothing on the account is foreign
STOP_UNVERIFIED_MS = 120_000
ZERO_READS = 3
EPS = 1e-9
TAG = "0xb07b07b0"           # marks our orders, so a stop is recognised even if its id was not saved


def new_cloid() -> str:
    return TAG + uuid4().hex[:24]


class LiveTrader:
    def __init__(self, broker, coin, path, cfg, clock=time.time):
        self.broker, self.coin, self.path, self.cfg, self.clock = broker, coin, path, cfg, clock
        self.state = load_state(path)
        self.dirty = self.entry_known = False
        self._reset_counters()
        s = self.state
        if s.phase != FLAT and (s.account.lower() != broker.address.lower() or s.symbol != coin):
            raise SystemExit("STOP | saved trade belongs to another account or coin")
        size = broker.position(coin)
        if s.phase == FLAT and size:
            raise SystemExit(f"STOP | exchange has an unknown {coin} position {size}. "
                             "It is NOT managed by this bot; check its stop yourself")
        self._check_side(size)

    @property
    def busy(self) -> bool:
        return self.state.phase != FLAT

    def _now(self) -> int:
        return int(self.clock() * 1000)

    def _reset_counters(self):
        self.zero_reads = self.stop_failures = 0
        self.stop_ok_ms = self._now()
        self.stop_verified = False
        self.extra_stops = True  # look for stops to remove once ours is confirmed

    def _check_side(self, size):
        if self.state.phase != FLAT and size and (size > 0) != (self.state.side == "LONG"):
            raise SystemExit(f"STOP | exchange position {size} is opposite to the saved trade")

    def _save(self):
        """Once a trade exists, a full disk must not block protecting or closing it.
        Saving is retried on every step, and enter() needs a working disk."""
        try:
            save_state(self.state, self.path)
            self.dirty = False
        except OSError as exc:
            self.dirty = True
            alert(f"state not saved ({type(exc).__name__}); managing from memory, no new entries")

    def _begin_exit(self, reason):
        print(f"EXIT | side={self.state.side} size={self.state.size} reason={reason}", flush=True)
        self.state.phase = EXIT_PENDING
        self.zero_reads = 0
        self._save()

    def _our_stops(self):
        return [o for o in self.broker.trigger_orders(self.coin) if (o["cloid"] or "").startswith(TAG)]

    # ---- entry
    def mark_bar(self, bar):
        self.state.last_bar = bar
        self._save()

    def enter(self, plan, notional, bar):
        if self.busy:
            raise RuntimeError("already in a trade")
        if self.broker.position(self.coin):
            raise SystemExit("STOP | unknown position appeared on the exchange; refusing to add to it")
        leftovers = self.broker.trigger_orders(self.coin)
        for order in leftovers:
            if (order["cloid"] or "").startswith(TAG):
                self.broker.cancel(self.coin, order["oid"], self._now() + ORDER_TTL_MS)
            else:
                alert(f"a trigger order (oid {order['oid']}) that is not ours would hit a new trade")
        if leftovers:
            raise RuntimeError("no entry while old trigger orders exist")
        mid = self.broker.mid(self.coin)
        size = self.broker.size_for(self.coin, notional, mid * (1 + self.cfg.ENTRY_SLIPPAGE))
        if not min(plan.sl, plan.tp) < mid < max(plan.sl, plan.tp) or size * mid < self.cfg.MIN_NOTIONAL_USD:
            print("ENTRY_SKIPPED | price beyond stop or target, or size below the minimum", flush=True)
            return self.mark_bar(bar)
        now = self._now()
        planned_loss = size * (abs(mid - plan.sl) + 2 * mid * self.cfg.TAKER_FEE)
        refusal = entry_refusal(self.broker.equity(), self.broker.realized_pnl(day_start(now)),
                                planned_loss, self.cfg.DAILY_LOSS_LIMIT)
        if refusal:
            alert(f"entry refused | {refusal}")
            return self.mark_bar(bar)
        pending = PositionState(
            phase=ENTRY_PENDING, account=self.broker.address, symbol=self.coin, side=plan.direction,
            size=size, requested=size, entry_px=mid, sl_px=float(plan.sl), tp_px=float(plan.tp), opened_ms=now,
            entry_cloid=new_cloid(), entry_deadline_ms=now + ORDER_TTL_MS, last_bar=bar)
        save_state(pending, self.path)  # must succeed, or nothing is sent
        self.state = pending
        self.entry_known = False
        self._reset_counters()
        accepted = self.broker.send_ioc(self.coin, plan.direction == "LONG", size, mid,
                                        self.cfg.ENTRY_SLIPPAGE, False, pending.entry_cloid,
                                        pending.entry_deadline_ms)
        if not accepted:
            print("ENTRY_REJECTED", flush=True)
            self.state = PositionState(last_bar=bar)
            return self._save()
        self.step()  # place the stop now, not on the next poll

    # ---- lifecycle
    def step(self):
        if self.dirty:
            self._save()
        if self.state.phase == ENTRY_PENDING:
            self._resolve_entry()
        if self.state.phase == OPEN:
            self._manage_open()
        if self.state.phase == EXIT_PENDING:
            self._manage_exit()

    def _outcome(self, cloid, deadline):
        """(filled size or None if unknown, whether the exchange positively refused it)."""
        return self.broker.outcome(self.coin, cloid, deadline - ORDER_TTL_MS,
                                   self._now() > deadline + SETTLE_MS)

    def _resolve_entry(self):
        """Order endpoint and position endpoint are asked separately; either can prove a fill."""
        s = self.state
        filled, refused, size = None, False, None
        try:
            filled, refused = self._outcome(s.entry_cloid, s.entry_deadline_ms)
        except Exception as exc:
            alert(f"entry status unavailable: {type(exc).__name__}")
        try:
            size = self.broker.position(self.coin)
        except Exception as exc:
            alert(f"position unavailable during entry: {type(exc).__name__}")
        self._check_side(size)

        if filled is not None and filled > EPS:
            return self._opened(filled, size)
        if size and refused:
            self.state = PositionState(last_bar=s.last_bar)
            self._save()
            raise SystemExit(f"STOP | our entry was refused but a {self.coin} position {size} exists; "
                             "it is not ours and is NOT managed")
        if size:
            # We were flat, hold the lock and asked for this side: treat it as our fill.
            alert(f"entry status unresolved but position {size} exists; protecting it")
            return self._opened(min(abs(size), s.size), size)
        self.zero_reads = self.zero_reads + 1 if size == 0 else 0
        if filled == 0 and self.zero_reads >= ZERO_READS:
            print("ENTRY_NOT_FILLED", flush=True)
            self.state = PositionState(last_bar=s.last_bar)
            self._save()
        elif self._now() > s.entry_deadline_ms + SETTLE_MS:
            alert("entry outcome still unknown; no new entries")

    def _opened(self, filled, position):
        self.state = replace(self.state, phase=OPEN, size=filled, opened_ms=self._now(),
                             entry_final=filled >= self.state.requested - EPS,
                             excess=max(0.0, abs(position or 0.0) - filled))
        if position is not None:
            self._claim(abs(position))
        self._reset_counters()
        print(f"ENTRY_FILLED | side={self.state.side} size={filled}", flush=True)
        self._save()

    def _claim(self, size) -> bool:
        """The first answer about an entry may show only part of the fill. Until the entry
        cannot grow any more, position up to the requested size is ours, not foreign.
        Returns True if our size grew."""
        s = self.state
        if s.entry_final:
            return False
        if self._now() > s.entry_deadline_ms + SETTLE_MS:
            # Freeze before inspecting a possibly foreign increase, even after downtime.
            s.entry_final = True
            s.excess = max(s.excess, size - s.size)
            self._save()
            return False
        before = s.size
        s.size = max(s.size, min(size, s.requested - s.exited))
        s.excess = max(0.0, size - s.size)
        s.entry_final = s.size + s.exited >= s.requested - EPS
        if s.size > before + EPS:
            alert(f"entry filled further: our size is now {s.size}")
        if s.size > before + EPS or s.entry_final:
            self._save()
        return s.size > before + EPS

    def _manage_open(self):
        s = self.state
        followed = False
        # Each part is independent: a failure in one must not skip the others.
        for part in (self._protect, self._follow, self._learn_entry, self._drop_extra_stops):
            try:
                part()
                followed = followed or part == self._follow
            except Exception as exc:
                alert(f"{part.__name__} failed: {type(exc).__name__}")
            if s.phase != OPEN:
                return
        if followed and self._now() - self.stop_ok_ms > STOP_UNVERIFIED_MS:
            alert("protective stop could not be verified for 2 minutes; closing")
            return self._begin_exit("STOP_UNVERIFIED")
        hit, reason = check_exit(s, self.broker.mid(self.coin))
        if hit:
            self._begin_exit(reason)

    def _follow(self):
        """Follow the exchange position; anything above our own fill is excess, not ours."""
        s = self.state
        size = self.broker.position(self.coin)
        self._check_side(size)
        size, settled = abs(size), self._now() - s.opened_ms > SETTLE_MS
        if not size:
            self.zero_reads += 1
            if self.zero_reads >= ZERO_READS and settled:
                self._begin_exit("POSITION_GONE")
            return
        self.zero_reads = 0
        if self._claim(size):
            self._protect()  # the resting stop is now too small
        excess = max(0.0, size - s.size)
        if excess > EPS:
            alert(f"exchange position {size} is larger than this bot's {s.size}; managing only ours")
        smaller = size < s.size - EPS and settled
        if smaller or abs(excess - s.excess) > EPS:
            s.excess = excess
            if smaller:
                s.size = size
                s.entry_final = True
                self.stop_verified = False
            self._save()
            if smaller:
                self._protect()  # replace now, cancel the old stop only after verification

    def _learn_entry(self):
        s = self.state
        if self.entry_known or self._now() - s.opened_ms > 60_000:
            return
        px = self.broker.average_price(self.coin, s.entry_cloid, s.entry_deadline_ms - ORDER_TTL_MS)
        if px:
            s.entry_px, self.entry_known = px, True
            self._save()

    # ---- protective stop
    def _stop_is_right(self, order) -> bool:
        s = self.state
        return (order["reduceOnly"] is True and order["isTrigger"] is True
                and order["side"] == ("A" if s.side == "LONG" else "B")
                and float(order["triggerPx"]) == self.broker.tick(self.coin, s.side == "SHORT", s.sl_px)
                and abs(float(order["sz"]) - s.size) <= EPS)

    def _stop_verified(self):
        self.stop_failures, self.stop_ok_ms, self.stop_verified = 0, self._now(), True

    def _drop_extra_stops(self):
        """Remove superseded stops, but only while the current one is confirmed active."""
        if not self.extra_stops or not self.stop_verified:
            return
        extra = [o for o in self._our_stops() if o["cloid"] != self.state.stop_cloid]
        for order in extra:
            self.broker.cancel(self.coin, order["oid"], self._now() + ORDER_TTL_MS)
        self.extra_stops = bool(extra)  # look again until they are really gone

    def _protect(self):
        """Keep one correct reduce-only stop resting on the exchange."""
        s = self.state
        self.stop_verified = False
        if s.stop_cloid:
            status, order = self.broker.order_info(s.stop_cloid)
            if status == "open" and self._stop_is_right(order):
                return self._stop_verified()
            if status is None and self._now() <= s.stop_deadline_ms + SETTLE_MS:
                return
            if status in ("filled", "triggered"):
                return self._begin_exit("EXCHANGE_STOP")
            self.stop_failures += 1
            alert(f"protective stop is not right (status={status})")
            if self.stop_failures >= 3 or (status or "").lower().endswith("rejected"):
                return self._begin_exit("STOP_UNAVAILABLE")
        try:  # a stop whose id was lost (disk failure, crash) is adopted, not duplicated
            for order in self._our_stops():
                if self._stop_is_right(order):
                    s.stop_cloid = order["cloid"]
                    self._save()
                    return self._stop_verified()
        except Exception as exc:  # a second reduce-only stop is safer than none; _finish removes both
            alert(f"open orders unavailable ({type(exc).__name__}); placing a stop anyway")
        s.stop_cloid = new_cloid()
        s.stop_deadline_ms = self._now() + ORDER_TTL_MS
        self._save()
        if not self.broker.send_stop(self.coin, s.side == "SHORT", s.size, s.sl_px,
                                     self.cfg.EXIT_SLIPPAGE, s.stop_cloid, s.stop_deadline_ms):
            alert("exchange rejected the protective stop")
            s.stop_cloid = None
            return self._begin_exit("STOP_REJECTED")
        self.extra_stops = True  # the previous stop stays until this one is verified

    # ---- exit
    def _manage_exit(self):
        s = self.state
        if s.exit_cloid:
            try:
                filled, _ = self._outcome(s.exit_cloid, s.exit_deadline_ms)
            except Exception as exc:
                filled = None
                alert(f"exit status unavailable: {type(exc).__name__}")
            if filled is not None:
                s.exit_cloid = None
                s.exited += filled
                s.size = s.size - filled if s.size - filled > EPS else 0.0
                self._save()

        size = self.broker.position(self.coin)  # always ask before believing we are out
        self._check_side(size)
        self._claim(abs(size))
        # Additional exposure after the entry window cannot be attributed to us.
        # Keep the excess while our exit settles, including across restart.
        partial_closed = s.size <= EPS and s.exited + EPS < s.requested
        if s.entry_final and (s.size > EPS or partial_closed) and abs(size) > s.size + s.excess + EPS:
            s.excess = abs(size) - s.size
            self._save()
        left = max(0.0, abs(size) - s.excess)
        if left <= EPS:
            self.zero_reads += 1
            settled = self._now() - s.opened_ms > SETTLE_MS
            if self.zero_reads >= ZERO_READS and s.entry_final and (s.size == 0 or settled):
                self._finish(abs(size))
            return
        self.zero_reads = 0
        # A partial exit also changes the size protected by the resting stop.
        # Protection errors must not block a reduce-only exit retry.
        if s.size > EPS and s.stop_cloid and s.size + EPS < s.requested:
            try:
                self._protect()
                self._drop_extra_stops()
            except Exception as exc:
                alert(f"exit stop verification failed: {type(exc).__name__}")
        if s.exit_cloid:
            # The order cannot execute after its deadline, so the position itself is the answer.
            # With foreign size on the account wait longer: a stale read could close some of it.
            if self._now() <= s.exit_deadline_ms + (SETTLE_MS if s.excess else EXIT_RETRY_MS):
                return
            alert(f"exit outcome unknown and {left} still open; sending a new exit")
            closed = max(0.0, s.size - left)
            s.exited, s.size, s.exit_cloid = s.exited + closed, s.size - closed, None
        if s.size == 0:
            if self._now() <= s.exit_deadline_ms + SETTLE_MS:
                return  # probably a lagging position query; the stop stays in place
            alert(f"exit filled but {left} is still open on the exchange; closing it")
            s.size = left
        self._send_exit(min(s.size, left))

    def _send_exit(self, size):
        s = self.state
        mid = self.broker.mid(self.coin)
        s.exit_cloid, s.exit_deadline_ms = new_cloid(), self._now() + ORDER_TTL_MS
        self._save()
        if not self.broker.send_ioc(self.coin, s.side == "SHORT", size, mid, self.cfg.EXIT_SLIPPAGE,
                                    True, s.exit_cloid, s.exit_deadline_ms):
            alert("exit order rejected; retrying")
            s.exit_cloid = None
            self._save()

    def _finish(self, excess):
        """Flat only after every stop of ours is gone, or one could hit a later trade."""
        s = self.state
        stops = self._our_stops()
        for order in stops:
            self.broker.cancel(self.coin, order["oid"], self._now() + ORDER_TTL_MS)
        if stops:
            return
        if s.stop_cloid:
            status, _ = self.broker.order_info(s.stop_cloid)
            if status == "open" or (status is None and self._now() <= s.stop_deadline_ms + SETTLE_MS):
                return
        if excess > EPS:
            alert(f"our trade is closed; {excess} {self.coin} that is not ours remains and is NOT managed")
        print("CLOSED | our position is closed and no stop of ours is left", flush=True)
        self.state = PositionState(last_bar=self._now() // BAR_MS * BAR_MS)
        self._save()
