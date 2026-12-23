#!/usr/bin/env python3
"""A page that says once, for all it offers, "pricing may vary by location" or "at participating locations": the venue
reader is not asked for that line, so code puts it on the rows of that page. Offline, no model.

  .venv/bin/python tests/atlas/test_page_fine_print.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-fine-print-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
sys.path.insert(0, str(ROOT))

from dealfinder import llm  # noqa: E402
from dealfinder.atlas import discover  # noqa: E402

VENUE = {"venue_id": "node/1", "name": "Harbor Grill", "addr": "1 Main St, Austin", "website": "https://h.example/a"}
LONG = "Happy hour with drafts and wells. " * 8


def read(text, summary="", title="$5 drafts Monday", quote="$5 drafts Monday"):
    def model(prompt, schema, **kw):
        return {"deals": [{"title": title, "summary": summary,
                           "evidence": [{"url": VENUE["website"], "quote": quote}]}]}
    saved, llm.extract = llm.extract, model
    try:
        rows, _ = discover._extract_rows([{"venue": VENUE, "venue_id": "node/1", "url": VENUE["website"],
                                           "text": text}], "Austin, TX", datetime(2026, 12, 22), "test")
    finally:
        llm.extract = saved
    return discover.normalize_all(rows[0], "2026-12-22")[0]["summary"]


def test_the_pages_line_reaches_the_row():
    got = read("$5 drafts Monday. Menu selection, hours of operation and pricing may vary by location or during "
               "holidays. Come by.")
    assert "pricing may vary by location" in got, got
    assert "at participating locations" in read("$5 drafts Monday\n*Available at participating locations").lower()


def test_the_note_is_the_line_alone_not_the_scraps_before_it():
    got = read("$5 drafts Monday. king's holiday banquet $250 price and participation may vary")
    assert got == "participation may vary", got
    got = read("$5 drafts Monday. food drinks happy hour pricing varies by location")
    assert got == "happy hour pricing varies by location", got


def test_two_common_words_do_not_name_a_row():
    page = "$5 drafts Monday. Earn double points on every sammie bundle at participating locations."
    assert read(page, title="Sammie bundle double stack", quote="sammie bundle double") == ""


def test_a_long_summary_gives_way_to_the_line():
    got = read("$5 drafts Monday. Prices vary by location.", summary=LONG[:239])
    assert len(got) <= 240 and "Prices vary by location" in got, got


def test_a_line_about_something_else_is_left_out():
    assert "participation may vary" in read("$5 drafts Monday. Prices and participation may vary.")
    for text in ("$5 drafts Monday. Hours may vary by location.", "$5 drafts Monday. Menu items may vary by location.",
                 "$5 drafts Monday. Happy hour menu items vary by location.",
                 "$5 drafts Monday. Holiday hours at each restaurant differ.", "$5 drafts Monday. Price varies.",
                 "$5 drafts Monday. Website prices may differ from in-store.",
                 "$5 drafts Monday. Party packages at participating locations.",
                 "$5 drafts Monday. Alcoholic beverages available at participating locations.",
                 "$5 drafts Monday. Mushrooms vary by location.", "$5 drafts Monday."):
        assert read(text) == "", text


def test_hours_under_an_offers_word_are_no_condition():
    for text in ("$5 drafts Monday. Weekend paella special - times vary by location.",
                 "$5 drafts Monday. Happy hour: 3:00 pm - 7:00 pm (varies per location).",
                 "$5 drafts Monday. Add-on prices may vary by location."):
        assert read(text) == "", text
    assert "offerings" in read("$5 drafts Monday. Happy hour times & offerings vary by location.")


def test_a_participating_line_that_names_one_offer_goes_to_that_offer_alone():
    ribs = "All the ribs you can eat for just $25 at participating locations."
    page = "$5 drafts Monday. " + ribs + " Join the waitlist in our app at participating locations."
    assert read(page) == "", read(page)
    assert "participating" in read(page, title="All you can eat ribs $25", quote="ribs you can eat for just $25")
    both = page + " Offers valid at participating locations."
    assert "at participating locations" in read(both)


if __name__ == "__main__":
    fns = [f for n, f in list(globals().items()) if n.startswith("test_")]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", f.__name__)
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
