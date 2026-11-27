"""Upsert rules, sanity checks and idempotence for Agmarknet price rows.

Runs against an in-memory collection (no database). The same rules are
exercised against a real MongoDB in test_agmarknet_upsert_mongo.py when
TEST_MONGO_URI is set.
"""
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.price_upsert import decide, sanity_check, upsert_prices  # noqa: E402

D = datetime(2026, 11, 19, tzinfo=timezone.utc)
TODAY = date(2026, 11, 27)
NOW = datetime(2026, 11, 27, 1, tzinfo=timezone.utc)


class FakeColl:
    """Just enough of a collection for upsert_prices."""
    def __init__(self):
        self.docs = {}
        self.bulk_calls = 0

    def find(self, q):
        ids = q["market_commodity_id"]["$in"]
        return [dict(d) for (m, dt), d in self.docs.items() if dt == q["date"] and m in ids]

    def bulk_write(self, ops, ordered=False):
        self.bulk_calls += 1
        for op in ops:
            f, u = op._filter, op._doc
            key = (f["market_commodity_id"], f["date"])
            if "$setOnInsert" in u:
                self.docs.setdefault(key, {**f, **u["$setOnInsert"]})
            else:
                self.docs[key].update(u["$set"])


def row(mc=1, mn=10, mx=30, md=20, arrival=None, endpoint="daily", d=D, state="bihar"):
    return dict(market_commodity_id=mc, date=d, state=state, market_name="m", commodity_name="c",
                source_endpoint=endpoint, min_price=mn, max_price=mx, modal_price=md, arrival_quantity=arrival)


def run(coll, rows, **kw):
    return upsert_prices(coll, rows, now=NOW, today=TODAY, **kw)


# ── sanity checks ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kw,reason", [
    (dict(mn=None), "null_price"), (dict(md=None), "null_price"), (dict(mx=None), "null_price"),
    (dict(mn=0), "zero_price"), (dict(md=0), "zero_price"),
    (dict(mn=-5), "negative_price"),
    (dict(mn=25, md=20, mx=30), "min_gt_modal"),
    (dict(mn=10, md=40, mx=30), "modal_gt_max"),
    (dict(arrival=-1), "negative_arrival"),
])
def test_sanity_rejects(kw, reason):
    assert sanity_check(row(**kw)) == reason


def test_sanity_accepts_good_and_equal_prices():
    assert sanity_check(row()) is None
    assert sanity_check(row(mn=20, md=20, mx=20)) is None


def test_bad_row_never_written_and_counted():
    c = FakeColl()
    res = run(c, [row(mn=25), row(mc=2, md=None), row(mc=3)])
    assert list(c.docs) == [(3, D)]
    assert res.total("rejected") == 2
    assert res.reject_reasons == {"min_gt_modal": 1, "null_price": 1}


def test_bad_row_never_overwrites_good_one():
    c = FakeColl()
    run(c, [row()])
    before = dict(c.docs[(1, D)])
    run(c, [row(mn=0, md=0, mx=0)])
    assert c.docs[(1, D)] == before


# ── insert / update / idempotence ────────────────────────────────────────────
def test_insert_sets_first_seen_fields():
    c = FakeColl()
    res = run(c, [row()], run_id="r1")
    d = c.docs[(1, D)]
    assert (d["revision"], d["ingested_at"], d["updated_at"], d["source_endpoint"]) == (1, NOW, NOW, "daily")
    assert res.total("inserted") == 1


def test_update_changes_values_bumps_revision_keeps_ingested_at():
    c = FakeColl()
    run(c, [row()])
    later = datetime(2026, 11, 27, 9, tzinfo=timezone.utc)
    res = upsert_prices(c, [row(mn=12, mx=35, md=22)], now=later, today=TODAY)
    d = c.docs[(1, D)]
    assert (d["min_price"], d["max_price"], d["modal_price"]) == (12, 35, 22)
    assert d["revision"] == 2 and d["ingested_at"] == NOW and d["updated_at"] == later
    assert res.total("updated") == 1


def test_running_same_fetch_twice_changes_nothing():
    c = FakeColl()
    rows = [row(), row(mc=2, mn=5, md=6, mx=7)]
    run(c, rows)
    snapshot = {k: dict(v) for k, v in c.docs.items()}
    calls = c.bulk_calls
    res = run(c, rows)
    assert c.docs == snapshot
    assert c.bulk_calls == calls          # no write issued at all
    assert res.total("unchanged") == 2 and res.total("updated") == 0


def test_null_arrival_does_not_wipe_stored_arrival():
    c = FakeColl()
    run(c, [row(arrival=120.0, endpoint="historical")])
    run(c, [row(arrival=None, endpoint="daily", d=D)])   # daily has no arrival
    assert c.docs[(1, D)]["arrival_quantity"] == 120.0


def test_duplicate_listing_date_in_batch_is_deduped_and_stable():
    c = FakeColl()
    rows = [row(mn=10, md=20, mx=30), row(mn=11, md=21, mx=31)]   # e.g. two grades, same listing
    res = run(c, rows)
    assert c.docs[(1, D)]["modal_price"] == 21 and res.total("skipped") == 1
    run(c, rows)
    assert c.docs[(1, D)]["revision"] == 1                         # no flapping on re-run


# ── historical vs daily ──────────────────────────────────────────────────────
def test_historical_wins_for_past_dates():
    c = FakeColl()
    run(c, [row(endpoint="daily", mn=10, md=20, mx=30)])
    run(c, [row(endpoint="historical", mn=12, md=22, mx=32)])
    assert c.docs[(1, D)]["modal_price"] == 22 and c.docs[(1, D)]["source_endpoint"] == "historical"
    res = run(c, [row(endpoint="daily", mn=1, md=2, mx=3)])        # daily must not undo it
    assert c.docs[(1, D)]["modal_price"] == 22
    assert res.total("skipped") == 1


def test_daily_updates_todays_rows_in_place():
    today_dt = datetime(2026, 11, 27, tzinfo=timezone.utc)
    c = FakeColl()
    run(c, [row(d=today_dt, endpoint="historical")])
    run(c, [row(d=today_dt, endpoint="daily", md=25, mx=40)])
    assert c.docs[(1, today_dt)]["modal_price"] == 25


def test_historical_over_identical_daily_row_only_retags_endpoint_once():
    c = FakeColl()
    run(c, [row(endpoint="daily")])
    run(c, [row(endpoint="historical")])
    assert c.docs[(1, D)]["source_endpoint"] == "historical" and c.docs[(1, D)]["revision"] == 2
    run(c, [row(endpoint="historical")])
    assert c.docs[(1, D)]["revision"] == 2


def test_legacy_row_without_new_fields_is_updated_and_gets_revision():
    c = FakeColl()
    c.docs[(1, D)] = dict(market_commodity_id=1, date=D, min_price=1, max_price=9, modal_price=5)
    run(c, [row(endpoint="daily")])
    assert c.docs[(1, D)]["revision"] == 2 and c.docs[(1, D)]["modal_price"] == 20


# ── dry run ──────────────────────────────────────────────────────────────────
def test_dry_run_writes_nothing_but_reports():
    c = FakeColl()
    res = run(c, [row(), row(mc=None, state="goa")], dry_run=True)
    assert c.docs == {} and c.bulk_calls == 0
    assert res.total("inserted") == 2 and len(res.planned) == 2


def test_decide_is_pure_unchanged():
    old = dict(min_price=10, max_price=30, modal_price=20, arrival_quantity=None, source_endpoint="daily")
    assert decide(old, row(), TODAY)[0] == "unchanged"


def test_dry_run_dedupes_listings_that_do_not_exist_yet():
    c = FakeColl()
    new = lambda **k: {**row(mc=None, **k), "variety": "other"}
    res = run(c, [new(mn=10, md=20, mx=30), new(mn=11, md=21, mx=31), new(state="goa")], dry_run=True)
    assert res.total("inserted") == 2 and res.total("skipped") == 1     # same listing+date twice -> one


def test_duplicate_winner_does_not_depend_on_input_order():
    a, b = row(mn=10, md=20, mx=30), row(mn=11, md=21, mx=31)
    for rows in ([a, b], [b, a]):
        c = FakeColl()
        run(c, rows)
        assert c.docs[(1, D)]["modal_price"] == 21
        res = run(c, list(reversed(rows)))
        assert res.total("updated") == 0 and c.docs[(1, D)]["revision"] == 1
