"""Per-state monitoring for Agmarknet runs: logging, warnings, optional webhook."""
from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

DROP_THRESHOLD = float(os.getenv("MONITOR_DROP_THRESHOLD", "0.5"))   # warn if > 50% below previous day
FINAL_HOUR_IST = int(os.getenv("MONITOR_FINAL_HOUR_IST", "23"))      # today's counts are only comparable late in the day
WEBHOOK_ENV = "MONITOR_WEBHOOK_URL"                                  # Slack-compatible incoming webhook; never logged


def stored_counts(price_coll, listings_coll, dates: list[date]) -> dict[tuple[str, str], int]:
    """(state, date_iso) -> number of agmarknet price rows already stored."""
    if not dates:
        return {}
    days = [datetime(d.year, d.month, d.day, tzinfo=timezone.utc) for d in dates]
    pipeline = [
        {"$match": {"date": {"$in": days}}},
        {"$lookup": {"from": listings_coll.name, "localField": "market_commodity_id",
                     "foreignField": "_id", "as": "l"}},
        {"$unwind": "$l"},
        {"$match": {"l.source_system": "agmarknet"}},
        {"$group": {"_id": {"s": "$l.state", "d": "$date"}, "n": {"$sum": 1}}},
    ]
    return {(r["_id"]["s"], r["_id"]["d"].date().isoformat()): r["n"] for r in price_coll.aggregate(pipeline)}


def previous_states(counts: dict[tuple[str, str], int], d: date) -> set[str]:
    prev = (d - timedelta(days=1)).isoformat()
    return {s for (s, day), n in counts.items() if day == prev and n > 0}


def build_report(
    *,
    fetched: dict[tuple[str, str], int],     # (state_lower, date_iso) -> records fetched
    upsert: dict | None,                      # UpsertResult.to_dict()
    previous: dict[tuple[str, str], int],    # stored counts for earlier days
    failed: dict[str, str],                   # "state@date" or "date" -> error
    suspicious: list[str],
    today: date,
    ist_hour: int,
    dry_run: bool = False,
) -> tuple[list[str], list[str]]:
    """Returns (summary_lines, warnings)."""
    rows = defaultdict(lambda: {"fetched": 0, "inserted": 0, "updated": 0, "unchanged": 0, "rejected": 0, "skipped": 0})
    for (st, d), n in fetched.items():
        rows[(st.lower(), d)]["fetched"] = n
    for r in (upsert or {}).get("by_state_date", []):
        for k in ("inserted", "updated", "unchanged", "rejected", "skipped"):
            rows[(r["state"].lower(), r["date"])][k] += r[k]

    lines = [f"{'state':<26}{'date':<12}{'fetched':>8}{'ins':>7}{'upd':>7}{'same':>7}{'rej':>6}{'skip':>6}"]
    warnings: list[str] = []
    prev_lower = {(s.lower(), d): n for (s, d), n in previous.items()}

    for (st, d), c in sorted(rows.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        lines.append(f"{st:<26}{d:<12}{c['fetched']:>8}{c['inserted']:>7}{c['updated']:>7}"
                     f"{c['unchanged']:>7}{c['rejected']:>6}{c['skipped']:>6}")
        day = date.fromisoformat(d)
        comparable = day < today or ist_hour >= FINAL_HOUR_IST
        stored = c["inserted"] + c["updated"] + c["unchanged"]
        prev_n = prev_lower.get((st, (day - timedelta(days=1)).isoformat()), 0)
        if comparable and prev_n and stored == 0:
            warnings.append(f"{st} {d}: 0 rows (previous day had {prev_n})")
        elif comparable and prev_n and stored < prev_n * (1 - DROP_THRESHOLD):
            warnings.append(f"{st} {d}: {stored} rows, {100 * (1 - stored / prev_n):.0f}% below previous day ({prev_n})")
        if c["rejected"]:
            warnings.append(f"{st} {d}: {c['rejected']} row(s) rejected by sanity checks")

    # States with data the day before that have no row at all for a reported date.
    for d in sorted({d for (_, d) in rows}):
        day = date.fromisoformat(d)
        if not (day < today or ist_hour >= FINAL_HOUR_IST):
            continue
        prev_day = (day - timedelta(days=1)).isoformat()
        present = {s for (s, dd) in rows if dd == d}
        for (s, dd), n in sorted(prev_lower.items()):
            if dd == prev_day and n > 0 and s not in present:
                warnings.append(f"{s} {d}: 0 rows, state missing (previous day had {n})")

    for key, err in failed.items():
        warnings.append(f"FAILED {key}: {err}")
    for st in suspicious:
        warnings.append(f"SUSPICIOUS {st}: 0 records after retries but had data the previous day")
    if upsert:
        for reason, n in (upsert.get("reject_reasons") or {}).items():
            warnings.append(f"rejects by reason: {reason}={n}")
    if dry_run:
        lines.insert(0, "[DRY RUN - nothing was written]")
    return lines, warnings


def emit(lines: list[str], warnings: list[str], title: str) -> None:
    """Workflow log always; webhook when MONITOR_WEBHOOK_URL is set."""
    for ln in lines:
        logger.info(ln)
    for w in warnings:
        logger.warning("MONITOR: %s", w)
    url = os.getenv(WEBHOOK_ENV, "").strip()
    if not url:
        return
    head = f"*{title}* - {len(warnings)} warning(s)"
    body = "\n".join(f"- {w}" for w in warnings[:25]) or "all states look healthy"
    if len(warnings) > 25:
        body += f"\n...and {len(warnings) - 25} more (see workflow log)"
    try:
        requests.post(url, data=json.dumps({"text": f"{head}\n{body}"}),
                      headers={"Content-Type": "application/json"}, timeout=10)
    except Exception as exc:  # noqa: BLE001 - alerting must never break the run
        logger.error("Webhook post failed: %s", type(exc).__name__)   # no URL / message: it is a secret
