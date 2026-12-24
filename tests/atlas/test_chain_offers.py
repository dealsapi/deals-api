"""Offline unit tests for the chain offer table prototype (dealfinder/atlas/chain_offers.py).

No network (recheck is given page texts), no LLM. Each test runs on its own temporary atlas DB.

    .venv/bin/python tests/atlas/test_chain_offers.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_chain_offers_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import chain_offers as C  # noqa: E402
from dealfinder.atlas import store  # noqa: E402

# the fake chain of these tests is on the seed list (the real list is data/seed/chain_seed.json)
C.seed_chains = lambda: {"examplechain": {"brand_key": "examplechain", "name": "Example Chain"}}

_n = [0]
URL = "https://www.examplechain.test/deals"
PAGE = ("<html><body><h1>Deals</h1><p>Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee. "
        "Available all day at participating restaurants.</p><p>Rewards members: free fries with any $1 purchase in the "
        "app.</p><p>Our restaurants are open early and late, with breakfast, lunch and dinner served at the counter and the drive-thru.</p></body></html>")


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def brand_row(con, deal_id, title, price, status="active", quote=None, url=URL, kind="brand_site", checked=None,
              gates=()):
    now = checked or store.now_iso()
    con.execute("INSERT INTO deals (deal_id, scope, brand_key, title, summary, items, price, trust, status, first_seen, "
                "last_checked) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (deal_id, "brand", "examplechain", title, title, json.dumps([{"name": "meal deal", "price": price}]),
                 price, "confirmed", status, now, now))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES (?,?,?,?,?,?,?)",
                (deal_id, url, "www.examplechain.test", kind, quote or title, 1, now))
    for g in gates:
        con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?,?,?)", (deal_id, "gate", g))
    con.execute("INSERT INTO venues (venue_id, name, brand_key, amenity, lat, lon, cell) VALUES (?,?,?,?,?,?,?)",
                (f"node/{deal_id}", "Example Chain", "examplechain", "fast_food", 40.0, -75.0, "c"))
    con.commit()


def test_confidence_from_source_kind_and_age():
    now = store.now_iso()
    assert C.confidence_of([{"url": URL, "kind": "brand_site", "page_confirmed": 1, "checked_at": now}]) == "high"
    assert C.confidence_of([{"url": URL, "kind": "brand_site", "page_confirmed": 1,
                             "checked_at": "2026-11-12T00:00:00+00:00"}]) in ("medium", "low")
    assert C.confidence_of([{"url": "https://news.test/a", "kind": "editorial", "page_confirmed": 1, "checked_at": now}]) == "low"
    arch = "https://web.archive.org/web/20261115000000id_/" + URL
    assert C.confidence_of([{"url": arch, "kind": "brand_site", "page_confirmed": 1, "checked_at": now}]) == "medium"


def test_migrate_copies_active_and_expired_skips_rejected_and_is_idempotent():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0)
    brand_row(con, "a2", "Old $5 bundle", 5.0, status="expired")
    brand_row(con, "a3", "Points reward", None, status="rejected")
    r = C.migrate(con)
    assert r["migrated"] == 2 and r["skipped_rejected"] == 1 and r["by_status"] == {"active": 1, "ended": 1}, r
    assert C.migrate(con)["already"] == 2
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='a1'").fetchone())
    assert o["confidence"] == "high" and json.loads(o["sources"])[0]["url"] == URL


def test_recheck_confirms_on_page_and_ends_off_page():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    brand_row(con, "a2", "$3 Breakfast Taco", 3.0, quote="$3 breakfast taco")
    C.migrate(con)
    r = C.recheck(con, {URL: PAGE}, fetch=False)
    assert r["confirmed"] == 1 and r["ended"] == 1, r
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='a2'").fetchone()[0] == "ended"
    ch = con.execute("SELECT kind, verdict, rule FROM chain_offer_change WHERE offer_id='a2' AND kind='end'").fetchone()
    assert ch["verdict"] == "auto_applied" and "not_on_page" in ch["rule"]


def test_an_offer_whose_only_page_is_gone_is_not_served():
    """(2026-12-22) venue rows had the rule (doubt `dead_page`), the chain table did not: two offers read off a chain's
    Thanksgiving page were served for weeks after it answered 404."""
    from dealfinder.atlas import refresh as RF
    con, gone, old = fresh_db(), "https://www.examplechain.test/thanksgiving", "2026-11-20T00:00:00+00:00"
    brand_row(con, "a1", "$6 Meal Deal", 6.0, url=gone)
    brand_row(con, "a2", "$5 Drinks", 5.0, url=gone)
    C.migrate(con)
    con.execute("UPDATE chain_offer SET checked_at=?", (old,))
    ids = lambda: {d["deal_id"] for d in C.served(con, ["examplechain"])}  # noqa: E731
    watch = lambda status, checks: con.execute(                             # noqa: E731
        "INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, status, checks) VALUES (?,'brand','examplechain',?,?,?)",
        (gone, "failed" if status != 200 else "unchanged_hash", status, checks))
    assert ids() == {"a1", "a2"}
    watch(404, RF.DEAD_READS - 1)
    assert ids() == {"a1", "a2"}, "one or two 404s are not a dead page"
    watch(0, 26)
    assert ids() == {"a1", "a2"}, "a page our reader could not fetch is not a dead page"
    watch(404, 26)
    assert ids() == set()
    con.execute("UPDATE chain_offer SET sources=? WHERE offer_id='a1'", (json.dumps(
        [{"url": gone, "kind": "brand_site"}, {"url": URL, "kind": "brand_site"}]),))
    con.execute("UPDATE chain_offer SET checked_at=? WHERE offer_id='a2'", (store.now_iso(),))
    assert ids() == {"a1", "a2"}, "another own page, or a recent confirmation, keeps it"
    con.execute("UPDATE chain_offer SET checked_at=? WHERE offer_id='a2'", (old,))
    watch(200, 27)
    assert ids() == {"a1", "a2"}, "the page answers again"


def test_recheck_leaves_unread_offers_alone():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0)
    C.migrate(con)
    r = C.recheck(con, {}, fetch=False)
    assert r["unread"] == 1 and r["ended"] == 0
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='a1'").fetchone()[0] == "active"


def _page(*lines: str) -> str:
    """A page long enough to be read: different sentences (the reader keeps a repeated block once)."""
    words = [f"Restaurant {i} serves food cooked to order, with friendly staff and parking." for i in range(30)]
    return "<html><body>" + "".join(f"<p>{x}</p>" for x in [*lines, *words]) + "</body></html>"


def test_an_offer_its_page_stops_naming_is_held_after_a_week_and_comes_back():
    """(2026-12-23) Alone on its page, an offer was "unread" for ever once the page dropped it."""
    quote = "Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee"
    bare, names, real_now = _page(), _page(quote), store.now_iso
    wall = "<html><head><title>Just a moment...</title></head><body>" + _page() + "</body></html>"
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=quote)
    C.migrate(con)
    ids = lambda: {d["deal_id"] for d in C.served(con, ["examplechain"])}  # noqa: E731

    def read(day, page=bare):
        store.now_iso = lambda: f"2026-12-{day:02d}T12:00:00+00:00"
        return C.recheck(con, {URL: page} if page else {}, fetch=False)

    def start(at="2026-11-20"):
        con.execute("DELETE FROM chain_offer_change")
        con.execute("UPDATE chain_offer SET checked_at=?", (at + "T00:00:00+00:00",))

    try:
        start()
        for day in (1, 2, 3, 7):
            read(day)
        assert ids() == {"a1"}, "four reads inside a week"
        for day in (8, 9, 10):
            read(day, wall), read(day, None)
        assert ids() == {"a1"}, "a bot wall and a failed read count for nothing"
        assert read(8)["unnamed_held"] == 1 and ids() == set()
        assert con.execute("SELECT status FROM chain_offer").fetchone()[0] == "active", "held, never ended"
        assert "`a1`" in C.daily_diff(con, "2026-12-08")
        read(9, names)
        assert ids() == {"a1"}, "named again, served again"
        for day in (10, 14, 18):
            read(day)
        assert ids() == set()
        C.override(con, "a1", "active")
        read(30)
        assert ids() == {"a1"}, "the owner decided"
        # a brand job that reads it again serves it
        con = fresh_db()
        brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=quote)
        C.migrate(con)
        start()
        for day in (1, 4, 8):
            read(day)
        assert ids() == set()
        C.propose(con, "examplechain", [C.proposal_from_deal(con, dict(con.execute("SELECT * FROM deals").fetchone()))],
                  {URL: names}, "page_reader")
        assert ids() == {"a1"}
        # named weakly once a week ('window'), bare the other days: never held
        con = fresh_db()
        brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=quote)
        C.migrate(con)
        start()
        real_judge = C.judge_against_page
        C.judge_against_page = lambda o, q, raw: "window" if raw == names else None
        try:
            for day in range(1, 22):
                read(day, names if day % 7 == 1 else bare)
                assert ids() == {"a1"}, day
        finally:
            C.judge_against_page = real_judge
        # an offer on its page on Tuesdays only (2026-12-01, -08, -15 are Tuesdays)
        con = fresh_db()
        brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=quote)
        C.migrate(con)
        start()
        for day in range(1, 22):
            read(day, names if day % 7 == 1 else bare)
            assert ids() == {"a1"}, day
    finally:
        store.now_iso = real_now


def test_propose_add_goes_to_review_on_first_sight_even_when_on_the_page():
    """(review of PR #37) Checkers' "BOGO available on burgers and sandwiches" is on its page, but only as a sign-up
    offer: page words prove the words are there, not who they apply to. Every new offer is uncertain + queued."""
    con = fresh_db()
    strong = {"title": "$6 Meal Deal", "terms": "sandwich, hash browns, medium coffee", "price": 6.0,
              "items": [{"name": "meal deal", "price": 6.0}],
              "sources": [{"url": URL, "kind": "brand_site", "quote": "Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee"}]}
    weak = {"title": "$4 Taco Tuesday", "price": 4.0, "items": [{"name": "taco", "price": 4.0}],
            "sources": [{"url": URL, "quote": "Taco Tuesday is back"}]}
    r = C.propose(con, "examplechain", [strong, weak], {URL: PAGE}, "page_reader")
    assert r["applied"] == 0 and r["queued"] == 2, r
    st = {t: s for t, s in con.execute("SELECT title, status FROM chain_offer")}
    assert st == {"$6 Meal Deal": "uncertain", "$4 Taco Tuesday": "uncertain"}, st
    rules = [x[0] for x in con.execute("SELECT rule FROM chain_offer_change ORDER BY change_id")]
    assert rules[0].startswith("facts_on_page=price_item") and "first sight" in rules[0], rules
    # the daily check confirms its words but does not promote it past review
    r = C.recheck(con, {URL: PAGE}, fetch=False)
    assert r["held_for_review"] == 1, r
    assert con.execute("SELECT status FROM chain_offer WHERE title='$6 Meal Deal'").fetchone()[0] == "uncertain"
    C.decide(con, 1, "approved", "agent", "quoted: Get the $6 Meal Deal")
    assert con.execute("SELECT status FROM chain_offer WHERE title='$6 Meal Deal'").fetchone()[0] == "active"


def test_signup_and_membership_offers_are_excluded_never_served():
    con = fresh_db()
    brand_row(con, "a1", "BOGO burgers when you sign up", 0.0, gates=("signup",))
    brand_row(con, "a2", "$6 Meal Deal", 6.0)
    r = C.migrate(con)
    assert r["by_status"].get("excluded") == 1, r
    C.seed_chains.cache_clear() if hasattr(C.seed_chains, "cache_clear") else None
    assert [x["deal_id"] for x in C.served(con, ["examplechain"])] == ["a2"]
    p = C.propose(con, "examplechain", [{"title": "Free fries for new app members", "price": 0.0, "gates": ["new_customer"],
                                         "sources": [{"url": URL, "quote": "free fries for new members"}]}], {}, "page_reader")
    assert p["applied"] == 1
    assert con.execute("SELECT status FROM chain_offer WHERE title LIKE 'Free fries%'").fetchone()[0] == "excluded"


def test_gate_flip_needs_the_offers_own_words():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    C.migrate(con)
    base = {"offer_id": "a1", "title": "$6 Meal Deal", "price": 6.0, "items": [{"name": "meal deal", "price": 6.0}]}
    # the model now says "app only", but the offer's own quote names no app: queued, the old gates stay
    r = C.propose(con, "examplechain", [{**base, "gates": ["app"], "sources": [
        {"url": URL, "quote": "Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee"}]}], {URL: PAGE}, "page_reader")
    assert r["queued"] == 1 and json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == []
    # the quote itself says the app: applied
    page2 = PAGE.replace("Get the $6 Meal Deal", "In the app only: get the $6 Meal Deal")
    r = C.propose(con, "examplechain", [{**base, "gates": ["app"], "sources": [
        {"url": URL, "quote": "In the app only: get the $6 Meal Deal: a sandwich, hash browns"}]}], {URL: page2}, "page_reader")
    assert r["applied"] == 1 and json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == ["app"]
    # removing a gate never settles by rule: a quote that omits "app" is not evidence the app is no longer needed
    r = C.propose(con, "examplechain", [{**base, "gates": [], "sources": [
        {"url": URL, "quote": "Get the $6 Meal Deal: a sandwich, hash browns"}]}], {URL: PAGE}, "page_reader")
    assert r["queued"] == 1 and json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == ["app"]


def test_recheck_never_ends_on_a_script_shell_or_a_page_showing_none_of_the_offers():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    C.migrate(con)
    shell = "<html><body><div id=root></div><script>window.__APP__={}</script></body></html>"
    r = C.recheck(con, {URL: shell}, fetch=False)
    assert r["ended"] == 0 and r["thin"] == 1 and r["unread"] == 1, r
    wall = "<html><body>" + "<p>We value your privacy. Choose your cookie preferences to continue to the site.</p>" * 5 + \
        "</body></html>"
    r = C.recheck(con, {URL: wall}, fetch=False)
    assert r["ended"] == 0 and r["unread"] == 1, r
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='a1'").fetchone()[0] == "active"


def test_recheck_past_end_and_days_beside_the_price():
    con = fresh_db()
    brand_row(con, "a1", "Bagel bucket for $9", 9.0, quote="bagel bucket deal with fresh-baked bagels for $9")
    brand_row(con, "a2", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    con.execute("UPDATE deals SET valid_to='2026-01-31' WHERE deal_id='a2'")
    con.commit()
    C.migrate(con)
    page = ("<html><body><p>$9 Mondays: a baker's dozen bagels for just $9 every Monday.</p><p>Bagel bucket, fresh "
            "baked bagels and shmear for the office.</p>" + "<p>Our bagels are kettle boiled and baked fresh daily in every store, from plain to everything.</p>"
            "<p>Catering trays, coffee carafes and shmear tubs are available for pickup with a day of notice.</p>" +
            "</body></html>")
    r = C.recheck(con, {URL: page}, fetch=False)
    assert r["past_end"] == 1 and r["days_conflict"] == 1 and r["confirmed"] == 0, r
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='a2'").fetchone()[0] == "ended"
    assert con.execute("SELECT verdict FROM chain_offer_change WHERE offer_id='a1' AND rule LIKE 'days_conflict%'").fetchone()[0] == "queued"


def test_limited_time_meal_is_typed_lto_and_ranks_as_a_deal_not_an_everyday_combo():
    """Live 2026-11-19: McDonald's $4 breakfast meal ("a limited-time meal deal") was stored as a bundle with no days,
    hours or end date, so rank.is_standing called it an everyday combo and "cheap breakfast" never showed it."""
    from dealfinder.atlas import rank
    con = fresh_db()
    brand_row(con, "m4", "$4 breakfast meal: sausage McMuffin with hash browns and coffee", 4.0,
              quote="pick a sausage mcmuffin get hash browns and a small premium roast coffee.")
    con.execute("UPDATE deals SET summary='Pick a sausage McMuffin meal for $4; this is a limited-time meal deal. "
                "At participating locations', deal_type='bundle' WHERE deal_id='m4'")
    for dim, val in (("daypart", "breakfast"), ("basis", "bundle_price"), ("basis", "hours_unstated"),
                     ("gate", "select_locations"), ("caveat", "participating_locations")):
        con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?,?,?)", ("m4", dim, val))
    brand_row(con, "u3", "Under $3 menu: hash browns, McDouble and more", None)
    con.commit()
    C.migrate(con)
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='m4'").fetchone())
    assert o["offer_kind"] == "lto" and json.loads(o["dayparts"]) == ["breakfast"] and o["participating"] == 1, o
    old = {"deal_type": "bundle", "title": o["title"], "tags": {"basis": ["bundle_price", "hours_unstated"]}}
    assert rank.is_standing(old)                       # the deals row as stored: an "everyday combo"
    assert not rank.is_standing(C.as_deal(o))          # the table row: a limited-time deal
    u = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='u3'").fetchone())
    assert u["offer_kind"] == "standing" and rank.is_standing(C.as_deal(u))
    rows = {d["deal_id"]: d for d in C.served(con, ["examplechain"])}
    m4 = rows["m4"]
    assert m4["tags"]["daypart"] == ["breakfast"] and "participating_locations" in m4["tags"]["caveat"], m4
    assert "time_limited" in m4["tags"]["basis"] and "hours_unstated" in m4["tags"]["basis"], "nothing lost"
    assert m4["tags"]["gate"] == ["select_locations"]


def test_a_bare_brand_tag_never_makes_a_branch():
    old = C.seed_chains
    C.seed_chains = lambda: {"subway": {"brand_key": "subway", "name": "Subway"},
                             "redlobster": {"brand_key": "red lobster", "name": "Red Lobster"},
                             "mcdonalds": {"brand_key": "mcdonalds", "name": "McDonald's"}}
    C._branch.cache_clear()
    try:
        no = [{"name": "Ike's - Fort Collins (CSU)", "brand_key": "subway"},
              {"name": "Red Rooster Bar and Grill", "brand_key": "red lobster"},
              {"name": "Breads Bakery", "brand_key": "breads bakery"},          # its own brand tag, not a chain
              {"name": "Bagel Pub", "brand_key": "bagel pub"}]
        for v in no:
            assert C.is_branch(v, {}) is None, v
        assert C.is_branch({"name": "McDonald's", "brand_key": "mcdonalds"}, {}) == "mcdonalds"
        assert C.is_branch({"name": "Subway Sandwiches", "brand_key": "subway"}, {}) == "subway"
        assert C.is_branch({"name": "Red Lobster", "brand_key": "red lobster"}, {}) == "red lobster"
    finally:
        C.seed_chains = old
        C._branch.cache_clear()


def test_decide_owner_overrides_agent_never_the_reverse():
    con = fresh_db()
    r = C.propose(con, "examplechain", [{"title": "$4 Taco Tuesday", "price": 4.0, "items": [{"name": "taco", "price": 4.0}],
                                         "sources": [{"url": URL, "quote": "Taco Tuesday is back"}]}], {URL: PAGE}, "press")
    C.decide(con, r["ids"][0], "rejected", "owner", "not on the chain's site")
    C.decide(con, r["ids"][0], "approved", "agent", "looks fine")
    assert con.execute("SELECT verdict, reviewer FROM chain_offer_change WHERE change_id=?",
                       (r["ids"][0],)).fetchone()[:] == ("rejected", "owner")


def test_decide_and_daily_diff():
    con = fresh_db()
    weak = {"title": "$4 Taco Tuesday", "price": 4.0, "items": [{"name": "taco", "price": 4.0}],
            "sources": [{"url": URL, "quote": "Taco Tuesday is back"}]}
    r = C.propose(con, "examplechain", [weak], {URL: PAGE}, "press")
    text = C.daily_diff(con)
    # (2026-11-20) a new offer waits labelled and never leads: counted, not put to the owner
    assert "Needs you" not in text and "1 other offer waits for the reviewer" in text and "not confirmed" in text and \
        "Taco Tuesday" in text and "chain-override" in text, text
    # a change to an offer served as confirmed can lead answers: that one is the owner's
    brand_row(con, "m1", "$6 Meal Deal", 6.0, gates=("app",))
    C.migrate(con)
    q = C.propose(con, "examplechain", [{"offer_id": "m1", "title": "$6 Meal Deal", "price": 6.0, "gates": [],
                                         "sources": [{"url": URL, "quote": "Get the $6 Meal Deal"}]}], {URL: PAGE}, "page_reader")
    assert q["queued"] == 1, q
    text = C.daily_diff(con)
    assert "Needs you (1)" in text and "$6 Meal Deal" in text and URL in text, text
    C.decide(con, r["ids"][0], "approved", "owner", "seen on the chain's app page")
    assert con.execute("SELECT status FROM chain_offer WHERE title='$4 Taco Tuesday'").fetchone()[0] == "active"
    assert con.execute("SELECT reviewer FROM chain_offer_change WHERE change_id=?", (r["ids"][0],)).fetchone()[0] == "owner"


def test_served_rows_active_and_uncertain_labelled():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0)
    C.migrate(con)
    C.propose(con, "examplechain", [{"title": "$4 Taco Tuesday", "price": 4.0, "items": [{"name": "taco", "price": 4.0}],
                                     "sources": [{"url": URL, "quote": "Taco Tuesday is back"}]}], {URL: PAGE}, "press")
    rows = {d["title"]: d for d in C.served(con, ["examplechain"])}
    assert rows["$6 Meal Deal"]["trust"] == "confirmed" and "trust_label" not in rows["$6 Meal Deal"], rows
    assert rows["$4 Taco Tuesday"]["trust"] == "reported" and "trust_label" not in rows["$4 Taco Tuesday"]     # search.trust_label words it
    assert C.served(con, ["otherchain"]) == []


def test_after78_the_chain_table_agrees_with_the_deals_table():
    """(2026-11-27, after #78) KFC's "Go Buckets from $3.49" (sources a news release and an editorial) was expired in
    `deals` by the third-party rule and still served from chain_offer. An offer whose brand row is expired, or whose
    only sources are third parties, is not served and is ended by agree_with_deals (logged; idempotent); never one
    the owner decided, and not when the chain's own page confirmed it after the brand row expired."""
    con = fresh_db()
    brand_row(con, "ok", "$6 Meal Deal", 6.0)
    brand_row(con, "gone", "Go Buckets from $3.49", 3.49, url="https://news.example/kfc-go-buckets", kind="other",
              quote="$3.49 Go Buckets")
    brand_row(con, "news", "6 pieces for $10", 10.0, url="https://food.example/6-for-10", kind="editorial",
              quote="six pieces for a suggested $10")
    brand_row(con, "mine", "$2 cone", 2.0, url="https://blog.example/cone", kind="editorial", quote="$2 cones")
    brand_row(con, "later", "$5 box", 5.0, checked="2031-03-01T10:00:00+00:00", quote="$5 box")
    C.migrate(con)
    # the brand rows expire afterwards (expire_brand_stale's rules), the chain rows were already in the table
    con.execute("UPDATE deals SET status='expired', last_checked='2031-03-02T10:00:00+00:00' WHERE deal_id IN "
                "('gone', 'later')")
    con.execute("INSERT INTO meta VALUES ('rej:gone', 'third_party_rule')")
    # the chain's own page read the $5 box again after its brand row expired: that newer read wins
    src = json.loads(con.execute("SELECT sources FROM chain_offer WHERE offer_id='later'").fetchone()[0])
    src[0]["checked_at"] = "2031-03-05T10:00:00+00:00"
    con.execute("UPDATE chain_offer SET sources=? WHERE offer_id='later'", (json.dumps(src),))
    C.override(con, "mine", "active", "seen at the counter")
    con.commit()
    st0 = dict(con.execute("SELECT offer_id, status FROM chain_offer").fetchall())
    assert st0["gone"] in C.SERVABLE and st0["news"] in C.SERVABLE, st0
    served = {d["deal_id"] for d in C.served(con, ["examplechain"])}
    assert served == {"ok", "mine", "later"}, served           # kept out of answers before any job runs
    dry = C.agree_with_deals(con, dry_run=True)
    assert dry["ended"] == 2 and dry["owner_kept"] == 1, dry
    assert dict(con.execute("SELECT offer_id, status FROM chain_offer").fetchall()) == st0, "a dry run writes"
    out = C.agree_with_deals(con)
    con.commit()
    assert sorted(out["ids"]) == ["gone", "news"] and out["by_rule"] == {"deal_expired": 1, "third_party_only": 1}, out
    st = dict(con.execute("SELECT offer_id, status FROM chain_offer").fetchall())
    assert st == {**st0, "gone": "ended", "news": "ended"}, st
    rule = con.execute("SELECT rule, kind, verdict FROM chain_offer_change WHERE offer_id='gone' ORDER BY change_id DESC"
                       ).fetchone()
    assert tuple(rule) == ("deal_expired: deals row gone expired (third_party_rule)", "end", "auto_applied"), tuple(rule)
    assert C.agree_with_deals(con)["ended"] == 0
    assert C.disagrees({"sources": "[]"}, "active") is None and C.disagrees({"sources": None}, "rejected") is None
    # the daily recheck does it first too
    con2 = fresh_db()
    brand_row(con2, "news2", "6 pieces for $10", 10.0, url="https://food.example/6-for-10", kind="editorial")
    C.migrate(con2)
    assert C.recheck(con2, {}, fetch=False)["disagreed_ended"] == 1
    assert con2.execute("SELECT status FROM chain_offer WHERE offer_id='news2'").fetchone()[0] == "ended"


def _v(page: str, i: int) -> str:
    """The same deals page with an unrelated paragraph changed: a new page text (a new page sha)."""
    return page.replace("</body>", f"<p>Store news number {i}: our newest restaurant opens soon with a drive-thru "
                                   f"and a patio for everyone in town.</p></body>")


def _job(con, deal_id, gates=(), quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee", page=PAGE):
    """One brand job run: the reader's deals row as it stores it now, then from_brand_job on the page it read."""
    con.execute("DELETE FROM tags WHERE deal_id=? AND dim='gate'", (deal_id,))
    for g in gates:
        con.execute("INSERT INTO tags (deal_id, dim, value) VALUES (?,?,?)", (deal_id, "gate", g))
    con.execute("UPDATE evidence SET quote=? WHERE deal_id=?", (quote, deal_id))
    con.commit()
    return C.from_brand_job(con, "examplechain", [deal_id], {URL: page})


def test_brand_job_proposes_and_a_model_flip_never_changes_the_served_row():
    """Writers propose, rules decide (chain table PR): the brand job's reread that suddenly says "app" (the model's
    wording, live 2026-11-19: McDonald's SMwE app -> delivery -> walk-in between refreshes) is queued once, the served
    row keeps its gates, and the same proposal on the same page is not queued again."""
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    assert C.from_brand_job(con, "examplechain", ["a1"], {URL: PAGE}) is None, "an unmigrated table is left alone"
    C.migrate(con)
    r = _job(con, "a1")
    from dealfinder.atlas import chain_repair
    if chain_repair.terms_on():
        # (ATLAS_CHAIN_TERMS=1) the page's "at participating restaurants" is stored on the first read (it only narrows)
        assert r["queued"] == 0 and r["applied"] == 1 and r["recheck"]["confirmed"] == 1, r
    else:
        assert r["queued"] == 0 and r["confirmed"] == 1 and r["recheck"]["confirmed"] == 1, r
    for _ in range(2):
        r = _job(con, "a1", gates=("app",))
        assert json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == []
    # (review of PR #38) on the very page text the offer was confirmed on, the model's new wording is not even queued
    n = con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='a1' AND verdict='queued'").fetchone()[0]
    assert n == 0 and r["same"] == 1, (n, r)
    # the page changes: the reread is asked about once, and not again on that page
    for _ in range(2):
        r = _job(con, "a1", gates=("app",), page=_v(PAGE, 1))
    n = con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='a1' AND verdict='queued'").fetchone()[0]
    assert n == 1 and r["same"] == 1, (n, r)
    assert json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == []
    # a new offer from the job: uncertain + queued on first sight, never active by the job itself
    brand_row(con, "a2", "$3 Breakfast Taco", 3.0, quote="$3 breakfast taco, every morning")
    r = C.from_brand_job(con, "examplechain", ["a2"], {URL: PAGE.replace("</body>", "<p>$3 breakfast taco, every morning</p></body>")})
    assert r["queued"] == 1 and con.execute("SELECT status FROM chain_offer WHERE offer_id='a2'").fetchone()[0] == "uncertain"


def test_days_hours_and_participating_need_the_page():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    C.migrate(con)
    con.execute("UPDATE chain_offer SET participating=0 WHERE offer_id='a1'")
    base = {"offer_id": "a1", "title": "$6 Meal Deal", "price": 6.0, "items": [{"name": "meal deal", "price": 6.0}],
            "sources": [{"url": URL, "quote": "Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee"}]}
    r = C.propose(con, "examplechain", [{**base, "participating": 1}], {URL: PAGE}, "page_reader")
    assert r["applied"] == 1 and con.execute("SELECT participating FROM chain_offer WHERE offer_id='a1'").fetchone()[0] == 1
    # the reader now says Mondays only: the page names no weekday beside the price -> queued, days unchanged
    r = C.propose(con, "examplechain", [{**base, "windows": [{"days": [0]}]}], {URL: _v(PAGE, 1)}, "page_reader")
    assert r["queued"] == 1 and C._days(dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='a1'").fetchone())) == []
    # dropping the caveat is never settled by rule (ATLAS_CHAIN_TERMS=1: a page that says "participating
    # restaurants" puts it back on the proposal before the comparison, so it is not even asked; on a page that does
    # not say it, it is queued as without the switch)
    page = _v(PAGE, 2)
    from dealfinder.atlas import chain_repair
    if chain_repair.terms_on():
        r = C.propose(con, "examplechain", [{**base, "participating": 0}], {URL: page}, "page_reader")
        assert r["applied"] == 0 and r["queued"] == 0
        page = _v(PAGE, 3).replace(" at participating restaurants", "")
    r = C.propose(con, "examplechain", [{**base, "participating": 0}], {URL: page}, "page_reader")
    assert r["queued"] == 1 and con.execute("SELECT participating FROM chain_offer WHERE offer_id='a1'").fetchone()[0] == 1


CHECKERS = ("<html><body><h1>Checkers & Rally's</h1><p>Sign up for Checkers Rewards and get a BOGO available on burgers "
            "and sandwiches with your first order.</p><p>$5 Big Buford combo every day at participating restaurants.</p>"
            "<p>Our burgers are seasoned and grilled to order, with fries cooked fresh at every drive-thru window.</p>"
            "</body></html>")


def test_reviewer_quotes_the_page_excludes_signup_offers_and_its_spend_is_bounded():
    """Checkers' "BOGO available on burgers and sandwiches" is on its page only as a sign-up offer (s7 truth): the
    reviewer excludes it (never served). A verdict whose quote is not on the page is ignored; a rejected add does
    not come back while its page is unchanged."""
    con = fresh_db()
    url = "https://www.checkers.test/"
    C.propose(con, "examplechain", [
        {"title": "BOGO burgers and sandwiches", "price": 0.0, "items": [{"name": "burger", "price": 0}],
         "sources": [{"url": url, "quote": "BOGO available on burgers and sandwiches"}]},
        {"title": "$5 Big Buford combo", "price": 5.0, "items": [{"name": "big buford combo", "price": 5.0}],
         "sources": [{"url": url, "quote": "$5 Big Buford combo every day"}]},
        {"title": "$2 shake", "price": 2.0, "items": [{"name": "shake", "price": 2.0}],
         "sources": [{"url": url, "quote": "$2 shakes"}]}], {url: CHECKERS}, "page_reader")
    ids = {t: cid for cid, t in con.execute("SELECT c.change_id, o.title FROM chain_offer_change c JOIN chain_offer o USING(offer_id)")}
    calls = []

    def fake(prompt, meta):
        calls.append(prompt)
        meta["cost_usd"] = 0.01
        return {"verdicts": [
            {"change_id": ids["BOGO burgers and sandwiches"], "verdict": "exclude", "reason": "sign-up reward",
             "quote": "Sign up for Checkers Rewards and get a BOGO available on burgers and sandwiches"},
            {"change_id": ids["$5 Big Buford combo"], "verdict": "accept", "reason": "on the page", "quote": "made up words"},
            {"change_id": ids["$2 shake"], "verdict": "reject", "reason": "not on the page", "quote": ""}]}
    r = C.review(con, page_texts={url: CHECKERS}, fetch=False, llm_call=fake)
    assert r["exclude"] == 1 and r["reject"] == 1 and r["unverified"] == 1 and r["cost_usd"] == 0.01, r
    st = {t: s for t, s in con.execute("SELECT title, status FROM chain_offer")}
    assert st == {"BOGO burgers and sandwiches": "excluded", "$5 Big Buford combo": "uncertain", "$2 shake": "rejected"}, st
    assert len(calls) == 1 and "other_offers" in calls[0] and "sign up for checkers rewards" in calls[0]
    again = C.propose(con, "examplechain", [{"title": "$2 shake", "price": 2.0, "items": [{"name": "shake", "price": 2.0}],
                                             "sources": [{"url": url, "quote": "$2 shakes"}]}], {url: CHECKERS}, "page_reader")
    assert again["same"] == 1 and again["queued"] == 0, again
    # the held-back Big Buford verdict waits for the owner: not re-sent (review of PR #38)
    r = C.review(con, page_texts={url: CHECKERS}, fetch=False, llm_call=fake)
    assert r["queued"] == 0 and r["calls"] == 0, r
    C.propose(con, "examplechain", [{"title": "$1 cone", "price": 1.0, "items": [{"name": "cone", "price": 1.0}],
                                     "sources": [{"url": url, "quote": "$1 cones"}]}], {url: CHECKERS}, "page_reader")
    r = C.review(con, page_texts={url: CHECKERS}, fetch=False, llm_call=fake, usd=0.0)
    assert r["calls"] == 0 and r["stopped"], r


def test_rules_never_overturn_a_reviewer_on_the_same_page():
    """Stability (three cycles on a copy): the reviewer approved a gate's removal, the model's next reading of the
    unchanged page put the gate back and the rule re-added it (a served flip each cycle); a rule's gate update also
    turned a reviewer-excluded offer active again."""
    con = fresh_db()
    q = "In the app only: get the $6 Meal Deal: a sandwich, hash browns"
    page = PAGE.replace("Get the $6 Meal Deal", "In the app only: get the $6 Meal Deal")
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=q, gates=("app",))
    C.migrate(con)
    base = {"offer_id": "a1", "title": "$6 Meal Deal", "price": 6.0, "items": [{"name": "meal deal", "price": 6.0}],
            "sources": [{"url": URL, "quote": q}]}
    r = C.propose(con, "examplechain", [{**base, "gates": []}], {URL: page}, "page_reader")
    C.decide(con, r["ids"][0], "approved", "agent", "the page offers it to everyone")
    r = C.propose(con, "examplechain", [{**base, "gates": ["app"]}], {URL: page}, "page_reader")
    assert r["same"] == 1 and json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='a1'").fetchone()[0]) == []
    con.execute("UPDATE chain_offer SET status='excluded' WHERE offer_id='a1'")
    C.propose(con, "examplechain", [{**base, "gates": ["app", "loyalty"],
                                     "sources": [{"url": URL, "quote": q + " for rewards members"}]}],
              {URL: page.replace("hash browns", "hash browns for rewards members")}, "page_reader")
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='a1'").fetchone()[0] == "excluded"


def test_owner_override_is_never_overwritten():
    con = fresh_db()
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    brand_row(con, "a2", "$3 Breakfast Taco", 3.0, quote="$3 breakfast taco")
    C.migrate(con)
    C.override(con, "a2", "active", "seen in the store")
    C.override(con, "a1", "excluded")
    C.recheck(con, {URL: PAGE}, fetch=False)                  # a2 is not on the page: the rules would end it
    _job(con, "a1", gates=("app",))
    q = C.propose(con, "examplechain", [{"offer_id": "a2", "title": "$3 Breakfast Taco", "price": 4.0,
                                         "sources": [{"url": URL, "quote": "$4 breakfast taco"}]}], {URL: PAGE}, "page_reader")
    assert q["owner_locked"] == 1
    st = dict(con.execute("SELECT offer_id, status FROM chain_offer").fetchall())
    assert st == {"a1": "excluded", "a2": "active"}, st
    assert "a2" in C.daily_diff(con) and "Your decisions (2)" in C.daily_diff(con)


def test_a_settled_question_is_not_asked_again_on_the_same_page():
    """Review of PR #38: in the PR's fifth cycle 15 of 37 review items were the model rewording an unchanged page (a
    gate set worded differently, or the reverse of a change the reviewer had approved). Once a reviewer decided an
    offer on a page text, unsettled proposals on that same text are not queued; a changed page is asked again."""
    con = fresh_db()
    q = "Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee"
    brand_row(con, "a1", "$6 Meal Deal", 6.0, quote=q, gates=("select_locations",))
    C.migrate(con)
    base = {"offer_id": "a1", "title": "$6 Meal Deal", "price": 6.0, "items": [{"name": "meal deal", "price": 6.0}],
            "sources": [{"url": URL, "quote": q}]}
    r = C.propose(con, "examplechain", [{**base, "gates": []}], {URL: PAGE}, "page_reader")
    assert r["queued"] == 1
    C.decide(con, r["ids"][0], "rejected", "agent", "the page says participating restaurants")
    for gates in ([], ["conditional"], ["select_locations", "with_purchase"][:1] + ["dine_in"]):
        r = C.propose(con, "examplechain", [{**base, "gates": gates}], {URL: PAGE}, "page_reader")
        assert r["queued"] == 0 and r["same"] == 1, (gates, r)
    page2 = PAGE.replace("Available all day", "Available all day, dine-in only,")
    r = C.propose(con, "examplechain", [{**base, "gates": ["dine_in"]}], {URL: page2}, "page_reader")
    assert r["queued"] == 1, r                                   # the page changed: asked again


def test_excluded_offer_rewordings_are_not_queued():
    """An excluded (sign-up) offer whose gates the model rewords but which stays a sign-up offer changes nothing
    served: not queued (Black Bear Diner, Bojangles, Village Inn ... in the PR's cycles)."""
    con = fresh_db()
    q = "Join and get a free meal as a welcome gift"
    brand_row(con, "a1", "Free meal when you join", 0.0, quote=q, gates=("membership", "new_customer", "signup"))
    C.migrate(con)
    assert con.execute("SELECT status FROM chain_offer").fetchone()[0] == "excluded"
    base = {"offer_id": "a1", "title": "Free meal when you join", "price": 0.0, "sources": [{"url": URL, "quote": q}]}
    r = C.propose(con, "examplechain", [{**base, "gates": ["new_customer", "signup"]}], {URL: PAGE}, "page_reader")
    assert r["queued"] == 0 and r["same"] == 1, r
    r = C.propose(con, "examplechain", [{**base, "gates": ["loyalty"]}], {URL: _v(PAGE, 1)}, "page_reader")
    assert r["queued"] == 1, r                                   # every excluded gate gone: could become served


ADV = ("<html><body><h1>Offers</h1><p>$6 Meal Deal: a sandwich, hash browns and a medium coffee, new members only "
       "when you join our rewards.</p><p>Free fries every Friday for everyone.</p><p>$2 shakes all summer.</p>"
       "<p>Our restaurants serve breakfast, lunch and dinner at the counter and the drive-thru, every day.</p>"
       "</body></html>")


def test_reviewer_verdicts_need_a_quote_about_this_offer_and_honest_context():
    """Adversarial pages: a true quote about ANOTHER offer does not accept this one; an accept whose quote sits
    beside "new members only / when you join" is held for the owner; an exclude needs sign-up, first-order, paid or
    earned words beside its quote; a free-rewards offer is not excluded for being "for members"."""
    con = fresh_db()
    url = "https://www.examplechain.test/offers"
    C.propose(con, "examplechain", [
        {"title": "$6 Meal Deal", "price": 6.0, "items": [{"name": "meal deal", "price": 6.0}],
         "sources": [{"url": url, "quote": "$6 Meal Deal: a sandwich, hash browns and a medium coffee"}]},
        {"title": "$1 large coffee", "price": 1.0, "items": [{"name": "coffee", "price": 1.0}],
         "sources": [{"url": url, "quote": "$1 large coffee"}]},
        {"title": "Free fries on Fridays", "price": 0.0, "items": [{"name": "fries", "price": 0}],
         "sources": [{"url": url, "quote": "Free fries every Friday for everyone"}]}], {url: ADV}, "page_reader")
    ids = {t: cid for cid, t in con.execute("SELECT c.change_id, o.title FROM chain_offer_change c JOIN chain_offer o USING(offer_id)")}

    def fake(prompt, meta):
        return {"verdicts": [
            {"change_id": ids["$6 Meal Deal"], "verdict": "accept", "reason": "on the page",
             "quote": "$6 Meal Deal: a sandwich, hash browns and a medium coffee"},
            {"change_id": ids["$1 large coffee"], "verdict": "accept", "reason": "on the page",
             "quote": "Free fries every Friday for everyone"},
            {"change_id": ids["Free fries on Fridays"], "verdict": "exclude", "reason": "members",
             "quote": "Free fries every Friday for everyone"}]}
    r = C.review(con, page_texts={url: ADV}, fetch=False, llm_call=fake)
    assert r["accept"] == 0 and r["exclude"] == 0 and r["unverified"] == 3, r
    notes = {t: n for t, n in con.execute("SELECT o.title, c.note FROM chain_offer_change c JOIN chain_offer o USING(offer_id)")}
    assert "for the owner" in notes["$6 Meal Deal"] and "another offer" in notes["$1 large coffee"] and \
        "exclude without" in notes["Free fries on Fridays"], notes
    assert {s for (s,) in con.execute("SELECT status FROM chain_offer")} == {"uncertain"}
    assert "FREE rewards" in C.REVIEW_PROMPT and "accepted, not excluded" in C.REVIEW_PROMPT


def test_seed_aliases_reach_map_keys_and_seed_domains_are_own_sites():
    """Review of PR #38: "Fuzzy's Tacos" venues (map key 'fuzzy tacos') are branches of the seed's Fuzzy's Taco Shop
    through its alias; outback.com is Outback Steakhouse's own site (the seed's domain), so its offers are not
    'untrusted'. Uses the real seed list."""
    import importlib
    import dealfinder.atlas.chain_offers as real
    importlib.reload(real)
    from dealfinder.atlas import verify
    assert real.is_branch({"name": "Fuzzy's Tacos", "brand_key": "fuzzy tacos"}) == "fuzzy taco shop"
    assert real.is_branch({"name": "Nero Express", "brand_key": "caffè nero"})
    assert real.is_branch({"name": "Ça Va", "brand_key": "cava"}) is None
    assert real.is_branch({"name": "Kentucky Fried Chicken", "brand_key": "kfc"}) == "kfc"
    assert verify.classify("https://www.outback.com/offers/specials", None, "outback steakhouse") == "brand_site"
    assert verify.classify("https://www.example.com/x", None, "outback steakhouse") == "other"


def test_panel_v1_bone_in_chicken_counts_and_names_are_head_final():
    """(2026-11-21, panel v1) Popeyes' 6-piece led one person's late-night ask: six or more pieces of bone-in chicken
    feed two or more (ontology party_size `chicken` 6). Tenders and nuggets keep their own count, "chicken wings" is
    wings (head-final), and a chicken sandwich is a sandwich (two counts as near: the smaller)."""
    for t in ("6 pieces signature chicken or tenders for $10; $16 with 2 sides and 2 drinks", "8 pc chicken bucket $20",
              "3 chicken sandwiches for $10"):
        assert C.serves_of({"title": t})["serves"] == "group", t
    for t in ("10 pc chicken nuggets $5", "2 piece chicken meal $7", "4 pc chicken tenders combo", "6 chicken tenders",
              "6 chicken wings or fingers, fries and 3 domestic beers for $30", "8 chicken wings $10", "Popcorn chicken $4"):
        assert C.serves_of({"title": t})["serves"] == "one", t
    assert C._count_limit("chicken wings or fingers") == 20 and C._count_limit("chicken or tenders") == 6
    assert C._count_limit("chicken sandwiches") == 3
    # local rows are typed by this rule too since 2026-11-21: two slices and a bento box are one person's lunch
    for t in ("Two plain slices for $5, weekday lunch", "2 cheese slices $5", "Weekday bento box lunch special $25",
              "Lunch box special $26: rice, two sides and a protein"):
        assert C.serves_of({"title": t})["serves"] == "one", t
    assert C.serves_of({"title": "2 large pizzas $20"})["serves"] == "group"
    assert C.serves_of({"title": "Touchdown trio for $29, Monday-Thursday"})["serves"] == "group"


def test_review45_one_persons_offers_the_count_rule_read_as_a_groups():
    """(review of #45) Typing every local row by serves_of made 249 local rows a group's on the live copy; these were
    among the plainly one-person ones (the head of the counted phrase, ranges and menu numbers, a choice among dishes,
    a price per person, oysters by the dozen, "no sharing", a price read as a pizza size)."""
    for t in ("$14 6 Chicken wontons", "Tuesday special: 8-piece Korean fried chicken wings with potato wedges for $18",
              "2-piece chick'n and fries for $6, weekdays 12-3pm", "$1.50 off 4 pc chicken tenders n' fries",
              "Throwback Thursday: $12-13 burgers from the original 2005 menu", "$14 #4 chicken sandwich",
              "Burger Wednesday: $14 for one of 6 burgers plus a happy hour drink, 3-6pm",
              "Wednesday pizza night: any of 16 pizzas for $17.99", "$40 prix fixe 4-7pm: choice of 2 entrées",
              "Taco Tuesday: $45 per person for 90 minutes of bottomless tacos and margaritas",
              "Happy hour raw oysters: half dozen $9, dozen $18, 3-6pm", "Happy hour oysters: over a dozen varieties from $2",
              "Weekday lunch express combos $18, 12-3pm Mon-Fri, dine-in only, no sharing",
              "California burrito $4.29 in a review"):
        assert C.serves_of({"title": t})["serves"] == "one", t
    # still a group's: a dozen of a dish counted at 12 or less, two pizzas bought, a limit per guest is no price per person
    for o in ({"title": "Buy any dozen, get an original glazed dozen for $5", "terms": "Limit 2 per guest."},
              {"title": "Free breadsticks with purchase of 2 large pizzas"},
              {"title": "6 pieces signature chicken or tenders for $10; $16 with 2 sides and 2 drinks"},
              {"title": "Lover deals: 50 pc wings, 30 pc tenders or 10 pc sliders for $75 each"}):
        assert C.serves_of(o)["serves"] == "group", o


def test_serves_and_min_qty_come_from_the_offers_own_words():
    # (2026-11-20, blind s8 test) the group offers that led one person's ask, and their one-person neighbours
    group = ["Triple Treat Box Holiday Edition: 2 medium pizzas, breadsticks, cinnamon sticks from $21.99",
             "$20 ten chili cheese dogs coupon", "10% off 30 and 50 pc wings with code TAILGATE10",
             "Order 2 single Shackburgers, get 1 free with code BOGOSHACK, up to $9.99 off, through Nov 30",
             "Grand papa pizza + 2-liter Pepsi bundle from $17.49, carryout", "Touchdown trio for $29, Monday-Thursday",
             "Family feasts $39.99: breakfast, buttermilk crispy chicken or steakburgers",
             # (review of #40) misses on the served table
             "Baker's dozen bagels for $9 every Monday", "Rewards members: buy 2 bowls, get 2 free",
             "Buy any dozen, get an original glazed dozen for $5", "$39.99 football deal: 18in 1-topping pizza + 12 jumbo wings",
             "$16 four chili dogs & two chili cheese fries coupon", "Pizza plus bundle from $36.99 after 2pm"]
    one = ["$8 Quarter Pounder with Cheese meal with medium fries and a drink", "$6 two chili dogs & chili cheese fries coupon",
           "$12.99 cheeseburger with 3 wings and fries on Saturdays", "$8.99 burger daily meal deal on Mondays",
           "Free original Runza or 1/4 lb. hamburger with a side", "Luxe Box $5 Classic, $7 Supreme, $9 Discovery",
           "$1 party tacos every Tuesday", "Tuesdays: two tacos, chips and a drink for $7.99, not through third-party delivery",
           "Choose two combo for $8.99 (two halves plus a side)", "Cha-ching value menu: apple pie, 8pc chicken bites, fries $1.99",
           "2 slices + soda for $8 (cheese) or $9 (pepperoni)",
           "A dozen wings for $12.99 on Tuesdays", "Half dozen donuts for $6", "Chicken bites & fries box for $4.99",
           "Go Buckets from $3.49: 4 nuggets, 2 wings or 1 tender with fries", "Chef's feast bundle from $30 per person",
           "4 chili dogs for $4 every Wednesday"]
    for t in group:
        assert C.serves_of({"title": t})["serves"] == "group", t
    for t in one:
        assert C.serves_of({"title": t}) == {"serves": "one", "min_qty": None}, t
    # a minimum on one dish counts as that many; on mixed items it is one person's order with a minimum
    assert C.serves_of({"title": "Medium specialty pizzas $9.99 each when you mix & match 2 or more"}) == \
        {"serves": "group", "min_qty": 2}
    assert C.serves_of({"title": "Papa Pairings: two or more eligible items from $6.99 each"}) == {"serves": "one", "min_qty": 2}
    assert C.serves_of({"title": "Free cheesecake slice on orders of $30 or more"})["min_qty"] is None
    # every write sets it, and the read path carries it
    con = fresh_db()
    brand_row(con, "p1", "Triple Treat Box: 2 medium pizzas from $21.99", 21.99)
    C.migrate(con)
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='p1'").fetchone())
    assert o["serves"] == "group" and C.as_deal(o)["serves"] == "group"


def test_stated_gates_from_the_offers_own_card_and_revalidate_logs_each_change_once():
    page = ("<html><body><h2>Free regular sized side</h2><p>Our holiday RewardsFest is here!</p><p>SmashRewards members get "
            "more all season long.</p><h2>$6 Meal Deal</h2><p>Order online, in-app and in-store.</p>"
            "<h2>15% off with military ID</h2><p>Must be a D&B Rewards member to play doomhour games.</p></body></html>")
    side = {"title": "Free regular sized side with holiday rewardsfest offer", "price": 0, "gates": "[]",
            "sources": json.dumps([{"url": URL, "quote": "free regular sized side"}])}
    assert set(C.stated_gates(side, page)) == {"loyalty"}
    meal = {"title": "$6 Meal Deal", "price": 6.0, "gates": "[]", "sources": json.dumps([{"url": URL, "quote": "$6 meal deal"}])}
    assert C.stated_gates(meal, page) == {}            # a list of ways to order is no app condition
    mil = {"title": "15% off with military ID", "gates": "[]", "sources": json.dumps([{"url": URL, "quote": "15% off with military id"}])}
    assert C.stated_gates(mil, page) == {}             # the next paragraph's condition is another promotion's
    # McDonald's $8 Quarter Pounder meal: the release says walk-in; its "today in the app" quote adds no app gate
    qpc = {"brand_key": "mcdonalds", "title": "$8 Quarter Pounder with Cheese meal with medium fries and a drink",
           "price": 8.0, "gates": "[]", "sources": json.dumps([{"url": URL, "quote": "get it with medium fries for $8 today in the app."}])}
    assert C.stated_gates(qpc, None) == {}
    con = fresh_db()
    brand_row(con, "s1", "Free regular sized side with holiday rewardsfest offer", 0.0, quote="free regular sized side")
    C.migrate(con)
    r = C.revalidate(con, page_texts={URL: page}, fetch=False)
    assert r["changed"] == 1 and r["changes"][0]["after"]["gates"] == ["loyalty"], r["changes"]
    assert json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='s1'").fetchone()[0]) == ["loyalty"]
    assert con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='s1' AND kind='update' AND "
                       "reviewer='rules'").fetchone()[0] == 1
    assert C.revalidate(con, page_texts={URL: page}, fetch=False)["changed"] == 0     # idempotent


def test_stated_gates_rewards_account_fine_print():
    # (2026-12-11, chain-apply blind check) DQ's "$8 Meal Deal" fine print "Must create a DQ Rewards account to
    # receive deal" was served with no condition
    fries = {"title": "$1 any size fries once a week in December", "price": 1.0, "gates": "[]",
             "sources": json.dumps([{"url": URL, "quote": "Loaded Rewards members get any size fries for $1, once a "
                                                          "week, all month long. Redeem online or in the Arby's app."}])}
    # (the banner's "Redeem online or in the Arby's app" is no app-only condition: its legal text says in-store and
    # drive-thru orders of $5+ qualify; blind check of the live apply, 2026-12-11)
    assert set(C.stated_gates(fries, None)) == {"loyalty"}
    dq = {"title": "$8 Meal Deal: chicken strips or cheeseburger, fries, drink and sundae", "price": 8.0, "gates": "[]",
          "sources": json.dumps([{"url": URL, "quote": "$8 Meal Deal. Must create a DQ Rewards account to receive deal."}])}
    assert set(C.stated_gates(dq, None)) == {"loyalty"}
    req = {"title": "$5 off $25", "price": None, "gates": "[]",
           "sources": json.dumps([{"url": URL, "quote": "$5 off orders of $25. A rewards account is required."}])}
    assert set(C.stated_gates(req, None)) == {"loyalty"}
    plain = {"title": "$6 meal", "price": 6.0, "gates": "[]",
             "sources": json.dumps([{"url": URL, "quote": "Order the $6 meal online or in the app."}])}
    assert C.stated_gates(plain, None) == {}


def test_reconsider_an_offer_excluded_for_a_signup_gate_its_words_do_not_state():
    # (2026-12-11, chain-apply) Arby's "$1 fries for Loaded Rewards members" and Wendy's "account registration
    # required" were excluded by rule for a model-written 'signup' gate; a real join reward stays excluded
    con = fresh_db()
    ins = "INSERT INTO chain_offer (offer_id, brand_key, title, terms, gates, sources, status, confidence) VALUES (?,?,?,?,?,?,?,?)"
    con.execute(ins, ("w1", "wendys", "$2 off every Biggie Bag delivery order placed in the app",
                      "Wendy's account registration required.", json.dumps(["app", "delivery_only", "signup"]),
                      json.dumps([{"url": URL, "quote": "get $2 off every biggie bag delivery order placed in the app"}]),
                      "excluded", "low"))
    con.execute(ins, ("s1", "sonic", "Free burger when you join Sonic Rewards", "", json.dumps(["new_customer", "signup"]),
                      json.dumps([{"url": URL, "quote": "join sonic rewards and get a free burger"}]), "excluded", "low"))
    con.commit()
    assert C.reconsider_exclusions(con) == 1
    c = con.execute("SELECT change_id, offer_id, after FROM chain_offer_change WHERE kind='reconsider'").fetchall()
    assert [r[1] for r in c] == ["w1"] and json.loads(c[0][2])["gates"] == ["app", "delivery_only"]
    assert C.decide(con, c[0][0], "approved", "agent", "ok")
    o = dict(con.execute("SELECT status, gates FROM chain_offer WHERE offer_id='w1'").fetchone())
    assert o["status"] == "active" and json.loads(o["gates"]) == ["app", "delivery_only"], o
    assert C.reconsider_exclusions(con) == 0       # asked once


def test_revalidate_queues_removal_of_an_app_gate_named_as_one_more_way_to_order():
    con = fresh_db()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, terms, price, gates, sources, status, confidence) "
                "VALUES (?,?,?,?,?,?,?,?,?)", ("lc1", "little caesars", "$6.99 large Cheesy Garlic Pepperoni pizza, "
                "Hot-N-Ready 4-8pm", "Hot-N-Ready from 4-8pm (also orderable online or in the app) through Dec 27, 2026.",
                6.99, json.dumps(["app"]), json.dumps([{"url": URL, "quote": "available for $6.99 through dec. 27"}]),
                "active", "medium"))
    con.commit()
    r = C.revalidate(con, page_texts={}, fetch=False)
    q = con.execute("SELECT after, verdict FROM chain_offer_change WHERE offer_id='lc1' AND kind='update'").fetchall()
    assert r["queued"] >= 1 and [(json.loads(a), v) for a, v in q] == [({"gates": []}, "queued")], q
    assert json.loads(con.execute("SELECT gates FROM chain_offer WHERE offer_id='lc1'").fetchone()[0]) == ["app"]
    C.revalidate(con, page_texts={}, fetch=False)          # queued once
    assert con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='lc1' AND kind='update'").fetchone()[0] == 1


def test_page_limits_read_the_legal_text_printed_after_the_offer():
    # (2026-12-11, chain-legal) Arby's $1 fries: "orders of $5+" and "Not valid for delivery orders" in its own legal
    page = ("Any size fries for $1 Might as well make it an XL "
            "Loaded Rewards members get any size fries for $1, once a week, all month long. Redeem online or in the "
            "Arby's app. December Monthly XL Boost - Legal Valid thru 12/31/26 at participating U.S. locations for "
            "in-store/drive-thru ordering & pick-up orders of $5+. Must have an active Arby's Rewards account. Not "
            "valid for delivery orders. BOGO Starts Now Buy one sandwich, get one free. Not available through "
            "3rd-party delivery. $7.99 Meat & 3")
    fries = {"title": "Any size fries for $1 once a week", "terms": "", "gates": "[]", "tags": "{}",
             "sources": json.dumps([{"url": URL, "quote": "any size fries for $1"}])}
    lim = C.page_limits(fries, page)
    assert "not for delivery orders" in lim["limit_note"] and "orders of $5+" in lim["limit_note"], lim
    assert lim.get("min_spend") == 5.0
    o2, added = C.with_page_limits(fries, page)
    assert "min_spend" in json.loads(o2["gates"]) and json.loads(o2["tags"])["min_spend"] == [5.0]
    bogo = {**fries, "title": "Buy one sandwich, get one free", "sources": json.dumps([{"url": URL, "quote": "Buy one sandwich, get one free"}])}
    assert C.page_limits(bogo, page)["limit_note"] == [], "no legal marker before the next offer: nothing read"


def test_removing_the_app_gate_moves_an_app_channel_offer_to_any():
    con = fresh_db()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, gates, channel, sources, status, confidence) VALUES "
                "(?,?,?,?,?,?,?,?)", ("a1", "arbys", "Any size fries for $1", json.dumps(["app", "loyalty"]), "app",
                                      json.dumps([{"url": URL, "quote": "any size fries for $1"}]), "active", "medium"))
    con.commit()
    cid = C.log_change(con, "a1", "arbys", "update", {"gates": ["app", "loyalty"]}, {"gates": ["loyalty"]}, "rules",
                       {"url": URL, "quote": None}, "test", "queued")
    assert C.decide(con, cid, "approved", "agent", "ok")
    o = dict(con.execute("SELECT channel, gates FROM chain_offer WHERE offer_id='a1'").fetchone())
    assert o["channel"] == "any" and json.loads(o["gates"]) == ["loyalty"], o


def test_hand_read_terms_keep_every_source_on_the_table_row():
    con = fresh_db()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, price, gates, sources, status, confidence) VALUES "
                "(?,?,?,?,?,?,?,?)", ("q1", "mcdonalds", "$8 Quarter Pounder with Cheese meal with medium fries and a drink",
                                      8.0, json.dumps(["app", "select_locations"]),
                                      json.dumps([{"url": URL, "kind": "brand_site", "quote": "for $8 today in the app"}]),
                                      "active", "medium"))
    con.commit()
    r = C.revalidate(con, page_texts={}, fetch=False)
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='q1'").fetchone())
    urls = [s["url"] for s in json.loads(o["sources"])]
    # (review of #40) the walk-in release does not remove the app gate by rule: removal is queued for the reviewer
    assert json.loads(o["gates"]) == ["app", "select_locations"] and len(urls) == 3, (o["gates"], urls)
    assert any("corporate.mcdonalds.com" in u for u in urls) and r["changed"] == 1 and r["queued"] == 1
    q = con.execute("SELECT change_id, after FROM chain_offer_change WHERE offer_id='q1' AND verdict='queued'").fetchall()
    assert len(q) == 1 and json.loads(q[0][1]) == {"gates": ["select_locations"]}
    r2 = C.revalidate(con, page_texts={}, fetch=False)
    assert r2["changed"] == 0 and r2["queued"] == 0
    assert C.decide(con, q[0][0], "approved", "reviewer")
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='q1'").fetchone())
    assert json.loads(o["gates"]) == ["select_locations"]
    r3 = C.revalidate(con, page_texts={}, fetch=False)
    assert r3["changed"] == 0 and r3["queued"] == 0


def test_a_foods_origin_is_no_region():
    """(review of #42) Bruegger's "$9 baker's dozen ... two tubs of made-in-Vermont cream cheese" carried regions
    ["VT"] and was served only in Vermont. A region limit comes from words about where the offer runs."""
    from dealfinder.atlas import discover as D
    bru = {"title": "$9 baker's dozen bagels every Monday for rewards members",
           "terms": "Every Monday, rewards members can get a baker's dozen bagels for $9, with two tubs of made-in-Vermont "
                    "cream cheese added for $6 more, for pickup.", "regions": '["VT"]'}
    assert C.regions_of(bru) is None
    assert D.states_named(bru["terms"]) is None
    assert D.states_named("Texas-style brisket plate for $12 at Texas locations only") == ["TX"]
    assert D.states_named("$6 martinis every Monday, Florida locations only") == ["FL"]
    assert C.regions_of({"title": "$6 martinis every Monday, Florida locations only", "regions": '["FL"]'}) == '["FL"]'
    con = fresh_db()
    C._put(con, {"offer_id": "bru", "brand_key": "bruegger bagels", "status": "active", **bru})
    con.execute("UPDATE chain_offer SET regions='[\"VT\"]' WHERE offer_id='bru'")     # stored before the rule
    r = C.revalidate(con, page_texts={}, fetch=False)
    assert con.execute("SELECT regions FROM chain_offer WHERE offer_id='bru'").fetchone()[0] is None, r
    assert C.revalidate(con, page_texts={}, fetch=False)["changed"] == 0


def test_one_store_offers_never_serve_every_branch():
    """(2026-11-20, live) Ono Hawaiian BBQ's "Buy one, get one free, in-store, at Woodland Hills grand opening on Nov
    20" was approved and served at every branch. An offer tied to one store or its event is excluded by rule: a new
    one when proposed, a served one by the re-validation pass."""
    from dealfinder.atlas import discover as D
    for t in ("Buy one, get one free, in-store, at Woodland Hills grand opening on Nov 20", "Free fries, this location only",
              "$5 off at our 123 Main Street store", "Grand Opening: free tacos for a year", "BOGO, Woodland Hills store only"):
        assert D.one_location({"title": t}), t
    for t in ("$5 off at participating locations", "Free fries in the app", "Grand Slam $9.99 all day",
              "$6 meal deal at select restaurants", "Taco Tuesday at all locations",
              # (review of #42) a store named as an exception, a headquarters address, a menu's "grand opening"
              "$6 meal deal. Not valid at the Times Square location.", "BOGO tacos. Airport store only items excluded.",
              "$1 burgers at all locations. Corporate HQ: 1234 Main Street, Irvine, CA.",
              "Celebrate the grand opening of our new menu with $5 bowls", "Free cone day at every Dairy Queen location only today",
              "Kids eat free at participating locations. Downtown Disney location excluded."):
        assert not D.one_location({"title": t}), t
    con = fresh_db()
    ono = {"title": "Buy one, get one free, in-store, at Woodland Hills grand opening on Nov 20", "deal_type": "bogo",
           "sources": [{"url": URL, "quote": "buy one, get one free! available in-store only!"}]}
    r = C.propose(con, "examplechain", [ono], {URL: PAGE}, "page_reader")
    o = dict(con.execute("SELECT status FROM chain_offer").fetchone())
    rule = con.execute("SELECT rule, verdict FROM chain_offer_change").fetchone()
    assert o["status"] == "excluded" and "one store" in rule[0] and rule[1] == "auto_applied" and r["queued"] == 0, (o, rule)
    # a served one (approved before the rule) is excluded by the re-validation, and logged
    con = fresh_db()
    brand_row(con, "o1", ono["title"], None)
    C.migrate(con)
    rv = C.revalidate(con, page_texts={}, fetch=False)
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='o1'").fetchone()[0] == "excluded", rv
    assert rv["changes"][0]["after"]["status"] == "excluded" and "one store" in rv["changes"][0]["why"], rv["changes"]
    assert C.revalidate(con, page_texts={}, fetch=False)["changed"] == 0


def test_meals_the_title_names_are_the_offers_dayparts():
    """(2026-11-20, live) McDonald's "$4 breakfast meal" was served "every day, hours not listed"; Ledo's "$12.99
    dine-in lunch" was typed lunch, dinner and late night; Wendy's "for breakfast, lunch or dinner" breakfast only."""
    assert C.dayparts_of({"title": "$4 breakfast meal: sausage McMuffin"}) == ["breakfast"]
    assert C.dayparts_of({"title": "$1 off premium combo for breakfast, lunch or dinner"}) == ["breakfast", "dinner", "lunch"]
    assert C.dayparts_of({"title": "From $5: McDouble meal (lunch to late night)"}) == ["dinner", "late_night", "lunch"]
    assert C.dayparts_of({"title": "$12.99 dine-in lunch: soup, salad & breadsticks"}) == ["lunch"]
    assert C.dayparts_of({"title": "$6 Meal Deal"}) is None and C.dayparts_of({"title": "Happy hour $5 bites"}) is None
    con = fresh_db()
    brand_row(con, "b1", "$4 breakfast meal: sausage McMuffin with hash browns", 4.0)
    con.execute("INSERT INTO tags (deal_id, dim, value) VALUES ('b1','daypart','lunch')")
    con.commit()
    C.migrate(con)
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='b1'").fetchone())
    assert json.loads(o["dayparts"]) == ["breakfast"], o["dayparts"]
    assert C.as_deal(o)["tags"]["daypart"] == ["breakfast"]
    from dealfinder.atlas import rank
    assert rank.unlisted_hours({"title": o["title"]}) == "breakfast hours"
    assert rank.unlisted_hours({"title": "$6 Meal Deal"}) == "hours not listed"


def test_the_same_archived_capture_is_never_news():
    """(2026-11-20, live) Casey's SAVE7 lost its with_purchase gate between two cycles that read the same archived
    copy: the offer was migrated with no page sha, so the first reading of the capture after migration was news. One
    capture address is one text: no proposal is made from it, and its sha is recorded."""
    arch = "https://web.archive.org/web/20261117221329id_/https://www.examplechain.test/"
    con = fresh_db()
    brand_row(con, "s7", "$7 off two large pizzas with code SAVE7", None, url=arch, gates=("code", "with_purchase"))
    C.migrate(con)
    page = PAGE.replace("</body>", "<p>Save $7 on two large pizzas with promo code SAVE7.</p></body>")
    r = C.propose(con, "examplechain", [{"offer_id": "s7", "title": "$7 off two large pizzas with code SAVE7",
                                         "gates": ["code"], "sources": [{"url": arch, "quote": "save $7 on two large pizzas"}]}],
                  {arch: page}, "archive")
    assert r["same"] == 1 and r["queued"] == 0 and r["applied"] == 0, r
    o = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='s7'").fetchone())
    assert json.loads(o["gates"]) == ["code", "with_purchase"] and C._source_sha(o, arch) == C.page_sha(page)
    # a live page read for the first time since is still news (it may have changed since the offer was settled)
    con = fresh_db()
    brand_row(con, "s8", "$7 off two large pizzas with code SAVE7", None, gates=("code", "with_purchase"))
    C.migrate(con)
    r = C.propose(con, "examplechain", [{"offer_id": "s8", "title": "$7 off two large pizzas with code SAVE7",
                                         "gates": ["code"], "sources": [{"url": URL, "quote": "save $7"}]}], {URL: page}, "page_reader")
    assert r["queued"] == 1, r


LEDO = ("<html><body><h2>$6 calzone tuesdays</h2><p>every tuesday, enjoy a $6 calzone all day long!</p>"
        "<h2>lunch deal - 6 jumbo wings, small fries &amp; drink</h2><p>$11.99</p><p>enjoy our great lunch deal! six jumbo "
        "wings with your choice of sauce served with small fries and a drink! available mon-fri: 11 am - 3 pm.</p>"
        "<h2>2 for tuesday for $29*</h2><p>get two 2 meat plates for just $29*.</p><p>valid in-store or online.</p>"
        "<p>available on tuesdays only.</p><h2>wild westerner wednesday for $10.85</h2><p>a westerner meal deal.</p>"
        "<h2>rewards</h2><p>free drink, any size 450 beans</p><p>$1 off your order 150 beans</p>"
        "<p>limited-time deals on our best sellers - taste more, pay less!</p>"
        "<p>Our restaurants serve lunch and dinner every day; walk-ins welcome at every location, and catering too.</p>"
        "</body></html>")


def test_real_offers_settle_without_the_owner():
    """(2026-11-20, live) 27 items sat "needing the owner", most of them ordinary offers: the reviewer quoted the
    offer's own card (Ledo's hours line, Dickey's "available on tuesdays only."), the check read only an excerpt that
    dropped overlapping text, and points redemptions ("for 450 app beans") had no join words beside the quote. The
    quote is checked on the whole page, the offer's card counts, an earned offer may be excluded, a held verdict is
    checked again without a model call, and a heading quote is still held."""
    con = fresh_db()
    url = "https://www.examplechain.test/deals"
    C.propose(con, "examplechain", [
        {"title": "$11.99 weekday lunch: 6 jumbo wings, small fries & drink", "price": 11.99,
         "sources": [{"url": url, "quote": "lunch deal - 6 jumbo wings"}]},
        {"title": "2 meat plates for $29 every Tuesday", "price": 29.0, "sources": [{"url": url, "quote": "2 for tuesday"}]},
        {"title": "Free drink up to $10 value for 450 app beans", "price": 0.0, "sources": [{"url": url, "quote": "free drink"}]},
        {"title": "Westerner meal $10.85 on Wednesdays", "price": 10.85, "sources": [{"url": url, "quote": "westerner"}]}],
        {url: LEDO}, "page_reader")
    ids = {t: cid for cid, t in con.execute("SELECT c.change_id, o.title FROM chain_offer_change c JOIN chain_offer o USING(offer_id)")}
    calls = []

    def fake(prompt, meta):
        calls.append(prompt)
        return {"verdicts": [
            {"change_id": ids["$11.99 weekday lunch: 6 jumbo wings, small fries & drink"], "verdict": "accept",
             "reason": "x", "quote": "available mon-fri: 11 am - 3 pm."},
            {"change_id": ids["2 meat plates for $29 every Tuesday"], "verdict": "accept", "reason": "x",
             "quote": "available on tuesdays only."},
            {"change_id": ids["Free drink up to $10 value for 450 app beans"], "verdict": "exclude", "reason": "earned",
             "quote": "free drink, any size"},
            {"change_id": ids["Westerner meal $10.85 on Wednesdays"], "verdict": "accept", "reason": "x",
             "quote": "limited-time deals on our best sellers - taste more, pay less!"}]}
    r = C.review(con, page_texts={url: LEDO}, fetch=False, llm_call=fake)
    assert r["accept"] == 2 and r["exclude"] == 1 and r["unverified"] == 1, r
    st = {t: s for t, s in con.execute("SELECT title, status FROM chain_offer")}
    assert st["$11.99 weekday lunch: 6 jumbo wings, small fries & drink"] == "active" and \
        st["Free drink up to $10 value for 450 app beans"] == "excluded" and \
        st["Westerner meal $10.85 on Wednesdays"] == "uncertain", st
    # a verdict held under the old check settles on the page without asking the model again
    con.execute("UPDATE chain_offer_change SET note=? WHERE change_id=?",
                ("reviewer quote is about another offer (accept): limited-time deals on our best sellers - taste more, pay less!",
                 ids["Westerner meal $10.85 on Wednesdays"]))
    cid = C.log_change(con, next(o for o, t in con.execute("SELECT offer_id, title FROM chain_offer") if t.startswith("2 meat")),
                       "examplechain", "update", {"price": 29.0}, {"price": 29.0}, "rules", {"url": url}, "x", "queued")
    con.execute("UPDATE chain_offer_change SET note=? WHERE change_id=?",
                ("reviewer quote not on the page (accept): get two 2 meat plates for just $29*.", cid))
    con.commit()
    calls.clear()
    r = C.review(con, page_texts={url: LEDO}, fetch=False, llm_call=fake)
    assert r["held_settled"] == 1 and not calls, (r, calls)
    assert con.execute("SELECT verdict FROM chain_offer_change WHERE change_id=?", (cid,)).fetchone()[0] == "approved"
    assert "names its item, price or discount" in C.REVIEW_PROMPT
    # overlapping excerpt spans are merged, not cut
    text = "x " * 400 + "lunch deal $11.99 six jumbo wings available mon-fri" + " y" * 400
    assert "available mon-fri" in C._excerpt({"title": "weekday lunch jumbo wings", "price": 11.99}, text, span=30)


# ---------------------------------------------------------------- chain happy hours (2026-11-20)
BWW = {"title": "Happy hour Mon-Fri 3-6pm: $6 strawberry margarita, $5 mozzarella sticks", "terms": "dine-in only",
       "deal_type": "happy_hour",
       "items": [{"name": "strawberry margarita", "price": 6}, {"name": "mozzarella sticks", "price": 5},
                 {"name": "tall draft beers", "price": 4}],
       "windows": [{"days": [0, 1, 2, 3, 4], "start_time": "15:00", "end_time": "18:00"}],
       "sources": [{"url": "https://www.examplechain.test/happy-hour", "quote": "monday - friday happy hour $3-6 from 3-6 pm"}]}
CHILI = {"title": "Happy hour: $3 select beers, $5 house wine", "deal_type": "happy_hour",
         "terms": "happy hour prices and availability vary by location, so see your local chili's for details",
         "items": [{"name": "16 oz. bud light", "price": 3}, {"name": "house red or white wine", "price": 5}],
         "windows": [{"days": None, "start_time": None, "end_time": None}], "sources": []}


def test_happy_hour_kind_parts_and_label():
    """A happy hour is typed 'happy_hour' (never 'lto', whatever else its words say); its items split into bar drinks
    and food by the Dish taxonomy (a beer-and-burger combo, "sushi & sip" are neither); a happy hour with no hours is
    labelled for the alternatives: "times vary" when its words say so, "times not listed" otherwise."""
    assert C.offer_kind_of(BWW) == "happy_hour"
    assert C.offer_kind_of({"title": "Happy hour, limited time: $5 drafts", "valid_to": "2026-12-31"}) == "happy_hour"
    assert C.offer_kind_of({"title": "$5 bevvies on Thursdays"}) is None
    p = C.happy_hour_parts(BWW)
    assert [i["name"] for i in p["drinks"]] == ["strawberry margarita", "tall draft beers"], p
    assert [i["name"] for i in p["food"]] == ["mozzarella sticks"], p
    assert C._alcohol_item("$23 beer or cider, cheeseburger & movie ticket") is None
    assert C._alcohol_item("sushi & sip pairing") is None and C._alcohol_item("drinks") is True
    assert C.hh_label(BWW) is None                                   # stated hours: may lead
    assert C.hh_label(CHILI) == C.HH_VARY_LABEL
    tgi = {"title": "$5 happy hour on cocktails, beers, wines and bites", "terms": "dine-in only. void where prohibited "
           "by law", "windows": [{"days": None}]}
    assert C.hh_label(tgi) == C.HH_UNLISTED_LABEL


def test_happy_hour_state_law_at_the_branch():
    """ontology.json drink_discount_law `happy_hour`: drink prices of a chain happy hour are not served at a branch in a
    state that bars them (food prices are, labelled); where the rule is unclear to us the row is served with the law
    said; elsewhere it is unchanged. The branch's address state wins over its point. A drink-only weekday special is
    dropped where `day_specials` is barred too (Utah, Massachusetts), and kept in North Carolina (all-day specials are
    allowed there)."""
    from dealfinder.atlas import ontology as O
    boston, slc, okc, nyc, charlotte = (42.36, -71.06), (40.76, -111.89), (35.47, -97.52), (40.75, -73.99), (35.22, -80.84)
    assert O.law_state_at(*boston) == "MA" and O.law_state_at(*nyc) is None
    # (review of #52) Vermont (its Regulation 43) and Alaska are banned; Oklahoma allows drink specials (37A O.S.
    # 6-102(4)(b)); Indiana, Ohio and others allow them only inside stated hours; South Carolina is a caveat
    assert O.happy_hour_law("NC")["rule"] == "banned" and O.happy_hour_law("VT")["rule"] == "banned"
    assert O.happy_hour_law("AK")["rule"] == "banned" and O.happy_hour_law("SC")["rule"] == "caveat"
    assert O.happy_hour_law("NY") is None and O.happy_hour_law("OK") is None
    assert O.happy_hour_law("IN")["rule"] == "hours" and O.happy_hour_law("OH")["hours"] == [None, "21:00"]
    for e in O.DRINK_LAW.values():                       # every state the table names cites its source and the day
        assert e.get("source", "").startswith("https://") and e.get("read"), e
    d = {**BWW, "offer": {**BWW, "offer_kind": "happy_hour"}}
    x = C.law_at_branch(d, {"lat": boston[0], "lon": boston[1]})
    assert x["title"].startswith("Happy hour food: mozzarella sticks") and [i["name"] for i in x["items"]] == ["mozzarella sticks"]
    assert "204 CMR 4.03" in x["law_note"] and x["law"]["state"] == "MA"
    assert C.law_at_branch({**CHILI, "offer": CHILI}, {"lat": slc[0], "lon": slc[1]}) is None     # drinks only
    tgi = {"title": "$5 happy hour on cocktails, beers, wines and bites", "offer_kind": "happy_hour", "windows": []}
    assert C.law_at_branch({**tgi, "offer": tgi}, {"lat": boston[0], "lon": boston[1]}) is None   # no food price to serve
    shrimp = {"title": "$7 bang bang shrimp social hour on Wednesdays", "items": [{"name": "bang bang shrimp", "price": 7}]}
    assert C.law_at_branch({**shrimp, "offer": shrimp}, {"lat": boston[0], "lon": boston[1]})["title"] == shrimp["title"]
    assert C.law_at_branch({**CHILI, "offer": CHILI}, {"lat": okc[0], "lon": okc[1]}) is not None
    assert O.law_state_at(*okc) is None, "Oklahoma is no longer listed"
    sc = C.law_at_branch({**CHILI, "offer": CHILI}, {"lat": 34.0, "lon": -81.03})      # Columbia, SC: caveat
    assert sc["title"] == CHILI["title"] and "South Carolina" in sc["law_note"]
    assert C.law_at_branch(d, {"lat": nyc[0], "lon": nyc[1]}) is d
    assert C.law_at_branch(d, {"lat": nyc[0], "lon": nyc[1], "addr": "1 Main St, Salt Lake City, UT 84101"})["law"]["state"] == "UT"
    wed = {"title": "Half-price bottles of wine on Wednesdays", "days": [2], "items": [{"name": "bottle of wine", "price": None}]}
    assert C.drink_day_special(wed)
    assert C.law_at_branch(wed, {"lat": boston[0], "lon": boston[1]}) is None
    assert C.law_at_branch(wed, {"lat": charlotte[0], "lon": charlotte[1]}) is wed
    assert not C.drink_day_special({"title": "Kids eat free on Tuesdays", "days": [1]})


def test_review52_hours_states_clip_the_happy_hour_window():
    """(review of PR #52) Where the state allows happy-hour drink prices only inside set hours (Ohio: not after 9pm,
    Ohio Adm. Code 4301:1-1-50; Alabama 10am-9pm), a chain happy hour is served inside them: "3pm-close" in Columbus
    ends at 9pm, 3-6pm is untouched, one wholly outside serves its food prices only; elsewhere it is unchanged."""
    from dealfinder.atlas import ontology as O
    cols, bham, nyc = (39.96, -83.0), (33.52, -86.8), (40.75, -73.99)
    assert O.law_state_at(*cols) == "OH" and O.law_state_at(*bham) == "AL"
    late = {**BWW, "windows": [{"days": [0, 3], "start_time": "15:00", "end_time": None, "hours_basis": "start_only"}],
            "start_time": "15:00", "end_time": None}
    x = C.law_at_branch({**late, "offer": late}, {"lat": cols[0], "lon": cols[1]})
    assert x["windows"][0]["end_time"] == "21:00" and x["end_time"] == "21:00" and "9pm" in x["law_note"], x
    early = {**BWW, "windows": [{"days": [0], "start_time": "15:00", "end_time": "18:00"}], "start_time": "15:00",
             "end_time": "18:00"}
    y = C.law_at_branch({**early, "offer": early}, {"lat": cols[0], "lon": cols[1]})
    assert y["windows"][0]["end_time"] == "18:00" and "law_clipped" not in y and y["law"]["state"] == "OH"
    night = {**BWW, "windows": [{"days": [4], "start_time": "21:30", "end_time": "23:30"}], "start_time": "21:30",
             "end_time": "23:30"}
    z = C.law_at_branch({**night, "offer": night}, {"lat": bham[0], "lon": bham[1]})
    assert z["title"].startswith("Happy hour food: mozzarella sticks"), z
    assert C.law_at_branch({**late, "offer": late}, {"lat": nyc[0], "lon": nyc[1]})["end_time"] is None


def test_seed_pages_puts_hand_found_happy_hour_pages_first():
    """A seed chain's `pages` (its happy-hour page, found on its own site through verify._get) come before the probe's
    deals / home / rewards pages, once each; a chain that refused the probe gives none."""
    old = C.seed_chains
    try:
        C.seed_chains = lambda: {"examplechain": {"brand_key": "examplechain", "name": "Example Chain",
                                                  "pages": [{"url": "https://ex.test/happy-hour", "kind": "happy_hour", "probe": "ok"},
                                                            {"url": "https://ex.test/x", "kind": "happy_hour", "probe": "js"}],
                                                  "probe": {"home": "https://ex.test/", "deals_url": "https://ex.test/happy-hour"}},
                                 "refuser": {"brand_key": "refuser", "name": "R", "pages": [{"url": "https://r.test/hh"}],
                                             "probe": {"refused": True}}}
        name, pages = C.seed_pages("examplechain")
        assert [p["url"] for p in pages] == ["https://ex.test/happy-hour", "https://ex.test/"], pages
        assert pages[0]["kind"] == "happy_hour"
        assert C.seed_pages("refuser")[1] == []
    finally:
        C.seed_chains = old


def test_happy_hour_served_row_carries_its_label():
    """as_deal: a happy-hour chain_offer row reads deal_type happy_hour (also a row typed before the kind existed) and,
    with no hours, carries the alternatives label `hh_alt`; one with stated hours does not."""
    def row(o, kind):
        return {"offer_id": "hh1", "brand_key": "examplechain", "title": o["title"], "terms": o["terms"], "price": None,
                "items": json.dumps(o["items"]), "windows": json.dumps(o["windows"]), "offer_kind": kind, "status": "active",
                "confidence": "high", "sources": "[]", "tags": "{}", "gates": "[]", "dayparts": "[]", "audience": "[]",
                "categories": "[]", "dishes": "[]"}
    a = C.as_deal(row(CHILI, None))
    assert a["deal_type"] == "happy_hour" and a["hh_alt"] == C.HH_VARY_LABEL, a
    b = C.as_deal(row(BWW, "happy_hour"))
    assert "hh_alt" not in b and b["days"] == [0, 1, 2, 3, 4] and b["start_time"] == "15:00"


# ---------------------------------------------------------------- review of PR #52
BONEFISH_PAGE = ("social hour menu ... $1 off select spirits (single liquor mixed drinks) absolut, tito's ... social hour "
                 "menu, products, price, and times vary by location based on availability and regionality. we look "
                 "forward to seeing you in the bar. cheers! not valid in oklahoma, massachusetts, north carolina and "
                 "gwinnett and fulton county, ga. *these items are cooked to order.")
RUBY_PAGE = ("monday: house wine. canyon road chardonnay or cabernet sauvignon for $6. upgrade to a 9 oz pour for $3 more. "
             "florida locations offer $6 tito's handmade vodka martinis on mondays instead. does ruby tuesday have a "
             "happy hour? ... not valid for online ordering, takeout or delivery.")
RED_ROBIN_PAGE = ("preview house margarita $6 small margarita lime, strawberry ... preview lagunitas $7 16 oz. craft drafts "
                  "upgrade to 22 oz. for only $2 more. available only at participating locations in apple valley, "
                  "bakersfield, chino, henderson and las vegas, nevada and prescott, az. only available at participating "
                  "locations.")


def test_review52_where_the_page_says_the_offer_does_not_run():
    """The blind reading of every chain happy-hour row (2 readers, 20 rows) found 3 of its 6 wrong rows wrong on where:
    Bonefish's "not valid in oklahoma, massachusetts, north carolina and gwinnett and fulton county, ga", Ruby
    Tuesday's "florida locations offer $6 tito's martinis on mondays instead" (the Monday wine row ran in Florida),
    Red Robin's Lagunitas "available only at participating locations in [CA cities], ... nevada and prescott, az".
    Read by rule into tags: states never served (`not_region`), the rest said (`limit_note`)."""
    bf = {"title": "Happy hour: $7 fresh margarita; $1 off select spirits", "windows": [{"days": None}], "tags": "{}"}
    lim = C.page_limits(bf, BONEFISH_PAGE)
    assert lim["not_region"] == ["MA", "NC", "OK"], lim
    assert lim["limit_note"] == ["not valid in gwinnett and fulton county, GA"], lim
    wine = {"title": "$6 house wine (6 oz) every Monday", "windows": [{"days": [0]}]}
    mai = {"title": "$6 island mai tai every Thursday", "windows": [{"days": [3]}]}
    tito = {"title": "$6 Tito's handmade vodka martinis every Monday, Florida locations only", "regions": '["FL"]',
            "windows": [{"days": [0]}]}
    assert C.page_limits(wine, RUBY_PAGE)["not_region"] == ["FL"]
    assert C.page_limits(mai, RUBY_PAGE)["not_region"] == [], "only the Monday offer gives way"
    assert C.page_limits(tito, RUBY_PAGE)["not_region"] == [], "the offer that runs there instead"
    rr = C.page_limits({"title": "Happy hour Mon-Fri 3-6pm: $5 drafts, $7 craft drafts", "windows": [{"days": [0]}]},
                       RED_ROBIN_PAGE)
    assert rr["not_region"] == [] and rr["limit_note"] == ["lagunitas $7 only at listed locations (AZ, NV)"], rr
    assert C.page_limits(wine, "not valid for online ordering. not available in stores") == {"not_region": [], "limit_note": []}
    # stored in the tags, kept (a rule never lifts one), and served nowhere in those states
    o, added = C.with_page_limits(bf, BONEFISH_PAGE)
    assert added["not_region"] == ["MA", "NC", "OK"] and json.loads(o["tags"])["not_region"] == ["MA", "NC", "OK"]
    assert C.with_page_limits(o, BONEFISH_PAGE)[1] == {"not_region": [], "limit_note": []}
    from dealfinder.atlas import rank as R
    d = {"deal_id": "bf1", "scope": "brand", "brand_key": "bonefish grill", "title": bf["title"],
         "tags": {"not_region": ["MA", "NC", "OK"]}}
    def at(addr):
        return R.attach_brand_deals([d], [{"venue_id": "n/1", "name": "Bonefish Grill", "brand_key": "bonefish grill",
                                           "branch_of": "bonefish grill", "distance_m": 300, "addr": addr}])
    assert at("1 Main St, Raleigh, NC 27601") == [] and at("1 Main St, Tulsa, OK 74103") == []
    assert len(at("1 Main St, Tampa, FL 33602")) == 1
    assert C.not_served_in(d, "ma") and not C.not_served_in(d, None)
    # (blind panel) a dine-in happy hour is never attached at a takeout-format store ("Buffalo Wild Wings GO")
    hh = {"deal_id": "bw1", "scope": "brand", "brand_key": "buffalo wild wings", "title": "Happy hour Mon-Fri 3-6pm",
          "tags": {"gate": ["dine_in"]}}
    def bw(name):
        return R.attach_brand_deals([hh], [{"venue_id": "n/2", "name": name, "brand_key": "buffalo wild wings",
                                            "branch_of": "buffalo wild wings", "distance_m": 300}])
    assert bw("Buffalo Wild Wings GO") == [] and len(bw("Buffalo Wild Wings")) == 1


def test_review52_a_happy_hour_with_no_days_is_not_every_day():
    """World of Beer's and Kona Grill's happy-hour rows claimed every day where their pages name no day (both blind
    readers: wrong). A happy hour whose window has no days and whose words never say daily is 'unstated', on write and
    when served; one whose words say "daily 4-7pm" stays daily."""
    wob = {"offer_id": "w1", "brand_key": "world of beer", "title": "Happy hour: $4 and $5 select drafts, $6 select wines",
           "terms": "", "offer_kind": "happy_hour", "windows": json.dumps([{"days": None, "days_basis": "daily",
                                                                            "start_time": None, "end_time": None,
                                                                            "hours_basis": "unstated"}]),
           "sources": "[]", "tags": "{}", "gates": "[]", "items": "[]", "status": "active", "confidence": "high"}
    assert C.hh_days_unstated(wob)
    assert C.as_deal(wob)["windows"][0]["days_basis"] == "unstated"
    carr = {**wob, "title": "Happy hour: select bites and sips from $5, daily 4-7pm"}
    assert not C.hh_days_unstated(carr)
    tgi = {**wob, "title": "$5 happy hour", "sources": json.dumps([{"quote": "introducing $5 happy hour. in here, every "
                                                                              "day feels like friday"}])}
    assert C.hh_days_unstated(tgi), "a slogan is no schedule"
    assert not C.hh_days_unstated({**wob, "title": "$5 burgers", "offer_kind": "standing"})
    from dealfinder.atlas import search as S
    assert S.hh_when_text({"hh_alt": C.HH_VARY_LABEL}) == "days and times vary by location"
    assert S.hh_when_text({"hh_alt": C.HH_UNLISTED_LABEL, "days": [0, 1, 2, 3, 4]}) == \
        "Mon-Fri; times not listed"
    assert S.hh_when_text({"hh_alt": C.HH_VARY_LABEL, "days": [0, 3, 6]}) == "Mon, Thu, Sun; times vary by location"


def test_panel53_words_only_in_the_pages_script_data_do_not_confirm():
    """(Dunkin', 2026-11-23 panel baseline) The $6 meal deal stayed in the deals page's __NEXT_DATA__ after the page
    a person sees showed only the holiday menu, and the daily check confirmed it there. Found only after the embedded
    mark: held uncertain (served labelled, never the lead), an end queued for the reviewer; seen in the visible text
    again, it is confirmed as before."""
    from dealfinder.atlas import verify as V
    con = fresh_db()
    brand_row(con, "d1", "$6 Meal Deal", 6.0, quote="Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee")
    C.migrate(con)
    visible = ("<html><body><h1>'Tis the season</h1><p>Try the Cookie Butter Cloud Latte and the Toasted White Chocolate "
               "Signature Latte, back for the holidays at participating restaurants.</p>" + "<p>Holiday menu.</p>" * 8 +
               "</body></html>")
    page = visible + "\n" + V.EMBEDDED_MARK + "<p>Get the $6 Meal Deal: a sandwich, hash browns and a medium coffee " \
        "for just $6.</p></div>"
    assert C.embedded_only({"title": "$6 Meal Deal", "price": 6.0}, "Get the $6 Meal Deal: a sandwich", page)
    # (review of #56) still confirmed and served as before, an end queued for the reviewer once
    r = C.recheck(con, {URL: page}, fetch=False)
    assert r.get("embedded_only") == 1 and r["confirmed"] == 1 and r["ended"] == 0, r
    assert con.execute("SELECT status FROM chain_offer WHERE offer_id='d1'").fetchone()[0] == "active"
    q = con.execute("SELECT kind, rule FROM chain_offer_change WHERE offer_id='d1' AND verdict='queued'").fetchall()
    assert [x[0] for x in q] == ["end"] and "still served" in q[0][1], q
    r = C.recheck(con, {URL: page}, fetch=False)          # a second pass queues nothing new
    assert con.execute("SELECT COUNT(*) FROM chain_offer_change WHERE offer_id='d1' AND verdict='queued'").fetchone()[0] == 1
DNB_PAGE = ("<html><body><h2>Play & Eat Combo</h2><p>Pick your play for a $4.99 entrée. Choose any Power Card and get "
            "a fan-favorite entrée like Dave's Double Cheeseburger, Boneless Wings, and more.</p><h2>Half-price games"
            "</h2><p>Every Sunday and Wednesday.</p><p class='legal'>*Power Card purchase must be $25 or more. One per "
            "person. Dine-in only. Times Square, Hawaii, Canada entrée from $9.99.</p></body></html>")


def test_panel53_a_fine_print_purchase_minimum_is_said():
    """(Dave & Buster's, 2026-11-23 panel baseline: 3 wrong first rows) "with any power card" while the fine print says
    the Power Card purchase must be $25 or more: read by rule into the row (limit note, min_spend gate) and served in
    its terms; the sentence says it (search._one). A minimum on something the offer does not name is not its."""
    from dealfinder.atlas import verify as V
    o = {"brand_key": "examplechain", "title": "From $4.99 entree with any power card in the play & eat combo",
         "terms": "Choose any power card and get a fan-favorite entree for $4.99.", "windows": [{"days": None}],
         "gates": json.dumps(["with_purchase"]), "tags": "{}"}
    lim = C.page_limits(o, V.page_text(DNB_PAGE))
    assert lim["limit_note"] == ["needs a $25+ power card purchase"] and lim["min_spend"] == 25.0, lim
    o2, added = C.with_page_limits(o, V.page_text(DNB_PAGE))
    assert added["limit_note"] and json.loads(o2["tags"])["min_spend"] == [25.0] and "min_spend" in json.loads(o2["gates"])
    assert C.spend_note(o2) == "needs a $25+ power card purchase"
    d = C.as_deal({**o2, "offer_id": "x1", "status": "active", "sources": "[]"})
    assert d["summary"].endswith("needs a $25+ power card purchase"), d["summary"]
    assert C.with_page_limits(o2, V.page_text(DNB_PAGE))[1] == {"not_region": [], "limit_note": []}
    other = {**o, "title": "$10 wings on Sundays", "terms": "10 wings for $10."}
    assert "min_spend" not in C.page_limits(other, V.page_text(DNB_PAGE))
    assert C.spend_note({**o2, "title": "$4.99 entree with a $25+ power card purchase"}) is None   # the title says it


def test_panel53_hand_read_prices_per_option_and_branch_exceptions():
    """(2026-11-23 panel baseline) McDonald's "From $5: McDouble or McChicken meal" (the McDouble meal is $6) and Dave &
    Buster's $4.99 entree ($9.99 at Times Square): the hand-read terms (ontology.json chain_offer_terms) give each
    option's price, the condition and the branch exception; revalidate writes them, once."""
    con = fresh_db()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, price, items, gates, sources, status, confidence) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("m5", "mcdonalds", "From $5: McDouble or McChicken meal with 4-pc nuggets, small fries and small Coca-Cola "
                 "(lunch to late night)", 5.0, json.dumps([{"name": "mcdouble meal", "price": 5.0},
                                                         {"name": "mcchicken meal", "price": 5.0}]),
                 json.dumps(["select_locations"]), json.dumps([{"url": URL, "kind": "brand_site", "quote": "pick a mcdouble"}]),
                 "active", "high"))
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, price, items, gates, sources, status, confidence) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("db", "dave and buster", "From $4.99 entree with any power card in the play & eat combo", 4.99,
                 json.dumps([{"name": "entree", "price": 4.99}]), json.dumps(["with_purchase"]),
                 json.dumps([{"url": URL, "kind": "brand_site", "quote": "pick your play for a $4.99 entree"}]), "active", "high"))
    con.commit()
    r = C.revalidate(con, page_texts={}, fetch=False)
    m = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='m5'").fetchone())
    assert m["title"].startswith("$5 McChicken meal or $6 McDouble meal"), m["title"]
    assert sorted(i["price"] for i in json.loads(m["items"])) == [5.0, 6.0]
    assert any("prnewswire" in s["url"] for s in json.loads(m["sources"]))
    db = dict(con.execute("SELECT * FROM chain_offer WHERE offer_id='db'").fetchone())
    assert "$25+ Power Card purchase" in db["title"] and "min_spend" in json.loads(db["gates"]), db
    assert r["changed"] == 2 and C.revalidate(con, page_texts={}, fetch=False)["changed"] == 0
    ts = {"name": "Dave & Buster's", "website": "https://www.daveandbusters.com/locations/new-york-city-times-square",
          "addr": "234 West 42nd Street", "lat": 40.7565, "lon": -73.9886}
    assert C.price_at_branch(db, ts)["price"] == 9.99
    assert C.price_at_branch(db, {"name": "Dave & Buster's", "lat": 21.3, "lon": -157.85})["price"] == 9.99   # Hawaii
    assert C.price_at_branch(db, {"name": "Dave & Buster's", "addr": "1 Main St", "lat": 40.0, "lon": -75.0}) is None
    # the general rule, without hand-read terms: a "from $X" choice of options does not price every option at $X
    sm = C.unsmeared_items({"title": "From $7: chicken or fish sandwich meal", "items": [{"name": "chicken meal", "price": 7.0},
                                                                                       {"name": "fish meal", "price": 7.0}]})
    assert [i["price"] for i in sm] == [None, None]
    assert C.unsmeared_items({"title": "Papa Pairings: two or more items from $6.99 each", "items": [
        {"name": "pizza", "price": 6.99}, {"name": "wings", "price": 6.99}]}) is None
    assert C.unsmeared_items({"title": "From $7: chicken or fish meal", "items": [{"name": "chicken meal", "price": 7.0},
                                                                                {"name": "fish meal", "price": 8.0}]}) is None


def test_panel53_a_regional_site_is_that_states_offer():
    """(America's Best Wings, 2026-11-23 panel baseline) abwingsmd.com lists the Maryland stores; its combo was served
    at the DC branch. Every own page on the chain's name plus a state code or name: that state only. A domain that only
    looks so (pizzahut, sonicdrivein) is not."""
    def o(bk, host):
        return {"brand_key": bk, "sources": json.dumps([{"kind": "brand_site", "url": f"https://www.{host}/menu"}])}
    assert C.site_region(o("americas best wings", "abwingsmd.com")) == "MD"
    for bk, host in (("pizza hut", "pizzahut.com"), ("sonic", "sonicdrivein.com"), ("mcdonalds", "mcdonalds.com"),
                     ("dennys", "dennys.com"), ("americas best wings", "abwings.com")):
        assert C.site_region(o(bk, host)) is None, host
    con = fresh_db()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, price, sources, status, confidence) VALUES "
                "(?,?,?,?,?,?,?)", ("ab", "americas best wings", "Cheese burger combo $11.99 (reg. $16.99), limited time",
                                    11.99, o("americas best wings", "abwingsmd.com")["sources"], "active", "high"))
    con.commit()
    C.revalidate(con, page_texts={}, fetch=False)
    assert json.loads(con.execute("SELECT regions FROM chain_offer WHERE offer_id='ab'").fetchone()[0]) == ["MD"]


def test_panel57_a_branch_row_copied_from_the_chains_page_gives_way_to_the_chain_row():
    """Dave & Buster's Times Square: a venue row read off the chain's national Thanksgiving page ($4.99 entrée) is the
    chain table's offer (which says $9.99 at this branch): not served. The branch's own page, a page off the chain's
    site, another offer, or other weekdays are not copies."""
    con = fresh_db()
    thx = "https://www.daveandbusters.com/us/en/holidaydeals/thanksgiving"
    rows = [("e499", "$4.99 entrée with a $25+ Power Card purchase (Play & Eat combo), dine-in, one per person",
             "the entrée is from $9.99 at Times Square", thx, "active", None),
            ("wings", "10 wings from $10 with one sauce or rub, Sun, Mon and Thu, dine-in",
             None, "https://www.daveandbusters.com/us/en/play/specials", "active", [0, 3, 6]),
            ("ufc", "UFC membership: 50% off arcade games, 20% off food & non-alcoholic drinks", None,
             "https://www.daveandbusters.com/us/en/play/specials", "excluded", None)]
    for oid, title, terms, url, status, days in rows:
        con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, terms, sources, windows, status, confidence, "
                    "updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (oid, "dave and buster", title, terms, json.dumps([{"url": url, "kind": "brand_site"}]),
                     json.dumps([{"days": days}]) if days else None, status, "high", "2026-11-23"))
    con.commit()
    idx = C.copy_index(con)
    ts = {"venue_id": "way/1", "name": "Dave & Buster's", "branch_of": "dave and buster",
          "website": "https://www.daveandbusters.com/locations/new-york-city-times-square"}

    def row(title, urls, days=None):
        return {"deal_id": title[:8], "scope": "venue", "title": title, "days": days,
                "evidence": [{"url": u} for u in urls]}

    hit = C.chain_copy(row("$4.99 entrée (burger, fish & chips, wings, chicken, salad) with a $25+ power card "
                           "purchase, Mon-Fri", [thx]), ts, "dave and buster", idx)
    assert hit and hit["offer_id"] == "e499"
    # the same offer said on another page of the chain's site: its price and two words
    hit = C.chain_copy(row("10 traditional or boneless wings for $10, Sundays, Mondays & Thursdays",
                           ["https://www.daveandbusters.com/us/en/menu"], [0, 3, 6]), ts, "dave and buster", idx)
    assert hit and hit["offer_id"] == "wings"
    # an excluded chain offer is not served through its copy either
    hit = C.chain_copy(row("20% off food and non-alcoholic drinks with a UFC Watch membership",
                           ["https://www.daveandbusters.com/us/en/play/specials"]), ts, "dave and buster", idx)
    assert hit and hit["offer_id"] == "ufc"
    # the branch's own page (its website, or a /locations/<store> path): the same price and words are still the chain's
    # offer; its own price, or hours the chain row lacks, are the branch's
    assert C.chain_copy(row("$4.99 entrée with a power card purchase", [ts["website"], thx]), ts, "dave and buster",
                        idx)["offer_id"] == "e499"
    assert C.chain_copy(row("$6.99 entrée with a power card purchase", [ts["website"], thx]), ts, "dave and buster",
                        idx) is None
    assert C.chain_copy({**row("$4.99 entrée with a power card purchase",
                               ["https://www.daveandbusters.com/us/en/about/locations/staten-island"]),
                         "start_time": "16:00"}, ts, "dave and buster", idx) is None
    # a page off the chain's site (a blog, the mall's page)
    assert C.chain_copy(row("$4.99 entrée with a power card purchase", ["https://mallblog.test/dnb"]), ts,
                        "dave and buster", idx) is None
    # another offer on the same page; the same offer on other weekdays
    assert C.chain_copy(row("Half-price games all day", [thx]), ts, "dave and buster", idx) is None
    assert C.chain_copy(row("10 wings for $10 on Tuesdays", ["https://www.daveandbusters.com/us/en/play/specials"],
                            [1]), ts, "dave and buster", idx) is None
    # not a branch of that chain
    assert C.chain_copy(row("$4.99 entrée with a power card purchase", [thx]), ts, None, idx) is None
    # the index follows the table
    con.execute("UPDATE chain_offer SET title='$5.99 entrée', updated_at='2026-11-24' WHERE offer_id='e499'")
    con.commit()
    assert "5.99" in next(o for o in C.copy_index(con)["dave and buster"]["offers"] if o["offer_id"] == "e499")["prices"]


def test_panel57_a_pin_carrying_another_branchs_store_page_is_a_ghost():
    """(review of #56, r56-002) Papa John's "8015 5th Avenue" carries the page .../5804-5th-ave of the Papa John's mapped
    at 5804 5th Avenue, 1.9 km away: a ghost, not served as a branch. A pin a door away, a page no other venue holds,
    or the store at the page's own address are not."""
    con = fresh_db()
    page = "https://locations.papajohns.com/united-states/ny/11220/brooklyn/5804-5th-ave"
    rows = [("real", "5804 5th Avenue", 40.64058, -74.01524, page), ("ghost", "8015 5th Avenue", 40.62530, -74.02417, page),
            ("door", "5806 5th Avenue", 40.64070, -74.01510, page),
            ("alone", "100 Main Street", 40.70, -74.00, "https://locations.papajohns.com/united-states/ny/1/x/90-main-st")]
    for vid, addr, lat, lon, site in rows:
        con.execute("INSERT INTO venues (venue_id, name, brand_key, lat, lon, cell, website, addr) VALUES (?,?,?,?,?,?,?,?)",
                    (vid, "Papa John's", "papa johns", lat, lon, store.cell_of(lat, lon), site, addr))
    con.commit()
    g = C.ghost_branches(con)
    assert set(g) == {"ghost"} and g["ghost"]["peer"] == "real" and g["ghost"]["m"] > 1500, g


def test_a_foursquare_venue_with_only_the_chains_general_site_gets_no_chain_offers():
    """(2026-12-22) Subway "1410 7th St, Oakland", known only from Foursquare with subway.com as its site, had closed: of
    11 such places read against the chains' store lists 9 had. Its place stays; the chain's offers do not reach it. A store
    page, another source holding the same place, another source alone, or another site than the chain's: as before."""
    from dealfinder.atlas import brand_ask, search
    con = fresh_db()
    rows = [("fsq/old", "fsq", 0.0, "http://www.subway.com/"), ("fsq/page", "fsq", 0.01, "https://restaurants.subway.com/united-states/ca/oakland/1-a-st"),
            ("fsq/both", "fsq", 0.02, "https://www.subway.com"), ("node/both", "osm", 0.0205, None),
            ("overture/x", "overture", 0.03, "https://www.subway.com"), ("fsq/fb", "fsq", 0.04, "https://www.facebook.com/subwayoakland"),
            ("fsq/town", "fsq", 0.045, "https://www.subway.com/oakland-ca"), ("fsq/sub", "fsq", 0.05, "http://oakland.subway.com"),
            *((f"fsq/en{i}", "fsq", 0.052 + i / 1000, "https://www.subway.com/en-us") for i in range(3))]
    for vid, src, d, site in rows:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, lat, lon, cell, website, source) VALUES "
                    "(?,?,?,?,?,?,?,?,?)", (vid, "Subway", "subway", "subway", 37.80 + d, -122.27, store.cell_of(37.80 + d, -122.27), site, src))
    con.commit()
    gone = {"fsq/old", "fsq/en0", "fsq/en1", "fsq/en2"}      # (one page for three places names none of them)
    assert set(C.ghost_branches(con)) == gone, C.ghost_branches(con)
    got = {v["venue_id"]: v["branch_of"] for v in search._nearby(37.82, -122.27, 5000)}
    assert set(got) == {r[0] for r in rows}, "every place stays on the map"
    assert {i for i, b in got.items() if b is None} == gone, got
    assert brand_ask.nearest_branch(con, ["subway"], 37.80, -122.27, 500) is None, "nor is it named as the nearest branch"



def test_unread_seed_lists_only_never_read_seed_chains_with_a_branch_in_an_onboarded_area():
    import importlib
    import dealfinder.atlas.chain_offers as real
    importlib.reload(real)
    from dealfinder.atlas import venues as V
    con = fresh_db()
    lat, lon = 29.7818, -95.5609
    far = (47.6, -122.3)
    rows = [("v1", "Texas De Brazil", "texas de brazil", lat, lon, "https://texasdebrazil.com/locations/houston/"),
            ("v2", "Nando's PERi-PERi", "nandos", *far, None),              # a seed chain with no branch in the area
            ("v3", "IHOP", "ihop", lat, lon, None),                           # a registry chain: the daily cycle's
            ("v4", "Juiceland", "juiceland", lat, lon, None)]                 # read before (a jobs row)
    for vid, name, bk, la, lo, web in rows:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell, website) VALUES "
                    "(?,?,?,?,?,?,?,?,?)", (vid, name, name.lower(), bk, "restaurant", la, lo, "c", web))
    con.execute("INSERT INTO jobs (key, kind, status) VALUES ('brand:juiceland', 'upkeep', 'done')")
    assert real.unread_seed(con) == [], "no onboarded area: nothing"
    con.execute("INSERT INTO onboarded_area (area_key, name, tiles) VALUES ('a', 'Houston, TX', ?)",
                (json.dumps([V.tile_of(lat, lon)]),))
    got = real.unread_seed(con)
    assert [c["brand_key"] for c in got] == ["texas de brazil"], got
    assert got[0]["branches"] == 1 and got[0]["deals_page"] and "https://texasdebrazil.com/specials/" in got[0]["pages"]
    con.execute("INSERT INTO jobs (key, kind, status) VALUES ('brand:texas de brazil', 'upkeep', 'done')")
    assert real.unread_seed(con) == []


def test_seed_chains_own_offer_pages_are_watched():
    """(2026-12-22) The daily chain watch took the registry's 81 chains and those with an active row. A seed chain read
    once on 11-20 (or never) fell out for good. Pages read by hand are watched; the probe's only with ATLAS_WATCH_SEED
    (17 of 25 rows right on the 12-06 blind read)."""
    import importlib
    import dealfinder.atlas.chain_offers as real
    from dealfinder.atlas import brand_policy, verify, watch
    importlib.reload(real)
    os.environ.pop("ATLAS_WATCH_SEED", None)
    hand = {p["url"] for c in real.seed_chains().values() for p in c.get("pages") or []}
    read = {u for us in real.seed_offer_pages().values() for u in us}
    assert read and read <= hand, read - hand
    os.environ["ATLAS_WATCH_SEED"] = "1"
    try:
        _seed_watch(real, brand_policy, verify, watch, read)
    finally:
        os.environ.pop("ATLAS_WATCH_SEED")


def _seed_watch(real, brand_policy, verify, watch, read):
    import re
    pages = real.seed_offer_pages()
    assert read < {u for us in pages.values() for u in us}
    assert pages and not [k for k in pages if verify.brand_info(k)["known"]], "a registry chain has its own pages"
    urls = [u for us in pages.values() for u in us]
    assert "https://texasdebrazil.com/specials/" in urls
    # an article about an offer, a sitemap, a home or rewards page is no offers page
    assert not [u for u in urls if verify.RELEASE_URL.search(u) or u.endswith(".xml") or re.search(r"/20\d\d/", u)], urls
    assert not any("celebrates-nurses" in u or "reward" in u for u in urls)
    con = fresh_db()
    got = {t["url"]: t for t in watch.chain_targets(con)}
    assert set(urls) <= set(got) and got["https://texasdebrazil.com/specials/"]["owner"] == "texas de brazil"
    assert {t["owner"] for t in watch.chain_targets(con, ["texas de brazil"])} == {"texas de brazil"}
    # a chain whose last read was turned away is not asked again; one that refused the probe, or asked us to stop, has none
    con.execute("INSERT INTO meta VALUES ('brandpages:texas de brazil', ?)",
                (json.dumps({"pages": [{"url": "https://texasdebrazil.com/specials/", "outcome": "blocked:HTTP 403"}]}),))
    assert not watch.chain_targets(con, ["texas de brazil"])
    seed = real.seed_chains()
    assert not [k for k in pages if (seed[verify.alias_key(k)].get("probe") or {}).get("refused")]
    policy, brand_policy.policy = brand_policy.policy, lambda k: "stop" if k == "texas de brazil" else "ok"
    try:
        assert "texas de brazil" not in real.seed_offer_pages()
    finally:
        brand_policy.policy = policy


def test_a_page_for_named_states_gives_its_rows_those_states():
    """(2026-12-22) Razzoo's /tx-happy-hour/ is the Texas happy hour; it has places in other states. The seed page's
    `regions` go to every row read from it that names none."""
    import importlib
    from datetime import datetime, timezone
    import dealfinder.atlas.chain_offers as real
    from dealfinder import llm
    from dealfinder.atlas import discover as D
    importlib.reload(real)
    limited = [(c["brand_key"], p) for c in real.seed_chains().values() for p in c.get("pages") or [] if p.get("regions")]
    assert limited and all(next(q for q in real.seed_pages(k)[1] if q["url"] == p["url"])["regions"] == p["regions"]
                           for k, p in limited)
    url = "https://chain.test/tx-happy-hour/"
    row = {"title": "Happy hour: $10 wings, Mon-Fri 2-6pm", "summary": "$10 wings", "price": 10.0, "regions": None,
           "evidence": [{"url": url, "quote": "$10 wings"}]}
    snip = {"url": url, "kind": "brand_site", "page_kind": "happy_hour", "date": None, "text": "$10 wings", "channels": None,
            "participating": False}
    old = llm.extract
    llm.extract = lambda *a, **k: {"deals": [json.loads(json.dumps(row))]}
    try:
        def read(**kw):
            res = {"cost_usd": 0.0, "calls": 0}
            return D._brand_extract([{**snip, **kw}], "Chain", datetime(2026, 12, 22, tzinfo=timezone.utc), "k", res)
        assert [r["regions"] for r in read(regions=["TX"])] == [["TX"]]
        assert [r["regions"] for r in read(regions=None)] == [None]
        row["regions"] = ["OK"]
        assert [r["regions"] for r in read(regions=["TX"])] == [["OK"]], "the offer's own words win"
    finally:
        llm.extract = old


def test_every_chain_an_offer_is_stored_under_has_a_brands_row():
    """docs/ONTOLOGY.md: 93 offers of 36 chains named a key with no `brands` row (the seed's key, not the map's)."""
    import importlib
    import dealfinder.atlas.chain_offers as real
    importlib.reload(real)
    con = fresh_db()
    for i, name in enumerate(["The Habit Burger Grill", "Habit Burger Grill", "The Habit Burger Grill"]):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell) VALUES "
                    "(?,?,?,?,?,?,?,?)", (f"h{i}", name, name.lower(), "habit burger grill", "fast_food", 34.0, -118.0, "c"))
    con.execute("INSERT INTO brands (brand_key, name, n_venues) VALUES ('habit burger grill', 'Habit Burger Grill', 3)")
    o = {"offer_id": "x1", "brand_key": "the habit burger grill", "title": "$6 Char meal", "status": "active"}
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, status) VALUES (?,?,?,?)", tuple(o.values()))
    from dealfinder.atlas import verify
    before = verify.brand_info("the habit burger grill")
    dry = real.brand_rows(con, dry_run=True)
    assert dry["brands"] == 1 and dry["offers"] == 1 and dry["rows"][0]["n_venues"] == 3, dry
    assert not con.execute("SELECT 1 FROM brands WHERE brand_key='the habit burger grill'").fetchone()
    real.brand_rows(con, dry_run=False)
    r = con.execute("SELECT name, domains, n_venues FROM brands WHERE brand_key='the habit burger grill'").fetchone()
    assert r["name"] == "The Habit Burger Grill" and "habitburger.com" in r["domains"] and r["n_venues"] == 3, dict(r)
    # (review of #141) the row changes nothing the brand job reads: no deals_url (brand_info would put it first in
    # `urls`, and read_brand would then read that one page instead of the seed's probed pages)
    after = verify.brand_info("the habit burger grill")
    assert con.execute("SELECT deals_url FROM brands WHERE brand_key='the habit burger grill'").fetchone()[0] is None
    assert after["urls"] == before["urls"] == [] and after["domains"] == before["domains"] and \
        after["known"] == before["known"] is False, (before, after)
    assert real.brand_rows(con, dry_run=True)["brands"] == 0, "idempotent"
    con.execute("UPDATE brands SET name='Kept' WHERE brand_key='habit burger grill'")
    assert real.brand_row(con, "habit burger grill") is None, "an existing row is never changed"
    # a new offer's write makes the row itself
    real._put(con, {"offer_id": "x2", "brand_key": "texas de brazil", "title": "$10 off takeout", "status": "uncertain"})
    assert con.execute("SELECT name FROM brands WHERE brand_key='texas de brazil'").fetchone()[0] == "Texas de Brazil"
    from dealfinder.atlas import objects as O
    O.attach(con)
    assert con.execute("SELECT COUNT(*) FROM l_offered_by").fetchone()[0] == 2


def test_the_read_path_does_not_serve_a_regional_offer_at_a_keyless_record_on_the_chains_site():
    """2026-12-08: the branch-by-site and area-state rules (parked/chain-offer-switches) were removed after their blind
    reads failed: a record with no brand key on the chain's own site is no branch, and an address with no state
    serves no regional offer, through search._read_graph (what every ask reads)."""
    import importlib
    import dealfinder.atlas.chain_offers as real
    importlib.reload(real)
    from dealfinder.atlas import search as S, venues as V
    con = fresh_db()
    lat, lon = 32.7502, -117.2122
    con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell, website, addr, source) "
                "VALUES ('overture/r1', 'Rubio''s Coastal Grill', 'rubios coastal grill', NULL, 'fast_food', ?, ?, ?, "
                "'https://www.rubios.com/restaurant-locations/california/point-loma', '3555 Rosecrans St', 'overture')",
                (lat, lon, store.cell_of(lat, lon) if hasattr(store, "cell_of") else "c"))
    now = store.now_iso()
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, terms, price, items, dishes, windows, dayparts, "
                "offer_kind, deal_type, gates, audience, participating, regions, sources, checked_at, confidence, status, "
                "first_seen, categories, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("rb1", "rubio", "Taco Tuesday: $2.50 fish taco", "every Tuesday, California locations", 2.5,
                 json.dumps([{"name": "fish taco", "price": 2.5}]), "[]",
                 json.dumps([{"days": [1], "start_time": None, "end_time": None}]), json.dumps(["lunch", "dinner"]),
                 "standing", "price_point", "[]", "[]", 0, json.dumps(["CA"]),
                 json.dumps([{"url": "https://rubios.com/weekly-deals/", "kind": "brand_site", "quote": "$2.50 fish taco",
                              "page_confirmed": 1, "checked_at": now}]),
                 now, "high", "active", now, json.dumps(["food"]), json.dumps({"basis": ["special_price"]})))
    con.execute("INSERT INTO onboarded_area (area_key, name, tiles) VALUES ('s', 'San Diego, CA', ?)",
                (json.dumps([V.tile_of(lat, lon)]),))
    con.commit()

    def chain_rows():
        vs, ds = S._read_graph(lat, lon, 800)
        assert [v["venue_id"] for v in vs] == ["overture/r1"], vs
        return [(d["deal_id"], d["venue"]["venue_id"], d["venue"].get("state")) for d in ds if d.get("scope") == "brand"]
    assert chain_rows() == []

if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
