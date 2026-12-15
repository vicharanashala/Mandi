import os

import pytest
from pymongo import ASCENDING, MongoClient

import database

URI = os.getenv("TEST_MONGO_URI")


@pytest.mark.parametrize("raw,commodity,unit", [
    ("QUINTAL", "Onion", None), ("Quintal", "Paddy", None), (None, "Rice", None),
    ("NAG", "Carnation", "nag"), ("नग", "Aster", "nag"),
    ("Numbers", "Coconut (Per 1000)", "1000 pieces"), ("Thousands", "Tender Coconut", "1000 pieces"), ("Numbers", "Bull (For Each)", "piece"),
])
def test_price_unit(raw, commodity, unit):
    assert database._price_unit(raw, commodity) == unit


@pytest.mark.skipif(not URI, reason="TEST_MONGO_URI not set")
def test_two_units_stay_separate_and_old_data_is_kept():
    client = MongoClient(URI)
    name = "test_units"
    client.drop_database(name)
    db = client[name]
    listings, prices = db[database.MASTER_COLLECTION], db[database.PRICE_COLLECTION]
    # a database written before units: the old index and one listing without the field
    listings.create_index([(f, ASCENDING) for f in database.MASTER_KEY_FIELDS if f not in ("grade", "unit")],
                          unique=True, name="unique_market_commodity")
    listings.insert_one({"source_system": "msamb", "state": "maharashtra", "market_name": "pune",
                         "commodity_name": "aster", "variety": "----"})
    rows = [{"Market": "Pune", "commodity": "Aster", "variety": "----", "date": "11/12/2026", "unit": u,
             "min_price": lo, "max_price": hi, "modal_price": mid}
            for u, lo, hi, mid in (("QUINTAL", 3000, 7000, 5000), ("NAG", 10, 20, 15))]
    docs = [database._norm_maharashtra(r, "maharashtra") for r in rows]
    for _ in range(2):  # a second run must not add anything
        database.upload_to_mongo(docs, uri=URI, db_name=name)
    assert sorted((l.get("unit") or "quintal") for l in listings.find()) == ["nag", "quintal"]
    assert sorted(p["modal_price"] for p in prices.find()) == [15, 5000]
    client.drop_database(name)


@pytest.mark.skipif(not URI, reason="TEST_MONGO_URI not set")
def test_two_grades_stay_separate():
    client = MongoClient(URI)
    name = "test_grades"
    client.drop_database(name)
    rows = [{"state": "Jammu and Kashmir", "market": "Shopian", "commodity": "Apple", "variety": "Delicious",
             "grade": g, "arrival_date": "12/12/2026", "min_price": p, "max_price": p, "modal_price": p}
            for g, p in (("Grade A", 7500), ("Grade B", 3125))]
    docs = [database._norm_agmarknet(r, "agmarknet") for r in rows]
    for _ in range(2):
        database.upload_to_mongo(docs, uri=URI, db_name=name)
    assert sorted(p["modal_price"] for p in client[name][database.PRICE_COLLECTION].find()) == [3125, 7500]
    client.drop_database(name)
