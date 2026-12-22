# src/trade/state_store.py
"""Durable record of the single live trade. Saved before any order is sent."""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from typing import Optional

FLAT, ENTRY_PENDING, OPEN, EXIT_PENDING = "FLAT", "ENTRY_PENDING", "OPEN", "EXIT_PENDING"


@dataclass
class PositionState:
    phase: str = FLAT
    account: str = ""
    symbol: str = ""
    side: str = ""                  # "LONG" or "SHORT"
    size: float = 0.0               # what this bot still owns, in base units
    requested: float = 0.0          # entry size we asked for
    exited: float = 0.0             # confirmed closed by our own exit orders
    entry_final: bool = False       # the entry can no longer fill any further
    excess: float = 0.0             # same-side exposure on the exchange that is not ours
    entry_px: float = 0.0
    sl_px: float = 0.0
    tp_px: float = 0.0
    opened_ms: int = 0
    entry_cloid: Optional[str] = None
    stop_cloid: Optional[str] = None
    exit_cloid: Optional[str] = None
    entry_deadline_ms: int = 0
    exit_deadline_ms: int = 0
    stop_deadline_ms: int = 0
    last_bar: Optional[int] = None  # last 15m candle already acted on

    @property
    def in_position(self) -> bool:
        return self.phase in (OPEN, EXIT_PENDING)

    def validate(self) -> None:
        def number(name, minimum_exclusive=None):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} is not a finite number")
            if minimum_exclusive is not None and v <= minimum_exclusive:
                raise ValueError(f"{name} must be > {minimum_exclusive}")

        for name in ("size", "requested", "exited", "excess", "entry_px", "sl_px", "tp_px", "opened_ms",
                     "entry_deadline_ms", "exit_deadline_ms", "stop_deadline_ms"):
            number(name)
        if self.last_bar is not None:
            number("last_bar", 0)
        for name in ("entry_cloid", "stop_cloid", "exit_cloid"):
            v = getattr(self, name)
            if v is not None and not (isinstance(v, str) and len(v) == 34 and v.startswith("0x")):
                raise ValueError(f"{name} is not a client order id")
        if not isinstance(self.entry_final, bool):
            raise ValueError("entry_final is not a boolean")
        if self.phase == FLAT:
            return
        if self.phase not in (ENTRY_PENDING, OPEN, EXIT_PENDING):
            raise ValueError(f"unknown phase {self.phase!r}")
        if self.side not in ("LONG", "SHORT") or not self.account or not self.symbol:
            raise ValueError("missing side, account or symbol")
        for name in ("entry_px", "sl_px", "tp_px", "opened_ms"):
            number(name, 0)
        if self.requested <= 0 or self.exited < 0 or self.excess < 0 or self.size < 0 or (self.size == 0 and self.phase != EXIT_PENDING):
            raise ValueError("bad size")
        low, high = (self.sl_px, self.tp_px) if self.side == "LONG" else (self.tp_px, self.sl_px)
        if not low < high:
            raise ValueError("stop and target are on the wrong sides")
        if self.phase == ENTRY_PENDING and not self.entry_cloid:
            raise ValueError("pending entry without a client order id")


def load_state(path: str) -> PositionState:
    """Missing file means flat. Anything unreadable or invalid raises: it may hide a position."""
    if not os.path.exists(path):
        return PositionState()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict) and "order_deadline_ms" in raw:
            if "entry_deadline_ms" in raw or "exit_deadline_ms" in raw:
                raise ValueError("ambiguous deadlines")
            old = raw.pop("order_deadline_ms")
            exiting = raw.get("phase") == EXIT_PENDING
            raw["entry_deadline_ms"] = 0 if exiting else old
            raw["exit_deadline_ms"] = old if exiting else 0
            if exiting:
                # The original entry deadline is unrecoverable after a legacy exit.
                raw["entry_final"] = True
        if not isinstance(raw, dict) or set(raw) != {f.name for f in fields(PositionState)}:
            raise ValueError("unexpected fields")
        state = PositionState(**raw)
        state.validate()
        return state
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(f"invalid state file {path} ({exc}); check the exchange before resetting it") from exc


def save_state(state: PositionState, path: str) -> None:
    """Atomic write: a crash leaves either the old file or the new one."""
    state.validate()
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(state), f, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
