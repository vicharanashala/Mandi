"""
Agmarknet jobs: run one or more dates through fetch -> normalise -> upsert -> monitor.

    daily      today's date on the daily endpoint            (intraday + end-of-day runs)
    morning    previous LOOKBACK_DAYS days, historical endpoint (~06:00 IST)
    backfill   an explicit date range (historical for past days, daily for today)

Exit code is non-zero when any date or state could not be fetched, so the
workflow is marked failed instead of looking green.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from markets.agmarknet import run2
from utils import agmarknet_monitor as monitor
from utils.agmarknet_time import date_range, lookback_dates, today_ist, IST

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "3"))


@dataclass
class JobResult:
    failed: dict = field(default_factory=dict)
    suspicious: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    fetched: dict = field(default_factory=dict)
    inserted: int = 0
    updated: int = 0
    rejected: int = 0

    @property
    def exit_code(self) -> int:
        return 1 if self.failed else 0


def endpoint_for(d: date, today: date) -> run2.Endpoint:
    """Dates older than today come from the historical endpoint."""
    return run2.daily_endpoint() if d >= today else run2.historical_endpoint()


def _db_counts(dates: list[date]) -> dict:
    from pymongo import MongoClient
    import database
    client = MongoClient(database.MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        db = client[database.DB_NAME]
        return monitor.stored_counts(db[database.PRICE_COLLECTION], db[database.MASTER_COLLECTION], dates)
    finally:
        client.close()


def run_dates(
    dates: list[date],
    *,
    dry_run: bool = False,
    today: date | None = None,
    fetch: Callable = run2.fetch_agmarknet,
    normalise: Callable | None = None,
    upload: Callable | None = None,
    previous_counts: Callable[[list[date]], dict] = _db_counts,
    title: str = "Agmarknet run",
) -> JobResult:
    if normalise is None or upload is None:
        import database
        normalise = normalise or database.normalise_all
        upload = upload or database.upload_to_mongo

    today = today or today_ist()
    ist_hour = datetime.now(IST).hour
    out = JobResult()
    run_id = uuid.uuid4().hex
    upserts: list[dict] = []

    # Stored counts for the day before each date: used to spot states that go missing.
    prev_days = sorted({d - timedelta(days=1) for d in dates})
    try:
        previous = previous_counts(prev_days)
    except Exception as exc:  # noqa: BLE001 - monitoring input only, never block the run
        logger.error("Could not read previous-day counts: %s", type(exc).__name__)
        previous = {}

    for d in dates:
        iso = d.isoformat()
        try:
            res = fetch(
                d.strftime("%d/%m/%Y"),
                endpoint_for(d, today),
                monitor.previous_states(previous, d),
            )
        except Exception as exc:  # noqa: BLE001
            out.failed[iso] = run2._redact(exc)
            logger.error("Date %s FAILED: %s", iso, out.failed[iso])
            continue

        for st, err in res.failed_states.items():
            out.failed[f"{st}@{iso}"] = err
        out.suspicious += [f"{st}@{iso}" for st in res.suspicious_states]
        for st, n in res.per_state.items():
            out.fetched[(st.lower(), iso)] = n
        if not res.records:
            if d < today and monitor.previous_states(previous, d):
                out.suspicious.append(f"ALL@{iso}")
            continue

        payload = {"agmarknet": {"success": True, "data": res.records, "endpoint": res.endpoint}}
        try:
            docs = normalise(payload)
            stats = upload(docs, run_id=run_id, dry_run=dry_run) or {}
        except Exception as exc:  # noqa: BLE001
            out.failed[f"upload@{iso}"] = run2._redact(exc)
            logger.error("Upload for %s FAILED: %s", iso, out.failed[f"upload@{iso}"])
            continue
        if stats.get("error"):
            out.failed[f"upload@{iso}"] = str(stats["error"])
        up = stats.get("agmarknet_upsert")
        if up:
            upserts.append(up)
        if dry_run:
            for action, key, old, new in (stats.get("agmarknet_planned") or [])[:20]:
                logger.info("DRY-RUN %s %s old=%s new=%s", action.upper(), key, old, new)
        elif docs:
            try:
                from review_log import save_run
                save_run(payload, docs, stats, started_at=datetime.now(timezone.utc), date_str=iso, run_id=run_id)
            except Exception:  # noqa: BLE001 - save_run is documented never to raise; belt and braces
                pass

    merged_up = {
        "by_state_date": [r for u in upserts for r in u["by_state_date"]],
        "reject_reasons": {},
    }
    for u in upserts:
        for k, n in u["reject_reasons"].items():
            merged_up["reject_reasons"][k] = merged_up["reject_reasons"].get(k, 0) + n
    out.inserted = sum(r["inserted"] for r in merged_up["by_state_date"])
    out.updated = sum(r["updated"] for r in merged_up["by_state_date"])
    out.rejected = sum(r["rejected"] for r in merged_up["by_state_date"])

    lines, out.warnings = monitor.build_report(
        fetched=out.fetched, upsert=merged_up, previous=previous,
        failed=out.failed, suspicious=out.suspicious,
        today=today, ist_hour=ist_hour, dry_run=dry_run,
    )
    monitor.emit(lines, out.warnings, f"{title}{' (dry-run)' if dry_run else ''}")
    logger.info("%s done: inserted=%d updated=%d rejected=%d failed=%d warnings=%d",
                title, out.inserted, out.updated, out.rejected, len(out.failed), len(out.warnings))
    return out


def run_daily(dry_run: bool = False) -> JobResult:
    return run_dates([today_ist()], dry_run=dry_run, title="Agmarknet daily")


def run_morning(dry_run: bool = False, days: int | None = None) -> JobResult:
    return run_dates(lookback_dates(days or LOOKBACK_DAYS), dry_run=dry_run, title="Agmarknet morning lookback")


def run_backfill(start: date, end: date, dry_run: bool = False) -> JobResult:
    return run_dates(date_range(start, end), dry_run=dry_run, title="Agmarknet backfill")
