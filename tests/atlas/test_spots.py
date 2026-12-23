"""Offline tests for named spots, addresses and corners (dealfinder/atlas/spots.py, public._head_in_city): the rules,
on a small made-up map. No network, no model.

    .venv/bin/python tests/atlas/test_spots.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_spots_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_THIRD_PARTY_DB"] = "off"
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_OSM_SPOTS"] = str(TMP / "spots.sqlite")
os.environ["DEALFINDER_PUBLIC"] = "1"           # the public server: no lookup leaves it
sys.path.insert(0, str(ROOT))


def _blocked(*a, **k):
    raise OSError("no network in tests")


socket.socket.connect = _blocked
socket.create_connection = _blocked

from dealfinder import public as P  # noqa: E402
from dealfinder.atlas import osm_build, places as PL, spots  # noqa: E402

LA, LO = 32.2226, -110.9747                     # Tucson's centre; the map below is made up around it


def obj(lat, lon, **tags):
    return spots.spot_rows({k.replace("__", ":"): v for k, v in tags.items()}, LA + lat, LO + lon)


def addr(lat, lon, number, street):
    return obj(lat, lon, addr__housenumber=str(number), addr__street=street)


MAP = [
    obj(.10, .04, name="Los Ejemplos", landuse="retail"),
    obj(.11, .09, name="The Example Country Club", leisure="golf_course", alt_name="Example Links"),
    # one name, two parks 11 km apart: no way to tell which
    obj(.05, .00, name="Twin Park", leisure="park"), obj(-.05, .00, name="Twin Park", leisure="park"),
    # one name, two spots, one of them known (a Wikidata entry)
    obj(.03, .03, name="Sample Center", amenity="theatre", wikidata="Q1"), obj(-.06, .00, name="Sample Center", club="x"),
    obj(.04, .04, name="Madeup Square Garden", alt_name="Garden", leisure="park"), obj(.04, .02, name="Food Trucks", landuse="retail"),
    obj(.05, .05, name="Country Club", leisure="park"), obj(.05, .04, name="Mission", landuse="retail"),
    spots.spot_rows({"name": "Bayside", "place": "suburb", "wikidata": "Q7"}, 40.768, -73.777),
    spots.spot_rows({"name": "Twinhood", "place": "suburb", "wikidata": "Q9"}, 40.852, -73.854),
    spots.spot_rows({"name": "Twinhood", "leisure": "park", "wikidata": "Q10"}, 40.690, -73.816),
    spots.spot_rows({"name": "Hudsonbank", "place": "suburb", "wikidata": "Q8"}, 40.7255, -74.036),
    obj(.06, .06, name="Deserd Ridge", landuse="retail"),
    obj(.02, .02, name="A Dentist", amenity="dentist"), obj(.04, .05, name="Museum in Tucson", tourism="museum"),
    addr(.100, .040, 2805, "East Horizon Drive"), addr(.101, .044, 3005, "East Horizon Drive"),
    addr(-.04, -.03, 2905, "West Horizon Drive"), addr(-.04, .01, 2905, "East Horizon Avenue"),
    # one street with and without a direction, 1 km apart; one with two directions only
    addr(.03, .010, 400, "Delta Street"), addr(.03, .021, 400, "East Delta Street"),
    addr(-.03, -.03, 100, "South Eta Street"), addr(.23, .10, 100, "Eta Street"),
    addr(.04, -.02, 400, "East Zeta Street"), addr(.04, .02, 400, "West Zeta Street"),
    # a hotel brand (two houses, one of them in another state) and a house of its own
    obj(.03, -.03, name="Samplott", tourism="hotel"), obj(3, 3, name="Samplott", tourism="hotel"),
    obj(.03, -.04, name="Hotel Unique", tourism="hotel"),
    obj(-.10, .03, name="Example Sky Field International Airport", aeroway="aerodrome", iata="QQX",
        wikidata="Q11"),
    obj(-.10, .05, name="Marana Field Airport", aeroway="aerodrome", iata="QQY", wikidata="Q13"),
    obj(.09, .02, name="Oro Valley Playhouse", amenity="theatre", wikidata="Q14"),
    obj(-.12, .03, name="Lone Strip Airport", aeroway="aerodrome", wikidata="Q15"),
    # known by the start of its name; one whose start two far apart places share
    obj(.08, .02, name="Quorum Center for the Performing Arts", amenity="theatre", wikidata="Q12"),
    obj(.06, .02, name="Lone Grove Park", leisure="park"),
    obj(.07, .00, name="Dual Row North", leisure="park"), obj(-.07, .00, name="Dual Row South", leisure="park"),
    # a strip far out whose name also starts the name of a place near the centre
    obj(.17, .02, name="Sampleroads", landuse="retail"), obj(.01, .01, name="Sampleroads Hotel", tourism="hotel"),
    addr(.02, -.030, 1200, "North Alpha Avenue"), addr(.021, -.0305, 700, "West 5th Street"),
    # "<neighbourhood> Village": one 4 km from the neighbourhood, one beside it (San Diego)
    spots.spot_rows({"name": "La Jolla Village", "place": "neighbourhood"}, 32.8669, -117.2333),
    spots.spot_rows({"name": "Hillcrest Village", "landuse": "retail"}, 32.750, -117.160),
    # bare names: one city's, two like cities', one with a small town of that name, one nobody lists, a hotel
    spots.spot_rows({"name": "Oneplace Row", "place": "suburb", "wikidata": "Q2"}, 25.80, -80.20),
    spots.spot_rows({"name": "Twotown", "place": "suburb", "wikidata": "Q3"}, 39.74, -104.98),
    spots.spot_rows({"name": "Twotown", "place": "suburb", "wikidata": "Q4"}, 47.61, -122.33),
    spots.spot_rows({"name": "Buckhead", "place": "suburb", "wikidata": "Q5"}, 33.84, -84.38),
    spots.spot_rows({"name": "Littleknown", "leisure": "park"}, 25.80, -80.20),
    spots.spot_rows({"name": "Samplott", "tourism": "hotel", "wikidata": "Q6"}, 25.80, -80.20),
    addr(-.02, .030, 1200, "South Beta Avenue"), addr(.06, -.06, "90-15", "Gamma Boulevard"),
]
osm_build.write_extract(os.environ["ATLAS_OSM_SPOTS"], [], [], [r for rows in MAP for r in rows])


def at(text):
    """(where, was it a fallback) for "text, Tucson, AZ"; where in degrees from the centre."""
    info = {}
    la, lo, _ = P.resolve_place(f"{text}, Tucson, AZ", info=info)
    return (round(la - LA, 3), round(lo - LO, 3)), "fallback" in info


def near(text, lat, lon, km=0.3):
    (a, b), fell = at(text)
    return not fell and PL.km(LA + a, LO + b, LA + lat, LO + lon) <= km


def test_a_named_spot_is_placed_however_it_is_written():
    for t in ("Los Ejemplos", "los ejemplos", "Los Ejemplos Mall", "Los Ejemplos Shopping Center", "Los Ejemplos Tucson"):
        assert near(t, .10, .04), (t, at(t))
    for t in ("Example Country Club", "The Example Country Club", "Example Links"):
        assert near(t, .11, .09), (t, at(t))


def test_two_far_apart_readings_are_no_answer_unless_one_is_known():
    assert at("Twin Park")[1]
    assert near("Sample Centre", .03, .03)
    assert at("A Dentist")[1]                                          # not a kind of spot people name


def test_a_brand_or_a_far_match_with_a_likelier_one_nearer_is_no_answer():
    assert at("Samplott")[1] and near("Hotel Unique", .03, -.04)
    assert at("Sampleroads")[1] and near("Sampleroads Hotel", .01, .01)


def test_an_airport_goes_by_its_code():
    assert near("QQX", -.10, .03)


def test_a_spot_goes_by_the_start_of_its_name_and_an_airport_by_any_part():
    """ "Lincoln Center" is the map's "Lincoln Center for the Performing Arts", "Sky Harbor" and "Tucson Airport" its airports."""
    assert near("Quorum Center", .08, .02) and near("near Quorum Center", .08, .02)
    assert at("Quorum")[1] and at("Dual Row")[1] and at("Lone Grove")[1]                       # one word is too little; two places are no answer
    for t in ("QQX", "QQX Airport", "Sky Field", "Sky Field Airport", "Example Airport"):
        assert near(t, -.10, .03), (t, at(t))
    # a town nearby is not its airport, nor the theatre that carries its name: said, as before
    # (the airport when the word is there; else the town itself, which lies in Tucson's metro)
    assert near("Marana Airport", -.10, .05)
    for t in ("Marana", "Oro Valley"):
        assert P.resolve_place(f"{t}, Tucson, AZ") == P.resolve_place(f"{t}, AZ") and not at(t)[1], (t, at(t))


def test_a_town_of_the_metro_is_that_town_unless_the_city_has_a_neighbourhood_of_the_name():
    def where(t):
        info = {}
        got = P.resolve_place(t, info=info)
        return got[2], bool(info.get("fallback")), [a["label"] for a in info.get("alternatives", [])]
    for t, lab in (("Scottsdale, Phoenix", "Scottsdale, AZ"), ("Mesa in Phoenix", "Mesa, AZ"), ("Tempe, Phoenix, AZ", "Tempe, AZ"),
                   ("Hoboken, New York", "Hoboken, NJ"), ("Newark in New York", "Newark, NJ"), ("Evanston, Chicago", "Evanston, IL"),
                   ("Arlington, Washington, DC", "Arlington, VA"), ("Ithaca, New York", "Ithaca, NY")):
        assert where(t)[:2] == (lab, False), (t, where(t))
    lab, said, others = where("Ridgewood, New York")                   # Queens' own, and the town in New Jersey
    assert lab.startswith("Ridgewood, Queens") and not said and "Ridgewood, NJ" in others
    for t in ("San Jose, San Francisco", "Mountain View, San Francisco"):       # another metro's, though a hamlet has the name
        assert where(t)[1], (t, where(t))
    assert P._place_in_ask("tacos Mesa, Phoenix")[0] == "Mesa in Phoenix"


def test_an_airport_with_no_city_is_asked_for_it():
    """ "Sky Harbor airport" went to the one airfield the map has under that very name, in Anchorage."""
    for t in ("Lone Strip Airport", "Sky Harbor airport", "Garland airport", "Santa Rosa airport", "near Oakland airport", "airport"):
        try:
            got = P.resolve_place(t)
        except P.BadInput as e:
            assert "needs its city" in str(e), (t, str(e))
        else:
            raise AssertionError((t, got))
    assert near("Lone Strip Airport", -.12, .03) and near("Sky Field", -.10, .03) and near("QQX airport", -.10, .03)


def test_words_of_an_ask_nobody_knows_are_always_in_say():
    from dealfinder.atlas import search as S
    real = S.search

    def full(*a, **k):                           # an answer whose sentences leave no room
        out = real(*a, **k)
        return {**out, "say": "Deal. " * (S.SAY_MAX // 6)}
    S.search = full
    try:
        out = P.deals_near(q="happy hour Guthrie Amphitheater in Tucson")
    finally:
        S.search = real
    assert "Guthrie Amphitheater" in out["say"] and "Tucson" in out["say"] and len(out["say"]) <= S.SAY_MAX, out["say"]
    assert "do not know" not in P.deals_near(q="Dollar Oysters in Tucson")["say"]       # a capital makes no name


def test_with_no_direction_typed_the_street_without_one_is_meant():
    assert near("400 Delta St", .03, .010) and near("400 E Delta St", .03, .021)
    assert near("100 Eta St", -.03, -.03)                              # the city's own street before a far one without
    assert at("400 Zeta St")[1]                                        # East or West: they lie far apart


def test_the_words_around_a_neighbourhood_do_not_lose_it():
    def where(x, city):
        info = {}
        got = P.resolve_place(f"{x}, {city}", info=info)
        assert not info.get("fallback"), x
        return got[:2]
    for x, plain, city in (
            ("the Castro area", "Castro", "San Francisco, CA"), ("near North Beach", "North Beach", "San Francisco, CA"),
            ("Hillcrest neighborhood", "Hillcrest", "San Diego, CA"), ("Hillcrest district", "Hillcrest", "San Diego, CA"),
            ("SoHo NoHo", "SoHo", "New York, NY"), ("Echo Park / Silver Lake", "Silver Lake", "Los Angeles, CA")):
        assert where(x, city) == where(plain, city), x
    assert P.resolve_place("West Loop, Chicago, IL")[2].startswith("West Loop")        # not the Loop
    assert near("near Los Ejemplos", .10, .04) and near("the Los Ejemplos area", .10, .04)


def test_a_spot_in_a_city_reads_as_spot_comma_city():
    """ "Skyline Country Club area in Tucson, Arizona" and "near La Encantada Mall in Tucson" were "could not find it"."""
    def where(t):
        info = {}
        la, lo, _ = P.resolve_place(t, info=info)
        return round(la - LA, 3), round(lo - LO, 3), (info.get("fallback") or {}).get("text")
    for t in ("Los Ejemplos in Tucson", "near Los Ejemplos Mall in Tucson", "the Los Ejemplos area in Tucson, Arizona",
              "around Los Ejemplos in Tucson AZ", "close to the Los Ejemplos mall in the Tucson area",
              "by Los Ejemplos neighborhood in Tucson, AZ, USA"):
        assert where(t) == (.10, .04, None), (t, where(t))
    for t in ("2850 E Horizon Dr in Tucson, AZ", "near 90-15 Gamma Blvd in Tucson", "near N Alpha Ave & W 5th St in Tucson",
              "near N Alpha Ave & W 5th St, Tucson, AZ"):
        assert where(t)[2] is None, t
    assert where("Museum in Tucson")[2] is None                        # the spot's own name ends in the city
    assert where("Nosuch Plaza in Tucson")[2] == "Nosuch Plaza"        # said, never the city in silence
    assert where("anywhere in Tucson") == where("Tucson, AZ")
    got = PL.read_loose("near Kalorama Park in Washington, DC")
    assert got["head"] == "near Kalorama Park" and got["place"]["state"] == "DC"
    info = {}
    assert P.resolve_place("Oakland Zoo in Oakland, California", info=info) and info["fallback"]


def ask(q):
    """(where the ask was answered, as in `at`; the words it says it could not place; what it read as misspelt)."""
    out = P.deals_near(q=q)
    loc = out["location"]
    city = loc.get("city") or {}
    if city.get("note"):
        assert out["say"].startswith(city["note"]), out["say"]
    return ((round(loc["lat"] - LA, 3), round(loc["lon"] - LO, 3)), city.get("fallback_for"),
            [r["said"] for r in out["understood"].get("read_as") or []])


def test_a_spot_in_an_ask_is_placed_or_said_never_the_city_in_silence():
    """ "happy hour Skyline Country Club area in Tucson, Arizona" was answered for the whole city."""
    for q in ("happy hour Los Ejemplos area in Tucson, Arizona", "tacos close to Los Ejemplos in Tucson",
              "Los Ejemplos mall happy hour in Tucson", "cheap beer next to the Los Ejemplos mall in Tucson, AZ"):
        assert ask(q)[:2] == ((.10, .04), None), (q, ask(q))
    for q, said in (("happy hour Nosuch Plaza in Tucson", "Nosuch Plaza"), ("dinner Nosuch Square area in Tucson", "Nosuch Square area"),
                    ("tacos close to Nosuch Gardens in Tucson", "Nosuch Gardens"), ("tacos near Nosuch in Tucson", "Nosuch"),
                    ("brunch at Nosuch Building in Tucson", "Nosuch Building"), ("brunch at Nosuch in Tucson", "Nosuch"),
                    ("happy hour Nosuch Street in Tucson", "Nosuch Street"),
                    ("happy hour University of Nosuch in Tucson", "University of Nosuch")):
        assert ask(q)[1] == said, (q, ask(q))


def test_a_food_or_a_venue_in_an_ask_is_no_spot():
    city = ask("happy hour in Tucson")[0]
    for q in ("happy hour margaritas in Tucson", "Taco Bell in Tucson", "lamb chops in Tucson", "deals at Panda Express in Tucson",
              "dog friendly patio in Tucson", "a dentist in Tucson", "beer garden in Tucson", "garden salad in Tucson",
              "country club sandwich in Tucson", "food trucks in Tucson", "food hall in Tucson", "mission margarita in Tucson", "a la carte taco in Tucson",
              "two street tacos in Tucson", "sex on the beach in Tucson"):
        assert ask(q)[:2] == (city, None), (q, ask(q))


def test_a_venue_whose_longer_name_holds_a_spots_words_is_the_venue():
    from dealfinder.atlas import store
    con = store.connect()
    con.executemany("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES (?, ?, ?, ?, 't')",
                    [("t/1", "Bar Los Ejemplos", LA + .03, LO - .04), ("t/2", "Hotel Unique", LA + .03, LO - .04)])
    con.commit()
    try:
        assert P._place_in_ask("happy hour Bar Los Ejemplos in Tucson") == ("Tucson", "happy hour Bar Los Ejemplos")
        assert P._place_in_ask("happy hour Hotel Unique in Tucson") == ("Hotel Unique in Tucson", "happy hour Hotel Unique")
        assert P._place_in_ask("happy hour Los Ejemplos in Tucson") == ("Los Ejemplos in Tucson", "happy hour")
    finally:
        con.execute("DELETE FROM venues WHERE venue_id LIKE 't/%'")
        con.commit()


def test_a_time_in_an_ask_is_no_place_and_reaches_the_time():
    """ "lunch at noon in Chicago" was answered for a place called noon, and "dinner at 8pm in Chicago" refused."""
    from datetime import datetime
    from dealfinder.atlas import intent as I
    now = datetime(2026, 12, 22, 10, 0)
    for q, hm in (("lunch at noon in Tucson", "12:00"), ("dinner at 8pm in Tucson", "20:00"), ("happy hour at 5 in Tucson", "17:00"),
                  ("dinner around 7:30 in Tucson", "19:30"), ("beer by 5pm in Tucson", "17:00"), ("dinner before 8 in Tucson", "20:00"),
                  ("dinner after 8 in Tucson", "20:00"), ("happy hour until 7 in Tucson", "19:00"), ("drinks at 5 or 6 in Tucson", "17:00"),
                  ("dinner at 7 o'clock in Tucson", "19:00"), ("dinner at 8 p.m. in Tucson", "20:00"), ("sushi at 7 tonight in Tucson", "19:00"),
                  ("pizza at midnight in Tucson", "00:00"), ("lunch in Tucson at noon", "12:00"), ("happy hour in Tucson at 5", "17:00")):
        place, rest = P._place_in_ask(q)
        when = I.parse(rest, now)["when"]
        assert place == "Tucson" and when and f"{when:%H:%M}" == hm, (q, place, rest, when)
    for q in ("tacos at lunch in Tucson", "drinks at happy hour in Tucson", "dinner at a rooftop bar in Tucson", "dinner at sunset in Tucson",
              "dinner at home in Tucson"):
        assert P._place_in_ask(q) == ("Tucson", q.removesuffix(" in Tucson")), (q, P._place_in_ask(q))
    assert P._place_in_ask("oysters at 4pm, Tucson, AZ") == ("Tucson, AZ", "oysters at 4pm")
    assert P._place_in_ask("Time Out Market in Tucson")[0] == "Time Out Market in Tucson"
    assert P._place_in_ask("lunch around noon near Los Ejemplos in Tucson") == ("Los Ejemplos in Tucson", "lunch around noon")


def test_a_number_or_a_time_word_in_a_name_is_no_time():
    from datetime import datetime
    from dealfinder.atlas import intent as I
    for name in ("Noon Mediterranean", "Midnight Diner", "7 Grand", "8 Mile", "5th & Main", "5 Points", "4 Charles Prime Rib"):
        place, rest = P._place_in_ask(f"tacos at {name} in Tucson")
        assert place == f"{name} in Tucson" and rest == "tacos", (name, place, rest)
        assert I.parse(f"tacos at {name}", datetime(2026, 12, 22, 10, 0))["when"] is None or name.split()[0] in ("Noon", "Midnight"), name


def test_the_words_of_a_place_are_never_corrected_to_food():
    """ "Park Slope" was read as "Park sope" and "Desert Ridge" as "dessert Ridge"; the place is read first."""
    assert ask("tacoz near Deserd Ridge in Tucson") == ((.06, .06), None, ["tacoz"])
    assert ask("tacoz near Deserd Bend in Tucson")[1:] == ("Deserd Bend", ["tacoz"])
    assert ask("lamb chops in Tucson")[2] == []                        # a real word, not a slip of "chips"


def test_an_in_that_is_part_of_a_name_or_before_no_one_city_splits_nothing():
    for t in ("Hole in the Wall", "Mall of America", "In-N-Out", "Inn at the Park", "Bay Area in California",
              "Union Station in Springfield"):
        assert (PL.read_loose(t) or {}).get("place") is None, t
    for t in ("Put-in-Bay, OH", "Lake in the Hills, IL", "Carmel-by-the-Sea, CA"):
        got = PL.read_loose(t)
        assert got["place"] and not got["head"], t
    for t in ("Near North Side in Chicago", "Near North Side, Chicago, IL"):       # "Near" is the name's own
        assert P.resolve_place(t)[2].startswith("Near North Side"), t


def test_an_address_is_placed_by_its_block_or_the_blocks_beside_it():
    assert near("2850 E Horizon Dr", .100, .040)                       # the block itself
    assert near("2905 E Horizon Dr", .1005, .042)                      # between 28 and 30, never West or Avenue
    assert near("2905 East Horizon Drive, Suite 5", .1005, .042)
    assert at("2905 Horizon")[1]                                       # it could be three streets: no answer
    assert near("90-15 Gamma Blvd", .06, -.06) and at("9015 Gamma Blvd")[1]      # two ways of counting houses
    assert at("9900 E Horizon Dr")[1] and at("12 Nowhere Rd")[1]


def test_a_corner_is_where_the_two_streets_have_addresses_side_by_side():
    for t in ("N Alpha Ave & W 5th St", "Alpha Avenue and Fifth Street", "W 5th St at N Alpha Ave"):
        assert near(t, .0205, -.030), (t, at(t))
    assert at("Alpha Ave & Beta Ave")[1]                               # they never come close


def test_a_name_inside_the_words_is_not_the_spot():
    """ "Oakland Zoo, Oakland, CA" was answered as Oakland and the address as Hollywood, neither saying so."""
    for t in ("Oakland Zoo, Oakland, CA", "6801 Hollywood Blvd, Los Angeles, CA"):
        info = {}
        P.resolve_place(t, info=info)
        assert info.get("fallback"), t
    info = {}
    assert "Hollywood" in P.resolve_place("Hollywood, Los Angeles, CA", info=info)[2] and not info.get("fallback")


def test_words_that_start_with_a_known_neighbourhood_fall_back_to_it_and_say_so():
    """Not the middle of the city; never for a name in the middle, a street or a corner, or the city's own name."""
    def read(x, city):
        info = {}
        got = P.resolve_place(f"{x}, {city}", info=info)
        return got, info.get("fallback") or {}
    for x, hood, city in (("Hillcrest Nowhere Hall", "Hillcrest", "San Diego, CA"),
                          ("North Beach Nowhere Club", "North Beach", "San Francisco, CA")):
        got, fell = read(x, city)
        assert got[:2] == read(hood, city)[0][:2] and hood in fell["hood"], (x, got, fell)
        said = P.deals_near(place=f"{x}, {city}")
        assert said["say"].startswith(f"This answer is for {hood}") and f"'{x}'" in said["say"], said["say"]
        assert P.locate(place=f"{x}, {city}")["note"].startswith(f"This answer is for {hood}")
        assert said["location"]["radius_m"] < 5000                     # a neighbourhood's reach, not the city's
    for x, city in (("Nowhere Hillcrest Hall", "San Diego, CA"), ("Hillcrest Nowhere Dr", "San Diego, CA"),
                    ("Hillcrest & Nowhere", "San Diego, CA"), ("Oakland Nowhere Hall", "Oakland, CA")):
        assert read(x, city)[1] and "hood" not in read(x, city)[1], x


def test_a_neighbourhoods_village_is_the_neighbourhood_when_the_maps_spot_of_that_name_is_far():
    info, near_info = {}, {}
    hood = P.resolve_place("La Jolla, San Diego, CA")
    assert P.resolve_place("La Jolla Village, San Diego, CA", info=info)[:2] == hood[:2] and info["fallback"]["hood"]
    got = P.resolve_place("Hillcrest Village, San Diego, CA", info=near_info)       # the map's own, beside it: that one
    assert "Hillcrest Village" in got[2] and not near_info.get("fallback"), got


def bare(text, near=None):
    """(label, the others) of a bare name that is placed; (None, the choices) of one that is asked; else the error."""
    info = {}
    try:
        return P.resolve_place(text, near=near, info=info)[2], [a["label"] for a in info.get("alternatives") or []]
    except P.BadInput as e:
        b = e.body()
        return (None, [a["label"] for a in b["alternatives"]]) if b["error"] == "ambiguous_place" else b["error"]


def test_a_bare_neighbourhood_is_the_far_bigger_citys_and_says_so():
    for t in ("West Village", "Financial District", "FiDi", "Chelsea", "east village", "Harlem"):
        got, others = bare(t)
        assert "Manhattan" in got and not any("Manhattan" in o for o in others), (t, got, others)
    assert bare("FiDi")[1] and "for Financial District, Manhattan" in P.deals_near(place="FiDi")["say"]
    assert P.deals_near(place="FiDi")["location"]["place_alternatives"]
    assert bare("Oneplace Row") == ("Oneplace Row, Miami, FL", [])


def test_the_only_town_of_a_name_answers_unless_a_neighbourhood_people_eat_in_has_it():
    from dealfinder.atlas import store, venues
    spot = (33.84, -84.38)
    assert bare("Buckhead") == ("Buckhead, GA", ["Buckhead, Atlanta, GA"])             # a spot, no neighbourhood known there
    said = P.deals_near(place="Buckhead")
    assert "This is for Buckhead, GA" in said["say"] + str(said["location"]) + str(said.get("hint")), said
    assert [a["label"] for a in said["location"]["place_alternatives"]] == ["Buckhead, Atlanta, GA"]
    con = store.connect()
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)",
                (f"places:{venues.tiles_within(*spot, 1)[0]}", json.dumps([["Buckhead", *spot, "suburb"]])))
    con.commit()
    assert bare("Buckhead")[0] == "Buckhead, GA"                       # a neighbourhood, but nowhere to eat
    was, venues.count_near = venues.count_near, lambda la, lo, m: 90 if abs(la - spot[0]) < .1 else 3
    try:
        assert bare("Buckhead") == (None, ["Buckhead, Atlanta, GA", "Buckhead, GA"])
    finally:
        venues.count_near = was


def test_no_spot_of_the_map_is_picked_while_a_town_has_the_name():
    """Over every Census name: "Athens" went to Los Angeles, "Racine" to a train station in Chicago."""
    was, at_town = spots.named, [40.0, -75.0]
    spots.named = lambda n: [(25.80, -80.20, n, True), (*at_town, n, True)]             # one in Miami, one in the town
    try:
        for n, towns in PL._table()["by_name"].items():
            at_town[:] = towns[0]["lat"], towns[0]["lon"]
            got = PL.readings(n)
            pick = PL.far_likelier(got)
            assert pick is None or pick["kind"] == "hood", (n, pick)
            here = {r["kind"] for r in got if PL.km(*at_town, r["lat"], r["lon"]) <= 8}
            twins = len({PL.label(p) for p in towns}) < len(towns)                      # (two of one name in a state)
            assert got and ("spot" not in here or twins), (n, got)                      # and the town keeps its own label
    finally:
        spots.named = was


def test_a_bare_name_several_big_cities_have_is_asked_never_refused():
    for t, first in (("Koreatown", "Koreatown, Manhattan"), ("Chinatown", "Chinatown, Manhattan"), ("Hyde Park", "Hyde Park, Chicago")):
        got, others = bare(t)
        assert got is None and others[0] == first and len(others) > 1, (t, got, others)
    got, others = bare("Twotown")
    assert got is None and others == ["Twotown, Seattle, WA", "Twotown, Denver, CO"], others
    got, others = bare("Glendale")                                     # cities of that name before a neighbourhood
    assert got is None and others[:2] == ["Glendale, AZ", "Glendale, CA"], others
    assert bare("Littleknown") == (None, ["Littleknown, Miami, FL"])   # a name we hold, but not enough to pick it
    assert bare("Samplott") == "unsupported_area" == bare("Nowhere Heights Xyz")


def test_a_position_sent_with_a_bare_name_wins():
    for near, city in (((37.79, -122.40), "San Francisco"), ((40.71, -74.0), "Manhattan")):
        assert city in bare("Financial District", near)[0]
    out = P.deals_near(place="West Village", lat=LA, lon=LO)
    assert abs(out["location"]["lat"] - LA) < .01 and "was not found near" in out["say"] + str(out), out["say"]


def test_a_place_not_found_is_not_called_uncovered():
    try:
        P.resolve_place("Nowhere Heights Xyz")
    except P.BadInput as e:
        b = e.body()
        assert "find 'Nowhere Heights Xyz'" in b["say"] and "ZIP" in b["say"] and "city" in b["say"], b
        assert "cover" not in str(b).lower() and "supported_metros" not in b and "Houston" not in str(b), b


def test_a_spot_not_placed_is_said_first_with_the_next_step_everywhere():
    place = {"place": "Nowhere Club, Tucson, AZ"}
    for out in (P.deals_near(**place), P.deals_near_v2(near=place), P.deals_near_v2(near=place, q="Taco Bell"),
                P.deals_near_v2(near=place, filter={"max_price": 10})):
        assert out["say"].startswith("This answer is NOT near 'Nowhere Club'"), out["say"]
        assert "lat and lon, a ZIP or a neighbourhood" in out["say"], out["say"]
    note = "This answer is NOT near 'X'."
    said = P._say_where("Offers: " + "a taco for $3; " * 30, {"city": {"note": note}})
    assert said.startswith(note + " Offers: a taco") and len(said) <= 320, said        # the lead adds no length
    got = P.locate(**place)
    assert next(iter(got)) == "note" and got["note"].startswith("This answer is NOT near 'Nowhere Club'"), got
    street = "Send its street address, lat and lon, a ZIP or a neighbourhood."
    assert street in P.deals_near(place="Samplott, Tucson, AZ")["say"]                 # a brand: which house?
    assert "street address" not in P.deals_near(place="12 Nowhere Rd, Tucson, AZ")["say"]
    assert "note" not in P.locate(place="Los Ejemplos, Tucson, AZ")


def _refused(t):
    try:
        P.resolve_place(t)
    except P.BadInput:
        return True


def test_x_new_york_is_the_citys_neighbourhood_unless_a_larger_town_has_the_name():
    """ "Bayside, New York" was refused and "Washington Heights, New York" went to a hamlet upstate."""
    def where(t):
        info = {}
        la, lo, lab = P.resolve_place(t, info=info)
        return lab, PL.km(la, lo, 40.7128, -73.95) < 27, [a["label"] for a in info.get("alternatives") or []], info
    for t in ("Bayside, New York", "Bayside in New York", "Bayside, NY", "near Bayside, New York"):
        lab, city, others, info = where(t)
        assert lab.startswith("Bayside") and city and not others and not info.get("fallback"), (t, lab)
    lab, city, others, _ = where("Washington Heights, New York")
    assert city and others[0] == lab and "Washington Heights, NY" in others[1:], (lab, others)      # says which, and the other
    for x in ("Rochester", "Buffalo", "Ithaca", "Oneonta"):
        for t in (f"{x}, New York", f"{x} in New York", f"{x}, NY"):
            assert where(t)[0] == f"{x}, NY", (t, where(t))
    lab, city, others, _ = where("Twinhood, New York")                 # two of the name in the city: both are listed
    assert city and others[0] == lab and len({o[-5:] for o in others}) == 2, (lab, others)
    assert _refused("Hudsonbank, New York")                            # New Jersey's side of the river
    assert where("New York, New York")[0] == "New York, NY" and where("Queens, New York")[0].startswith("Queens")
    assert "Nosuch" in where("Nosuch Row in New York")[3]["fallback"]["text"]


def test_near_before_a_nickname_does_not_lose_it():
    want = P.resolve_place("The Strip, Las Vegas, NV")
    for t in ("near The Strip in Las Vegas", "the Strip area, Las Vegas, NV", "near the Strip, Las Vegas"):
        assert P.resolve_place(t) == want, t


def test_no_file_or_an_old_one_is_the_fallback_not_an_error():
    was = os.environ["ATLAS_OSM_SPOTS"]
    try:
        for f in (str(TMP / "none.sqlite"), "0", os.environ["DEALFINDER_ATLAS_DB"]):
            os.environ["ATLAS_OSM_SPOTS"] = f
            assert at("Los Ejemplos")[1], f
    finally:
        os.environ["ATLAS_OSM_SPOTS"] = was


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"{len(fns)} passed")
