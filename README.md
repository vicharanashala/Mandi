# 🌾 Indian APMC Mandi Intelligence & Universal Scraper Pipeline

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MongoDB](https://img.shields.io/badge/MongoDB-4.4+-green.svg)](https://www.mongodb.com/)
[![Playwright](https://img.shields.io/badge/Playwright-Chromium-red.svg)](https://playwright.dev/)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP-purple.svg)](https://modelcontextprotocol.io/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)](https://www.docker.com/)

An enterprise-grade, distributed web scraping, data normalization, entity resolution, and dimensional modeling pipeline designed to ingest, harmonize, and store agricultural produce price and arrival data across India's network of APMC (*Agricultural Produce Market Committee*) mandis.

This system ingests data from central government feeds (**Agmarknet / data.gov.in**) and state-specific agricultural marketing board portals (**Karnataka, Maharashtra, Meghalaya, Nagaland, Punjab, Uttar Pradesh, Andhra Pradesh**), normalizes heterogeneous schemas into a unified dimensional star-schema on **MongoDB**, resolves messy vernacular and geographical entities, detects database anomalies, and exposes support operations via a **Model Context Protocol (MCP)** server.

---

> **Branch `feat/catalog-v2` — v2 data model.** On this branch the scraper no longer guesses which crop or
> mandi a name means. Names are matched only through person-approved links (`crop_names`, `mandi_names`,
> `states`); new names are stored as *pending* and get no crop or mandi until someone approves them on the
> review website. Listings live in `listings` (same `_id`s as v1 `markets_commodities`); prices point only at
> their listing. See [v2 data model](#-v2-data-model-branch-featcatalog-v2) below.

## 📑 Table of Contents

1. [Architectural Overview](#-architectural-overview)
2. [End-to-End Execution Flow & Concurrency](#-end-to-end-execution-flow--concurrency)
3. [Integrated Data Sources & Scraper Engineering](#-integrated-data-sources--scraper-engineering)
4. [Database Architecture & Data Modeling](#-database-architecture--data-modeling)
5. [Entity Resolution & Cleansing Subsystems](#-entity-resolution--cleansing-subsystems)
6. [Data Integrity & Anomaly Auditing Engine](#-data-integrity--anomaly-auditing-engine)
7. [Model Context Protocol (MCP) Zoho Desk Server](#-model-context-protocol-mcp-zoho-desk-server)
8. [Installation & Environment Setup](#-installation--environment-setup)
9. [CLI Usage & Operating Instructions](#-cli-usage--operating-instructions)
10. [Docker Containerization & Cloud Deployment](#-docker-containerization--cloud-deployment)
11. [Repository Structure](#-repository-structure)

---

## 🏛️ Architectural Overview

```mermaid
flowchart TD
    subgraph DataSources["External Data Portals & Feeds"]
        AGM["Agmarknet National API<br/>(data.gov.in REST)"]
        KA["Karnataka KRAMA<br/>(Playwright Headless)"]
        MH["Maharashtra MSAMB<br/>(HTTP REST JSON/HTML)"]
        MEG["Meghalaya MEGAMB<br/>(ASP.NET Postback Grid)"]
        NAG["Nagaland CommodityOnline<br/>(Playwright Headless)"]
        PB["Punjab eMandikaran<br/>(REST API)"]
        UP["UP Krishi Vipran<br/>(Concurrent HTTP POST)"]
        AP["Andhra Pradesh eMarket<br/>(REST API + Coordinates)"]
    end

    subgraph ScraperEngine["Scraper & Orchestration Layer (main.py)"]
        O_AGM["step2_scrape_agmarknet()"]
        O_OTH["step3_scrape_other_markets()<br/>(run_all_scrapers)"]
        MERGE["step4_merge()<br/>Checkpoint to final_data.json"]
    end

    subgraph ResolutionLayer["Normalization & Entity Resolution (database.py)"]
        NORM["normalise_all()<br/>State-Specific Normalizers"]
        GEO["get_market_id()<br/>available_mandi"]
        CROP["get_commodity_alias_lookup_id()<br/>commodity_alias_lookup"]
        SPLIT["split_document()<br/>Master vs Fact Split"]
    end

    subgraph MongoDBStorage["MongoDB Dimensional Storage"]
        COLL_MC[("markets_commodities<br/>(Master / Dimension)")]
        COLL_PR[("price_records<br/>(Fact / Time-Series)")]
        COLL_MANDI[("available_mandi<br/>(2dsphere Geo Master)")]
        COLL_CROP[("commodity_alias_lookup<br/>(Crop & Alias Master)")]
    end

    AGM --> O_AGM
    KA & MH & MEG & NAG & PB & UP & AP --> O_OTH
    O_AGM & O_OTH --> MERGE
    MERGE --> NORM
    NORM <--> GEO
    NORM <--> CROP
    GEO <--> COLL_MANDI
    CROP <--> COLL_CROP
    NORM --> SPLIT
    SPLIT -->|Upsert Dimension| COLL_MC
    SPLIT -->|Insert Fact Series| COLL_PR
```

---

## ⚡ End-to-End Execution Flow & Concurrency

The master orchestrator [`main.py`](file:///home/kishar/uni_scrapper/uni_scrapper/main.py) manages a non-blocking asynchronous pipeline leveraging Python's `asyncio` event loop and thread-pool executors:

```mermaid
sequenceDiagram
    autonumber
    participant CLI as CLI / Cloud Run Trigger
    participant Main as main.py (Orchestrator)
    participant Agmarknet as markets/agmarknet/run2.py
    participant OtherMarkets as markets/othermarkets/run.py
    participant DB as database.py
    participant Mongo as MongoDB Cluster

    CLI->>Main: run_pipeline(date_str, skip_agmarknet)
    Note over Main: Parallel Execution via asyncio.gather()
    par Scrape Agmarknet
        Main->>Agmarknet: agmarknet(date_str) [HTTP / curl]
        Agmarknet-->>Main: list[raw_agmarknet_records]
    and Scrape Other States
        Main->>OtherMarkets: run_all_scrapers(date_str)
        note over OtherMarkets: Playwright (KA, NAG) + Requests (MH, MEG, PB, UP, AP)
        OtherMarkets-->>Main: dict[state -> {success, data}]
    end
    Main->>Main: step4_merge() -> Combine all feeds
    Main->>Main: step5_save_json("final_data.json")
    Main->>DB: normalise_all(merged_payload)
    DB->>Mongo: In-Memory Cached Entity Resolution (Mandis & Crops)
    DB->>DB: split_document() -> (master_doc, price_doc)
    DB->>Mongo: Bulk upsert markets_commodities ($setOnInsert)
    DB->>Mongo: Single-query batch resolution of master _ids ($or)
    DB->>Mongo: Bulk upsert price_records ($set by composite key)
    Main->>CLI: Summary table & execution metrics logged
```

---

## 🌐 Integrated Data Sources & Scraper Engineering

Every mandi portal presents unique technical requirements, ranging from anti-bot mechanisms, ASP.NET postback state-machines, and dynamic JavaScript rendering to rate-limited Elasticsearch backends:

| Source / Region | Target URL | Protocol & Ingestion Method | Concurrency / Driver | Key Characteristics & Parsing Logic |
| :--- | :--- | :--- | :--- | :--- |
| **Agmarknet (National)** | `api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070` | REST API / HTTPS JSON | `requests.Session` + `curl` fallback | Handles 10,000 Elasticsearch window limit via state-partitioned pagination across 36 States/UTs with exponential backoff. |
| **Karnataka** | `krama.karnataka.gov.in/Reports/Main_rep` | ASP.NET WebForms HTML | Playwright Headless Chromium | Automates date entry, radio selection, and "All" pagination button with a 3-tier navigation fallback (`domcontentloaded` &rarr; `load` &rarr; `commit`). |
| **Maharashtra** | `msamb.com/ApmcDetail/DataGridBind` | HTTP GET / JSON-wrapped HTML | `requests` (Threaded) | Iterates all APMC codes defined in `utils/maharashtra.py` with custom ASP.NET session tokens and extracts HTML tables via BeautifulSoup. |
| **Meghalaya** | `megamb.gov.in/Public/MegambDailyReport.aspx` | ASP.NET Postback Grid | `requests.Session` + BeautifulSoup | State-machine extractor maintaining `__VIEWSTATE`, `__EVENTVALIDATION`, and stepping through `Page$Next` links. |
| **Nagaland** | `commodityonline.com/mandiprices/state/nagaland` | Dynamic HTML | Playwright Headless Chromium | Headless browser rendering DOM, stripping advertisement/social columns (e.g. Telegram share links), and extracting table matrices. |
| **Punjab** | `api.emandikaran-pb.in/CommonMasterDataAPI/getDailyArrival` | REST API / HTTPS JSON | `requests` (Threaded) | Path-parameterized date-range endpoint; maps localized market keys (`BranchName` &rarr; `Market`). |
| **Uttar Pradesh** | `upkrishivipran.in/Default.aspx/GetHomeCenterBhavDetails` | HTTP POST JSON | `httpx.AsyncClient` + `asyncio.Semaphore(30)` | Asynchronously evaluates the Cartesian product of Mandi Centers (`up_mandi_code`) and Commodity Groups (`up_product_category`). |
| **Andhra Pradesh** | `agriculture.ap.gov.in/staging/api/emarket/getMarketPriceData` | HTTP POST REST API | `requests` (Threaded) | Submits millisecond unix timestamp range payloads and extracts multi-tiered location UUIDs, commodity maps, and Geo coordinates. |

### Technical Deep-Dive: Agmarknet Elasticsearch Pagination Engine

The national feed endpoint enforces a strict Elasticsearch limit: `offset + limit <= 10,000`. On peak trading days with 15,000+ national records, an unfiltered query crashes with a `query_phase_execution_exception`.

[`markets/agmarknet/run2.py`](file:///home/kishar/uni_scrapper/uni_scrapper/markets/agmarknet/run2.py) resolves this via an intelligent state-partitioning algorithm:
1. **Probe Phase**: Dispatches a lightweight `limit=1` request to inspect total national volume.
2. **Dynamic Strategy Selection**:
   - If `total <= 10,000`, downloads the full payload in a single bulk request.
   - If `total > 10,000`, iterates through `KNOWN_STATES` (all 36 Indian states & union territories).
3. **State Scoped Pagination**: For each state, performs a `limit=1` probe. If records exist, paginates in chunks of `PAGE_SIZE` (default 10,000) using URL-encoded state filters (`filters[state.keyword]=...`).
4. **Resilience & Egress Recovery**: Handles flaky cloud egress connections (common on Google Cloud Run and GitHub Actions) with `HTTP_MAX_RETRIES=8`, connection drop detection (`RemoteDisconnected`, `ConnectionResetError`), and randomized exponential backoff with jitter.

---

## 🗄️ Database Architecture & Data Modeling

The MongoDB schema uses a **Normalized Dimensional Star-Schema** separating static dimensional metadata from high-frequency time-series price facts.

```
                    ┌──────────────────────────────────────────────┐
                    │               available_mandi                │
                    ├──────────────────────────────────────────────┤
                    │ _id : ObjectId                               │
                    │ name : string                                │
                    │ state : string                               │
                    │ district : string                            │
                    │ postcode : string                            │
                    │ aliases : array[string]                      │
                    │ location : Point [lon, lat] (2dsphere)       │
                    └──────────────────────┬───────────────────────┘
                                           │ 1:N
                                           ▼
┌──────────────────────────────┐ 1:N  ┌──────────────────────────────────────────────┐
│   commodity_alias_lookup     ├─────►│             markets_commodities              │
├──────────────────────────────┤      ├──────────────────────────────────────────────┤
│ _id : ObjectId               │      │ _id : ObjectId (PK)                          │
│ crop_master_id : string      │      │ source_system : string                       │
│ canonical_name : string      │      │ state : string                               │
│ aliases : array[string]      │      │ market_name : string                         │
│ confidence : double          │      │ market_id : ObjectId (FK -> available_mandi) │
│ source_tags : array[string]  │      │ commodity_alias_lookup_id : ObjectId (FK)    │
└──────────────────────────────┘      │ commodity_name : string                      │
                                      │ variety : string                             │
                                      │ grade : string                               │
                                      └──────────────────────┬───────────────────────┘
                                                             │ 1:N
                                                             ▼
                                      ┌──────────────────────────────────────────────┐
                                      │                price_records                 │
                                      ├──────────────────────────────────────────────┤
                                      │ _id : ObjectId (PK)                          │
                                      │ market_commodity_id : ObjectId (FK -> MC)    │
                                      │ market_id : ObjectId (Denormalized FK)       │
                                      │ commodity_alias_lookup_id : ObjectId (FK)    │
                                      │ date : Date (UTC BSON)                       │
                                      │ arrival_quantity : double (Tonnes/Quintals)  │
                                      │ min_price : double (Rs / Quintal)            │
                                      │ max_price : double (Rs / Quintal)            │
                                      │ modal_price : double (Rs / Quintal)          │
                                      │ ingested_at : string / Date                  │
                                      └──────────────────────────────────────────────┘
```

### 1. `markets_commodities` (Dimension Collection)
Stores unique combinations of markets, commodities, varieties, and source systems.
- **Compound Unique Index**: `unique_market_commodity` on `(source_system, state, market_name, commodity_name, variety)`
- **Lookup Indexes**: `idx_mc_state` on `(state)`, `idx_mc_commodity` on `(commodity_name)`
- **Write Policy**: Uses MongoDB `$setOnInsert` for immutable identity metadata and `$set` for refreshed entity foreign keys (`market_id`, `commodity_alias_lookup_id`).

### 2. `price_records` (Fact / Time-Series Collection)
Stores daily arrival volumes and pricing metrics.
- **Compound Unique Index**: `unique_price_entry` on `(market_commodity_id, date)`
- **Lookup Indexes**: `idx_pr_date` on `(date)`, `idx_pr_mc_id` on `(market_commodity_id)`
- **Denormalization Strategy**: `market_id` and `commodity_alias_lookup_id` are replicated directly into each price row to enable fast, join-free analytics.

### 3. `available_mandi` (Market Entity Master)
Maintains physical APMC mandi locations, official names, vernacular aliases, and postal details.
- **Geospatial Index**: `idx_location_2dsphere` on `location` (GeoJSON `Point` format: `[longitude, latitude]`)
- **Compound Unique Index**: `unique_state_name` on `(state, name)`

### 4. `commodity_alias_lookup` (Crop & Commodity Master)
Provides multilingual synonym mapping, phonetic aliases, and mapping to enterprise master crop IDs.
- **Text Search Index**: `idx_text_search` across `canonical_name` (weight 10), `aliases` (weight 5), and `language_variants` (weight 3).

---

## 🔍 Entity Resolution & Cleansing Subsystems

Raw mandi datasets contain spelling errors, varying state naming conventions, suffixes (e.g. *APMC, Yard, Sub-Market*), and regional language names. The resolution pipeline cleanses these records automatically:

```mermaid
flowchart TD
    RAW["Raw Scraped Record<br/>(e.g., 'Kolar Sub Yard', 'Karnataka', 'Tomato (Hybrid)')"] --> S1["1. State Canonicalization<br/>('keralam'->'kerala', 'chattisgarh'->'chhattisgarh')"]
    
    subgraph MandiResolution["Market Resolver (get_market_id)"]
        S1 --> M_STEP1{"Exact Match on 'name'<br/>(state-filtered)"}
        M_STEP1 -- Yes --> M_FOUND["Cache & Return ObjectId"]
        M_STEP1 -- No --> M_STEP2{"Exact Match in 'aliases' array<br/>(state-filtered)"}
        M_STEP2 -- Yes --> M_FOUND
        M_STEP2 -- No --> M_STEP3{"Suffix Normalization<br/>(strip/add 'apmc', 'mandi', 'yard')"}
        M_STEP3 -- Yes --> M_FOUND
        M_STEP3 -- No --> M_STEP4{"Regex Partial Match on 'aliases'"}
        M_STEP4 -- Yes --> M_FOUND
        M_STEP4 -- No --> M_STEP5{"Cross-State Global Match"}
        M_STEP5 -- Yes --> M_FOUND
        M_STEP5 -- No --> M_NULL["Return None / Flag for Auto-Resolution"]
    end

    subgraph CropResolution["Commodity Resolver (get_commodity_alias_lookup_id)"]
        RAW --> C_STEP1{"Exact Match in aliases[]"}
        C_STEP1 -- Yes --> C_FOUND["Cache & Return _id"]
        C_STEP1 -- No --> C_STEP2{"Case-Insensitive Regex Match"}
        C_STEP2 -- Yes --> C_FOUND
        C_STEP2 -- No --> C_NULL["Return None / Flag for Alias Enrichment"]
    end
```

### Date Normalization & Misparse Repair

Different sources format dates in ISO (`YYYY-MM-DD`), compact (`YYYYMMDD`), and Indian regional formats (`DD/MM/YYYY`).
- [`_parse_date`](file:///home/kishar/uni_scrapper/uni_scrapper/database.py#L54-L93) applies deterministic regex parsing before falling back to `dateutil`, preventing standard `YYYY-MM-DD` strings from being misparsed under `dayfirst=True`.
- [`repair_ap_iso_dayfirst_dates`](file:///home/kishar/uni_scrapper/uni_scrapper/database.py#L952-L1064) detects and repairs historical date swaps (e.g. `2026-08-12` flipped to `2026-12-08`) with transactional two-step bulk updates and duplicate deduplication.

---

## 🛡️ Data Integrity & Anomaly Auditing Engine

The repository includes dedicated verification tools to audit database health:

### `anomaly_check.py`
Runs a multi-point audit against live MongoDB instances:
1. **Null Field Scanner**: Identifies missing `market_id`, `commodity_alias_lookup_id`, `date`, or `modal_price` records.
2. **Future-Date Detector**: Flags and breaks down records with `date > UTC now`.
3. **Price Logic Validator**: Verifies mathematical consistency: $\text{Min Price} \le \text{Modal Price} \le \text{Max Price}$ (`min_price <= modal_price <= max_price`).
4. **Orphaned Fact Audit**: Scans `price_records` referencing non-existent `markets_commodities` documents.

### `resolving.py`
Audits and repairs cross-source discrepancies:
1. **Duplicate Diagnostic**: Detects duplicate entries arising from legacy source tags (`agmarknet` vs `agmarknet2`).
2. **Alias Merge Engine**: Merges historical price records onto canonical master documents and deletes redundant dimensional rows without data loss.

---

## ⚙️ Installation & Environment Setup

### Prerequisites
- **Python**: 3.11 or higher
- **MongoDB**: 4.4+ (local or MongoDB Atlas)
- **Chromium / Playwright**: Required for JavaScript scraping

### Setup Instructions

```bash
# 1. Clone the repository
git clone https://github.com/your-org/uni_scrapper.git
cd uni_scrapper

# 2. Create and activate a virtual environment
python3.11 -m venv .venv
source .venv/bin/activate

# 3. Install core dependencies
pip install --upgrade pip
pip install -r requirements.txt

# 4. Install Playwright browser binaries with system dependencies
python -m playwright install --with-deps chromium
```


---

## 🧭 v2 data model (branch feat/catalog-v2)

### Why
v1 matched crop and mandi names by guessing (substring and look-alike matches), and copied the guessed group
id onto every listing and price on every run. That put `hen` under groundnut and `tur` under brinjal, made fixes
disappear on the next scrape, and meant every fix rewrote price history.

### Collections (v2 database, e.g. `PriceV2`)
| Collection | What it holds |
| --- | --- |
| `listings` | v1 `markets_commodities` with the same `_id`s, plus `state_code`, `product_id`, `mandi_id` |
| `price_records` | prices; each points only at its listing (`market_commodity_id`) and the `run_id` that wrote it |
| `crops`, `products` | crop → products, with a default product per crop |
| `crop_names` | `(source, raw_name, raw_variety)` → `product_id`, `status` pending / approved / rejected |
| `mandi_names` | `(source, state_code, raw_name)` → `mandi_id` (an `available_mandi` `_id`), `status` |
| `states` | state code → every spelling the sources use |
| `available_mandi` | unchanged schema |
| `ingestion_runs`, `review_items`, `audit_log` | run log, problems for review, website change history |

### What the scraper does on each run
1. Parse and normalise as before.
2. For every listing: look up the state code, the crop name link and the mandi name link (`catalog.py`).
   `product_id` / `mandi_id` are set from **approved** links only, and cleared if a link is pending or rejected.
3. New names are inserted as `pending`; they show no price until approved.
4. Prices are upserted with the listing id and `run_id`.
5. `review_log.py` records the run per source and state, and adds review items for failed sources,
   unknown state spellings and impossible prices.

**Why a run is faster than in v1.** v1 resolved each new mandi and crop name with database queries during
normalisation: up to six case-insensitive regex queries per mandi name (exact, alias, "+ apmc" variations,
partial, cross-state) and two per crop name. Regex queries cannot use an index, so each one scanned the whole
collection over the network. v2 loads the three link tables (`states`, `crop_names`, `mandi_names`) once per
run; every lookup after that is an in-memory dictionary hit, and new names are written in one bulk write at the
end. Price rows are also smaller (no copied `market_id` / `commodity_alias_lookup_id`). Fetching from the sources
takes the same time as before; recent runs fetch 21,000–31,000 records in 5–7 minutes.

### Building the v2 database
```bash
python maintenance/migrate_v2.py --source Price --target PriceV2      # v1 is only read
```
It copies `available_mandi`, `price_records` and `markets_commodities` (as `listings`) server-side, builds
crops/products from the v1 groups, and creates one link per name. A link starts approved (marked
`decided_by: migration`, `needs_check: true`) only when the v1 match was unambiguous and plausible;
everything else starts pending with the v1 answer kept as a suggestion.

### Farmer words (`crop_words`)
The farmer's question reaches the price tool already translated into English, so `crop_words` holds only
English words: other names for a crop ("dry chillies", "blackgram"). The migration's last step (or
`python maintenance/seed_crop_words.py --source Price --target Price --prefix v2_`) builds it from the v1
aliases, which are only read; words in an Indian script are skipped. A word claimed
by two crops ("rice") or that looks wrong ("hen" under groundnut) starts pending; re-running never overrides a
reviewer's decision. `maintenance/recheck_v2_links.py` (report only unless `--apply`) re-runs the "looks wrong"
check on links approved automatically and not yet reviewed.

### v2 next to v1 in the same database (`v2_` prefix)
When a separate database is not available, v2 can live inside `Price` with every v2 collection prefixed:
```bash
python maintenance/migrate_v2.py --source Price --target Price --prefix v2_
```
`available_mandi` is then shared: v2 reads it in place and never changes it. The v1 collections
(`markets_commodities`, `price_records`, `available_mandi`, `commodity_alias_lookup`) are only read, and
`--replace` drops only `v2_` collections. Run the scraper with `MANDI_DB_NAME=Price V2_COLLECTION_PREFIX=v2_`;
it refuses to start if it would write to a v1 collection.

### Running v2
Push to `feat/catalog-v2` and the **v2 - Test, Build & Push image** workflow runs the tests and pushes
`vicharanashala/mandi-scrapping:v2-<sha>` and `:v2-latest`. Run it with the v2 database:
```bash
docker run --rm -e MONGO_URI=... -e MANDI_DB_NAME=PriceV2 -e MASTER_COLLECTION=listings \
  -e PRICE_COLLECTION=price_records -e ALL_MANDI_COLLECTION=available_mandi \
  vicharanashala/mandi-scrapping:v2-latest
```

### Tests
```bash
TEST_MONGO_URI=mongodb://127.0.0.1:27017 pytest tests     # v2 tests need a throwaway MongoDB
```

## Agmarknet: lookback, backfill and in-place updates

Prices are upserted on `(market_commodity_id, date)`: later runs update min/max/modal/arrival in
place (`updated_at`, `revision` bump only when a value changes; `ingested_at` stays first-seen).
Each row records `source_endpoint` (`daily` or `historical`); historical wins for dates before today (IST).
Rows with null/zero/negative prices, `min > modal` or `modal > max` are rejected and counted.

```
python main.py --agmarknet-only            # today, daily endpoint (intraday / end-of-day runs)
python main.py --morning                   # previous LOOKBACK_DAYS days, historical endpoint
python main.py --backfill 2026-11-10 2026-11-26
python main.py --backfill 2026-11-19 2026-11-20 --dry-run   # print changes, write nothing
python -m markets.agmarknet.run2 --backfill 2026-11-10 2026-11-26   # same thing
```

The process exits non-zero if any state or date could not be fetched.

| Setting | Purpose |
|---|---|
| `DATA_GOV_IN_API_KEY` | daily endpoint key (required; no default) |
| `AGMARKNET_HIST_RESOURCE_ID`, `AGMARKNET_HIST_API_KEY` | historical resource; key falls back to the daily key |
| `LOOKBACK_DAYS` | days re-fetched by `--morning` (default 3) |
| `AGMARKNET_STATE_RETRIES`, `AGMARKNET_STATE_RETRY_BACKOFF` | per-state retries (3) and base backoff seconds (5, doubling) |
| `MONITOR_WEBHOOK_URL` | optional Slack-compatible webhook for the per-state summary |
| `MONITOR_DROP_THRESHOLD` (0.5), `MONITOR_FINAL_HOUR_IST` (23) | drop warning threshold; hour after which today's counts are compared |
