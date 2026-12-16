"""Offline tests for the site finder's wider guesses (site_finder.wide_guesses, ATLAS_SITEFINDER_WIDE). Pure.

    .venv/bin/python tests/atlas/test_sitefinder_wide.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dealfinder.atlas import site_finder as F  # noqa: E402


def test_kind_words_join_the_name_stem():
    g = F.wide_guesses({"name": "Rosie's Taqueria", "amenity": "restaurant", "cuisine": "mexican"}, "Austin, TX")
    assert "rosiestacos.com" in g and "rosieskitchen.com" in g and "rosies.com" in g, g
    assert not set(g) & set(F.guesses("Rosie's Taqueria", "Austin, TX")), "never one guesses() already tries"
    assert len(g) <= F.MAX_WIDE and len(g) == len(set(g))


def test_state_hyphen_and_other_tlds():
    g = F.wide_guesses({"name": "The Blue Door Pub", "amenity": "pub"}, "Denver, CO")
    assert {"bluedoorco.com", "blue-door-pub.com", "bluedoor.co", "bluedoortavern.com"} <= set(g), g


def test_short_names_guess_nothing():
    assert F.wide_guesses({"name": "Bo", "amenity": "bar"}, "Boston, MA") == []


def test_a_wide_guess_is_a_guess_for_every_rule():
    assert not F.guess_ok({"method": "guess:wide", "evidence": "placed"})
    assert F.guess_ok({"method": "guess:wide", "evidence": "street"})
    ok = {"verdict": "ok", "evidence": "street", "final": "https://rosiestacos.com/", "method": "guess:wide"}
    assert F.choose({}, [ok])[0] is ok
    assert F.choose({}, [dict(ok, evidence="placed")]) == (None, "none_verified")


def test_a_page_about_the_venue_is_not_its_site():
    g = {"method": "guess:wide"}
    assert F.disowned(g, "https://madamesousou.com", "http://page70.com/Madamesousoucafe/",
                      "<p>The unofficial website for Madame Sousou</p>")
    assert not F.disowned(g, "https://nomwahnolita.com", "https://www.nomwah.com/nolita", "<p>Nom Wah Nolita</p>")
    assert F.disowned(g, "https://x.com", "https://x.com/", "<p>This website is user-generated and functions as "
                                                             "a source for information, reviews, and feedback.</p>")
    assert F.disowned({"method": "overture"}, "https://x.com", "https://x.com/", "<b>Unofficial website</b> of X")
    assert not F.disowned(g, "https://rosiestacos.com", "https://www.rosiestacos.com/menu", "<p>Rosie's Tacos</p>")


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
