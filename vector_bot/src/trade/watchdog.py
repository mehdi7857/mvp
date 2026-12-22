"""Tell systemd that the loop is alive. Does nothing when not run by systemd."""
import os
import socket


def heartbeat() -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect("\0" + address[1:] if address.startswith("@") else address)
            s.send(b"WATCHDOG=1")
    except OSError:
        pass
