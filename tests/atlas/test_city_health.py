"""Offline tests for the check every area gets in the coverage report (atlas/city_health.py). No network, no model.

    .venv/bin/python tests/atlas/test_city_health.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_city_health_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import city_health as H, national as N, onboard as O, store  # noqa: E402


def venues(area: str, n: int, dead: int, deals: int) -> list[dict]:
    """n venues with a site: `dead` of them marked dead, then `deals` with a shown deal, the rest read with none."""
    f = lambda i: H.STAGES.index("reachable") if i < dead else len(H.STAGES) if i < dead + deals else \
        H.STAGES.index("deal wording")  # noqa: E731
    return [{"amenity": "bar", "url": f"https://{area}{i}.example/", "deals": [], "shown": 0, "chain": False, "site": True,
             "f": f(i), "untried": False, "why": "dead" if i < dead else None} for i in range(n)]


def groups():
    g = {f"a:{i}": venues(f"x{i}", 400, 40, 60) for i in range(5)}
    return {**g, "a:good": venues("good", 400, 40, 60), "a:walled": venues("walled", 400, 300, 5), "a:tiny": venues("tiny", 8, 8, 0)}


def _report(g, est=None, promised=()):
    keep, N.first_areas = N.first_areas, lambda: [{"key": k, "promised": True} for k in promised]
    try:
        return {r["key"]: r for r in H.report(store.connect(), [{"area_key": k, "name": "Same Name"} for k in g], list(g.values()), est or {})}
    finally:
        N.first_areas = keep


def test_an_area_out_of_line_is_flagged_with_its_stage_and_a_command_by_key():
    rep = _report(groups())
    assert [k for k, r in rep.items() if r["out_of_line"]] == ["a:walled"], "a tiny one is no evidence"
    f = rep["a:walled"]["findings"][0]
    assert f["stage"] == "reachable" and rep["a:walled"]["expected"] > rep["a:walled"]["shown"], f
    assert "--area a:walled " in f["repair"], "two areas can share a name"
    assert not rep["a:good"]["findings"]
    assert list(_report(groups(), promised=["a:good"]))[:2] == ["a:good", "a:walled"], "a promised city is always listed, first"


def test_an_area_in_line_with_many_dead_sites_is_named():
    g = {**groups(), "a:dead": venues("d", 400, int(400 * H.DEAD), 60)}
    out = H.text(list(_report(g).values()))
    assert "Same Name 140 of 400" in out[-1] and out[-1].startswith("1 more"), out[-1]


def test_a_box_drawn_over_a_city_is_not_listed_beside_it():
    assert "bbox:1,2,3,4" not in _report({**groups(), "bbox:1,2,3,4": venues("b", 400, 300, 5)})


def test_a_refusing_site_is_never_worked_around():
    assert H.cause("readable", Counter(refused=10))[1] is None
    assert H.cause("readable", Counter(parked=10))[1]
    assert all(H.cause(s, Counter())[0] for s in ("on the map", *H.STAGES)), "every stage has a cause in words"


def test_a_thin_map_is_flagged():
    est = {**{k: 400 for k in groups() if k != "a:tiny"}, "a:good": 4000}
    assert [f["stage"] for f in _report(groups(), est)["a:good"]["findings"]] == ["on the map"]


def test_a_map_is_compared_with_maps_of_its_size():
    small = {f"s{i}": (960 + 9 * i, 1000 + 10 * i) for i in range(H.PEERS + 5)}
    big = {f"b{i}": (6000, 10000 + i) for i in range(H.PEERS + 5)}
    t = H.map_typical({**small, **big})
    assert t["b3"] < 0.65 < 0.8 < t["s3"], "a big city's raw count holds more closed and doubled records"


def test_no_boundary_file_no_report():
    con = store.connect()
    con.execute("INSERT INTO onboarded_area (area_key, name, status, tiles, first_at, last_run_at) VALUES "
                "('census:9999999', 'Nowhere', 'complete', '[]', 'x', 'x')")
    keep, O.CENSUS_DIR = O.CENSUS_DIR, TMP / "none"
    try:
        N.area_venues(con, [])
        raise AssertionError("whole map tiles were counted instead")
    except FileNotFoundError:
        pass
    finally:
        O.CENSUS_DIR = keep
        con.rollback()


def test_reasons_come_from_what_is_stored():
    con = store.connect()
    v = venues("r", 5, 1, 1)
    v[1]["shown"] = 1
    from dealfinder.atlas import site_reason
    for x, d in ((v[2], {"no_basis": 2, "chain": 1}), (v[3], {})):          # written as the screen writes it
        site_reason.keep(con, {"url": x["url"], "pages": [{"dropped": d}]}, "x")
    assert H.reasons(con, v) == {"site dead": 1, "shows a deal": 1, "read, dropped by no_basis": 1, "read, no deal found": 1,
                                 "read, no reason kept": 1}
    con.rollback()


def test_every_repair_command_parses():
    from dealfinder.atlas import jobs
    keep, got = jobs._run, []
    jobs._run = lambda a, *r, **k: got.append(a.cmd) or 0
    try:
        cmds = [c for s in ("on the map", *H.STAGES) if (c := H.cause(s, Counter(parked=1))[1])]
        for c in cmds:
            assert jobs.main([*c.split(), "--area", "census:0653000", "--apply"]) == 0
    finally:
        jobs._run = keep
    assert got == [c.split()[0] for c in cmds] and got


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok", k)
