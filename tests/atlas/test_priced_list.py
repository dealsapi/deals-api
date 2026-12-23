#!/usr/bin/env python3
"""A named day's price list goes to the reader whole where there is room: the cheap items often come last. Offline.

  .venv/bin/python tests/atlas/test_priced_list.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dealfinder.atlas import discover  # noqa: E402

FILLER = "served on a soft corn tortilla and topped with garlic sauce, lettuce, tomatoes and cilantro. "
ITEMS = "".join(f"premium taco {n} {FILLER}$3.5 order online " for n in range(6)) + \
        "".join(f"bean taco {n} {FILLER}$2.5 order online " for n in range(6))
STORY = "We opened our doors to the neighbourhood and have been cooking ever since. " * 30
PAGE = "Welcome. " * 40 + "Taco Tuesday " + ITEMS + STORY + "Gift cards from $25."


def test_the_cheap_items_after_the_dear_ones_reach_the_reader():
    got = discover.deal_signal(PAGE)
    assert got.count("$2.5") == 6 and "Gift cards" not in got, got[-300:]


DEARER = "".join(f"entree {n} {FILLER}$16 order online " for n in range(20))


def test_a_short_day_list_stops_at_the_dearer_section():
    page = "Welcome. " * 40 + "Taco Tuesday " + "".join(f"bean taco {n} $2.5 " for n in range(4)) + DEARER + STORY
    got = discover.deal_signal(page)
    assert got.count("$2.5") == 4 and got.count("$16") <= 6, (got.count("$16"), got)


def test_a_day_named_only_in_a_menu_bar_adds_nothing():
    page = "home menus taco tuesday gift cards Happy hour daily 3-6pm $5 wells. " + DEARER
    plain = discover.deal_signal(page.replace("taco tuesday", "our team now"))
    assert len(discover.deal_signal(page)) <= len(plain) + 40, (len(discover.deal_signal(page)), len(plain))


def test_the_cap_still_holds():
    long = "Taco Tuesday " + ITEMS * 8
    assert len(discover.deal_signal(long)) <= discover.SNIPPET_CHARS + 40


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
