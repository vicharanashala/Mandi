"""IST helpers. Agmarknet dates are Indian calendar dates."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def today_ist() -> date:
    return datetime.now(IST).date()


def lookback_dates(days: int, *, today: date | None = None) -> list[date]:
    """The previous ``days`` calendar days (not including today), oldest first."""
    today = today or today_ist()
    return [today - timedelta(days=n) for n in range(days, 0, -1)]


def date_range(start: date, end: date) -> list[date]:
    if end < start:
        raise ValueError(f"end {end} is before start {start}")
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]
