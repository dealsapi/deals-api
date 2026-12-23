"""The facts the screen keeps when a site gives no deal (atlas/site_reason.py). No network, no model.

Run:  .venv/bin/python tests/atlas/test_site_reason.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["DEALFINDER_ATLAS_DB"] = os.path.join(tempfile.mkdtemp(), "atlas.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dealfinder.atlas import discover, screen, site_reason as SR, store  # noqa: E402

AT = "2031-12-22T10:00:00+00:00"


def test_the_screen_keeps_the_pages_not_reached_and_the_rules_that_dropped_rows():
    con, u = store.connect(), "https://place.example/"
    def kept(**kw):
        s = {"url": u, "venue_ids": ["node/1"], "pages_seen": [(u, "h", 900, None)], "pages": [], **kw}
        screen._write(con, "", s, "no_offer_stored", {}, AT)
        at, d = con.execute("SELECT at, detail FROM site_reason WHERE key=?", (discover._site_key(u),)).fetchone()
        assert at == AT
        return json.loads(d)
    assert kept(pages=[{"url": u, "dropped": {"no_price": 2}}, {"url": u + "b", "dropped": {"no_price": 1}}]) == {"dropped": {"no_price": 3}}
    assert kept(read_order=[(u, 3), (u + "happy-hour", 3)]) == {"not_read": [u + "happy-hour"]}
    assert kept() == {}, "the newest read replaces the older one"
    SR.keep(con, {"url": u, "error": "its shared host is busy"}, AT)
    assert con.execute("SELECT detail FROM site_reason").fetchone()[0] == '{"error": "its shared host is busy"}'


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f()
            print("PASS", n)
