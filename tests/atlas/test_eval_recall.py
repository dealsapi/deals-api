#!/usr/bin/env python3
"""Recall in the change test (2026-12-04; atlas/eval_recall.py; docs/eval/README.md "Recall on the black-box sets").

Result files only: no store, no network, no model.

    .venv/bin/python tests/atlas/test_eval_recall.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_eval_recall_"))
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import eval_recall as ER  # noqa: E402


def _results(name, found):
    rows = [{"tid": t, "point": "p1", "venue": v, "city": "NYC", "best": "found-exact" if f else "missed"}
            for t, v, f in found]
    p = TMP / name
    p.write_text(json.dumps({"results": rows}))
    return str(p)


BASE = [(f"t{i}", f"v{i // 2}", i % 2 == 0) for i in range(40)]              # 20 of 40 found, two deals a venue


def test_paired_by_deal_with_the_gates_verdicts():
    old = _results("old.json", BASE)
    same = ER.compare([old], [old])
    s = same["sets"][0]
    assert s["diff"] == 0 and s["verdict"] == "not improved" and s["guard_holds"], s
    better = _results("new.json", [(t, v, f or int(t[1:]) % 4 == 1) for t, v, f in BASE])       # +10
    c = ER.compare([old], [better])["sets"][0]
    assert (c["found_old"], c["found_new"], len(c["gained"]), c["lost"]) == (20, 30, 10, []), c
    assert c["verdict"] == "improved" and c["ci95"][0] > 0 and c["guard_holds"]
    worse = _results("worse.json", [(t, v, f and int(t[1:]) % 4 != 0) for t, v, f in BASE])      # -10
    c = ER.compare([old], [worse])["sets"][0]
    assert c["verdict"] == "worse" and not c["guard_holds"] and len(c["lost"]) == 10, c
    # a change that swaps one found deal for another: no difference, but the ids are named
    swap = _results("swap.json", [(t, v, (f and t != "t0") or t == "t1") for t, v, f in BASE])
    c = ER.compare([old], [swap])["sets"][0]
    assert c["diff"] == 0 and c["lost"] == ["t0"] and c["gained"] == ["t1"], c


def test_two_truth_sets_are_pooled_without_mixing_their_ids():
    old = _results("old.json", BASE)
    better = _results("new.json", [(t, v, f or int(t[1:]) % 4 == 1) for t, v, f in BASE])
    c = ER.compare([old, old], [better, old])
    assert len(c["sets"]) == 2 and c["pooled"]["n"] == 80, c["pooled"]
    assert (c["pooled"]["found_old"], c["pooled"]["found_new"]) == (40, 50)
    assert c["pooled"]["venues"] == 40                       # the same venue name in two sets is two venues
    json.dumps(c)                                             # the whole comparison is JSON (--out)
    try:
        ER.compare([old], [])
        raise AssertionError("unequal file lists must be refused")
    except ValueError:
        pass


def test_the_headline_leaves_the_excluded_truth_deals_out_and_prints_both():
    old = _results("old.json", BASE)
    # the new side finds t1, t5, t9 (all three excluded) and loses nothing
    new = _results("new.json", [(t, v, f or t in ("t1", "t5", "t9")) for t, v, f in BASE])
    ex = TMP / "exclude.json"
    ex.write_text(json.dumps({"exclude": {"t1": {}, "t5": {}, "t9": {}, "t3": {}, "zz-not-in-any-file": {}}}))
    c = ER.compare([old], [new], exclude=ER.load_exclude(str(ex)))
    s = c["sets"][0]
    assert (s["n"], s["excluded"], s["found_old"], s["found_new"], s["gained"]) == (36, 4, 20, 20, []), s
    assert s["verdict"] == "not improved"
    a = s["all_truth"]
    assert (a["n"], a["found_old"], a["found_new"]) == (40, 20, 23) and len(a["gained"]) == 3, a
    assert c["excluded_unknown"] == ["zz-not-in-any-file"]
    t = ER.text(c)
    assert "without the excluded truth deals" in t and "every truth deal, 4 excluded ones included" in t, t
    assert "WARNING: 1 excluded ids are in no result file" in t
    # no list: the old definition, said so
    assert "the definition before 2026-12-04" in ER.text(ER.compare([old], [new]))
    # a plain list works too; anything else is refused
    ex.write_text(json.dumps(["t1"]))
    assert ER.load_exclude(str(ex)) == {"t1"} and ER.load_exclude(None) == set()
    ex.write_text(json.dumps({"exclude": 3}))
    try:
        ER.load_exclude(str(ex))
        raise AssertionError("a malformed exclusion file must be refused")
    except ValueError:
        pass


def test_the_job_reads_files_only_and_refuses_bad_input():
    from types import SimpleNamespace as ns
    from dealfinder.atlas import jobs
    assert jobs.store_only_job(ns(cmd="eval-recall")) == "eval-recall"
    old = _results("old.json", BASE)
    assert jobs.main(["eval-recall", "--old", old, "--new", old, "--out", str(TMP / "out.json")]) == 0
    assert json.loads((TMP / "out.json").read_text())["pooled"]["n"] == 40
    assert jobs.main(["eval-recall", "--old", old, "--new", old, "--max-drop", "2"]) == 2        # a share, not percent
    assert jobs.main(["eval-recall", "--old", old, "--new", str(TMP / "missing.json")]) == 2
    assert jobs.main(["eval-recall", "--old", old, "--new", old, "--exclude", str(TMP / "missing.json")]) == 2
    # exit 1 when the pooled recall guard fails; 0 with identical sides even at --max-drop 0
    worse = _results("worse.json", [(t, v, f and int(t[1:]) % 4 != 0) for t, v, f in BASE])
    assert jobs.main(["eval-recall", "--old", old, "--new", worse]) == 1
    assert jobs.main(["eval-recall", "--old", old, "--new", old, "--max-drop", "0", "--min-effect", "0"]) == 0
    # every truth deal excluded: nothing to compare
    allx = TMP / "all.json"
    allx.write_text(json.dumps([t for t, _v, _f in BASE]))
    assert jobs.main(["eval-recall", "--old", old, "--new", old, "--exclude", str(allx)]) == 2


def test_review121_a_run_cut_short_or_malformed_is_refused_not_compared():
    old = _results("old.json", BASE)
    # the new side holds only the first 30 truth deals, all found: before the fix this printed "improved"
    short = _results("short.json", [(t, v, True) for t, v, _f in BASE[:30]])
    for a, b in ((old, short), (short, old)):
        try:
            ER.compare([a], [b])
            raise AssertionError("sides with different truth deals must be refused")
        except ValueError as ex:
            assert "do not hold the same truth deals" in str(ex) and "10 only in" in str(ex), ex
    from dealfinder.atlas import jobs
    assert jobs.main(["eval-recall", "--old", old, "--new", short]) == 2
    # a row with no tid, a results file that is a list, an empty run, a deal listed twice: exit 2, no traceback
    bad = TMP / "bad.json"
    for body in ({"results": [{"best": "found-exact"}]}, [1, 2], {"results": []},
                 {"results": [{"tid": "t0", "best": "x"}, {"tid": "t0", "best": "x"}]}):
        bad.write_text(json.dumps(body))
        assert jobs.main(["eval-recall", "--old", str(bad), "--new", str(bad)]) == 2, body
    # identical sides: "not improved" and the guard holds, also at the edge values
    c = ER.compare([old], [old], min_effect=0.0, max_drop=0.0)
    assert c["pooled"]["verdict"] == "not improved" and c["pooled"]["guard_holds"], c["pooled"]
    # a truth id with a colon is excluded the same way in its set and in the pool
    col = _results("colon.json", [("a:b", "v1", True), ("c", "v2", False)])
    c = ER.compare([col], [col], exclude={"a:b"})
    assert c["sets"][0]["n"] == 1 and c["pooled"]["n"] == 1 and c["pooled"]["excluded"] == 1, c


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} eval-recall tests passed")
