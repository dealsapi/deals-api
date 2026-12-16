"""Offline tests for the carried-deal fix (refresh.CARRY_MATCH) and the audit / re-check (atlas/carried_audit.py).
No network (a mock site), no model (fakes).

    .venv/bin/python tests/atlas/test_carried_audit.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import sys
import time

import test_refresh as T          # its throwaway store, fake site and helpers (its own tests run only as __main__)
from dealfinder.atlas import carried_audit as C, refresh, watch


def footer_page(offer):
    return (f"<html><body><main><h1>The Gin Mill</h1>{T.FILL}<p>442 Amsterdam Ave, New York, NY 10024</p></main>"
            f"<footer><p>{offer}</p></footer></body></html>")


def test_a_deal_changed_in_the_footer_is_no_longer_carried():
    con = T.fresh_db()
    T.add_deal(con)
    site = T.Site({"/hh": footer_page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas")})
    out = T.run(site, extract=False)
    assert out["deals"]["confirmed"] == {"quote": 1}, out["deals"]
    h1 = watch._row(con, "https://bar.test/hh")["page_hash"]
    site.pages["/hh"] = footer_page("Happy Hour Mon-Fri 4-7pm: $9 drafts, $11 margaritas")
    out = T.run(site, extract=False)
    assert watch._row(con, "https://bar.test/hh")["page_hash"] == h1, "the footer is outside the hash"
    _, r = T.deal_row(con)
    assert out["deals"].get("carry_unmatched") == 1 and out["deals"]["absent_first"] == 1, out["deals"]
    assert r["verdict"] != "present", r


def test_an_unchanged_deal_is_still_carried_and_the_switch_restores_the_old_carry():
    con = T.fresh_db()
    T.add_deal(con)
    site = T.Site({"/hh": T.page()})
    T.run(site, extract=False)
    out = T.run(site, extract=False)
    assert out["deals"]["confirmed"] == {"carried": 1}, out["deals"]
    # off: the hash alone carries a deal whose footer text changed
    con = T.fresh_db()
    T.add_deal(con)
    site = T.Site({"/hh": footer_page("Happy Hour Mon-Fri 4-7pm: $5 drafts, $7 margaritas")})
    T.run(site, extract=False)
    site.pages["/hh"] = footer_page("Happy Hour Mon-Fri 4-7pm: $9 drafts, $11 margaritas")
    refresh.CARRY_MATCH = False
    try:
        out = T.run(site, extract=False)
    finally:
        refresh.CARRY_MATCH = True
    assert out["deals"]["confirmed"] == {"carried": 1}, out["deals"]


def test_summary_counts_stale_with_an_interval():
    picked = [{"readable": True, "same_hash": True, "matcher": {"present": True}, "blind": {"verdict": v}}
              for v in ["same"] * 18 + ["changed", "absent", "unclear"]] + \
             [{"readable": False, "why_unread": "refused"}]
    s = C.summarise(picked, 1000)
    assert s["judged"] == 20 and s["stale"] == 2 and s["stale_rate"] == 0.1, s
    lo, hi = s["ci95"]
    assert 0 < lo < 0.1 < hi < 0.4 and s["unread"] == {"refused": 1}, s


def test_recheck_holds_only_when_both_readers_object():
    con = T.fresh_db()
    T.add_deal(con, "d1")
    T.add_deal(con, "d2", url="https://bar.test/hh2")
    T.add_deal(con, "d3", url="https://bar.test/hh3")
    con.execute("INSERT INTO deal_refresh (deal_id, url, verdict, how) SELECT deal_id, url, 'present', 'carried' FROM evidence")
    con.execute("INSERT INTO deal_tier (deal_id, tier) SELECT deal_id, 'stated' FROM deals")
    con.commit()
    answers = {"d1": ("same", "pass"), "d2": ("changed", "fail"), "d3": ("absent", "pass")}
    from dealfinder.atlas import page_store, row_check, not_deal, holds
    real = (C.blind_read, row_check.check_row, page_store.stored_text)
    C.blind_read = lambda d, *a, **k: {"verdict": answers[d["deal_id"]][0], "note": "t"}
    row_check.check_row = lambda con, did, **k: {"verdict": answers[did][1], "reason": "r"}
    page_store.stored_text = lambda con, url: ("happy hour text", "h")
    try:
        dry = C.recheck(con, 10, apply=False, workers=1)
        assert dry["fail"] == 1 and dry["held"] == 0, dry
        con.execute("INSERT OR IGNORE INTO page_watch (url, scope, owner) SELECT url, 'venue', 'node/1' FROM evidence")
        con.commit()
        res = C.recheck(con, 10, apply=True, workers=1, seed=1)
        assert res["reread_asked"] == 1 and res["held"] == 0, res
        assert [r[0] for r in con.execute("SELECT url FROM page_reread")] == ["https://bar.test/hh2"]
        con.execute("DELETE FROM meta WHERE k LIKE 'carried_check:%'")
        res = C.recheck(con, 10, apply=True, workers=1, hold=True)
    finally:
        C.blind_read, row_check.check_row, page_store.stored_text = real
    assert res["fail"] == 1 and res["held"] == 1 and res["pass"] == 2, res
    assert holds.get(con, not_deal.HOLD_KEY, "d2") and not holds.get(con, not_deal.HOLD_KEY, "d1")
    assert C.recheck_targets(con, 10) == [], "each row is re-checked once per RECHECK_DAYS"


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f) and f.__module__ == __name__]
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
