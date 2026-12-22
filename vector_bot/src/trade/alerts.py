"""Alerts go to the log, and to Telegram when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set."""
import os
import time

import requests

from src.network import NETWORK

REPEAT_S = 300
_last: dict[str, float] = {}


def alert(message: str) -> None:
    print(f"ALERT | {message}", flush=True)
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    now = time.monotonic()
    if not (token and chat) or now - _last.get(message, -REPEAT_S) < REPEAT_S:
        return
    _last[message] = now
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": f"vector_bot {NETWORK}: {message}"}, timeout=3).raise_for_status()
    except requests.RequestException as exc:  # never print exc itself: its URL holds the token
        print(f"ALERT_NOT_DELIVERED error={type(exc).__name__}", flush=True)
