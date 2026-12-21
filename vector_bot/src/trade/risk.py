"""Daily loss limit for real accounts. The day starts at 00:00 UTC."""
DAY_MS = 86_400_000


def day_start(now_ms: int) -> int:
    return now_ms // DAY_MS * DAY_MS


def entry_refusal(equity: float, pnl_today: float, planned_loss: float, limit: float) -> str | None:
    """Why a new trade is not allowed, or None.

    The limit is a share of the equity the day started with. A trade must also fit: what it
    would lose at its stop, plus what is already lost, may not pass the limit.
    """
    start = equity - pnl_today
    if equity <= 0 or start <= 0:
        return "account equity is not positive or not visible"
    allowed = limit * start
    lost = max(0.0, -pnl_today)
    if lost >= allowed:
        return f"daily loss limit reached: lost {lost:.2f} of {allowed:.2f} USD; no entries until 00:00 UTC"
    if lost + planned_loss > allowed:
        return (f"trade does not fit the daily loss limit: {lost:.2f} lost today + {planned_loss:.2f} "
                f"at the stop > {allowed:.2f} USD")
    return None
