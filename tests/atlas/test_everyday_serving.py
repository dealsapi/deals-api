#!/usr/bin/env python3
"""Everyday rows as served (search.deal_class, the `everyday` ask parameter): a standing price is left out with
everyday=exclude and carries no class field. (2026-12-08: the everyday-deal experiment, ATLAS_EVERYDAY and the basis
everyday_deal, was removed under the tag parked/everyday; its serving tests went with it.)

Offline: a temp graph DB filled through store.upsert_deal, venues and coverage stubbed (as test_search.py does).

    .venv/bin/python tests/atlas/test_everyday_serving.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-everyday-serve-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC",):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

venues_stub = types.ModuleType("dealfinder.atlas.venues")
venues_stub.tz_of = lambda lat, lon: "America/Los_Angeles"
venues_stub.area_label = lambda lat, lon: "Testville, CA"
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: "Testville, CA"
venues_stub.geocode_place = lambda text: None
sys.modules["dealfinder.atlas.venues"] = venues_stub

from dealfinder import public as V  # noqa: E402
from dealfinder.atlas import ontology as _ONT, rank as R, search as S, store  # noqa: E402

_ONT.holiday_on = lambda day: None          # an ordinary day, whatever day the suite runs


_READ_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")   # (2026-12-09) one instant per run, as test_search


def _reads(lat, lon, venues, deal_venues=None):
    n = max(1, len(venues))
    at = _READ_AT
    return {"sites": n, "read": n, "last_read": at, "searched_at": at, "area": None, "searched": True,
            "other": {"sites": n, "screened": n, "half_screened_by": at, "last_screened": at}}


S.site_reads = _reads
S.map_state = lambda lat, lon, radius_m: "loaded" if S._nearby(lat, lon, radius_m) else "empty"
_search = S.search


def search(*a, **kw):
    kw.setdefault("_now", kw.get("when"))
    return _search(*a, **kw)


BASE = (32.7477, -117.1297)
con = store.connect()
_n = [0]


def venue(north_m, name, oh="Mo-Su 11:00-23:00"):
    _n[0] += 1
    lat, lon = BASE[0] + north_m / 111_000, BASE[1]
    vid = f"node/{_n[0]}"
    con.execute("INSERT INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,opening_hours,addr,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'osm',?)", (vid, name, store.norm(name), "bar", lat, lon,
                                                       store.cell_of(lat, lon), oh, f"{_n[0]} Main St", store.now_iso()))
    return vid


def deal(vid, title, basis, start=None, end=None, dayparts=("dinner",), cats=("drinks",), items=None, dtype="special"):
    d = {"scope": "venue", "venue_id": vid, "title": title, "items": items, "deal_type": dtype, "start_time": start,
         "end_time": end, "trust": "confirmed"}
    tags = {"daypart": list(dayparts), "category": list(cats), "basis": list(basis)}
    d["value"] = R.value_of({**d, "tags": tags})
    ev = [{"url": f"https://v{_n[0]}.example/specials", "host": f"v{_n[0]}.example", "kind": "venue_site",
           "quote": title[:100], "page_confirmed": True, "source_date": "2026-10-20"}]
    return store.upsert_deal(con, d, tags, ev)


HH = deal(venue(100, "Hoppy Hour Bar"), "$5 drafts happy hour 4-7pm", ["time_limited", "special_price"], "16:00", "19:00",
          dayparts=("happy_hour",), items=[{"name": "drafts", "price": 5}], dtype="happy_hour")
EV = deal(venue(150, "Shot House"), "Beer & shot special: lager and a Jameson shot $12", ["standing_value_menu"],
          items=[{"name": "lager and jameson shot", "price": 12}])
FAR = (BASE[0] + 9000 / 111_000, BASE[1])
con.commit()
WHEN = (datetime.now(timezone(timedelta(hours=-8))).replace(hour=17, minute=0, second=0, microsecond=0)
        ).strftime("%Y-%m-%dT%H:%M")


def rows(out):
    return out["deals"] + out.get("chains", []) + out.get("also", [])


def test_a_caller_can_filter_everyday_rows_out():
    out = search(*BASE, when=WHEN, intent="drinks", everyday="exclude")
    ids = [d["id"] for d in rows(out)]
    assert EV not in ids and HH in ids, ids
    assert out["next"].get("everyday") == "exclude" if out.get("next") else True
    try:
        search(*BASE, when=WHEN, everyday="maybe")
        raise AssertionError("bad value accepted")
    except S.BadRequest:
        pass
    # through the one entry for HTTP and MCP
    got = V.deals_near(lat=BASE[0], lon=BASE[1], q="drinks", when=WHEN, everyday="exclude")
    assert EV not in [d["id"] for d in rows(got)]
    got = V.deals_near(lat=BASE[0], lon=BASE[1], q="drinks", when=WHEN)
    assert EV in [d["id"] for d in rows(got)]
    try:
        V.deals_near(lat=BASE[0], lon=BASE[1], everyday="nope")
        raise AssertionError("bad value accepted")
    except V.BadInput:
        pass


def test_http_and_mcp_accept_the_parameter():
    from dealfinder import web
    assert "everyday" in web.KNOWN_PARAMS["v2"]
    src = (ROOT / "dealfinder" / "mcp_server.py").read_text()
    assert "everyday: str | None = None" in src and "everyday=everyday" in src


B2 = (BASE[0] + 20000 / 111_000, BASE[1])
BL = deal(venue(20000, "Later Burger"), "$8 burger 9pm-11pm late special", ["time_limited", "special_price"], "21:00",
          "23:00", cats=("food",), items=[{"name": "burger", "price": 8}])
BP = deal(venue(20080, "Slice Shop"), "$2 cheese slice", ["everyday_value"], cats=("food",),
          items=[{"name": "cheese slice", "price": 2}])
con.commit()


def test_review91_a_standing_price_is_unmarked():
    """A standing price carries no deal_class field (only a plain menu price says its class)."""
    out = search(*B2, when=WHEN.replace("T17:00", "T12:30"), intent="pizza")
    p = [d for d in rows(out) if d["id"] == BP]
    assert p and "deal_class" not in p[0], p


def test_review91_ask_words_unchanged():
    """The ontology's ask words are main's: "everyday deals" is not read as a value-menu ask (a switch-off answer is
    byte-for-byte main's); only the basis everyday_deal was added to the `everyday` deal type's stored tags."""
    e = next(x for x in _ONT._DATA["facets"]["deal_type"] if x["id"] == "everyday")
    assert e["pattern"] == "everyday (?:low )?prices?|value menus?|dollar menus?", e
    assert e["tags"] == ["standing_value_menu", "everyday_deal"], e


def test_deal_class_of_rows():
    assert S.deal_class({"tags": {"basis": ["everyday_value"]}, "title": "$1.50 slice"}) == "everyday_price"
    assert S.deal_class({"tags": {"basis": ["menu_price"]}}) == "everyday_price"
    assert S.deal_class({"tags": {"basis": ["time_limited"]}, "start_time": "16:00", "end_time": "19:00",
                         "title": "$5 drafts"}) == "offer"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} everyday serving tests passed")
