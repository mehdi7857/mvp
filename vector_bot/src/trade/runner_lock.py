"""One live runner per account and coin on this machine. The OS frees the lock on exit or crash."""
from __future__ import annotations

import os
from pathlib import Path


def acquire(account: str, coin: str, root: Path | None = None):
    """Return an open file that must stay referenced for the life of the process."""
    root = root or Path.home() / ".vector_bot"
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root / f"{account.lower()}-{coin}.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit(f"STOP | another live runner already holds {coin} for this account")
    return handle
