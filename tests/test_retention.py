"""prune_old_prices: deletes only rows older than the cutoff, in batches, and dry-run deletes nothing."""
from datetime import datetime, timedelta, timezone

import pytest

import database


class FakeColl:
    """Just enough of a pymongo collection: count_documents, find().limit(), delete_many."""

    def __init__(self, rows):
        self.rows = {r["_id"]: r for r in rows}

    def _match(self, q):
        cut = q.get("date", {}).get("$lt")
        return [r for r in self.rows.values() if cut is None or r["date"] < cut]

    def count_documents(self, q):
        return len(self._match(q))

    def find(self, q, proj=None):
        class C(list):
            def limit(self, n):
                return C(self[:n])
        return C(dict(r) for r in self._match(q))

    def delete_many(self, q):
        ids = q["_id"]["$in"]
        for i in ids:
            self.rows.pop(i, None)
        return type("R", (), {"deleted_count": len(ids)})()


NOW = datetime(2026, 12, 16, 13, 0, tzinfo=timezone.utc)


def rows():
    day = datetime(2026, 12, 16)
    # ages in days: 0, 1, 14, 15, 16, 30, 200
    return [{"_id": n, "date": day - timedelta(days=n)} for n in (0, 1, 14, 15, 16, 30, 200)]


def test_dry_run_counts_but_deletes_nothing():
    c = FakeColl(rows())
    r = database.prune_old_prices(15, dry_run=True, price_coll=c, now=NOW)
    assert (r["total"], r["older"], r["deleted"], r["cutoff"]) == (7, 3, 0, "2026-12-01")
    assert len(c.rows) == 7


def test_deletes_only_rows_before_the_cutoff():
    c = FakeColl(rows())
    r = database.prune_old_prices(15, dry_run=False, price_coll=c, now=NOW)
    assert r["deleted"] == 3
    assert sorted(c.rows) == [0, 1, 14, 15]  # the row exactly 15 days old is kept


def test_batches_still_delete_everything_old():
    c = FakeColl(rows())
    assert database.prune_old_prices(15, dry_run=False, price_coll=c, now=NOW, batch=1)["deleted"] == 3


def test_rejects_zero_days():
    with pytest.raises(ValueError):
        database.prune_old_prices(0, price_coll=FakeColl([]))


# ---- the hook that runs at the end of a scrape (main.apply_retention) ----

def _hook(monkeypatch, env, stats, boom=False):
    import main
    calls = []

    def fake_prune(days, dry_run=True, **kw):
        calls.append((days, dry_run))
        if boom:
            raise RuntimeError("not authorized to delete")
        return {"deleted": 1}

    monkeypatch.setattr(main, "prune_old_prices", fake_prune)
    monkeypatch.delenv("RETENTION_DAYS", raising=False)
    if env is not None:
        monkeypatch.setenv("RETENTION_DAYS", env)
    return main.apply_retention(stats), calls


def test_hook_off_when_not_set(monkeypatch):
    assert _hook(monkeypatch, None, {"price_upserted": 5000}) == (None, [])


@pytest.mark.parametrize("value", ["", "0", "-3"])
def test_hook_off_for_empty_zero_or_negative(monkeypatch, value):
    assert _hook(monkeypatch, value, {"price_upserted": 5000})[1] == []


def test_hook_deletes_for_real_when_enabled(monkeypatch):
    result, calls = _hook(monkeypatch, "15", {"price_upserted": 5000})
    assert calls == [(15, False)] and result == {"deleted": 1}


def test_hook_skipped_when_the_run_saved_no_prices(monkeypatch):
    assert _hook(monkeypatch, "15", {"price_upserted": 0})[1] == []
    assert _hook(monkeypatch, "15", {"price_upserted": 0, "price_matched": 0})[1] == []
    assert _hook(monkeypatch, "15", {})[1] == []


def test_hook_runs_on_a_rerun_that_only_updated_existing_rows(monkeypatch):
    # Nothing new inserted, but 31,113 existing rows were matched: a healthy run.
    result, calls = _hook(monkeypatch, "15", {"price_upserted": 0, "price_matched": 31113})
    assert calls == [(15, False)] and result == {"deleted": 1}


def test_hook_never_raises(monkeypatch):
    result, calls = _hook(monkeypatch, "15", {"price_upserted": 5000}, boom=True)
    assert calls == [(15, False)] and result is None


def test_hook_bad_value_does_not_crash(monkeypatch):
    assert _hook(monkeypatch, "fifteen", {"price_upserted": 5000}) == (None, [])
