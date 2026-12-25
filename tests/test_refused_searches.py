"""(2026-12-24) Searches that were refused for how they were written (docs/DECISIONS.md "Refused searches").

  .venv/bin/python tests/test_refused_searches.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="refused-searches-"))
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_LLM_BACKGROUND", None)
os.environ.update(DEALFINDER_PUBLIC="1", DEALFINDER_ATLAS_DB=str(TMP / "atlas.db"), PUBLIC_HOSTS="testserver",
                  PUBLIC_URL="https://api.dealsapi.dev", RATE_PER_MIN="100000")
sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

from dealfinder import citypages, devsite, serve, web  # noqa: E402

APP, _ = serve.build_app()
C = TestClient(APP, raise_server_exceptions=False)
C.__enter__()
BROWSER = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
EXAMPLE = f"{web.BASE}/v2/deals?{devsite.EXAMPLE_QS}"


def _ask(query, **headers):
    return C.get("/v2/deals?wait=0&" + query, headers=headers)


def _where(r):
    assert r.status_code == 200, r.text[:300]
    loc = r.json()["location"]
    return loc["lat"], loc["lon"], loc.get("label")


def test_near_and_other_words_for_the_location_are_place():
    for name in ("near", "location", "city", "address"):
        assert _where(_ask(f"{name}=Greensboro,+NC&q=tacos")) == _where(_ask("place=Greensboro,+NC&q=tacos")), name
    for name in ("near", "zip"):
        assert _where(_ask(f"{name}=85718")) == _where(_ask("place=85718")), name
    for name in ("near", "place"):
        assert _where(_ask(f"{name}=36.07,-79.79")) == _where(_ask("lat=36.07&lon=-79.79")), name


def test_two_locations_or_another_word_is_an_error_with_an_example():
    for q in ("near=85718&place=85001", "city=Tucson,+AZ&zip=85718", "zipcode=85718", "place=Tucson,+AZ&state=AZ"):
        body = _ask(q).json()
        assert body["error"] == "unknown_parameter" and "place" in body["message"] and EXAMPLE in body["message"], (q, body)


def test_a_word_for_place_never_competes_with_another_location():
    tucson, boston = "lat=32.2226&lon=-110.9747", "lat=42.3601&lon=-71.0589"
    for q in (f"near=Boston,+MA&{tucson}", f"near=85718&{boston}", f"near=36.07,-79.79&{tucson}", "near=85718&lat=32.2",
              "near=Boston,+MA&near=Tucson,+AZ", "city=Boston,+MA&city=Tucson,+AZ"):
        r = _ask(q)
        assert r.status_code == 400 and r.json()["error"] == "unknown_parameter" and EXAMPLE in r.json()["message"], (q, r.text[:200])
    typed = _ask("place=%27near+me%27,+Toronto,+Canada").json()["message"]
    assert "'near me'" in typed and "Example:" not in typed, typed                  # typed words are not a missing location


def test_a_search_without_a_location_shows_an_example_that_answers():
    for q in ("q=tacos", "q=tacos+near+me", "place=near+me", "ref=llms-txt"):
        r = _ask(q)
        body = r.json()
        assert r.status_code == 400 and set(body) == {"error", "message", "docs"} and body["error"] == "bad_input", (q, body)
        assert body["message"].endswith(f"Example: {EXAMPLE}"), body
        page = _ask(q, **BROWSER)
        assert page.status_code == 400 and page.headers["content-type"].startswith("text/html"), q
        assert devsite.EXAMPLE_QS.replace("&", "&amp;") in page.text and f'href="{web.BASE}/app"' in page.text
    assert C.get(EXAMPLE).status_code == 200
    assert _ask("place=asdfgh", **BROWSER).headers["content-type"] == "application/json", "other errors stay JSON"


def test_a_get_on_a_tool_is_still_405_and_says_what_works():
    r = C.get("/v2/tools/deals_near")
    assert r.status_code == 405 and r.headers["allow"] == "POST" and set(r.json()) == {"error", "message"}
    assert r.json()["error"] == "method_not_allowed" and EXAMPLE in r.json()["message"]
    page = C.get("/v2/tools/deals_near", headers=BROWSER)
    assert page.status_code == 405 and page.headers["content-type"].startswith("text/html") and "/app" in page.text
    assert C.put("/v2/tools/deals_near").status_code == 405
    ok = C.post("/v2/tools/deals_near", json={"near": {"place": "North Park, San Diego"}})
    assert ok.status_code == 200, ok.text[:300]


def test_published_search_links_carry_a_location():
    channels = json.loads((ROOT / "dealfinder" / "channels.json").read_text()) if (ROOT / "dealfinder" / "channels.json").exists() else {}
    links = {c["tag"]: c["api"] for c in channels.get("channels", []) if "/v2/deals" in c.get("api", "")}
    cities = {citypages.city_ref(p): "New York" if p == "/nyc" else p.rsplit("/", 1)[1].replace("-", " ").title()
              for p in citypages.BIG}
    cities.update({"site-neighbourhood": "New York", "site-borough": "New York"})
    for tag, link in links.items():
        q = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
        assert q.pop("ref") == tag, link
        if tag in cities:
            assert q.pop("place").startswith(cities[tag] + ", ") and q == {"q": "tacos"}, link
            assert _where(C.get(link))[2].startswith(cities[tag]), link
        else:
            assert q == {k: v[0] for k, v in parse_qs(devsite.EXAMPLE_QS).items()}, link
    assert f"{devsite.API}/v2/deals?{devsite.EXAMPLE_QS}&ref=llms-txt" in (ROOT / "dealfinder" / "devsite.py").read_text().replace(
        "{API}", devsite.API).replace("{EXAMPLE_QS}", devsite.EXAMPLE_QS)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
