"""
Agmarknet price upsert with sanity checks.

Used by database.upload_to_mongo for source_system == "agmarknet" only; other
sources keep their existing write path.

Key        : (market_commodity_id, date)  - the existing unique index.
Insert     : ingested_at (first seen), updated_at, revision=1, source_endpoint.
Update     : min/max/modal/arrival + updated_at + revision+1, only when a value
             (or the producing endpoint) actually changed => idempotent.
Rules      : - bad rows are rejected, never written (see sanity_check)
             - a null arrival never overwrites a stored one
             - the historical endpoint wins for dates older than today
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

from pymongo import UpdateOne
from pymongo.errors import BulkWriteError

VALUE_FIELDS = ("min_price", "max_price", "modal_price", "arrival_quantity")
PRICE_ONLY = ("min_price", "max_price", "modal_price")


# ─────────────────────────────────────────────
# Sanity checks
# ─────────────────────────────────────────────

def sanity_check(row: dict) -> str | None:
    """Return a reject reason, or None if the row is acceptable."""
    prices = [row.get(k) for k in PRICE_ONLY]
    if any(p is None for p in prices):
        return "null_price"
    if any(p < 0 for p in prices):
        return "negative_price"
    if any(p == 0 for p in prices):
        return "zero_price"
    mn, mx, md = prices
    if mn > md:
        return "min_gt_modal"
    if md > mx:
        return "modal_gt_max"
    arrival = row.get("arrival_quantity")
    if arrival is not None and arrival < 0:
        return "negative_arrival"
    return None


# ─────────────────────────────────────────────
# Decision logic (pure, no DB)
# ─────────────────────────────────────────────

def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 1e-9


def _day(d: datetime | date) -> date:
    return d.date() if isinstance(d, datetime) else d


def _rank(row: dict) -> tuple:
    return (row["modal_price"], row["max_price"], row["min_price"])


def decide(existing: dict | None, new: dict, today: date) -> tuple[str, dict]:
    """
    Returns (action, fields_to_set).
    action: "insert" | "update" | "unchanged" | "skipped_historical_wins"
    """
    endpoint = new.get("source_endpoint")
    if existing is None:
        return "insert", {k: new.get(k) for k in VALUE_FIELDS}

    if (
        endpoint == "daily"
        and existing.get("source_endpoint") == "historical"
        and _day(new["date"]) < today
    ):
        return "skipped_historical_wins", {}

    merged = {k: new.get(k) for k in PRICE_ONLY}
    # Never wipe a stored arrival with a missing one (daily payload has none).
    arrival = new.get("arrival_quantity")
    merged["arrival_quantity"] = arrival if arrival is not None else existing.get("arrival_quantity")

    changed = any(not _same(merged[k], existing.get(k)) for k in VALUE_FIELDS)
    endpoint_changed = bool(endpoint) and endpoint != existing.get("source_endpoint") and not (
        endpoint == "daily" and existing.get("source_endpoint") is None
    )
    if not changed and not endpoint_changed:
        return "unchanged", {}
    return "update", merged


# ─────────────────────────────────────────────
# Upsert
# ─────────────────────────────────────────────

@dataclass
class UpsertResult:
    # (state, date_iso) -> Counter of inserted/updated/unchanged/rejected/skipped
    by_state_date: dict = field(default_factory=lambda: defaultdict(Counter))
    reject_reasons: Counter = field(default_factory=Counter)
    reject_samples: list = field(default_factory=list)
    write_errors: int = 0
    planned: list = field(default_factory=list)   # (action, key, old, new) for dry-run printing

    def total(self, name: str) -> int:
        return sum(c[name] for c in self.by_state_date.values())

    def to_dict(self) -> dict:
        """JSON/BSON-safe summary (goes into upload_stats)."""
        return {
            "by_state_date": [
                {"state": st, "date": d, **{k: c[k] for k in ("inserted", "updated", "unchanged", "rejected", "skipped")}}
                for (st, d), c in sorted(self.by_state_date.items())
            ],
            "reject_reasons": dict(self.reject_reasons),
            "reject_samples": self.reject_samples,
            "write_errors": self.write_errors,
        }


def upsert_prices(
    price_coll,
    rows: Iterable[dict],
    *,
    now: datetime,
    today: date,
    run_id: str | None = None,
    dry_run: bool = False,
    chunk: int = 1000,
) -> UpsertResult:
    """
    rows: dicts with market_commodity_id (None allowed only in dry-run, for
    listings that do not exist yet), date, state, source_endpoint and the
    VALUE_FIELDS.
    """
    res = UpsertResult()

    def bump(row: dict, what: str) -> None:
        res.by_state_date[(row.get("state") or "unknown", _day(row["date"]).isoformat())][what] += 1

    # 1. sanity checks
    good: dict[tuple, dict] = {}
    for row in rows:
        reason = sanity_check(row)
        if reason:
            bump(row, "rejected")
            res.reject_reasons[reason] += 1
            if len(res.reject_samples) < 10:
                res.reject_samples.append(
                    f"{reason}: {row.get('state')}/{row.get('market_name')}/{row.get('commodity_name')} "
                    f"{_day(row['date'])} min={row.get('min_price')} max={row.get('max_price')} "
                    f"modal={row.get('modal_price')}"
                )
            continue
        # Listings that do not exist yet (dry-run only) are identified by their name key.
        ident = row.get("market_commodity_id") or (row.get("state"), row.get("market_name"),
                                                   row.get("commodity_name"), row.get("variety"))
        key = (ident, row["date"], None if row.get("market_commodity_id") else "new")
        if key in good:
            # Same listing+date twice in one batch (e.g. several grades; the listing key has no
            # grade). Keep a deterministic winner so API ordering can never cause flapping.
            bump(row, "skipped")
            if _rank(row) <= _rank(good[key]):
                continue
        good[key] = row

    # 2. load existing rows for the keys involved
    by_date: dict[datetime, list] = defaultdict(list)
    for (_, d, _), row in good.items():
        mc_id = row.get("market_commodity_id")
        if mc_id is not None:
            by_date[d].append(mc_id)
    existing: dict[tuple, dict] = {}
    for d, ids in by_date.items():
        for i in range(0, len(ids), chunk):
            for doc in price_coll.find({"date": d, "market_commodity_id": {"$in": ids[i:i + chunk]}}):
                existing[(doc["market_commodity_id"], d)] = doc

    # 3. decide
    ops = []
    for (_, d, _), row in good.items():
        mc_id = row.get("market_commodity_id")
        old = existing.get((mc_id, d)) if mc_id is not None else None
        action, values = decide(old, row, today)
        if action == "skipped_historical_wins":
            bump(row, "skipped")
            continue
        if action == "unchanged":
            bump(row, "unchanged")
            continue
        bump(row, "inserted" if action == "insert" else "updated")
        res.planned.append((action, (row.get("state"), row.get("market_name"), row.get("commodity_name"), _day(d)),
                            {k: old.get(k) for k in VALUE_FIELDS} if old else None, values))
        if dry_run or mc_id is None:
            continue
        flt = {"market_commodity_id": mc_id, "date": d}
        if action == "insert":
            ops.append(UpdateOne(flt, {"$setOnInsert": {
                **values,
                "run_id": run_id,
                "source_endpoint": row.get("source_endpoint"),
                "ingested_at": now,
                "updated_at": now,
                "revision": 1,
            }}, upsert=True))
        else:
            ops.append(UpdateOne(flt, {"$set": {
                **values,
                "run_id": run_id,
                "source_endpoint": row.get("source_endpoint") or old.get("source_endpoint"),
                "updated_at": now,
                "revision": int(old.get("revision") or 1) + 1,
            }}))

    # 4. write
    for i in range(0, len(ops), 5000):
        try:
            price_coll.bulk_write(ops[i:i + 5000], ordered=False)
        except BulkWriteError as bwe:
            res.write_errors += len(bwe.details.get("writeErrors", []))
    return res
