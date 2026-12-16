"""Switch values (dealfinder/switches.py): 0, false, off, no and '' mean off for every on/off switch.

After #187 made six adopted switches code defaults, they were read as `value != "0"`, so ATLAS_NOT_DEAL=false
turned the rule ON. Every default-on switch now reads through one helper.

    .venv/bin/python tests/test_switches.py

No network, no model, no store.
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")

from dealfinder.switches import is_on, switch  # noqa: E402

OFF_VALUES = ("0", "false", "False", "FALSE", "off", "OFF", "no", "No", "", "  ", " 0 ", "false\n")
ON_VALUES = ("1", "true", "on", "yes", "YES", " 1 ", "2")


def test_helper_reads_off_words_as_off():
    for v in OFF_VALUES:
        assert is_on(v) is False, repr(v)
        assert is_on(v, default=False) is False, repr(v)
    for v in ON_VALUES:
        assert is_on(v) is True, repr(v)
        assert is_on(v, default=False) is True, repr(v)


def test_unset_gives_the_default():
    os.environ.pop("ATLAS_TEST_SWITCH_X", None)
    assert switch("ATLAS_TEST_SWITCH_X") is True
    assert switch("ATLAS_TEST_SWITCH_X", default=False) is False


def _with(name, value, fn):
    old = os.environ.get(name)
    try:
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
        return fn()
    finally:
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old


def test_the_six_adopted_switches_of_187_turn_off_with_false_off_no():
    from dealfinder.atlas import chain_repair, discover, not_deal, offer_terms, page_store, verify
    cases = {"ATLAS_NOT_DEAL": not_deal.on, "ATLAS_CHAIN_TERMS": chain_repair.terms_on,
             "ATLAS_PAGE_STORE": page_store.on, "ATLAS_OFFER_TERMS": offer_terms.on,
             "ATLAS_CENT_PRICES": verify.cent_prices_on, "ATLAS_DEEP_FIND": discover.find_on}
    for name, fn in cases.items():
        assert _with(name, None, fn) is True, f"{name} unset is on (code default since #187)"
        for v in ("0", "false", "off", "no", "", "FALSE"):
            assert _with(name, v, fn) is False, f"{name}={v!r} must be off"
        for v in ("1", "true", "yes"):
            assert _with(name, v, fn) is True, f"{name}={v!r} must be on"


def test_no_default_on_switch_reads_the_environment_by_hand():
    """A default-on switch read as `os.environ.get(X, "1") != "0"` (or a hand-made word list) would bring the bug
    back: every one goes through dealfinder.switches."""
    pat = re.compile(r'environ\.get\(\s*"[A-Z0-9_]+"\s*,\s*"1"\s*\)')
    bad = []
    for p in (ROOT / "dealfinder").rglob("*.py"):
        for n, line in enumerate(p.read_text().splitlines(), 1):
            if pat.search(line):
                bad.append(f"{p.relative_to(ROOT)}:{n}")
    assert not bad, f"read these through dealfinder.switches.switch: {bad}"


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", n, "->", type(e).__name__, str(e)[:400])
            traceback.print_exc(limit=4)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
