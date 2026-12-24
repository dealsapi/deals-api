#!/usr/bin/env python3
"""dealfinder/nolink.py: work in a folder another account may write never leaves that folder, and what reads the
server's count files uses it. Temp folders only.

    .venv/bin/python tests/test_nolink.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dealfinder import feedback, growth, nolink  # noqa: E402
from dealfinder.atlas import growth_report as G, market  # noqa: E402


def box():
    t = Path(os.path.realpath(tempfile.mkdtemp(prefix="nolink-test-")))
    (t / "data/in").mkdir(parents=True)
    (t / "out").mkdir()
    (t / "out/f").write_text("outside")
    return t


def refused(f, *a):
    try:
        f(*a)
    except OSError:
        return True
    return False


def test_only_a_plain_file_in_a_plain_folder_is_read():
    t = box()
    d = t / "data/in"
    (d / "f").write_text("inside")
    assert nolink.read(d / "f") == "inside"
    (d / "sym").symlink_to(t / "out/f")
    os.link(t / "out/f", d / "hard")
    os.mkfifo(d / "pipe")
    (d / "dir").mkdir()
    (t / "data/linked").symlink_to(t / "out")
    for p in (d / "sym", d / "hard", d / "pipe", d / "dir", d / "none", t / "data/linked/f"):
        assert refused(nolink.read, p), p
    real, nolink.MAX_BYTES = nolink.MAX_BYTES, 5
    try:
        assert refused(nolink.read, d / "f"), "larger than a count file can be"
    finally:
        nolink.MAX_BYTES = real


def test_a_file_is_put_in_place_of_a_link_never_through_it():
    t = box()
    p = t / "data/in/digest"
    p.symlink_to(t / "out/f")
    subprocess.run([sys.executable, "-I", str(ROOT / "dealfinder/nolink.py"), "put", str(p)], input=b"new", check=True)
    assert p.read_text() == "new" and not p.is_symlink() and (t / "out/f").read_text() == "outside"
    assert [x.name for x in p.parent.iterdir()] == ["digest"], "no half-written file stays"
    (t / "data/linked").symlink_to(t / "out")
    assert refused(nolink.put, t / "data/linked/f", b"x") and (t / "out/f").read_text() == "outside"


def test_a_folder_swapped_while_open_is_not_followed():
    t = box()
    d = t / "data/in"
    (d / "a").mkdir()
    (t / "out/a").mkdir()
    with nolink.folder(d) as fd:
        d.rename(t / "data/moved")
        d.symlink_to(t / "out")
        nolink.remove("a", fd)
        (t / "data/moved/l").symlink_to(t / "out")
        nolink.remove("l", fd)
    assert (t / "out/a").is_dir() and (t / "out/f").exists() and not (t / "data/moved/a").exists()


def test_the_count_files_are_read_through_it():
    t = box()
    day, row = "2026-12-20", {"st": 200, "p": "deals", "s": "api"}
    ev = dict.fromkeys(market.FIELDS, 1)
    (t / "out/x").write_text(json.dumps(ev) + "\n" + json.dumps(row) + "\n")
    (t / "out/fb").write_text(json.dumps({"wrong|d1|mcp": 3, **{f"{k}|d1|mcp": 3 for k in feedback.KINDS}}))
    d = t / "data/in"
    for name, to in ((f"hits-{day}.jsonl", "x"), ("bank-2026-12.jsonl", "x"), (f"feedback-{day}.json", "fb"), (f"asks-{day}.json", "fb")):
        (d / name).symlink_to(t / "out" / to)
    assert not list(G._lines(d / f"hits-{day}.jsonl")) and G.day_from_hits(day, d)["asks"] == 0
    assert not feedback.counts(d, day) and refused(lambda: list(market.read_bank(str(d))))
    for p in d.iterdir():
        to = p.resolve()
        p.unlink()
        p.write_bytes(to.read_bytes())
    assert feedback.counts(d, day) and len(list(G._lines(d / f"hits-{day}.jsonl"))) == 2 and list(market.read_bank(str(d))) == [ev]


def test_the_server_stops_adding_to_a_file_at_the_limit():
    d = box() / "data/in"
    ev = {"hour": "2026-12-20T10:00Z"}
    real, nolink.MAX_BYTES = nolink.MAX_BYTES, 100
    try:
        for _ in range(20):
            growth._open_append(str(d / "hits-2026-12-20.jsonl"), "x" * 30 + "\n")
            market._append(str(d), ev)
        assert market._append(str(d), ev) is False
    finally:
        nolink.MAX_BYTES = real
    assert all(60 < p.stat().st_size <= 100 for p in d.iterdir()) and len(list(d.iterdir())) == 2


if __name__ == "__main__":
    for n, f in [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]:
        f()
        print("PASS", n, flush=True)
