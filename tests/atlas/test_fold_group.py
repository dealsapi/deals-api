#!/usr/bin/env python3
"""Two rows of one slot are folded only when the same people can get them (2026-12-23). Offline.

  .venv/bin/python tests/atlas/test_fold_group.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import test_discover as T          # its throwaway store, fake site, no socket
import json
import sys

from dealfinder.atlas import discover as D, store

URL = "https://cheese.example/coupons"
PAGE = ("<p>$49.99 ultimate family deal: a large 1-topping pizza, 4 soft drinks, 2 cotton candies.</p>"
        "<p>The Alpha military deal $34.99: 1 large 1-topping pizza, 4 soft drinks.</p>"
        "<p>The Bravo military deal $58.48: 2 large 1-topping pizzas, 4 soft drinks.</p>")


def row(title, price, item, quote):
    return T.deal(venue_name="Cheese Hall", _venue_id="node/9", _from_page=True, title=title, summary=title + ". Coupon deal, save $10, limited time.", gates=["code"], code="SAVE",
                  valid_to="2099-12-31",
                  items=[{"name": item, "price": price, "regular_price": None}], deal_type="bundle", dayparts=[],
                  categories=["food"], cuisines=[], days=None, start_time=None, end_time=None,
                  evidence=[{"url": URL, "kind": "venue_site", "quote": quote, "source_date": None}])


def run(rows, first=True):
    if first:
        T.reset()
        T.add_venue("node/9", "Cheese Hall", website="https://cheese.example/", amenity="restaurant")
        T.PAGES[URL] = PAGE
    D.ingest("cell:x:sweep", rows, scope="venue", today=T.TODAY, centre=(T.LAT, T.LON), expire=False)
    con = store.connect()
    return {r["title"]: (json.loads(r["items"]), store.deal_tags(con, [r["deal_id"]])[r["deal_id"]].get("audience") or [])
            for r in con.execute("SELECT * FROM deals WHERE status='active'")}


FAMILY = ("$49.99 family deal: large 1-topping pizza, 4 soft drinks", 49.99, "large 1-topping pizza, 4 soft drinks",
          "$49.99 ultimate family deal: a large 1-topping pizza, 4 soft drinks, 2 cotton candies")
ALPHA = ("Alpha military deal: large 1-topping pizza, 4 soft drinks $34.99", 34.99, "large 1-topping pizza, 4 soft drinks (alpha)",
         "The Alpha military deal $34.99: 1 large 1-topping pizza, 4 soft drinks")
BRAVO = ("Bravo military deal: large 1-topping pizza, 4 soft drinks $58.48", 58.48, "2 large 1-topping pizzas, 4 soft drinks",
         "The Bravo military deal $58.48: 2 large 1-topping pizzas, 4 soft drinks")


def test_a_group_offer_is_not_folded_into_the_offer_for_everyone():
    for first, second in ((FAMILY, ALPHA), (ALPHA, FAMILY)):
        got = run([row(*first), row(*second)])
        assert len(got) == 2, got
        items, who = got[FAMILY[0]]
        assert who == [] and [i["price"] for i in items] == [49.99], got


def test_reading_again_stores_no_offer_twice():
    for again in ((ALPHA, FAMILY), (FAMILY, ALPHA), (ALPHA,), (FAMILY,)):
        run([row(*FAMILY), row(*ALPHA)])
        got = run([row(*x) for x in again], first=False)
        n = store.connect().execute("SELECT count(*) FROM deals WHERE status='active'").fetchone()[0]
        assert n == 2 and len(got) == 2 and got[FAMILY[0]][1] == [], (again, n, got)


def test_two_offers_of_one_group_still_fold():
    got = run([row(*ALPHA), row(*BRAVO)])
    assert len(got) == 1 and list(got.values())[0][1] == ["military"], got


if __name__ == "__main__":
    fns = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("FAIL", f.__name__, str(e)[:600])
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
