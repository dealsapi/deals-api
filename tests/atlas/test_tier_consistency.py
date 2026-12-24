#!/usr/bin/env python3
"""(f66, 2026-11-24) Ingest and `jobs tiers` judge the same row on the same page; rule v8 (a served price must be on the
page to confirm; a page naming its branches without this venue's is not served). Offline: temp DBs, pages served by an
httpx MockTransport through the production fetch, no LLM.

    .venv/bin/python tests/atlas/test_tier_consistency.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_tier_consistency_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    """No network: any connection that is not loopback fails the test run."""
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, store, tiers as T, verify  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402


def _no_net(*a, **k):
    raise OSError("no network in tests")


_venues._nominatim = _no_net
discover._extract_rows = lambda snips, label, now, key, second_read=None: ([], {"cost_usd": 0.0})

_n = [0]
LAT, LON = 40.7845, -73.9775
FILL = ("<p>Our kitchen serves seasonal plates from local farms, with a raw bar, wood-fired flatbreads and a long list "
        "of natural wines by the glass. Walk-ins welcome at the bar; groups of eight or more please call ahead.</p>"
        "<p>Private events: the back room seats forty for birthdays, rehearsal dinners and office parties, with a "
        "dedicated host, a custom menu and a sound system for toasts. Ask about weekday availability.</p>")
LD = ('<script type="application/ld+json">{"@type": "BarOrPub", "address": {"streetAddress": "442 Amsterdam Ave", '
      '"addressLocality": "New York", "postalCode": "10024"}, "telephone": "(212) 555-0121"}</script>')
# page A: the event page whose line the row quotes; page B: the drinks menu, the same offer laid out as a menu
EVENT = (f"<html><head>{LD}</head><body><main><h1>The Gin Mill</h1><h2>Happy Hour</h2>"
         f"<p>Join us for happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas</p>{FILL}</main></body></html>")
MENU = (f"<html><body><main><h1>Drinks</h1><p>Drafts $9 | Margaritas $13 | Wine $12</p>"
        f"<p>Happy hour pricing at the bar on weekday afternoons: drafts $5, margaritas $7</p>{FILL}</main></body></html>")
Q_EVENT = "join us for happy hour mon-fri 4-7pm: $5 drafts, $7 margaritas"
Q_MENU = "happy hour pricing at the bar on weekday afternoons: drafts $5, margaritas $7"
A, B = "https://bar.test/event/happy-hour/", "https://bar.test/menus/"


class Site:
    def __init__(self, pages):
        self.pages = dict(pages)

    def handler(self, req):
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def fresh():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    T._BCTX.clear()
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/1', 'The Gin Mill', 'gin mill', 'bar', ?, ?, ?, 'https://bar.test/', '442 Amsterdam Ave', 'osm')",
                (LAT, LON, store.cell_of(LAT, LON)))
    con.commit()
    return con


def raw(url, quote):
    return {"venue_name": "The Gin Mill", "address": "442 Amsterdam Ave", "venue_website": "https://bar.test/",
            "title": "Happy hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas", "summary": "Happy hour.",
            "items": [{"name": "drafts", "price": 5, "regular_price": None},
                      {"name": "margaritas", "price": 7, "regular_price": None}],
            "deal_type": "happy_hour", "dayparts": ["happy_hour"], "categories": ["drinks"], "days": [0, 1, 2, 3, 4],
            "start_time": "16:00", "end_time": "19:00", "valid_from": None, "valid_to": None, "gates": [],
            "code": None, "channel": "in_store", "condition": None, "ended_or_uncertain": False, "prev_ref": None,
            "evidence": [{"url": url, "kind": "venue_site", "quote": quote, "source_date": None}],
            "_from_page": True, "_venue_id": "node/1", "_extractor": discover.EXTRACTOR_ID}


def ingest(site, rows, key="cell:test:drinks"):
    real = lf.client

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    try:
        return discover.ingest(key, rows, scope="venue", today="2026-11-24", centre=(LAT, LON),
                               expire=False, capture=False)
    finally:
        lf.client = real


def cache(*urls_html):
    """A `jobs tiers --pages` cache as backfill saves it: the visible text plus the JSON-LD contact after LD_MARK."""
    out = {}
    for u, html in urls_html:
        ld = T.ld_contact(html)
        out[u] = (verify.page_text(html)[:300_000] + (T.LD_MARK + ld if ld else ""), "2026-11-24T18:00:00+00:00")
    return out


def tier_row(con, did):
    r = con.execute("SELECT tier, reasons, url FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    return tuple(r) if r else None


def test_a_common_name_stores_a_deal_only_when_its_site_prints_its_own_place_alone():
    """25 places share the name: whatever job found the deal, it needs the venue's own street or phone on its own site and
    no second place there. A chain that asked us to stop stores none, whatever its site prints."""
    from dealfinder.atlas import brand_policy as BP
    os.environ["ATLAS_BRAND_POLICY_FILE"] = str(TMP / "policy.json")
    bare, two = EVENT.replace(LD, ""), "<html><body><main><h1>Contact</h1><p>442 Amsterdam Ave, New York, NY 10024</p>" \
        "<p>1900 Broadway, New York, NY 10023</p>" + FILL + "</main></body></html>"

    def stored(key, event, contact=None, stop=False, url=A):
        con = fresh()
        con.execute("UPDATE venues SET brand_key='gin mill'")
        con.execute("INSERT INTO brands (brand_key, name, n_venues) VALUES ('gin mill', 'Gin Mill', 30)")
        con.commit()
        Path(os.environ["ATLAS_BRAND_POLICY_FILE"]).unlink(missing_ok=True)
        BP._CACHE.update(path=None, mtime=None, data={})
        if stop:
            BP.set_policy("gin mill", "stop", note="asked us to stop")
        if contact:                          # a contact page the same run read
            u = "https://bar.test/contact"
            lf.CACHE.pages[u] = lf.Page(u, 200, u, contact, time.time(), 0.1)
        out = ingest(Site({"/event/happy-hour/": event}), [raw(url, Q_EVENT)], key)
        n = con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0]
        assert n == len(out.get("deal_ids") or []) and (n or out["dropped"].get("chain")), out
        if url != A:
            return n
        said = {r[0] for r in con.execute("SELECT identity FROM venue_site_identity")}
        assert said == ({"matches"} if n else set()), "a refused row leaves no verdict that could lower a served deal"
        return n
    try:
        for key in ("cell:test:drinks", "onboard:x", "refresh", "rescreen", "watch", "ask", "catchup", "rolling:x", "pageset:x"):
            assert [stored(key, EVENT), stored(key, bare), stored(key, EVENT, two), stored(key, EVENT, stop=True)] == [1, 0, 0, 0], key
            # the own site shows its place, but the deal was read at a namesake's in another town
            assert stored(key, bare, EVENT, url="https://ginmillhouston.test/event/happy-hour/") == 0, key
    finally:
        Path(os.environ.pop("ATLAS_BRAND_POLICY_FILE")).unlink(missing_ok=True)
        BP._CACHE.update(path=None, mtime=None, data={})
    # no other way in: only ingest writes a deal (discover.py), through the one writer
    src = {p.name: p.read_text() for p in (ROOT / "dealfinder" / "atlas").glob("*.py")}
    assert {n for n, s in src.items() if re.search(r"(?<!def )\bwrite_local\(", s)} - {"writer.py"} == {"discover.py"}
    assert {n for n, s in src.items() if re.search(r"(?<!def )\bupsert_deal\(", s)} == {"discover.py", "writer.py"}


# ---------------------------------------------------------------------------------------------- fault 1
def test_reingest_from_a_second_page_judges_the_cited_page_and_retier_is_a_noop():
    """Cadillac Bar / River Roast: a row first stored from the event page, then re-found (its terms re-read) on the
    menu page. Ingest used to judge the event page's quote on the menu page's text (unserved quote_not_on_page) while
    `jobs tiers` judged it on the event page: now the row cites the page its terms were last read from (tiers.cited:
    page-confirmed, then the freshest), ingest and the re-tier judge that page, and a --no-fetch re-tier changes
    nothing."""
    con = fresh()
    site = Site({"/event/happy-hour/": EVENT, "/menus/": MENU})
    out1 = ingest(site, [raw(A, Q_EVENT)])
    assert out1["n_stored"] == 1, out1
    did = out1["deal_ids"][0]
    first = tier_row(con, did)
    assert first[0] == "confirmed" and first[2] == A, first
    # (the first read was an earlier run)
    con.execute("UPDATE evidence SET checked_at='2026-11-24T17:00:00+00:00' WHERE deal_id=?", (did,))
    con.commit()
    assert T.backfill(con, pages=cache((A, EVENT)), fetch=False, dry_run=True)["changed"] == 0
    out2 = ingest(site, [raw(B, Q_MENU)])
    assert out2["deal_ids"] == [did], out2
    urls = {r[0] for r in con.execute("SELECT url FROM evidence WHERE deal_id=?", (did,))}
    assert urls == {A, B}, urls
    after = tier_row(con, did)
    assert after[2] == B, after
    d, tags, ev, v = T._row(con, did)
    assert T.cited(ev)["url"] == B and after[0] == T.judge(d, tags, ev, v, cache((B, MENU))[B][0], None)[0]
    # the v2 spans the writer located are on the cited page
    assert {r[0] for r in con.execute("SELECT DISTINCT url FROM deal_field WHERE deal_id=? AND page_hash IS NOT NULL",
                                      (did,))} == {B}
    # the property: `jobs tiers --pages <cache of what was read> --no-fetch` agrees with ingest on every row
    got = T.backfill(con, pages=cache((A, EVENT), (B, MENU)), fetch=False, dry_run=True)
    assert got["changed"] == 0, got
    # the old fault, for the record: the event page's quote judged on the menu page's text is not on the page
    ev_a = [e for e in ev if e["url"] == A]
    assert T.judge(d, tags, ev_a, v, cache((B, MENU))[B][0], None)[0] == "unserved"


def test_one_run_reading_both_pages_tiers_on_the_cited_one():
    con = fresh()
    site = Site({"/event/happy-hour/": EVENT, "/menus/": MENU})
    r = raw(B, Q_MENU)
    r["evidence"].append({"url": A, "kind": "venue_site", "quote": Q_EVENT, "source_date": None})
    out = ingest(site, [r])
    did = out["deal_ids"][0]
    t = tier_row(con, did)
    assert t[2] == T.cited(T._row(con, did)[2])["url"], t
    assert T.backfill(con, pages=cache((A, EVENT), (B, MENU)), fetch=False, dry_run=True)["changed"] == 0


def test_tier_deal_ignores_another_pages_text():
    con = fresh()
    site = Site({"/event/happy-hour/": EVENT})
    did = ingest(site, [raw(A, Q_EVENT)])["deal_ids"][0]
    before = tier_row(con, did)
    # the refresh read another page of the site (its link is not the cited page): the tier is left as it was
    assert T.tier_deal(con, did, "nothing about drinks here " + "-" * 600, "2026-11-25T09:00:00+00:00", url=B) is None
    assert tier_row(con, did) == before
    # the same text, said to be the cited page's, is judged
    assert T.tier_deal(con, did, "nothing about drinks here " + "-" * 600, "2026-11-25T09:00:00+00:00", url=A) == "unserved"


def test_refresh_link_follows_the_cited_page_but_not_mid_miss():
    from dealfinder.atlas import refresh
    con = fresh()
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/1", "title": "Happy hour Mon-Fri 4-7pm: $5 drafts",
                                  "deal_type": "happy_hour", "days": [0, 1, 2, 3, 4], "start_time": "16:00",
                                  "end_time": "19:00", "trust": "confirmed"}, {"basis": ["time_limited"]},
                            [{"url": A, "kind": "venue_site", "quote": Q_EVENT, "page_confirmed": 1,
                              "checked_at": "2026-11-20T09:00:00+00:00"},
                             {"url": B, "kind": "venue_site", "quote": Q_MENU, "page_confirmed": 1,
                              "checked_at": "2026-11-24T09:00:00+00:00"}])
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at, verdict, misses) VALUES (?,?,?,?,?)",
                (did, A, "2026-11-20T09:00:00+00:00", "expiring", 1))
    con.commit()
    assert T.cited(T._row(con, did)[2])["url"] == B
    refresh.link(con)
    r = con.execute("SELECT url, verdict, misses FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
    assert tuple(r) == (A, "expiring", 1), tuple(r)          # the miss record is not wiped by a re-link
    con.execute("UPDATE deal_refresh SET verdict='present', misses=0 WHERE deal_id=?", (did,))
    con.commit()
    refresh.link(con)
    assert con.execute("SELECT url FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()[0] == B


def test_cited_page_is_one_answer_in_any_order():
    ev = [{"url": B, "kind": "venue_site", "page_confirmed": 1, "checked_at": "2026-11-24T19:00:11+00:00"},
          {"url": A, "kind": "venue_site", "page_confirmed": 1, "checked_at": "2026-11-24T19:00:04+00:00"},
          {"url": "https://bar.test/zz", "kind": "venue_site", "page_confirmed": 0, "checked_at": "2026-11-25T00:00:00+00:00"}]
    assert T.cited(ev)["url"] == T.cited(list(reversed(ev)))["url"] == B      # page-confirmed, then the freshest
    tie = [{**e, "checked_at": "2026-11-24T19:00:00+00:00"} for e in ev]
    assert T.cited(tie)["url"] == T.cited(list(reversed(tie)))["url"] == A     # then by URL


# ---------------------------------------------------------------------------------------------- rule v8: prices
VENUE = {"venue_id": "node/1", "name": "The Gin Mill", "addr": "442 Amsterdam Avenue", "amenity": "bar",
         "website": "https://ginmill.example/", "lat": LAT, "lon": LON}
HH = {"title": "Happy hour Mon-Fri 4-7pm: $5 drafts", "days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00",
      "deal_type": "happy_hour", "valid_to": None, "items": '[{"name": "drafts", "price": 5}]', "price": 5}
Q = "happy hour monday - friday 4pm - 7pm $5 drafts"
PAD = " " + "-" * 600
PAGE = f"the gin mill 442 amsterdam ave, new york, ny 10024 (212) 555-0121 drinks food {Q} trivia tuesdays" + PAD


def judge(row=None, quote=Q, page=PAGE, venue=None, bctx=None, url="https://ginmill.example/", branch=None):
    ev = [{"url": url, "quote": quote, "kind": "venue_site", "page_confirmed": 1}]
    return T.judge({**HH, **(row or {})}, {"basis": ["time_limited"]}, ev, {**VENUE, **(venue or {})}, page, branch,
                   "2026-11-24", bctx=bctx)


def test_a_served_price_the_page_does_not_print_is_never_confirmed():
    assert judge()[0] == "confirmed"
    # Monarch and Lion: $9 wine served, the page says $10
    tier, why, f = judge(row={"title": "Happy hour Mon-Fri 4-7pm: $5 drafts, $9 wine",
                              "items": '[{"name": "drafts", "price": 5}, {"name": "wine", "price": 9}]'},
                         quote=Q, page=PAGE.replace("trivia", "$10 house wine trivia"))
    assert tier == "stated" and "price_not_on_page" in why and f["prices_unplaced"] == [9.0], (tier, why, f["prices_unplaced"])
    # a price printed far from the quote (another section of the page) does not count either
    far = f"the gin mill 442 amsterdam ave, new york, ny 10024 {Q} " + "x" * 1600 + " wine $9 " + PAD
    tier, why, _ = judge(row={"items": '[{"name": "drafts", "price": 5}, {"name": "wine", "price": 9}]'}, page=far)
    assert "price_not_on_page" in why, why
    # (review of #66) ... but the quote's own section, below it up to the next schedule heading, does (Tokyo Pearl)
    two = {"items": '[{"name": "drafts", "price": 5}, {"name": "wine", "price": 9}]'}
    sect = f"the gin mill 442 amsterdam ave, new york, ny 10024 {Q} " + "beers ciders " * 50 + " wine $9 " + PAD
    assert "price_not_on_page" not in judge(row=two, page=sect)[1]
    other = (f"the gin mill 442 amsterdam ave, new york, ny 10024 {Q} " + "beers ciders " * 40 +
             " saturday 11am - 3pm brunch " + "eggs " * 20 + " wine $9 " + PAD)
    assert "price_not_on_page" in judge(row=two, page=other)[1]
    # printed as "$5.00", "5.00" or "$ 5" it is the same price; "free" (0) is no price to find
    for p in ("$5.00 drafts", "drafts 5.00", "$ 5 drafts"):
        q = f"happy hour monday - friday 4pm - 7pm {p}"
        assert judge(quote=q, page=PAGE.replace(Q, q))[0] == "confirmed", p
    assert T.served_prices({"price": 0, "items": [{"name": "kids meal", "price": 0}]}) == []
    # "$15" does not place $5, nor "$5.50" place $5.5's neighbour $5
    assert T._price_rx(5.0).search("cocktails $15") is None and T._price_rx(5.0).search("$5.50 wells") is None
    assert T._price_rx(6.5).search("wine $6.50") and T._price_rx(6.5).search("wine 6.50")
    # a menu that prints bare prices ("margarita 7 jose cuervo", "house pints 5"); a time, range or size is no price
    assert T._price_rx(7.0).search("happy hour | 3pm-6pm margarita 7 jose cuervo") and T._price_rx(5.0).search("pints 5")
    for s in ("4-7pm", "from 7pm", "5:30", "a 7 oz pour", "kids 7 and under", "open 7 days", "1/2 off", "50% off"):
        n = float(re.search(r"\d+", s).group(0)) if not s.startswith("1/2") else 2.0
        assert not T._price_rx(n).search(s), s


# ---------------------------------------------------------------------------------------------- rule v8: branches
BCTX = {"own": {"new york", "upper west side"}, "area": {"upper west side", "harlem", "astoria", "park slope"},
        "cities": {"houston", "chicago", "rosemont", "boston", "new york", "baltimore", "napa", "mobile", "portland"},
        "metros": {"houston", "chicago", "boston", "new york", "baltimore", "mobile", "portland"}, "others": []}


def test_a_page_naming_other_branches_and_not_this_one_is_unserved():
    # McCormick & Schmick's: a location list of "<city>, <st>" labels, not this venue's city
    lst = ("find a location rosemont, il baltimore, md (baltimore waterfront) houston, tx (uptown park) houston, tx "
           "(downtown greenstreet) ")
    tier, why, f = judge(page=lst + Q + " bar & lounge only" + PAD, bctx=BCTX, branch="chain")
    assert tier == "unserved" and "branch_not_listed" in why, (tier, why, f.get("branch_labels"))
    # Mia Bella: neighbourhood names in the menu; the city named too ("in new york, ny") does not make it this branch's
    tier, why, _ = judge(page="italian restaurant in new york, ny locations & menus harlem astoria private dining "
                              + Q + PAD, bctx=BCTX, branch="brand_key")
    assert tier == "unserved" and "branch_not_listed" in why, why
    # Proper 21: the page's host is another stored branch's street
    other = {**BCTX, "others": [{"venue_id": "node/9", "addr": "1319 F Street NW"}]}
    tier, why, _ = judge(page="proper 21 specials " + Q + PAD, bctx=other, venue={"addr": "2033 K Street NW"},
                         url="https://fstreet.proper21.com/happy-hours-specials", branch="shared_site")
    assert tier == "unserved" and "branch_not_listed" in why, why
    # not caught (left stated by rule v4): Pink Taco's location menu names ONE other city with no state
    tier, why, _ = judge(page="pink taco location choose location down arrow boston order takeout " + Q + PAD,
                         bctx=BCTX, branch="brand_key")
    assert "branch_not_listed" not in why, why


def test_a_branch_listing_that_includes_this_venue_is_judged_as_before():
    # this venue's city among the listed ones (both Houston branches on the McCormick page)
    lst = "find a location rosemont, il new york, ny (upper west side) baltimore, md "
    tier, why, _ = judge(page=lst + Q + PAD, bctx=BCTX, branch="chain")
    assert "branch_not_listed" not in why, why
    # the page prints the venue's own street: never "not listed"
    tier, why, _ = judge(page="find a location boston, ma rosemont, il | 442 amsterdam ave " + Q + PAD, bctx=BCTX,
                         branch="chain")
    assert "branch_not_listed" not in why, why
    # nav and menu words that are place names; a footer naming its own city; a wine region; a lone place
    for p in (f"the gin mill {Q} new york, ny 10024", f"{Q} chardonnay sonoma, ca $14", f"locations & hours {Q}",
              f"{Q} draft beer hazy ipa / baltimore, md / 6.8% pale ale / rosemont, il / 5.6%",
              f"location: upper west side {Q}", f"locations order on mobile, or pick up in portland, or {Q}",
              f"locations | mobile ordering | gift cards {Q}"):
        tier, why, f = judge(page=p + PAD, bctx=BCTX, branch="chain")
        assert "branch_not_listed" not in why, (p, why, f.get("branch_labels"))
    # Barnaby's: the menu names the venue's branch by a short name ("heights" for houston heights)
    hood = {**BCTX, "own": BCTX["own"] | {"houston heights"}}
    tier, why, _ = judge(page="locations downtown harlem heights astoria specials " + Q + PAD, bctx=hood, branch="brand_key")
    assert "branch_not_listed" not in why, why
    # City Tacos: the menu names other branches ("ob playground" is this one), the offer is at every branch
    tier, why, _ = judge(page="locations harlem astoria ob playground taco tuesday 10% off all food (all locations) "
                              + Q + PAD, bctx=BCTX, branch="brand_key")
    assert "branch_not_listed" not in why, why
    # a single-place business: the rule does not apply, whatever the page names
    assert "branch_not_listed" not in judge(page="find a location rosemont, il chicago, il " + Q + PAD, bctx=BCTX)[1]
    # no branch context (a caller without the store): the rule does not apply
    assert "branch_not_listed" not in judge(page="find a location rosemont, il " + Q + PAD, branch="chain")[1]
    # the host names this venue's own street, not another's
    mine = {**BCTX, "others": [{"venue_id": "node/9", "addr": "1319 F Street NW"}]}
    assert "branch_not_listed" not in judge(page="specials " + Q + PAD, bctx=mine, venue={"addr": "2033 K Street NW"},
                                            url="https://kstreet.proper21.com/specials", branch="shared_site")[1]


# ---------------------------------------------------------------------------------------------- review of #66
def test_a_long_quotes_own_prices_are_placed():
    # the price window is measured from the whole quote: discover._quote_pos ends after its first five words
    long_q = Q + " " + " ".join(f"item{i} special" for i in range(60)) + " and $9 wine"
    tier, why, f = judge(row={"items": '[{"name": "drafts", "price": 5}, {"name": "wine", "price": 9}]'},
                         quote=long_q, page=PAGE.replace(Q, long_q))
    assert len(long_q) > T.PRICE_NEAR + 100 and "price_not_on_page" not in why, (why, f["prices_unplaced"])


def test_a_quote_that_runs_into_the_next_days_heading_is_not_confirmed():
    # Off the Wagon: "<day> <time> <items>" list; the quote ran on into Thursday's heading, the spritzes are Wednesday's
    page = ("menus tuesday 7pm-4am $7 tito's drinks wednesday 7pm-4am $7 spritzes redbull white peach, aperol, hugo and "
            "sarti thursday 7pm-4am $8 mules $8 cherry bombs friday 7pm-4am $5 shots" + PAD)
    q = "$7 spritzes redbull white peach, aperol, hugo and sarti thursday 7pm-4am"
    row = {"title": "$7 spritzes Thursdays 7pm-4am", "days": [3], "start_time": "19:00", "end_time": "04:00",
           "items": '[{"name": "spritz", "price": 7}]', "price": 7}
    tier, why, f = judge(row=row, quote=q, page=page, venue={"addr": None})
    assert f["lead_day"] == [2] and "day_heading_conflict" in why and tier != "confirmed", (tier, why, f["lead_day"])
    # the same quote, served on Wednesday, is not flagged
    assert not judge(row={**row, "days": [2]}, quote=q, page=page, venue={"addr": None})[2]["lead_day"]
    # a list that prints each item's day AFTER it goes on to no price: left alone (Olivier Bistro)
    page2 = ("specials $1 oysters with a main course sunday - wednesday, 5-7pm 30% off wine bottle, all night thursday "
             "catering private groups up to 60 people" + PAD)
    q2 = "30% off wine bottle, all night thursday"
    f2 = judge(row={"title": "30% off wine bottles Thursday", "days": [3], "start_time": None, "end_time": None,
                    "items": "[]", "price": None}, quote=q2, page=page2)[2]
    assert not f2["lead_day"], f2["lead_day"]


def test_another_branchs_path_and_a_nav_link_are_read_as_branches():
    # Parm: the venue's own site is /locations/mulberry-street/, the cited page is Battery Park City's menu. The venue's
    # place names (2.5 km in Manhattan) include battery park city, so only the URL can tell
    bctx = {**BCTX, "own": {"new york", "battery park city", "little italy"}, "area": {"battery park city", "little italy"}}
    page = "parm locations battery park city mulberry street upper west side happy hour " + Q + PAD
    v = {"website": "https://www.parmitalian.com/locations/mulberry-street/", "addr": None}
    tier, why, f = judge(page=page, bctx=bctx, venue=v, branch="shared_site",
                         url="https://www.parmitalian.com/locations/battery-park-city/menu/")
    assert tier == "unserved" and "branch_not_listed" in why, (tier, why, f.get("branch_labels"))
    # its own branch's page is judged as before
    assert "branch_not_listed" not in judge(page=page, bctx=bctx, venue=v, branch="shared_site",
                                            url="https://www.parmitalian.com/locations/mulberry-street/menu/")[1]
    # "view all of our locations" is a link, not "at all locations"; "(all locations)" still is
    assert not T._every_branch("happy hour at selected stores view all of our locations")
    assert T._every_branch("10% off all food (all locations)")


def test_refresh_checks_only_the_spans_located_on_the_page_it_reads():
    from dealfinder.atlas import refresh
    fmap = {"d1": [{"url": A, "field": "price", "exact": "$5"}, {"url": B, "field": "price", "exact": "$9"}],
            "d2": [{"url": B, "field": "days", "exact": "monday"}]}
    assert refresh.fields_on_page(fmap, A) == {"d1": [{"url": A, "field": "price", "exact": "$5"}], "d2": []}


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
