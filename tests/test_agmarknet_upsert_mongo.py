"""upload_to_mongo for Agmarknet rows against a throwaway MongoDB.

    TEST_MONGO_URI=mongodb://127.0.0.1:27017 pytest tests/test_agmarknet_upsert_mongo.py
"""
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pymongo import MongoClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MASTER_COLLECTION", "listings")
os.environ.setdefault("PRICE_COLLECTION", "price_records")
os.environ.setdefault("ALL_MANDI_COLLECTION", "available_mandi")

URI = os.getenv("TEST_MONGO_URI")
needs_db = pytest.mark.skipif(not URI, reason="TEST_MONGO_URI not set")


@pytest.fixture
def v2db():
    client = MongoClient(URI)
    name = f"test_v2_{uuid.uuid4().hex[:8]}"
    yield client[name], name
    client.drop_database(name)
    client.close()


def doc(**kw):
    base = {"source_system": "agmarknet", "state": "bihar", "market_name": "patna", "commodity_name": "wheat",
            "variety": "other", "grade": "faq", "date": datetime(2026, 11, 19, tzinfo=timezone.utc),
            "min_price": 2000.0, "max_price": 2600.0, "modal_price": 2300.0, "source_endpoint": "daily",
            "source_url": "u", "source_name": "agmarknet", "method": "api"}
    base.update(kw)
    return base


@needs_db
def test_idempotent_update_in_place_and_sanity(v2db):
    import database
    db, name = v2db
    up = lambda docs, **kw: database.upload_to_mongo(docs, uri=URI, db_name=name, run_id="r", **kw)

    up([doc()])
    first = db.price_records.find_one()
    assert first["revision"] == 1 and first["source_endpoint"] == "daily" and first["ingested_at"] == first["updated_at"]

    up([doc()])                                         # same fetch again: nothing changes
    assert db.price_records.find_one() == first

    up([doc(modal_price=2400.0, max_price=2700.0)])     # later in the day: updated in place
    row = db.price_records.find_one()
    assert db.price_records.count_documents({}) == 1
    assert (row["modal_price"], row["revision"], row["ingested_at"]) == (2400.0, 2, first["ingested_at"])

    stats = up([doc(min_price=3000.0)])                 # min > modal: rejected, good row untouched
    assert stats["agmarknet_rejected"] == 1
    assert db.price_records.find_one()["min_price"] == 2000.0


@needs_db
def test_dry_run_writes_nothing(v2db):
    import database
    db, name = v2db
    stats = database.upload_to_mongo([doc()], uri=URI, db_name=name, run_id="r", dry_run=True)
    assert stats["agmarknet_upsert"]["by_state_date"][0]["inserted"] == 1
    assert db.price_records.count_documents({}) == 0 and db.listings.count_documents({}) == 0


@needs_db
def test_other_sources_keep_old_behaviour(v2db):
    import database
    db, name = v2db
    other = doc(source_system="karnataka")
    database.upload_to_mongo([other], uri=URI, db_name=name, run_id="r")
    row = db.price_records.find_one()
    assert "revision" not in row and "updated_at" not in row     # untouched write path
