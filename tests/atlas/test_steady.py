"""One way to handle a failure (dealfinder/atlas/steady.py, docs/RELIABILITY.md), with each fault really made where a test
can make it: a process killed in the middle, a disk that is full. No network, no model; the store is a temporary folder.

    .venv/bin/python tests/atlas/test_steady.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import errno
import os
import random
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_steady_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import onboard, steady as S, store  # noqa: E402

GOOD = ("a.example", "b.example", "c.example")
LOGIN = "Failed to authenticate. API Error: 401 OAuth access token has expired. Re-authenticate to continue."


def fresh():
    store.DB = Path(tempfile.mkdtemp(dir=TMP)) / "atlas.db"


def ours(fn):
    try:
        fn()
    except S.Ours as ex:
        return str(ex)
    raise AssertionError("not stopped")


def test_a_write_check_that_crashes_on_many_rows_is_our_fault_and_red():
    fresh()
    assert S.write_checks() == []                                # no store
    con = store.connect()

    def put(n, status, age="-1 hours", reason=None, first=0):
        con.executemany("INSERT INTO deal_change (old_deal_id, at, status, reason) VALUES (?, strftime('%Y-%m-%dT%H:%M:%S', 'now', ?), ?, ?)",
                        [(f"d{first + i}{status}", age, status, reason) for i in range(n)])
        con.commit()
    put(400, "rewritten")
    put(20, "check_crashed", reason="terms: KeyError: x")
    assert S.write_checks()[0].startswith("ok write-checks "), "20 of 420"
    put(400, "created", first=1000)
    put(5, "check_crashed", reason="terms: KeyError: x", first=2000)
    assert S.write_checks()[0].startswith("ok "), "25 of 825 is under 5%"
    put(30, "check_crashed", reason="terms: KeyError: x", first=3000)
    line = S.write_checks()[0]
    assert line.startswith("RED write-checks ") and "terms" in line and "55 of 855" in line, line
    assert line in S.report()
    con.execute("UPDATE deal_change SET at=strftime('%Y-%m-%dT%H:%M:%S', 'now', '-9 hours')")
    con.commit()
    assert S.write_checks()[0].startswith("ok ")                 # over: the health check says it works again


def test_an_error_alone_never_says_gone():
    later = [TimeoutError("read"), ConnectionResetError("peer"), sqlite3.OperationalError("database is locked"), onboard.Busy("x")]
    our = [OSError(errno.EMFILE, "Too many open files"), OSError(errno.ENOSPC, "No space left on device"),
           OSError(errno.ENETUNREACH, "unreachable"), sqlite3.OperationalError("database or disk is full"), RuntimeError(LOGIN),
           RuntimeError("usage_limit: You've hit your weekly limit"), RuntimeError("keychain: locked: some-key"),
           socket.gaierror(8, "nodename nor servname provided, or not known"), KeyError("a bug")]
    assert [S.classify(e) for e in later] == [S.LATER] * len(later)
    assert [S.classify(e) for e in our] == [S.OURS] * len(our)


def test_a_batch_is_believed_only_when_its_failures_stay_failures():
    dead = [f"dead{i}.example" for i in range(200)]
    S.check_batch([], lambda x: 1 / 0, GOOD)                                     # nothing failed: nothing is asked
    S.check_batch(dead, lambda x: x in GOOD, GOOD)                               # every one of them is really dead: fine
    S.check_batch(dead, lambda x: x in (*GOOD, *dead[:2]), GOOD)                 # two that came back are no proof
    assert "3 of 200" in ours(lambda: S.check_batch(dead, lambda x: x in (*GOOD, *dead[:3]), GOOD)), "three of 200 are found"
    assert "0 of 3 known good" in ours(lambda: S.check_batch(dead, lambda x: False, GOOD))
    rnd = random.Random(1)
    assert "when asked again" in ours(lambda: S.check_batch(dead, lambda x: x in GOOD or rnd.random() < .5, GOOD))


def test_a_login_or_key_failure_ends_the_run_with_3_and_its_reason():
    for words in (LOGIN, "keychain: locked: some-key"):
        fresh()
        with S.run("reader") as r:
            r.note(read=7)
            raise RuntimeError(words)
        h, = S.health()
        assert r.code == 3 and h["state"] == "ours" and words in h["why"] and h["counts"] == {"read": 7}, h


def test_a_bug_is_recorded_and_still_raised():
    fresh()
    try:
        with S.run("j"):
            raise KeyError("x")
    except KeyError:
        assert S.health()[0]["state"] == "ours"
    else:
        raise AssertionError("swallowed")


def test_a_busy_lock_is_later_and_a_good_run_says_when():
    fresh()
    with S.run("j") as r:
        pass
    assert r.code == 0 and S.health()[0]["last_good_h"] == 0
    with S.run("j") as r:
        raise onboard.Busy("held by pid 1")
    assert r.code == 1 and S.health()[0]["state"] == "later" and S.health()[0]["last_good_h"] == 0


def test_a_killed_process_shows_as_died_and_its_half_written_batch_is_gone():
    fresh()
    code = ("import os, signal, sys\nfrom contextlib import closing\nfrom pathlib import Path\n"
            "from dealfinder.atlas import steady as S, store\nstore.DB = Path(sys.argv[1])\n"
            "with S.run('j') as r:\n    S.park('j', ['whole'], 'w')\n    r.note(done=1)\n"
            "    def items():\n        yield 'half'\n        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    S.park('j', items(), 'w')\n")
    p = subprocess.run([sys.executable, "-c", code, str(store.DB)], cwd=ROOT)
    assert p.returncode == -signal.SIGKILL
    h, = S.health()
    assert h["state"] == "died" and h["counts"] == {"done": 1} and S.waiting("j") == {"whole"}, h
    r = subprocess.run([sys.executable, "-m", "dealfinder.atlas.steady"], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "DEALFINDER_ATLAS_DB": str(store.DB)})
    assert r.returncode == 1 and r.stdout.startswith("RED j was cut off; "), r.stdout
    with S.run("j"):
        pass
    assert S.health()[0]["state"] == "worked", "the next run needs no clean-up"


def test_a_full_disk_stops_the_job_but_a_full_record_does_not():
    fresh()
    with S.run("j") as r:
        raise sqlite3.OperationalError("database or disk is full")       # the job's own write
    assert r.code == 3 and "full" in r.why
    S.park("j", ["before"], "w")
    real = S._db

    def full():
        con = real()
        con.execute(f"PRAGMA max_page_count={con.execute('PRAGMA page_count').fetchone()[0]}")      # not one page more
        return con
    S._db = full
    try:
        with S.run("j") as r:
            assert S.park("j", [f"item{i:05d}" for i in range(5000)], "w") == []
    finally:
        S._db = real
    assert r.code == 0 and S.waiting("j") == {"before"}, "all of the batch or none of it, and the job goes on"


def _a_whole_job():
    t = time.monotonic()
    with S.run("j") as r:
        assert S.waiting("j") == set() and S.park("j", ["a"], "w") == []
        S.unpark("j", ["a"])
        r.note(done=1)
    assert r.code == 0
    return time.monotonic() - t


def test_a_record_that_cannot_be_read_or_is_locked_never_stops_the_job():
    fresh()
    (store.DB.parent / "runs.db").write_bytes(b"not a database " * 500)
    _a_whole_job()
    fresh()
    S.park("j", ["a"], "w")
    con = sqlite3.connect(store.DB.parent / "runs.db", isolation_level=None)
    con.execute("BEGIN EXCLUSIVE")
    waits, real = [], sqlite3.connect
    S.sqlite3.connect = lambda *a, **k: (waits.append(k["timeout"]), real(*a, **k))[1]
    try:
        took = _a_whole_job()
        con.close()
        S._write("DELETE FROM run WHERE id=?", (0,))
        S.waiting("j")
    finally:
        S.sqlite3.connect = real
    assert sum(waits[:-2]) <= S.LOCK_WAIT_S and took < 15, f"waits for the lock once, not at every step: {waits}"
    assert waits[-1] == S.LOCK_WAIT_S, "and as usual once it is free"


def test_a_check_that_runs_out_of_time_is_no_verdict():
    clock, real, asked = [100.0], time.monotonic, []

    def slow(x):
        asked.append(x)
        clock[0] += 5
        return x in GOOD
    time.monotonic = lambda: clock[0]
    try:
        assert S.check_batch([f"d{i}" for i in range(400)], slow, GOOD, until=160.0) is False
        assert len(asked) == 12, "stopped at its time, not 400 lookups later"
        assert S.check_batch(["d"], slow, GOOD, until=clock[0] + 60) is True
        assert S.check_batch([], slow, GOOD, until=0) is True
    finally:
        time.monotonic = real


def test_a_live_run_that_says_nothing_is_silent():
    fresh()
    r = S.Run("j")
    assert S.health()[0]["state"] == "running"
    S._write("UPDATE run SET beat=? WHERE id=?", (time.time() - S.SILENT_S - 1, r.id))
    assert S.health()[0]["state"] == "silent"
    r.note()
    assert S.health()[0]["state"] == "running"


def _command():
    r = subprocess.run([sys.executable, "-m", "dealfinder.atlas.steady"], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "DEALFINDER_ATLAS_DB": str(store.DB)})
    assert not r.stderr, r.stderr
    return r.returncode, r.stdout.splitlines()


def test_the_command_says_one_line_a_job_and_only_reads():
    fresh()
    assert _command() == (0, []) and not (store.DB.parent / "runs.db").exists(), "no record yet is not a fault"
    with S.run("good"):
        S.park("good", ["a"], "w")
    with S.run("busy"):
        raise onboard.Busy("held by pid 1")
    with S.run("login"):
        raise RuntimeError(LOGIN + "\nsecond line")
    S.Run("now")
    code, lines = _command()
    assert code == 1 and len(lines) == 4, lines
    by = {ln.split()[1]: ln for ln in lines}
    assert by["good"].startswith("ok good worked; ") and "1 parked" in by["good"], by
    assert by["busy"].startswith("wait busy ") and by["now"].startswith("wait now "), "neither good nor bad"
    assert by["login"].startswith("RED login stopped by a fault on our side; ") and "expired" in by["login"], by
    assert "no good run on record" in by["login"]


def test_a_record_that_cannot_be_read_is_red():
    fresh()
    (store.DB.parent / "runs.db").write_bytes(b"not a database " * 500)
    code, lines = _command()
    assert code == 1 and len(lines) == 1 and lines[0].startswith("RED run-record cannot be read; "), lines


if __name__ == "__main__":
    failed = 0
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
