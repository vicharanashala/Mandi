# Deploying the scraper on a server

Runs the v2 scraper every 3 hours with Docker Compose. You need a server in India, Docker with the Compose plugin, and the database login and data.gov.in key below. Nothing else.

**Why in India:** most Indian government sites (Agmarknet, Karnataka, Andhra Pradesh, Punjab...) refuse connections from foreign addresses. That includes GitHub's runners, so the scheduled GitHub run can only reach Maharashtra and Uttar Pradesh.

## What you need

| Item | Notes |
|---|---|
| A server in India | Linux, Docker and the Compose plugin (`docker compose version`) |
| `MONGO_URI` | A login with read and write on the `v2_` collections of the database the Mandi API reads |
| `DATA_GOV_IN_API_KEY` | A personal key from data.gov.in. The shared sample key returns only 10 records per request |

## First start

```sh
git clone https://github.com/vicharanashala/Mandi.git
cd Mandi/deploy
cp env.example .env      # fill in MONGO_URI and DATA_GOV_IN_API_KEY
./check.sh                # tests the server, database and key
docker compose up -d --build   # builds the image from this repo (a few minutes the first time) and starts it
docker compose logs -f    # watch it
```

1. **`./check.sh`**: every source should show a status code, not `000`; step 2 should print collection names; step 3 should say `records returned: 100`. A `000` means that source is blocked from this server.
2. **Leave `MANDI_DB_NAME=PriceTest` for the first run.** Look at the log: each run ends with a table of sources marked `OK` or `FAILED`, and `Indexes ensured`.
3. **Go live:** change `MANDI_DB_NAME` to `Price` in `.env`, then `docker compose up -d` again.

## Everyday use

| What | Command |
|---|---|
| Watch the log | `docker compose logs -f` |
| Run once now | `docker compose restart` |
| Update to the newest code | `git pull && docker compose up -d --build` |
| Stop | `docker compose down` |
| Change the interval | `SCRAPE_INTERVAL_SECONDS` in `.env` (seconds, default 10800), then `docker compose up -d` |
| Keep only recent prices | Set `RETENTION_DAYS=15` in `.env` (off by default). After each successful run, price rows older than that are deleted for good, so **back up first** (`mongodump` of the price collection) and preview with `python maintenance/prune_prices.py --days 15` |

Every run logs `=== scrape finished with exit code N`: **0** means every source worked, **2** means at least one source failed (the table above that line says which). Sources in `OPTIONAL_SOURCES` (default `Meghalaya`, whose site is down) don't count. Nagaland is often blocked by its site's bot protection and shows as failed with 0 records; add it to `OPTIONAL_SOURCES` if you don't want exit code 2 for that.

## Notes

- `.env` holds secrets and is ignored by git. Never commit it.
- The image is built on the server from this repo, so nothing is pulled from Docker Hub. To run an older version, `git checkout <commit>` and run `docker compose up -d --build`. The root `.dockerignore` keeps `.env`, `.git` and the review app out of the image.
- Email summaries: set `NOTIFICATION_EMAIL` and `EMAIL_PASS`. Leave them empty to turn them off.

## If something is wrong

| You see | It means |
|---|---|
| `000` for a source in `check.sh` | That source blocks this server too |
| `Refusing to run: ... must write to v2 collections` | `V2_COLLECTION_PREFIX` is empty or `MANDI_DB_NAME` is the v1 database without it |
| `not authorized` / `OperationFailure` | The database login can't write; ask for `readWrite` on the database |
| `DATA_GOV_IN_API_KEY is not set` | The key is missing in `.env` |
| Agmarknet has only a few hundred records | The key is the shared sample key (10 per request) |
