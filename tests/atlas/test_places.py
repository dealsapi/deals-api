"""Offline tests for typed US cities and towns (dealfinder/atlas/places.py, public.resolve_place; docs/DECISIONS.md
"US cities and towns offline").

No network (sockets refused; Nominatim replaced by a stub that records the attempt and answers as its ceiling does),
no model, no date dependence. Runs on its own temporary atlas DB.

    .venv/bin/python tests/atlas/test_places.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import math
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_places_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_THIRD_PARTY_DB"] = "off"
os.environ["ATLAS_OSM_EXTRACT"] = "0"           # hermetic: never the machine's local OSM extract
os.environ.pop("DEALFINDER_PUBLIC", None)       # geocoding on: the stub below stands in for Nominatim
sys.path.insert(0, str(ROOT))


def _blocked(*a, **k):
    raise OSError("no network in tests")


socket.socket.connect = _blocked
socket.create_connection = _blocked

from dealfinder import public as P  # noqa: E402
from dealfinder.atlas import places as PL  # noqa: E402
from dealfinder.atlas import thirdparty as TP  # noqa: E402
from dealfinder.atlas import venues as V  # noqa: E402

CALLS: list = []


def _ceiling(path, params, max_wait_s=1.0):
    CALLS.append(params.get("q"))
    raise TP.Capped("the 10-a-minute ceiling (test stub)")


V._nominatim = _ceiling
ROWS = json.loads((ROOT / "tests" / "atlas" / "fixtures" / "place_strings.json").read_text())["rows"]
OFFLINE_KINDS = {"city_st", "city_state", "variant", "city_bare", "town", "alias", "abroad", "ambiguous", "zip"}


def km(a, b, c, d):
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def resolve(t, info=None):
    return P.resolve_place(t, info=info if info is not None else {})


def test_fixture_list_is_big_enough_and_well_formed():
    assert len(ROWS) >= 150, len(ROWS)
    kinds = {r["kind"] for r in ROWS}
    for k in ("city_st", "city_state", "hood_city", "zip", "landmark", "address", "variant", "abroad", "alias"):
        assert k in kinds, k
    assert sum(1 for r in ROWS if r["kind"] == "city_st") >= 50 and sum(1 for r in ROWS if r["kind"] == "city_state") >= 50
    for r in ROWS:
        assert r["expect"] in ("resolve", "refuse") and (r["expect"] == "refuse" or r.get("tol_km")), r


def test_every_string_resolves_right_falls_back_to_its_city_or_is_refused_as_it_should_with_no_network():
    centres = {r["text"]: (r["lat"], r["lon"]) for r in ROWS if r["kind"] == "city_st"}
    want_err = {"abroad": "out_of_scope", "ambiguous": "ambiguous_place"}
    bad = []
    for r in ROWS:
        n0 = len(CALLS)
        info = {}
        try:
            la, lo, label = resolve(r["text"], info)
        except P.BadInput as e:
            if r["expect"] != "refuse" or e.extra.get("error") != want_err.get(r["kind"]):
                bad.append((r["text"], "refused", e.extra.get("error"), str(e)[:80]))
            continue
        if r["kind"] in OFFLINE_KINDS and len(CALLS) > n0:
            bad.append((r["text"], "asked Nominatim", CALLS[n0:]))
        if r["expect"] == "refuse":
            bad.append((r["text"], "resolved", label))
            continue
        off = km(r["lat"], r["lon"], la, lo)
        if off <= r["tol_km"]:
            if r.get("label_has") and r["label_has"].lower() not in label.lower():
                bad.append((r["text"], "label", label, r["label_has"]))
            continue
        city = centres.get(r.get("city") or "")
        if city and info.get("fallback") and km(city[0], city[1], la, lo) <= 6.0:
            continue                    # "X, City, ST" with X not placeable here: the city's centre, said so
        bad.append((r["text"], "wrong", label, round(off, 2)))
    assert not bad, "\n".join(map(str, bad))


def test_city_forms_never_ask_nominatim_and_carry_the_city_radius():
    for t in ("Las Vegas, NV", "Las Vegas, Nevada", "las vegas nv", "LAS VEGAS, NV", "Las Vegas", "Las Vegas, NV, USA",
              "las vegas, nv.", "Las Vegas Nevada", "Vegas"):
        n0 = len(CALLS)
        info = {}
        la, lo, label = resolve(t, info)
        assert len(CALLS) == n0, (t, CALLS[n0:])
        assert label == "Las Vegas, NV" and km(36.1699, -115.1398, la, lo) < 2, (t, label, la, lo)
        assert info["city"]["label"] == "Las Vegas, NV" and 2500 <= info["city"]["radius_m"] <= 8000, info


def test_every_alias_resolves_to_its_labelled_place_and_never_shadows_a_real_place_with_its_state():
    for key, v in PL.ALIASES.items():
        la, lo, label = resolve(key)
        want = v["label"] if isinstance(v, dict) else f"{v[0]}, {v[1]}"
        assert label == want, (key, label, want)
    # an alias that is also a real place's name: with that place's state, the real place answers
    assert resolve("Las Vegas, NM")[2] == "Las Vegas, NM"
    assert resolve("Manhattan, KS")[2] == "Manhattan, KS"
    assert resolve("Brooklyn, MI")[2] == "Brooklyn, MI"
    assert resolve("Austin, MN")[2] == "Austin, MN" and resolve("Miami, OK")[2] == "Miami, OK"
    assert PL.alias("Vegas", "NM") is None                      # "Vegas, NM" is not Las Vegas, NV
    # alone, the far larger place: Las Vegas, NV (679k) against Las Vegas, NM (13k)
    assert resolve("Vegas")[2] == "Las Vegas, NV" and resolve("Las Vegas")[2] == "Las Vegas, NV"
    # "SD" alone is San Diego; after a city it is still South Dakota
    assert resolve("SD")[2] == "San Diego, CA" and resolve("Sioux Falls, SD")[2] == "Sioux Falls, SD"
    assert resolve("LA")[2] == "Los Angeles, CA" and resolve("Baton Rouge, LA")[2] == "Baton Rouge, LA"


def test_bare_names_far_larger_place_or_a_question():
    assert resolve("Portland")[2] == "Portland, OR" and resolve("Columbus")[2] == "Columbus, OH"
    assert resolve("Portland, ME")[2] == "Portland, ME"
    for t in ("Springfield", "Kansas City"):
        try:
            resolve(t)
            raise AssertionError(f"{t} is a toss-up: ask for the state")
        except P.BadInput as e:
            assert e.extra.get("error") == "ambiguous_place" and len(e.extra["alternatives"]) >= 2, e.body()
            assert "add the state" in str(e)
    assert resolve("Kansas City, KS")[2] == "Kansas City, KS" and resolve("Springfield, IL")[2] == "Springfield, IL"


def test_landmark_in_city_falls_back_to_the_city_when_the_lookup_is_at_its_limit():
    info = {}
    la, lo, label = resolve("Liberty Bell, Philadelphia, PA", info)
    assert label == "Philadelphia, PA" and info["fallback"] == {"text": "Liberty Bell", "city": "Philadelphia, PA",
                                                                "why": "lookup_limit"}, (label, info)
    # the demo string: the Strip itself (an alias inside the city), not a 400
    la, lo, label = resolve("Las Vegas Strip, Las Vegas, NV")
    assert km(36.1147, -115.1728, la, lo) < 1 and "Strip" in label, label
    # an address naming a ZIP in that city: the ZIP's middle
    info = {}
    la, lo, label = resolve("3600 S Las Vegas Blvd, Las Vegas, NV 89109", info)
    assert label == "Las Vegas, NV 89109" and info["fallback"]["zip"] == "89109", (label, info)
    # a Nominatim reading outside the city is not used
    old = V.geocode_place
    V.geocode_place = lambda text, near=None, load_s=None: V.Place(lat=40.0, lon=-75.0, label="Elsewhere, PA",
                                                                   alternatives=[], ambiguous=False, kind="tourism",
                                                                   snapped=False)
    try:
        info = {}
        la, lo, label = resolve("Caesars Palace, Las Vegas, NV", info)
        assert label == "Las Vegas, NV" and info["fallback"]["why"] == "elsewhere", (label, info)
    finally:
        V.geocode_place = old


def test_lookup_limit_is_said_for_a_name_nobody_could_look_up():
    try:
        resolve("Zzyzx Qwerty Plaza")
        raise AssertionError("must be a 400")
    except P.BadInput as e:
        assert e.extra.get("error") == "place_lookup_limit" and "could not find" not in str(e), e.body()


def test_abroad_is_out_of_scope_and_us_namesakes_with_a_state_resolve():
    for t in ("Toronto, ON", "Paris, France", "London", "Vancouver, BC", "Mexico City", "San Juan, PR", "Tokyo"):
        try:
            resolve(t)
            raise AssertionError(t)
        except P.BadInput as e:
            assert e.extra.get("error") == "out_of_scope", (t, e.body())
    assert resolve("London, KY")[2] == "London, KY" and resolve("Paris, TX")[2] == "Paris, TX"
    assert resolve("Vancouver, WA")[2] == "Vancouver, WA"


def test_cities_resolve_with_geocoding_off():
    os.environ["DEALFINDER_PUBLIC"] = "1"
    try:
        assert resolve("Boise, ID")[2] == "Boise, ID"
        assert resolve("Vegas")[2] == "Las Vegas, NV"
    finally:
        os.environ.pop("DEALFINDER_PUBLIC", None)


def test_city_ask_searches_the_city_extent_and_says_so():
    r = P.deals_near(place="Las Vegas, NV")
    assert r["location"]["city"]["label"] == "Las Vegas, NV" and r["location"]["radius_m"] == 8000, r["location"]
    assert "This is for Las Vegas, NV, within 8 km of its centre." in (r.get("hint") or ""), r.get("hint")
    r = P.deals_near(place="Liberty Bell, Philadelphia, PA")
    assert r["location"]["city"]["fallback_for"] == "Liberty Bell" and r["location"]["city"]["why"] == "lookup_limit"
    assert "NOT near 'Liberty Bell'" in r["hint"] and "centre of Philadelphia, PA" in r["hint"], r["hint"]
    r = P.deals_near(place="Philadelphia, PA", radius_m=1000)
    assert r["location"]["radius_m"] == 1000                     # the caller's radius stands


def test_a_town_that_is_no_census_place_needs_its_state_and_yields_to_a_place():
    seed = TMP / "us_places.json"
    seed.write_text(json.dumps({"places": {"TX": [["Alpha", "i", 30.0, -97.0, 5]], "CA": [["Hollywood Park", "i", 1, 1, 1]]},
                                "towns": {"NJ": [["Alpha", 40.5, -74.4, 9]], "TX": [["Alpha", 31.0, -98.0, 2]],
                                          "CA": [["North Hollywood", 34.17, -118.38, 3]]}}))
    was, PL.SEED = PL.SEED, seed
    PL._table.cache_clear()
    try:
        assert [p["kind"] for p in PL.find("Alpha", "NJ")] == ["t"] and PL.find("Alpha Township", "NJ")
        assert [p["kind"] for p in PL.find("Alpha", "TX")] == ["i"]                 # the Census place wins
        assert [p["state"] for p in PL.find("Alpha")] == ["TX"]                     # a bare name never means a town
        assert resolve("Alpha, NJ")[2] == "Alpha, NJ"
        # a town is not the neighbourhood whose name is inside its own ("Hollywood", built in)
        assert resolve("North Hollywood, CA") == (34.17, -118.38, "North Hollywood, CA")
    finally:
        PL.SEED = was
        PL._table.cache_clear()


def test_the_towns_an_address_names():
    sys.path.insert(0, str(ROOT / "ops" / "seeds"))
    import sqlite3
    import build_us_places as B
    assert B.address_town("1 A St, Alpha, NJ 08817, USA") == ("Alpha", "NJ")
    assert B.address_town("1 A St, Alpha") == ("Alpha", None)
    assert B.address_town("1 A St, Suite 5") == B.address_town("Alpha, NJ 08817") == (None, None)
    db = TMP / "addr.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE venues (addr TEXT, lat REAL, lon REAL)")
    few, enough = B.ADDRESS_MIN - 1, B.ADDRESS_MIN
    for town, n, step in (("Few", few, 0), ("Near", enough, .001), ("Scattered", enough, 1), ("Across", enough, 0),
                          ("Taken", enough, 0)):
        con.executemany("INSERT INTO venues VALUES (?,?,?)",
                        [(f"{i} A St, {town}, NY", 41 + i * step, -74.0) for i in range(n)])
    con.commit()
    con.close()
    got = B.address_towns(B.venue_towns(db), {("taken", "NY")}, [["NJ", "Across", 41.05, -74.0, 3]])   # the next state's
    assert list(got) == [("near", "NY")] and got[("near", "NY")][1][0] == "Near", got


def test_of_two_townships_of_one_name_the_addresses_say_which_or_neither():
    sys.path.insert(0, str(ROOT / "ops" / "seeds"))
    import build_us_places as B
    east, west = ["Alpha", 40.0, -75.0, 5], ["Alpha", 40.0, -78.0, 5]
    subs = {("alpha", "PA"): [west, east]}

    def named(*at):
        return B.named_subdivisions(subs, {("alpha", "PA"): [(la, lo, "Alpha") for la, lo in at]})
    near, bad = (40.01, -75.01), (40.0, -78.0)                        # one venue with the other township's coordinates
    assert named(near, near, bad) == {("alpha", "PA"): ("PA", east)}
    assert named((40.0, -76.5), (40.0, -76.5)) == {}                  # near neither: not found, never the other one
    assert B.address_town("1 A Road, East") == (None, None)


def test_seed_file_is_small_cited_and_complete():
    raw = PL.SEED.read_bytes()
    assert len(raw) < 1_500_000, len(raw)
    d = json.loads(raw)
    assert d["source"].startswith("https://www2.census.gov/") and "OpenStreetMap" in d["licence"]
    assert set(d["places"]) == set(PL.STATES), set(PL.STATES) ^ set(d["places"])
    assert sum(len(v) for v in d["places"].values()) > 30_000


def test_app_page_intro_and_unchecked_area():
    from dealfinder.atlas import webapp
    src = Path(webapp.__file__).read_text()
    assert "takes a few minutes" not in src and "alts-head" in src
    js = (Path(webapp.__file__).parent / "static" / "app.js").read_text()
    assert "res.alternatives" in js and "els.chainsBox.open = true" in js and '"Not searched yet"' not in js


def test_review_of_97_no_wrong_place_for_a_state_a_nickname_or_a_namesake():
    # a whole state is asked, never the town that shares its name (Indiana, PA was the answer)
    for t in ("Indiana", "Delaware", "Nevada", "Texas", "Washington State"):
        try:
            resolve(t)
            raise AssertionError(t)
        except P.BadInput as e:
            assert e.extra.get("error") == "whole_state", (t, e.body())
    assert resolve("New York")[2] == "New York, NY" and resolve("Indiana, PA")[2] == "Indiana, PA"
    # "Frisco" alone is not San Francisco (Frisco, TX has 235k people); with its state it is Texas's
    try:
        assert "San Francisco" not in resolve("Frisco")[2]
    except P.BadInput as e:
        assert e.extra.get("error") == "ambiguous_place", e.body()
    assert resolve("Frisco, TX")[2] == "Frisco, TX"
    # no alias is the name of a benchmark city other than the one it reads as
    for key, v in PL.ALIASES.items():
        for p in PL.find(key):
            assert not p["pop"] or (isinstance(v, tuple) and (p["name"], p["state"]) == v), (key, p["name"], p["state"])
    # an alias of the state named wins over a small namesake there: "South Beach, FL" is Miami Beach's
    la, lo, label = resolve("South Beach, FL")
    assert km(25.7826, -80.1341, la, lo) < 1 and "Miami Beach" in label, label
    assert resolve("Vegas, NV")[2] == "Las Vegas, NV"


def test_review_of_97_more_forms_read_offline():
    n0 = len(CALLS)
    for t, want in (("near Las Vegas", "Las Vegas, NV"), ("the Las Vegas area", "Las Vegas, NV"),
                    ("greater Boston", "Boston, MA"), ("in Seattle, WA", "Seattle, WA"), ("Seattle metro", "Seattle, WA"),
                    ("Motor City", "Detroit, MI"), ("the Big Easy", "New Orleans, LA"), ("Summerlin", "Summerlin")):
        assert resolve(t)[2].startswith(want), (t, resolve(t)[2])
    assert len(CALLS) == n0, CALLS[n0:]
    # misspelt benchmark cities, labelled with what was read; a real place one letter off is never "corrected"
    for t, want in (("Pheonix, AZ", "Phoenix, AZ"), ("Albuqerque, NM", "Albuquerque, NM"), ("Pittsburg, PA", "Pittsburgh, PA"),
                    ("San Fransisco, CA", "San Francisco, CA"), ("Philedelphia", "Philadelphia, PA")):
        label = resolve(t)[2]
        assert label.startswith(want) and "read as" in label, (t, label)
    assert resolve("Pittsburg, KS")[2] == "Pittsburg, KS"
    assert PL.misspelt("Irvin, TX") is None or PL.misspelt("Irvin, TX")["name"] == "Irving"
    # "X, DC": DC is one city, so X is placed inside it (or its centre, said)
    info = {}
    la, lo, label = resolve("Dupont Circle, DC", info)
    assert km(38.9072, -77.0369, la, lo) < 6 and ("Washington, DC" in label), (label, info)
    # a place in q is never "corrected" to a food word ("Vegas" was read as "vegan")
    from datetime import datetime, timezone
    from dealfinder.atlas import intent as I
    assert I.parse("cheap eats in Vegas", datetime.now(timezone.utc))["place"] == "Vegas"


def test_review_of_97_fallback_is_said_first_in_say():
    r = P.deals_near(place="Liberty Bell, Philadelphia, PA")
    assert r["say"].startswith("This answer is NOT near 'Liberty Bell': we could not place it, so it is for the centre of "
                               "Philadelphia, PA."), r["say"]
    from dealfinder.atlas import search as S
    assert len(r["say"]) <= S.SAY_MAX


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"{len(fns)} passed")
