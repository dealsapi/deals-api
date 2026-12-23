#!/usr/bin/env python3
"""A row its own words tie to a named holiday ends that day (atlas/holiday_end.py). Offline.

  .venv/bin/python tests/atlas/test_holiday_end.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import test_one_day as T          # its throwaway store, no socket
import sys
from datetime import date

from dealfinder.atlas import holiday_end as H
from dealfinder.atlas import windows as W  # noqa: E402

READ = date(2026, 12, 10)
XMAS, NYD = date(2026, 12, 25), date(2027, 1, 1)


def test_words_that_tie_a_row_to_a_holiday():
    for said, end in (("50% off bottles of wine, Tue-Sat, through Christmas", XMAS),
                      ("Christmas Eve dinner, $45", date(2026, 12, 24)),
                      ("New Year's Eve bottle special: 2 for $399", date(2026, 12, 31)),
                      ("Complimentary champagne with the New Year menu", NYD),
                      ("$2.50 hot dogs during the 12 Days of Güero Christmas promo", XMAS),
                      ("20% off food with code NB20 during Christmas and New Year celebration", NYD),
                      ("Thanksgiving week fire sale: $3 rum punch", date(2026, 11, 26))):
        assert H.end_of(said, said, READ) == end, (said, H.end_of(said, said, READ))


def test_a_promotion_naming_both_ends_with_the_later_one():
    for said in ("Open bar through Christmas and New Year", "Deal during Christmas & New Year's Eve",
                 "Christmas and New Year promo", "20% off during Christmas and New Year celebration"):
        end = date(2026, 12, 31) if "Eve" in said else NYD
        assert H.end_of(said, said, READ) == end, (said, H.end_of(said, said, READ))


def test_a_weekly_row_ends_only_when_the_offer_itself_is_the_holidays():
    listed = "Luna Nera for two, Fri-Sun. The New Year's Eve menu page lists it."
    assert H.end_of("Luna Nera for two", listed, READ, weekly=True) is None
    for said in ("Half-off wine Tue-Sat, through Christmas", "$2.50 hot dogs during the 12 Days of Güero Christmas promo",
                 "Sunday Christmas special: catfish $15.99", "Thanksgiving week fire sale: $3 rum punch"):
        assert H.end_of(said, said, READ, weekly=True), said


def test_exclusions_closures_and_names_do_not_count():
    for said in ("Kids eat free, not valid on Christmas Eve or New Year's Eve", "Lunch $18; excludes Thanksgiving",
                 "Pint night (closed Thanksgiving)", "Happy hour; not available for Christmas parties menu",
                 "$5 Santa Fe Brewing drafts", "Drink of the month: $3.75 Great Lakes Christmas Ale draft",
                 "Lunar New Year edition, $85 for two", "Thanksgiving on a plate $13.25", "Christmas in July sale",
                 "Kids eat free at Lunch with Santa",
                 "Daily happy hour $5 (christmas eve & new year's eve we will offer only our $95 prix fixe)"):
        assert H.end_of(said, said, READ) is None, (said, H.end_of(said, said, READ))


def test_a_read_after_the_holiday_means_the_one_just_past():
    assert H.end_of("Christmas dinner menu", "", date(2027, 1, 5)) == XMAS


def test_a_new_row_is_stored_with_the_holiday_as_its_end():
    con = T.fresh_db()
    d = T.write(con, title="Wednesday Christmas special: $12 burger", text="Wednesday Christmas special basic burger $12", quote="burger $12")
    assert T.deal(con, d)["valid_to"] == "2026-12-25", T.deal(con, d)


def test_the_repair_lists_applies_and_undoes():
    con = T.fresh_db()
    d = T.write(con, text="basic burger $12 on Wednesdays", quote="burger $12")
    con.execute("UPDATE deals SET title='Sunday Christmas special: catfish $15.99' WHERE deal_id=?", (d,))
    con.commit()
    log = str(T.TMP / "holiday.jsonl")
    rows = H.plan(con)
    assert [(x["deal_id"], x["end"]) for x in rows] == [(d, "2026-12-25")], rows
    assert T.deal(con, d)["valid_to"] is None
    row = W._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (d,)).fetchone())])[0]
    W._store(con, d, [{**W._window(row, [6], "17:00", "20:00", "text", None, W.row_sig(row), 0), "source_text": W.PAGE_SET_MARK}])
    H.apply(con, rows, log)
    assert T.deal(con, d)["valid_to"] == "2026-12-25" and not H.plan(con)
    assert [w["start_time"] for w in W.load(con, [d])[d]] == ["17:00"], "the hours a page read gave stay"
    H.undo(con, log)
    assert T.deal(con, d)["valid_to"] is None


if __name__ == "__main__":
    fns = [f for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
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
