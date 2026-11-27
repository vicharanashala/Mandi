"""State retry, failure exit code, lookback and endpoint config for the Agmarknet jobs."""
import os
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MASTER_COLLECTION", "listings")
os.environ.setdefault("PRICE_COLLECTION", "price_records")

from markets.agmarknet import job, run2  # noqa: E402
from utils.agmarknet_time import date_range, lookback_dates  # noqa: E402

EP = run2.Endpoint("daily", "rid", "SECRET-KEY-123")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    sleeps = []
    monkeypatch.setattr(run2.time, "sleep", sleeps.append)
    monkeypatch.setattr(run2, "KNOWN_STATES", ["Aaa", "Bbb", "Ccc"])
    monkeypatch.setattr(run2, "STATE_DELAY_S", 0)
    monkeypatch.setattr(run2, "ES_MAX_WINDOW", 2)                       # force the per-state path
    monkeypatch.setattr(run2, "_fetch", lambda url: {"total": 3})
    return sleeps


def rec(state):
    return {"state": state, "market": "m", "commodity": "c", "arrival_date": "19/11/2026",
            "min_price": 1, "max_price": 3, "modal_price": 2}


# ── retry / failure ──────────────────────────────────────────────────────────
def test_state_retried_3_times_with_exponential_backoff_then_recorded(monkeypatch, fast):
    calls = {"Bbb": 0}

    def fake(date_, state, ep):
        if state == "Bbb":
            calls["Bbb"] += 1
            raise TimeoutError("boom")
        return [rec(state)]
    monkeypatch.setattr(run2, "_fetch_for_state", fake)

    res = run2.fetch_agmarknet("19/11/2026", EP)
    assert calls["Bbb"] == 3
    assert list(res.failed_states) == ["Bbb"] and not res.ok
    assert len(res.records) == 2                       # the other states still came through
    assert [s for s in fast if s >= run2.STATE_RETRY_BACKOFF_S] == [5, 10]


def test_state_that_recovers_is_not_a_failure(monkeypatch):
    n = {"c": 0}

    def fake(date_, state, ep):
        if state == "Aaa" and n["c"] < 2:
            n["c"] += 1
            raise ConnectionError("reset")
        return [rec(state)]
    monkeypatch.setattr(run2, "_fetch_for_state", fake)
    res = run2.fetch_agmarknet("19/11/2026", EP)
    assert res.ok and len(res.records) == 3


def test_zero_rows_for_state_with_data_yesterday_is_retried_then_flagged(monkeypatch):
    n = {"Bbb": 0}

    def fake(date_, state, ep):
        if state == "Bbb":
            n["Bbb"] += 1
            return []
        return [rec(state)]
    monkeypatch.setattr(run2, "_fetch_for_state", fake)
    res = run2.fetch_agmarknet("19/11/2026", EP, previous_states={"bbb"})
    assert n["Bbb"] == 3 and res.suspicious_states == ["Bbb"]
    assert res.ok                                      # flagged, but not a transport failure


def test_zero_rows_without_prior_data_is_not_retried(monkeypatch):
    n = {"Bbb": 0}

    def fake(date_, state, ep):
        n["Bbb"] += state == "Bbb"
        return [] if state == "Bbb" else [rec(state)]
    monkeypatch.setattr(run2, "_fetch_for_state", fake)
    res = run2.fetch_agmarknet("19/11/2026", EP, previous_states={"aaa"})
    assert n["Bbb"] == 1 and res.suspicious_states == []


def test_job_exit_code_nonzero_when_a_state_fails_but_others_are_uploaded(monkeypatch):
    def fake_fetch(d, endpoint, prev):
        r = run2.FetchResult(date=d, endpoint=endpoint.name, records=[rec("Aaa")], per_state={"Aaa": 1})
        r.failed_states["Bbb"] = "timed out"
        return r
    uploaded = []
    out = job.run_dates(
        [date(2026, 11, 19)], today=date(2026, 11, 27), fetch=fake_fetch,
        normalise=lambda p: p["agmarknet"]["data"],
        upload=lambda docs, run_id=None, dry_run=False: uploaded.append(len(docs)) or {},
        previous_counts=lambda ds: {},
    )
    assert out.exit_code == 1 and "Bbb@2026-11-19" in out.failed
    assert uploaded == [1]                              # partial data is still saved


def test_job_exit_code_zero_when_all_ok_and_date_failure_is_nonzero():
    ok = lambda d, e, p: run2.FetchResult(date=d, endpoint=e.name, records=[rec("Aaa")], per_state={"Aaa": 1})
    common = dict(today=date(2026, 11, 27), normalise=lambda p: [1],
                  upload=lambda docs, run_id=None, dry_run=False: {}, previous_counts=lambda ds: {})
    assert job.run_dates([date(2026, 11, 19)], fetch=ok, **common).exit_code == 0

    def boom(d, e, p):
        raise RuntimeError("probe failed")
    assert job.run_dates([date(2026, 11, 19)], fetch=boom, **common).exit_code == 1


# ── lookback / backfill / endpoint choice ────────────────────────────────────
def test_lookback_is_previous_n_days_excluding_today():
    assert lookback_dates(3, today=date(2026, 11, 27)) == [date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)]
    assert lookback_dates(1, today=date(2026, 3, 1)) == [date(2026, 2, 28)]


def test_backfill_range_inclusive_and_validated():
    r = date_range(date(2026, 11, 10), date(2026, 11, 26))
    assert len(r) == 17 and r[0] == date(2026, 11, 10) and r[-1] == date(2026, 11, 26)
    with pytest.raises(ValueError):
        date_range(date(2026, 11, 26), date(2026, 11, 10))


def test_morning_run_fetches_lookback_days_on_historical_endpoint(monkeypatch):
    monkeypatch.setattr(job, "today_ist", lambda: date(2026, 11, 27))
    monkeypatch.setenv("AGMARKNET_HIST_RESOURCE_ID", "hist")
    monkeypatch.setattr(run2, "HIST_RESOURCE_ID", "hist")
    seen = []

    def fake_fetch(d, endpoint, prev):
        seen.append((d, endpoint.name))
        return run2.FetchResult(date=d, endpoint=endpoint.name)
    monkeypatch.setattr(job.run2, "fetch_agmarknet", fake_fetch)
    monkeypatch.setattr(job, "_db_counts", lambda ds: {})
    job.run_dates(lookback_dates(3, today=date(2026, 11, 27)), today=date(2026, 11, 27),
                  fetch=fake_fetch, previous_counts=lambda ds: {},
                  normalise=lambda p: [], upload=lambda *a, **k: {})
    assert seen == [("24/11/2026", "historical"), ("25/11/2026", "historical"), ("26/11/2026", "historical")]


def test_today_uses_daily_endpoint_past_uses_historical():
    t = date(2026, 11, 27)
    assert job.endpoint_for(t, t).name == "daily"
    assert job.endpoint_for(date(2026, 11, 26), t).name == "historical"


# ── secrets ──────────────────────────────────────────────────────────────────
def test_key_not_in_repr_and_redacted_from_errors():
    assert "SECRET-KEY-123" not in repr(EP)
    assert "SECRET-KEY-123" not in run2._redact(f"HTTPError for {EP.url(limit=1)}")


def test_missing_key_or_resource_id_is_a_clear_error():
    with pytest.raises(RuntimeError, match="API key"):
        run2.Endpoint("daily", "rid", "").url()
    with pytest.raises(RuntimeError, match="resource id"):
        run2.Endpoint("historical", "", "k").url()


def test_no_hardcoded_key_in_source():
    src = (Path(run2.__file__)).read_text()
    assert "579b464d" not in src


# ── date filter guard, completeness, per-endpoint filter names ───────────────
def test_fails_when_api_ignores_the_date_filter(monkeypatch):
    monkeypatch.setattr(run2, "_fetch", lambda url: {"total": 50, "records": [{"arrival_date": "27/11/2026"}]})
    with pytest.raises(RuntimeError, match="ignored the date filter"):
        run2.fetch_agmarknet("19/11/2026", EP)


def test_unlisted_states_are_reported_not_dropped(monkeypatch):
    monkeypatch.setattr(run2, "_fetch", lambda url: {"total": 3000})
    monkeypatch.setattr(run2, "_fetch_for_state", lambda d, s, e: [rec(s)])
    res = run2.fetch_agmarknet("19/11/2026", EP)
    assert "(unlisted states)" in res.failed_states and not res.ok


def test_filter_field_names_are_per_endpoint():
    seen = []
    daily = run2.Endpoint("daily", "r", "k")
    hist = run2.Endpoint("historical", "r", "k", "Arrival_Date", "State")
    for ep in (daily, hist):
        seen.append(ep.url(**{f"filters[{ep.date_field}]": "x", f"filters[{ep.state_field}]": "y"}))
    assert "filters%5Barrival_date%5D" in seen[0] and "filters%5Bstate.keyword%5D" in seen[0]
    assert "filters%5BArrival_Date%5D" in seen[1] and "filters%5BState%5D" in seen[1]


def test_historical_defaults_use_capitalised_fields():
    ep = run2.historical_endpoint()
    assert (ep.date_field, ep.state_field) == ("Arrival_Date", "State")
