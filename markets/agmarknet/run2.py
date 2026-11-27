"""
run2.py
=======
Agmarknet price-arrival scraper using the data.gov.in open API.

Resource
--------
ID   : 9ef84268-d588-465a-a308-a864a43d0070
Title: Current Daily Price of Various Commodities from Various Markets (Mandi)
URL  : https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070

API hard limit (Elasticsearch max_result_window)
-------------------------------------------------
The backend enforces:  offset + limit  <=  10 000

Fetching everything
-------------------
A single unfiltered query is limited to 10 000 records.  To retrieve the
full dataset (e.g. ~15 000+ records on busy days) we split by state:

    1. Probe the API (no filter) to get the global total and the list of
       states present in the response.
    2. For each state, paginate independently (each state has < 10 000
       records) and collect all its records.
    3. Merge the per-state lists into a single flat result.

Record schema (new API – lowercase field names)
-----------------------------------------------
{
    "state":        "Andhra Pradesh",
    "district":     "Prakasam",
    "market":       "Santhamaguluru APMC",
    "commodity":    "Maize",
    "variety":      "Hybrid",
    "grade":        "FAQ",
    "arrival_date": "30/07/2026",
    "min_price":    2400,
    "max_price":    2400,
    "modal_price":  2400
}
"""

import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date as date_type
from typing import Any
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

RESOURCE_ID = os.getenv(
    "AGMARKNET_RESOURCE_ID",
    "9ef84268-d588-465a-a308-a864a43d0070",   # daily (current-day) resource; not a secret
)
# Secrets come from the environment only. Never commit a key here.
API_KEY = os.getenv("DATA_GOV_IN_API_KEY", "")

# Historical endpoint (same API, different resource). Required only when the
# historical client is used.
# Default: data.gov.in "Variety-wise Daily Market Prices Data of Commodity" (public id, holds past
# dates; capitalised field names, no arrival quantity). Override to use another resource.
HIST_RESOURCE_ID = os.getenv("AGMARKNET_HIST_RESOURCE_ID", "35985678-0d79-46b4-9ed6-6f13308a1d24")
HIST_DATE_FIELD = os.getenv("AGMARKNET_HIST_DATE_FIELD", "Arrival_Date")
HIST_STATE_FIELD = os.getenv("AGMARKNET_HIST_STATE_FIELD", "State")
HIST_API_KEY = os.getenv("AGMARKNET_HIST_API_KEY", "")   # falls back to DATA_GOV_IN_API_KEY
API_BASE_URL = os.getenv("AGMARKNET_BASE_URL", "https://api.data.gov.in/resource")

# Per-state retry (on top of the HTTP-level retries inside _fetch()).
STATE_RETRIES: int = int(os.getenv("AGMARKNET_STATE_RETRIES", "3"))
STATE_RETRY_BACKOFF_S: float = float(os.getenv("AGMARKNET_STATE_RETRY_BACKOFF", "5"))

# Elasticsearch hard ceiling: offset + limit must NOT exceed ES_MAX_WINDOW.
# Requests violating this return a query_phase_execution_exception error.
ES_MAX_WINDOW: int = 10_000
PAGE_SIZE: int = min(int(os.getenv("AGMARKNET_PAGE_SIZE", "10000")), ES_MAX_WINDOW)

# Seconds to sleep between consecutive state fetches to avoid API rate-limiting.
# Increase this if you observe silent empty responses after heavy traffic.
STATE_DELAY_S: float = float(os.getenv("AGMARKNET_STATE_DELAY", "0.5"))

# HTTP request timeouts (seconds).  Cloud Run / GHA paths to data.gov.in are
# flaky (RemoteDisconnected / connection aborted); keep these generous.
HTTP_CONNECT_TIMEOUT: float = float(os.getenv("AGMARKNET_CONNECT_TIMEOUT", "30"))
HTTP_READ_TIMEOUT: float    = float(os.getenv("AGMARKNET_READ_TIMEOUT",    "180"))

# Retry settings for _fetch() — applied to every individual HTTP call.
# Defaults are tuned for Cloud Run where api.data.gov.in often closes
# the socket before sending a response.
HTTP_MAX_RETRIES: int         = int(os.getenv("AGMARKNET_HTTP_RETRIES",   "8"))
HTTP_BACKOFF_BASE: float      = float(os.getenv("AGMARKNET_BACKOFF_BASE", "10"))  # seconds

# Complete list of every Indian state / UT that can appear in this API.
# We iterate all of them unconditionally so no state is ever silently missed,
# even if it falls beyond the ES_MAX_WINDOW in an unfiltered sort order.
# States absent for a given date are detected via a cheap limit=1 probe
# (returns total=0) and skipped without downloading any records.
KNOWN_STATES: list[str] = [
    "Andaman and Nicobar",
    "Andhra Pradesh",
    "Arunachal Pradesh",
    "Assam",
    "Bihar",
    "Chandigarh",
    "Chattisgarh",
    "Dadra and Nagar Haveli",
    "Daman and Diu",
    "Goa",
    "Gujarat",
    "Haryana",
    "Himachal Pradesh",
    "Jammu and Kashmir",
    "Jharkhand",
    "Karnataka",
    "Keralam",
    "Lakshadweep",
    "Madhya Pradesh",
    "Maharashtra",
    "Manipur",
    "Meghalaya",
    "Mizoram",
    "NCT of Delhi",
    "Nagaland",
    "Odisha",
    "Pondicherry",
    "Punjab",
    "Rajasthan",
    "Sikkim",
    "Tamil Nadu",
    "Telangana",
    "Tripura",
    "Uttar Pradesh",
    "Uttarakhand",
    "West Bengal",
]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"(api-key=)[^&\s'\"]+", re.IGNORECASE)


def _redact(text: object) -> str:
    """Strip API keys from any text before it is logged or raised."""
    return _KEY_RE.sub(r"\1***", str(text))


@dataclass(frozen=True)
class Endpoint:
    """One data.gov.in resource. ``name`` is stored on each row ("daily"/"historical")."""
    name: str
    resource_id: str
    api_key: str = field(repr=False, default="")   # repr=False: never printed
    date_field: str = "arrival_date"               # filter field names differ per resource
    state_field: str = "state.keyword"             # (a wrong name is silently ignored by the API)

    def url(self, **params: Any) -> str:
        if not self.api_key:
            raise RuntimeError(
                f"No API key configured for the {self.name} endpoint "
                "(set DATA_GOV_IN_API_KEY / AGMARKNET_HIST_API_KEY)."
            )
        if not self.resource_id:
            raise RuntimeError(f"No resource id configured for the {self.name} endpoint.")
        query = {"api-key": self.api_key, "format": "json", **params}
        return f"{API_BASE_URL}/{self.resource_id}?{urlencode(query)}"


def daily_endpoint() -> Endpoint:
    return Endpoint("daily", RESOURCE_ID, API_KEY)


def historical_endpoint() -> Endpoint:
    return Endpoint("historical", HIST_RESOURCE_ID, HIST_API_KEY or API_KEY,
                    HIST_DATE_FIELD, HIST_STATE_FIELD)


@dataclass
class FetchResult:
    """Outcome of one date fetch, including what went wrong."""
    date: str
    endpoint: str
    records: list = field(default_factory=list)
    per_state: dict = field(default_factory=dict)     # api state name -> record count
    failed_states: dict = field(default_factory=dict)  # state -> error text (hard failures)
    suspicious_states: list = field(default_factory=list)  # 0 rows but had data the day before

    @property
    def ok(self) -> bool:
        return not self.failed_states


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _backoff_seconds(attempt: int, *, connection_drop: bool = False) -> float:
    """
    Exponential backoff with jitter.

    Connection drops (RemoteDisconnected / Connection aborted) get a longer
    base wait — data.gov.in often recovers only after tens of seconds when
    hit from cloud egress IPs.
    """
    base = HTTP_BACKOFF_BASE * (2 if connection_drop else 1)
    wait = base * (2 ** (attempt - 1))
    # Cap so a single call cannot stall the whole cron for > ~3 minutes.
    wait = min(wait, 120.0)
    jitter = random.uniform(0, min(5.0, wait * 0.25))
    return wait + jitter


def _is_connection_drop(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "remotedisconnected",
            "connection aborted",
            "connection reset",
            "broken pipe",
            "timed out",
            "temporarily unavailable",
        )
    )


def _fetch(url: str) -> dict[str, Any]:
    """
    Perform a GET request and return parsed JSON.

    Retries up to HTTP_MAX_RETRIES times with exponential backoff + jitter on
    transient errors (timeout, RemoteDisconnected, connection reset, 5xx).
    Each attempt uses a fresh Session with Connection: close so a half-closed
    keep-alive socket cannot poison the next try — common on Cloud Run when
    api.data.gov.in aborts mid-handshake.

    Timeouts (configurable via env)
    --------------------------------
    AGMARKNET_CONNECT_TIMEOUT : default 30 s
    AGMARKNET_READ_TIMEOUT    : default 180 s
    AGMARKNET_HTTP_RETRIES    : default 8
    AGMARKNET_BACKOFF_BASE    : default 10 s
    """
    last_exc: Exception | None = None

    for attempt in range(1, HTTP_MAX_RETRIES + 1):
        session: requests.Session | None = None
        try:
            # Fresh TCP connection every attempt — avoids reuse of sockets that
            # data.gov.in already closed without a response.
            session = requests.Session()
            resp = session.get(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Connection": "close",
                    "Accept-Encoding": "gzip, deflate",
                },
                timeout=(HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT),
            )
            resp.raise_for_status()

            if not resp.text.strip():
                raise ValueError("API returned an empty response body")

            data: dict[str, Any] = resp.json()

            # Surface Elasticsearch window-exceeded errors in the JSON payload
            msg = data.get("message", "")
            if isinstance(msg, str) and "Result window is too large" in msg:
                raise RuntimeError(
                    f"Elasticsearch max_result_window exceeded (offset + limit > {ES_MAX_WINDOW}). "
                    "Reduce PAGE_SIZE or add a state/commodity filter."
                )
            return data

        except RuntimeError:
            # Non-retryable (ES window, HTTP 4xx already wrapped, etc.)
            raise

        except requests.exceptions.HTTPError as exc:
            last_exc = exc
            status = exc.response.status_code if exc.response is not None else None
            # Do not burn the full retry budget on permanent client errors.
            if status is not None and 400 <= status < 500 and status != 429:
                raise RuntimeError(
                    f"Agmarknet HTTP {status} (non-retryable): {_redact(exc)}"
                ) from exc
            wait = _backoff_seconds(attempt, connection_drop=status == 429)
            logger.warning(
                "HTTP %s on attempt %d/%d — sleeping %.1f s before retry.",
                status, attempt, HTTP_MAX_RETRIES, wait,
            )
            time.sleep(wait)

        except (requests.exceptions.Timeout, requests.exceptions.RequestException, ValueError) as exc:
            last_exc = exc
            drop = _is_connection_drop(exc)
            wait = _backoff_seconds(attempt, connection_drop=drop)
            logger.warning(
                "HTTP error on attempt %d/%d (%s) — sleeping %.1f s before retry.",
                attempt, HTTP_MAX_RETRIES, _redact(exc), wait,
            )
            time.sleep(wait)

        finally:
            if session is not None:
                session.close()

    raise RuntimeError(
        f"All {HTTP_MAX_RETRIES} HTTP attempts failed. Last error: {_redact(last_exc)}"
    )


# Keep the old name as an alias so any external callers aren't broken.
_fetch_via_curl = _fetch


def _to_dd_mm_yyyy(date_str: str | None) -> str:
    """
    Accept YYYY-MM-DD or DD/MM/YYYY and always return DD/MM/YYYY.
    Falls back to today if date_str is None or empty.
    """
    if not date_str:
        return date_type.today().strftime("%d/%m/%Y")

    date_str = date_str.strip()

    if "/" in date_str:       # already DD/MM/YYYY
        return date_str

    if "-" in date_str:       # YYYY-MM-DD  ->  DD/MM/YYYY
        parts = date_str.split("-")
        if len(parts) == 3:
            return f"{parts[2]}/{parts[1]}/{parts[0]}"

    return date_str           # fallback: return as-is


# ---------------------------------------------------------------------------
# Per-state pagination helper
# ---------------------------------------------------------------------------

def _fetch_for_state(
    arrival_date: str,
    state: str,
    endpoint: Endpoint,
) -> list[dict[str, Any]]:
    """
    Fetch all records for a single state on a given date.

    Raises on HTTP/timeouts (a hard failure). Returns [] when the API reports
    zero records, so callers can tell "failed" from "empty".
    """
    base = {
        f"filters[{endpoint.date_field}]": arrival_date,
        f"filters[{endpoint.state_field}]": state,
    }
    probe = _fetch(endpoint.url(limit=1, offset=0, **base))
    state_total: int = int(probe.get("total", 0))
    if state_total == 0:
        return []

    state_records: list[dict[str, Any]] = []
    offset = 0
    while True:
        remaining_window = ES_MAX_WINDOW - offset
        if remaining_window <= 0:
            logger.warning(
                "  State %s: ES window reached at offset=%d (%d/%d records collected).",
                state, offset, len(state_records), state_total,
            )
            break
        batch_size = min(PAGE_SIZE, remaining_window)
        response = _fetch(endpoint.url(limit=batch_size, offset=offset, **base))
        batch: list[dict[str, Any]] = response.get("records", [])

        # API says there is data but returned none: transient, raise so the
        # state-level retry loop backs off and tries again.
        if not batch and len(state_records) < state_total:
            raise ValueError(
                f"API returned 0 records for state '{state}' at offset={offset} "
                f"but total={state_total} (likely rate-limited)"
            )
        state_records.extend(batch)
        if not batch or len(state_records) >= state_total:
            break
        offset += len(batch)
    return state_records


def _fetch_state_with_retry(
    arrival_date: str,
    state: str,
    endpoint: Endpoint,
    had_data_before: bool,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """
    Up to STATE_RETRIES attempts with exponential backoff.

    Returns (records, error, suspicious):
      error       - set when every attempt raised (HTTP error / timeout).
      suspicious  - True when the state returned 0 rows on every attempt but
                    had data the previous day. This is NOT an error.
    """
    last_error: str | None = None
    for attempt in range(1, STATE_RETRIES + 1):
        try:
            records = _fetch_for_state(arrival_date, state, endpoint)
            last_error = None
        except Exception as exc:  # noqa: BLE001 - classify, then retry
            last_error = _redact(exc)
            logger.warning(
                "  State %s attempt %d/%d failed: %s", state, attempt, STATE_RETRIES, last_error
            )
            records = []
        else:
            if records or not had_data_before:
                return records, None, False
            logger.warning(
                "  State %s returned 0 rows but had data the previous day (attempt %d/%d).",
                state, attempt, STATE_RETRIES,
            )
        if attempt < STATE_RETRIES:
            time.sleep(STATE_RETRY_BACKOFF_S * (2 ** (attempt - 1)))

    if last_error is not None:
        return [], last_error, False
    return [], None, True


# ---------------------------------------------------------------------------
# Public scraper functions
# ---------------------------------------------------------------------------

def fetch_agmarknet(
    date: str | None = None,
    endpoint: Endpoint | None = None,
    previous_states: set[str] | None = None,
) -> FetchResult:
    """
    Fetch all records for ``date`` from ``endpoint`` and report failures.

    Never skips a failed state silently: failures are returned in
    ``FetchResult.failed_states`` and the caller must act on them.
    Raises RuntimeError only when the date-level probe itself fails.

    ``previous_states``: lower-case names of states that had data the day
    before; an empty result for one of them is retried and then flagged.
    """
    endpoint = endpoint or daily_endpoint()
    previous_states = {s.lower() for s in (previous_states or set())}
    if not date:
        from utils.agmarknet_time import today_ist
        date = today_ist().strftime("%d/%m/%Y")      # Agmarknet dates are Indian calendar dates
    arrival_date = _to_dd_mm_yyyy(date)
    result = FetchResult(date=arrival_date, endpoint=endpoint.name)
    logger.info("Fetching Agmarknet (%s) data for date: %s", endpoint.name, arrival_date)

    date_filter = {f"filters[{endpoint.date_field}]": arrival_date}
    try:
        count_resp = _fetch(endpoint.url(limit=1, offset=0, **date_filter))
    except Exception as exc:
        raise RuntimeError(
            f"Failed to probe Agmarknet ({endpoint.name}) for {arrival_date}: {_redact(exc)}"
        ) from exc

    total: int = int(count_resp.get("total", 0))
    if total == 0:
        logger.warning("No records found for %s (%s endpoint)", arrival_date, endpoint.name)
        return result

    # The daily resource ignores the date filter for past dates (it always returns the
    # current day), and a wrongly-cased filter name is ignored too. Never load rows
    # that are not for the date that was asked for.
    sample = (count_resp.get("records") or [{}])[0]
    got = sample.get("arrival_date") or sample.get("Arrival_Date")
    if got and got != arrival_date:
        raise RuntimeError(
            f"{endpoint.name} endpoint ignored the date filter: asked {arrival_date}, got {got}"
        )

    if total <= ES_MAX_WINDOW:
        full = _fetch(endpoint.url(limit=total, offset=0, **date_filter))
        result.records = full.get("records", [])
        for rec in result.records:
            st = rec.get("state") or rec.get("State") or "unknown"
            result.per_state[st] = result.per_state.get(st, 0) + 1
        logger.info("Agmarknet %s fetch for %s: %d record(s) (single page)",
                    endpoint.name, arrival_date, len(result.records))
        return result

    for i, state in enumerate(KNOWN_STATES):
        if i > 0:
            time.sleep(STATE_DELAY_S)
        records, error, suspicious = _fetch_state_with_retry(
            arrival_date, state, endpoint, state.lower() in previous_states
        )
        if error is not None:
            result.failed_states[state] = error
            logger.error("State '%s' FAILED after %d attempts: %s", state, STATE_RETRIES, error)
            continue
        if suspicious:
            result.suspicious_states.append(state)
        result.per_state[state] = len(records)
        result.records.extend(records)

    missing = total - len(result.records)
    if not result.failed_states and missing > max(20, total // 500):
        # Every listed state succeeded but rows are unaccounted for: a state name we do
        # not list. Fail loudly rather than load a partial day.
        result.failed_states["(unlisted states)"] = f"fetched {len(result.records)} of {total} rows"
    logger.info(
        "Agmarknet %s fetch for %s: %d record(s) (per-state, expected ~%d, %d failed state(s))",
        endpoint.name, arrival_date, len(result.records), total, len(result.failed_states),
    )
    return result


def agmarknet(date: str | None = None, endpoint: Endpoint | None = None) -> list[dict[str, Any]]:
    """
    Backwards-compatible wrapper returning only the records.

    Failed states are logged at ERROR and are NOT visible to this caller; new
    code should use ``fetch_agmarknet`` and check ``FetchResult.failed_states``.
    """
    return fetch_agmarknet(date, endpoint).records


# ---------------------------------------------------------------------------
# Entry point (standalone test)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Pipeline options (--backfill START END, --dry-run, ...) live in main.py;
    # delegate so `python -m markets.agmarknet.run2 --backfill A B` works.
    import sys
    if any(a.startswith("--") for a in sys.argv[1:]):
        import main as _main
        _main.main()
    else:
        data = agmarknet()
        print(json.dumps(data[:5], indent=2))
        print(f"\n Total records fetched: {len(data)}")
