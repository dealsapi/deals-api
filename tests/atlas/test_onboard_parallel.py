"""Offline tests for several areas onboarded at once (`jobs onboard --areas "A; B; C" --parallel N`,
onboard.run_parallel; docs/DECISIONS.md 2026-12-07 "Several areas onboarded at once"; docs/LIMITS.md B62-B65).

What must hold (the reason the switch may exist): the same three areas read in turn and read at once send the SAME
requests (each page once, robots.txt once per host), and at once
  * no host is asked faster than livefetch.GAP_S (or its robots.txt Crawl-delay),
  * no shared network (/24) has more than livefetch.NET_CONCURRENCY requests in flight, and its request starts are
    onboard.PARALLEL_NET_PACE_S apart (a platform's /24 serves sites of EVERY area),
  * a site two areas share is read once,
  * the first usage-limit answer stops every area (no slice starts, areas not begun never fetch) and no site whose
    pages the model did not read gets a verdict.

The real fetch path runs (discover.read_venue_sites -> _sweep_site -> verify._get -> livefetch.turn / net_slot /
robots.txt) over an httpx MockTransport that logs each request's start; a socket guard forbids the network; the model
is a fake. Each run has its own temporary DB and lock directory.

    .venv/bin/python tests/atlas/test_onboard_parallel.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_onboard_par_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = str(TMP / "extract.sqlite")
for k in ("DEALFINDER_PUBLIC", "ATLAS_UPKEEP_DAILY_USD", "ATLAS_UPKEEP_DAILY_STARTS", "ATLAS_MODEL_WORKERS"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder import livefetch as lf, llm  # noqa: E402
from dealfinder.atlas import discover, layers, onboard, store, venues as V  # noqa: E402

V._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))
layers.CACHE = TMP / "venue_layers"
layers.CACHE.mkdir()

PLATFORM_NET = "198.51.100.0/24"          # one site builder's network: hosts of every area
N_AREAS, OWN, PLAT = 4, 4, 3              # per area: 4 sites on their own networks, 3 on the platform's
SLOW_HOST = "own0-0.test"                 # its robots.txt asks for a Crawl-delay of 1 s
PACE = 0.25                               # the per-/24 spacing these runs use (the shipped value is pinned below)


def square(i):
    w, s = -117.20 + i * 0.5, 32.70
    return [[w, s], [w + 0.04, s], [w + 0.04, s + 0.04], [w, s + 0.04], [w, s]]


ELEMENTS, HOSTS_OF = [], {}
_id = 0
for a in range(N_AREAS):
    w = -117.20 + a * 0.5
    hosts = [f"own{a}-{n}.test" for n in range(OWN)] + [f"sqsp-site{a}-{n}.test" for n in range(PLAT)]
    HOSTS_OF[a] = hosts
    for n, h in enumerate(hosts):
        _id += 1
        ELEMENTS.append(("node", _id, 32.71 + n * 0.003, w + 0.01 + n * 0.003,
                         {"amenity": "bar", "name": f"Tap {a} {n}", "website": f"https://{h}/"}))
# one group's site with a branch in area 0 and a branch in area 1: read once
for a in (0, 1):
    _id += 1
    ELEMENTS.append(("node", _id, 32.735, -117.20 + a * 0.5 + 0.03,
                     {"amenity": "bar", "name": "Twin Anchor", "website": "https://twinanchor.test/"}))
V.write_extract(os.environ["ATLAS_OSM_EXTRACT"], ELEMENTS,
                [[(-118.0, 32.0), (-114.0, 32.0), (-114.0, 34.0), (-118.0, 34.0)]], source="test",
                osm_date=store.now_iso())
SPECS = []
for a in range(N_AREAS):
    p = TMP / f"area{a}.geojson"
    p.write_text(json.dumps({"type": "Polygon", "coordinates": [square(a)]}))
    SPECS.append(str(p))


def net_of(host: str) -> str:
    if host.startswith("sqsp-"):          # (each its own registrable domain, as a builder's customer sites are)
        return PLATFORM_NET
    return f"10.{sum(host.encode()) % 250}.{len(host)}.0/24" if host != "twinanchor.test" else "10.77.7.0/24"


class Web:
    """Every host: robots.txt (404: allowed), a home page that links its happy-hour page, that page. Logs each
    request's start and counts the requests in flight per /24."""

    def __init__(self):
        self.log: list[tuple[float, str, str, str]] = []      # (start, host, path, /24)
        self.busy: dict[str, int] = {}
        self.max_busy: dict[str, int] = {}
        self.lock = threading.Lock()

    async def handler(self, req):
        h, p = req.url.host, req.url.path
        net = net_of(h)
        with self.lock:
            self.log.append((time.monotonic(), h, p, net))
            self.busy[net] = self.busy.get(net, 0) + 1
            self.max_busy[net] = max(self.max_busy.get(net, 0), self.busy[net])
        try:
            await asyncio.sleep(0.04)           # a server's answer time: requests overlap
        finally:
            with self.lock:
                self.busy[net] -= 1
        if p == "/robots.txt":
            if h == SLOW_HOST:
                return lf.httpx.Response(200, text="User-agent: *\nCrawl-delay: 1\n")
            return lf.httpx.Response(404)
        name = h.split(".")[0]
        if p == "/":
            return lf.httpx.Response(200, html=f"<html><head><title>{name} bar and grill</title></head><body><h1>{name}"
                                               f"</h1><p>Neighbourhood bar and restaurant, open daily 11am to 2am. Craft "
                                               f"beer, burgers, wings, cocktails and a patio.</p><a href='/happy-hour'>"
                                               f"Happy Hour</a></body></html>")
        if p == "/happy-hour":
            return lf.httpx.Response(200, html=f"<html><head><title>Happy hour at {name}</title></head><body><h1>Happy "
                                               f"Hour</h1><p>Monday to Friday 4pm - 6pm: $5 draft beers, $7 margaritas, "
                                               f"half-price wings.</p></body></html>")
        return lf.httpx.Response(404)


WEB = Web()
REAL = {"client": lf.client, "net": lf._net_key, "extract": discover._extract_rows}


def fake_client(limits=None, **k):
    """livefetch.client() over the mock transport, marked as a client that goes to the network (net_slot gates only
    those: the per-/24 slots and the per-/24 pace must run here as they do live)."""
    k.pop("limits", None)
    t = lf.httpx.MockTransport(WEB.handler)
    t._pool = types.SimpleNamespace(_network_backend=lf.PublicOnlyBackend())
    return lf.httpx.AsyncClient(transport=t, **k)


async def fake_net(host):
    return net_of(host)


MODEL = {"calls": 0, "limit_after": None}
_model_lock = threading.Lock()


def fake_extract(snips, label, now, key, second_read=None):
    """The model: no rows (a read that found nothing to store), or, from call `limit_after` on, the usage limit."""
    with _model_lock:
        MODEL["calls"] += 1
        hit = MODEL["limit_after"] is not None and MODEL["calls"] > MODEL["limit_after"]
    if hit or llm.usage_latched():
        llm._note_usage("usage limit reached (test)")
        return [], {"cost_usd": 0.0, "error": "usage_limit: usage limit reached (test)"}
    return [], {"cost_usd": 0.001}


lf.client, lf._net_key, discover._extract_rows = fake_client, fake_net, fake_extract
onboard.PARALLEL_NET_PACE_S_SHIPPED = onboard.PARALLEL_NET_PACE_S
onboard.PARALLEL_NET_PACE_S = PACE
# (2026-12-22) every process has a default pace now; this file measures the parallel run's own spacing from none
lf.NET_PACE_S_SHIPPED, lf.NET_PACE_S = lf.NET_PACE_S, 0.0
_n = [0]


def fresh():
    global WEB
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    onboard._NATIONAL.clear()
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    for x in (lf._REST, lf._LADDER, lf._NEXT, lf._NET_NEXT, lf._HOST_AT, lf._NET_BUSY, lf._NET_SITES, lf._NET_429,
              lf._NET_REST):
        x.clear()
    for d in lf.STATS.values():
        d.clear()
    lf._SHARED.update(sig=None, rests={})
    Path(os.environ["ATLAS_REST_FILE"]).unlink(missing_ok=True)
    llm.reset_usage_limit()
    MODEL.update(calls=0, limit_after=None)
    WEB = Web()
    return store.connect()


def gaps(times):
    ts = sorted(times)
    return [b - a for a, b in zip(ts, ts[1:])]


def by(log, idx):
    out: dict = {}
    for r in log:
        out.setdefault(r[idx], []).append(r[0])
    return out


def peak(times, window):
    ts, j, best = sorted(times), 0, 0
    for i in range(len(ts)):
        while ts[i] - ts[j] > window:
            j += 1
        best = max(best, i - j + 1)
    return best


def verdicts(con):
    return {r[0]: (r[1], r[2]) for r in con.execute("SELECT url, outcome, error FROM page_watch WHERE scope='venue'")}


JIT = 0.08          # allowed on a gap: a start is never early, but the one before it may wake late on a busy machine


def sites_at_once(log, net):
    """The most hosts of one network being read at the same moment (first to last request of each host)."""
    spans = sorted((min(ts), max(ts)) for ts in by([r for r in log if r[3] == net], 1).values())
    return max((sum(1 for a, b in spans if a <= t <= b) for t, _ in spans), default=0)


def check_host_and_net_limits(log, max_busy, what, robots_too=False):
    """robots_too: at once, a host's robots.txt and its first page are a full gap apart as well (in turn, as before
    this change, robots.txt is outside the host's pace: tests/atlas/test_limits_unchanged.py)."""
    for h, ts in by([r for r in log if robots_too or r[2] != "/robots.txt"], 1).items():
        g = gaps(ts)
        if h == SLOW_HOST and g:        # its Crawl-delay, between its pages; at once, after its robots.txt as well
            pages = gaps(t for t, hh, p, _ in log if hh == h and (robots_too or p != "/robots.txt"))
            assert min(pages) >= 1.0 - JIT, f"{what}: {h} asked {min(pages):.3f} s apart (Crawl-delay 1)"
        assert not g or min(g) >= lf.GAP_S - JIT, f"{what}: {h} asked {min(g):.3f} s apart (GAP_S {lf.GAP_S})"
    for net, n in max_busy.items():
        assert n <= lf.NET_CONCURRENCY, f"{what}: {n} requests in flight on {net} (NET_CONCURRENCY {lf.NET_CONCURRENCY})"
    urls = [(h, p) for _, h, p, _ in log]
    assert len(urls) == len(set(urls)), f"{what}: a URL asked twice: {sorted(u for u in urls if urls.count(u) > 1)[:4]}"


def test_the_shipped_limits():
    assert onboard.PARALLEL_NET_PACE_S_SHIPPED == 0.5 and onboard.PARALLEL_MAX == 16, "docs/LIMITS.md B62 / B63"
    assert lf.NET_SITE_CONCURRENCY == 2, "docs/LIMITS.md B64"
    assert lf.NET_PACE_S_SHIPPED == 0.5, "(2026-12-22) every job holds one start per 0.5 s on a /24, parallel or not"
    assert lf.GAP_S == 0.3 and lf.NET_CONCURRENCY == 4, "B1 / B7 unchanged"
    assert "usage_limit" in onboard.ALL_STOP


def test_at_once_sends_the_same_requests_never_faster_per_host_or_per_network():
    specs = SPECS[:3]
    # in turn (today's path): the queue
    con = fresh()
    q = TMP / "queue.txt"
    q.write_text("\n".join(specs) + "\n")
    t0 = time.monotonic()
    seq = onboard.run_queue(str(q), stop_at="none", report_dir=str(TMP / "r1"))
    seq_s = time.monotonic() - t0
    assert not seq.get("error") and all(a.get("status") == "complete" for a in seq["areas"].values()), seq
    seq_log, seq_busy, seq_verdicts = list(WEB.log), dict(WEB.max_busy), verdicts(con)
    check_host_and_net_limits(seq_log, seq_busy, "in turn")
    assert lf.NET_PACE_S == 0.0

    # at once
    con = fresh()
    t0 = time.monotonic()
    par = onboard.run_parallel(specs, 3, stop_at="none", report_dir=str(TMP / "r2"))
    par_s = time.monotonic() - t0
    assert not par.get("error") and par["parallel"] == 3 and not par.get("stopped"), par
    assert all(a.get("status") == "complete" for a in par["areas"].values()), par
    par_log, par_busy = list(WEB.log), dict(WEB.max_busy)
    assert lf.NET_PACE_S == 0.0, "the spacing is the run's: restored after it"
    assert not onboard.LOCK.exists(), "the lock is released"
    check_host_and_net_limits(par_log, par_busy, "at once", robots_too=True)

    # the same requests, the same verdicts
    assert sorted((h, p) for _, h, p, _ in par_log) == sorted((h, p) for _, h, p, _ in seq_log), "the same requests"
    assert verdicts(con) == seq_verdicts and len(seq_verdicts) >= 3 * (OWN + PLAT), "the same verdicts"
    twin = [r for r in par_log if r[1] == "twinanchor.test"]
    assert sorted(p for _, _, p, _ in twin) == ["/", "/happy-hour", "/robots.txt"], f"a shared site is read once: {twin}"
    assert sum(1 for r in par_log if r[2] == "/robots.txt") == len({r[1] for r in par_log}), "robots.txt once per host"

    # the platform's /24 (sites of all three areas): starts PACE apart, so never more than 1 / PACE a second
    plat = sorted(t for t, _, _, net in par_log if net == PLATFORM_NET)
    assert len(plat) == 3 * PLAT * 3, len(plat)
    g = gaps(plat)
    assert min(g) >= PACE - JIT, f"platform /24 starts {min(g):.3f} s apart (pace {PACE})"
    for w in (2.0, 5.0):
        assert peak(plat, w) <= w / PACE + 1, f"platform /24: {peak(plat, w)} requests in {w:g} s (pace {PACE})"
    for w in (1.0, 2.0, 5.0):                       # (whatever a late wake does to one gap, the rate holds)
        assert peak(plat, w) <= w / PACE + 2, (w, peak(plat, w))
    # at most NET_SITE_CONCURRENCY of its sites are read at once (in turn: every site of a slice at once)
    assert sites_at_once(par_log, PLATFORM_NET) <= lf.NET_SITE_CONCURRENCY < sites_at_once(seq_log, PLATFORM_NET), \
        (sites_at_once(par_log, PLATFORM_NET), sites_at_once(seq_log, PLATFORM_NET))
    assert not any(lf._NET_SITES.values()) and not any(lf._NET_BUSY.values()), "every slot given back"
    # ... and no busier than the same areas read in turn made it (slots only, no spacing)
    seq_plat = sorted(t for t, _, _, n in seq_log if n == PLATFORM_NET)
    assert peak(plat, 2.0) <= peak(seq_plat, 2.0), (peak(plat, 2.0), peak(seq_plat, 2.0))
    for net, ts in by(par_log, 3).items():          # every network, not only the platform's
        assert not gaps(ts) or min(gaps(ts)) >= PACE - JIT, (net, min(gaps(ts)))
    areas_at_once = {a for a in range(3) if any(h in HOSTS_OF[a] for _, h, _, _ in par_log)}
    assert areas_at_once == {0, 1, 2}
    # the screens did overlap: the first request of each area came before the last request of another
    first = {a: min(t for t, h, _, _ in par_log if h in HOSTS_OF[a]) for a in range(3)}
    last = {a: max(t for t, h, _, _ in par_log if h in HOSTS_OF[a]) for a in range(3)}
    assert max(first.values()) < min(last.values()), (first, last)
    rep = Path(par["areas"][specs[0]]["report"]).read_text()
    assert "--parallel 3" in rep and "every 0.25 s at most" in rep, rep[-600:]
    print(f"     in turn {seq_s:.1f} s, at once {par_s:.1f} s; requests {len(par_log)}; platform /24 min gap "
          f"{min(g):.2f} s, peak {peak(plat, 2.0)} in 2 s (in turn {min(gaps(seq_plat)):.2f} s, {peak(seq_plat, 2.0)} in 2 s)")


def test_the_usage_limit_stops_every_area_and_leaves_no_verdict():
    con = fresh()
    MODEL["limit_after"] = 1                       # the second model call answers "usage limit"
    out = onboard.run_parallel(SPECS, 2, stop_at="none", report_dir=str(TMP / "r3"), lanes=1)
    assert out.get("stopped") == "usage_limit", out
    started = [s for s in SPECS if "not_started" not in out["areas"][s]]
    never = [s for s in SPECS if out["areas"][s].get("not_started")]
    assert never and all(out["areas"][s]["not_started"] == "usage_limit" for s in never), out
    assert len(started) <= 2, out
    for s in never:                                # an area not begun fetched nothing
        a = SPECS.index(s)
        assert not [r for r in WEB.log if r[1] in HOSTS_OF[a]], f"area {a} was fetched after the limit"
    # no site whose happy-hour page the model did not read has a verdict; nothing is 'failed'
    v = verdicts(con)
    assert not [u for u, (o, e) in v.items() if e == "failed"], v
    unread = con.execute("SELECT COUNT(*) FROM onboarded_area WHERE status='partial'").fetchone()[0]
    assert unread >= 1, "an area cut short stays partial (it resumes on the next run)"
    assert len(v) < len(started) * (OWN + PLAT) + 1, (len(v), out)
    calls_at_stop = MODEL["calls"]
    assert calls_at_stop <= 2 + 2 * 12, calls_at_stop
    check_host_and_net_limits(list(WEB.log), dict(WEB.max_busy), "usage limit run", robots_too=True)
    # the next run (limit over) reads what is left, once
    llm.reset_usage_limit()
    MODEL["limit_after"] = None
    n0 = len(WEB.log)
    again = onboard.run_parallel(SPECS, 2, stop_at="none", report_dir=str(TMP / "r3"))
    assert not again.get("stopped") and all(a.get("status") == "complete" for a in again["areas"].values()), again
    urls = [(h, p) for _, h, p, _ in WEB.log if p != "/robots.txt"]
    homes = [u for u in urls if u[1] == "/"]
    assert len(WEB.log) > n0 and len(set(homes)) == N_AREAS * (OWN + PLAT) + 1, (len(set(homes)), len(homes))


def test_a_feed_replaces_a_finished_area_at_once_and_never_more_than_parallel_screen():
    """(2026-12-21) feed: the areas after the first two come from it as places free up; at most `parallel` areas read
    sites at once though more threads load maps; the per-host and per-/24 limits hold; the same verdicts."""
    from dealfinder.atlas import screen
    con = fresh()
    live, peak_live, lock, order = [0], [0], threading.Lock(), []
    real = screen.run

    def counted(cities, *a, **k):
        with lock:
            live[0] += 1
            peak_live[0] = max(peak_live[0], live[0])
            order.append(("start", cities[0]))
        try:
            return real(cities, *a, **k)
        finally:
            with lock:
                live[0] -= 1
                order.append(("end", cities[0]))
    rest = [SPECS[1], SPECS[2], SPECS[2], SPECS[3]]       # one named twice: once
    screen.run = counted
    try:
        out = onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rf"),
                                   feed=lambda: rest.pop(0) if rest else None)
    finally:
        screen.run = real
    assert set(out["areas"]) == set(SPECS) and not out.get("stopped"), out
    assert all(a.get("status") == "complete" for a in out["areas"].values()), out
    assert peak_live[0] == 2, order
    check_host_and_net_limits(list(WEB.log), dict(WEB.max_busy), "fed", robots_too=True)
    # the third area started when the first ended, not when both had
    kinds = [k for k, _ in order]
    assert kinds[:4] == ["start", "start", "end", "start"], order
    # a feed that raises ends the intake, not the run; a finite ceiling cannot be split over an open list
    fresh()

    def bad():
        raise OSError("no queue")
    out = onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rf"), feed=bad)
    assert out["areas"][SPECS[0]]["status"] == "complete", out
    try:
        onboard.run_parallel(SPECS[:1], 2, stop_at="none", usd=1.0, feed=bad)
        raise AssertionError("a finite usd with a feed must be refused")
    except ValueError:
        pass


def test_an_area_cut_off_by_the_stores_lock_is_taken_again():
    """(2026-12-21) "database is locked" says nothing about an area: it is taken again at once, up to LOCK_RETRIES times,
    and other errors are not. The run's threads wait PARALLEL_BUSY_S for the lock; other jobs wait 15 s as before."""
    import sqlite3
    con = fresh()
    real, left, waits = onboard._onboard_close, [1], []

    def close(c, area, *a, **k):
        waits.append(c.execute("PRAGMA busy_timeout").fetchone()[0])
        if left[0]:
            left[0] -= 1
            c.execute("INSERT OR REPLACE INTO meta VALUES ('half','written')")
            raise sqlite3.OperationalError("database is locked")
        return real(c, area, *a, **k)
    onboard._onboard_close = close
    try:
        out = onboard.run_parallel(SPECS[:2], 2, stop_at="none", report_dir=str(TMP / "rl"))
        assert all(out["areas"][x]["status"] == "complete" for x in SPECS[:2]) and len(waits) == 3, (out, waits)
        assert set(waits) == {int(onboard.PARALLEL_BUSY_S * 1000)}, waits
        assert store.BUSY_S == 15 and con.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        assert con.execute("SELECT 1 FROM meta WHERE k='half'").fetchone() is None, "the failed try's write is undone"
        check_host_and_net_limits(list(WEB.log), dict(WEB.max_busy), "retried", robots_too=True)
        fresh()
        left[0], waits[:] = 99, []
        out = onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rl"))
        assert store.lock_error(out["areas"][SPECS[0]]["error"]) and len(waits) == 1 + onboard.LOCK_RETRIES, (out, waits)
        fresh()
        waits.clear()

        def broken(*a, **k):
            waits.append(1)
            raise ValueError("a bug")
        onboard._onboard_close = broken
        out = onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rl"))
        assert "a bug" in out["areas"][SPECS[0]]["error"] and waits == [1], (out, waits)
    finally:
        onboard._onboard_close = real


def test_the_half_of_a_step_that_failed_is_not_stored():
    """(2026-12-21) _onboard records a failed area 'error' and commits: until then that also stored whatever the failed
    step had written so far. Any error, one area alone (run) and a parallel run: the step's writes are undone, what was
    committed before it stays, and the area is recorded 'error'."""
    real = onboard._onboard_close

    def half(c, *a, **k):
        c.execute("INSERT OR REPLACE INTO meta VALUES ('done','step')")
        c.commit()
        c.execute("INSERT OR REPLACE INTO meta VALUES ('half','step')")
        raise ValueError("halfway")
    onboard._onboard_close = half
    try:
        for alone in (True, False):
            con = fresh()
            if alone:
                try:
                    onboard.run(SPECS[0], stop_at=None, report_dir=str(TMP / "rh"), lock=False)
                    raise AssertionError("the error is passed on")
                except ValueError:
                    pass
            else:
                assert "halfway" in onboard.run_parallel(SPECS[:1], 2, stop_at="none",
                                                         report_dir=str(TMP / "rh"))["areas"][SPECS[0]]["error"]
            assert [r[0] for r in con.execute("SELECT k FROM meta WHERE v='step'")] == ["done"], alone
            assert [r[0] for r in con.execute("SELECT status FROM onboarded_area")] == ["error"], alone
    finally:
        onboard._onboard_close = real


def test_a_swallowed_lock_error_does_not_fail_every_later_write():
    """(2026-12-21) SQLite's two errors behind "database is locked". Python's default transaction stays open after a write
    that waited in vain; the next read pins a snapshot, and once another writer commits, every write there fails at
    once (SQLITE_BUSY_SNAPSHOT). A parallel run's connections open transactions IMMEDIATE: nothing is left open."""
    import sqlite3
    fresh()
    seen = {}
    for iso in ("", "IMMEDIATE"):
        kept = store.ISOLATION, store.BUSY_S
        store.ISOLATION, store.BUSY_S = iso, 0.05
        try:
            a, b = V._own_con(), V._own_con()
        finally:
            store.ISOLATION, store.BUSY_S = kept
        names = []
        for step in (1, 2):
            if step == 1:
                b.execute("INSERT OR REPLACE INTO meta VALUES ('other','1')")
            try:
                a.execute("INSERT OR REPLACE INTO meta VALUES ('mine','1')")
                names.append("ok")
            except sqlite3.OperationalError as ex:
                names.append(store.err(ex).rsplit("[", 1)[1].rstrip("]"))
            a.execute("SELECT COUNT(*) FROM meta").fetchone()
            b.commit()
        a.rollback(), a.close(), b.close()
        seen[iso] = names
    assert seen == {"": ["SQLITE_BUSY", "SQLITE_BUSY_SNAPSHOT"], "IMMEDIATE": ["SQLITE_BUSY", "ok"]}, seen


def test_a_late_start_moves_the_next_ones_so_the_gap_is_between_real_starts():
    """(2026-12-22) page work holds an event loop, so a request can start later than its turn; the next one kept its
    own turn and went out right behind it (0.28 s for a 0.5 s rule). The /24's spacing counts from the real start, and
    so does a host's Crawl-delay, also one longer than the spacing."""
    real, pace, delay = (lf.NET_PACE_S, lf._net_key, lf.crawl_delay), 0.3, 0.8
    client = types.SimpleNamespace(_transport=types.SimpleNamespace(_pool=types.SimpleNamespace(
        _network_backend=lf.PublicOnlyBackend())))

    async def key(host):
        return f"net of {host.split('.', 1)[1]}"

    def starts(hosts, rule):
        """The first two hosts are asked by a loop that page work then holds past the second one's turn; the third by
        another loop, whose turn comes right after."""
        out, planned = [], threading.Event()

        async def ask(host):
            async with lf.net_slot(client, f"https://{host}/", time.monotonic() + 30) as ok:
                out.append(time.monotonic() if ok else None)

        async def held():
            t = [asyncio.create_task(ask(h)) for h in hosts[:2]]
            await asyncio.sleep(0.05)
            planned.set()
            time.sleep(rule * 1.7)
            await asyncio.gather(*t)

        def other():
            planned.wait()
            asyncio.run(ask(hosts[2]))
        th = threading.Thread(target=other)
        th.start()
        asyncio.run(held())
        th.join()
        return out
    lf.NET_PACE_S, lf._net_key, lf.crawl_delay = pace, key, lambda url: delay if "slow" in url else 0.0
    try:
        for hosts, rule in ((["a.shared", "b.shared", "c.shared"], pace), (["slow.own"] * 3, delay)):
            got = starts(hosts, rule)
            assert None not in got and min(gaps(got)) >= rule - 0.02, (hosts, rule, [round(g, 3) for g in gaps(got)])
    finally:
        lf.NET_PACE_S, lf._net_key, lf.crawl_delay = real


def test_nothing_slow_stands_between_a_turn_and_its_request():
    """(2026-12-22) the look at the rests came after the turn was taken: a slow one sent the request late, and the next
    turn, 0.5 s after the taken one, followed close behind it (0.08 s measured in a replay)."""
    real, pace = (lf.NET_PACE_S, lf._net_key, lf.resting), 0.3
    client = types.SimpleNamespace(_transport=types.SimpleNamespace(_pool=types.SimpleNamespace(
        _network_backend=lf.PublicOnlyBackend())))
    out = []

    async def key(host):
        return "one shared net"

    def slow_look(url, *a, **k):
        if "first" in url:
            time.sleep(0.2)
        return real[2](url, *a, **k)

    async def ask(host):
        async with lf.net_slot(client, f"https://{host}/", time.monotonic() + 30) as ok:
            out.append(time.monotonic() if ok else None)
    lf.NET_PACE_S, lf._net_key, lf.resting = pace, key, slow_look
    try:
        first = threading.Thread(target=lambda: asyncio.run(ask("first.test")))
        first.start()
        time.sleep(0.25)
        asyncio.run(ask("second.test"))
        first.join()
        assert None not in out and min(gaps(out)) >= pace - 0.02, [round(g, 3) for g in gaps(out)]
    finally:
        lf.NET_PACE_S, lf._net_key, lf.resting = real


def test_a_request_that_wakes_past_its_deadline_is_not_sent():
    """(2026-12-22, review) its caller would give it a last 0.3 s and keep the timeout as the site's robots failure."""
    real = lf.NET_PACE_S, lf._net_key
    client = types.SimpleNamespace(_transport=types.SimpleNamespace(_pool=types.SimpleNamespace(
        _network_backend=lf.PublicOnlyBackend())))

    async def key(host):
        return "net of past.deadline"

    async def ask(host, s):
        async with lf.net_slot(client, f"https://{host}/", time.monotonic() + s) as ok:
            return ok

    async def go():
        t = [asyncio.create_task(ask("a.deadline", 5)), asyncio.create_task(ask("b.deadline", 0.6))]
        await asyncio.sleep(0.05)
        time.sleep(1.0)
        return await asyncio.gather(*t)
    lf.NET_PACE_S, lf._net_key = 0.3, key
    try:
        assert asyncio.run(go()) == [True, False]
        assert not lf._NET_BUSY.get("net of past.deadline"), "its slot is given back"
    finally:
        lf.NET_PACE_S, lf._net_key = real


def test_a_slice_or_a_batch_cut_off_by_the_stores_lock_is_taken_again():
    """(2026-12-21) a site slice the lock cut off is read again at once, and a batch whose rows could not be written is
    written again without a second model call; neither counts towards a site's 'failed'."""
    import sqlite3
    reads, writes = discover.read_venue_sites, discover.ingest
    n = {"read": 0, "write": 0, "model": 0, "fail_reads": 1, "fail_writes": 1}
    iso = set()

    def read(*a, **k):
        n["read"] += 1
        iso.add(store.connect().isolation_level)
        if n["read"] <= n["fail_reads"]:
            store.connect().execute("INSERT OR REPLACE INTO meta VALUES ('half','slice')")
            raise sqlite3.OperationalError("database is locked")
        return reads(*a, **k)

    def write(key, rows, **k):
        n["write"] += 1
        if n["write"] <= n["fail_writes"]:
            rows.clear()                    # a try that changed its rows before it failed
            raise sqlite3.OperationalError("database is locked")
        assert rows, "the rows as the model gave them"
        return {"n_stored": 0, "deal_ids": []}

    def extract(part, *a, **k):
        n["model"] += 1
        return [{"title": "x"}], {}
    kept = discover._extract_rows
    discover.read_venue_sites, discover.ingest, discover._extract_rows = read, write, extract
    try:
        con = fresh()
        out = onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rs"))["areas"][SPECS[0]]
        assert out["status"] == "complete" and n["write"] == n["model"] + 1, (out, n)
        assert iso == {"IMMEDIATE"} and store.ISOLATION == "" and con.isolation_level == "", iso
        assert con.execute("SELECT 1 FROM meta WHERE k='half'").fetchone() is None
        check_host_and_net_limits(list(WEB.log), dict(WEB.max_busy), "slice again", robots_too=True)
        con = fresh()
        n.update(read=0, write=0, model=0, fail_reads=0, fail_writes=10 ** 6)       # locked for good: no strike
        onboard.run_parallel(SPECS[:1], 2, stop_at="none", report_dir=str(TMP / "rs"))
        st = [json.loads(r[0]) for r in con.execute("SELECT v FROM meta WHERE k LIKE 'screen:%'")]
        assert n["write"] and not any((x.get("failed") if isinstance(x, dict) else None) for x in st), st
        assert any((x.get("totals") or {}).get("store_locked") for x in st if isinstance(x, dict)), st
    finally:
        discover.read_venue_sites, discover.ingest, discover._extract_rows = reads, writes, kept


def test_one_lock_one_area_named_twice_and_the_cli():
    con = fresh()
    onboard.LOCK.mkdir()
    (onboard.LOCK / "pid").write_text(str(os.getpid()))
    try:
        out = onboard.run_parallel(SPECS[:2], 2, stop_at="none", report_dir=str(TMP / "r4"))
        assert "busy" in out.get("error", "") and not WEB.log, "another fetching job holds the lock: nothing is fetched"
    finally:
        import shutil
        shutil.rmtree(onboard.LOCK, ignore_errors=True)
    out = onboard.run_parallel([SPECS[3], SPECS[3]], onboard.PARALLEL_MAX + 5, stop_at="none", report_dir=str(TMP / "r4"))
    assert out["parallel"] == onboard.PARALLEL_MAX and list(out["areas"]) == [SPECS[3]], out
    assert out["areas"][SPECS[3]]["status"] == "complete", out
    again = onboard.run_parallel([SPECS[3]], 2, stop_at="none", report_dir=str(TMP / "r4"))
    assert again["areas"][SPECS[3]] == {"skipped": "complete"}, again
    # (2026-12-25) `jobs unreached` found sites to read in it: run again, once
    from dealfinder.atlas import national
    key = con.execute("SELECT area_key FROM onboarded_area WHERE status='complete'").fetchone()[0]
    con.execute("UPDATE onboarded_area SET last_run_at='2026-12-01T00:00:00+00:00' WHERE area_key=?", (key,))
    con.execute("INSERT INTO meta VALUES (?,?)", (f"reopen:{key}", store.now_iso()))
    con.commit()
    again = onboard.run_parallel([SPECS[3]], 2, stop_at="none", report_dir=str(TMP / "r4"))
    assert again["areas"][SPECS[3]].get("status") == "complete" and not national.reopened(con), again
    # the command line: --areas "A; B" --parallel 2
    import argparse
    import contextlib
    import io
    ap = argparse.ArgumentParser()
    onboard.add_parser(ap.add_subparsers(dest="cmd"))
    a = ap.parse_args(["onboard", "--areas", f"{SPECS[2]}; {SPECS[3]}", "--parallel", "2", "--stop-at", "none",
                       "--report-dir", str(TMP / "r4")])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = onboard.cli(a)
    got = json.loads(buf.getvalue())
    assert rc == 0 and got["parallel"] == 2 and got["areas"][SPECS[2]]["status"] == "complete", got
    assert got["areas"][SPECS[3]] == {"skipped": "complete"}, got
    a = ap.parse_args(["onboard", "--areas", SPECS[2], "--parallel", "2", "--save-pages", str(TMP / "p.sqlite")])
    with contextlib.redirect_stdout(io.StringIO()):
        assert onboard.cli(a) == 2
    assert con.execute("SELECT COUNT(*) FROM onboarded_area WHERE status='complete'").fetchone()[0] == 2


def test_the_map_step_works_out_no_place_terms_it_cannot_use():
    """onboard.load_map lays the layers with no check time (the screen checks per slice): layers.check_sites then
    reports what is due and stops, without the place terms of every due venue (0.11 s of CPU each on the live map,
    a third of an onboarding's wall time before 2026-12-07). With time, it works them out and fetches as before."""
    con = fresh()
    lat, lon = 32.72, -117.17
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('ovt/1', 'Lent Site Bar', 'lent site bar', 'bar', ?, ?, ?, 'https://own0-0.test/', '1 Main St', "
                "'overture')", (lat, lon, store.cell_of(lat, lon)))
    con.commit()
    calls, real = [], layers.place_terms

    def counted(*a, **k):
        calls.append(a)
        return real(*a, **k)
    layers.place_terms = counted
    try:
        box = (lat - 1e-3, lon - 1e-3, lat + 1e-3, lon + 1e-3)
        out = layers.check_sites(con, box, time.monotonic())            # no time: as load_map calls it
        assert out == {"due": 1, "checked": 0, "ok": 0, "fail": {}} and not calls and not WEB.log, (out, calls)
        out = layers.check_sites(con, box, time.monotonic() + 10)
        assert out["due"] == 1 and out["checked"] == 1 and len(calls) == 1, (out, calls)
        assert [(h, p) for _, h, p, _ in WEB.log if p != "/robots.txt"] == [("own0-0.test", "/")], WEB.log
    finally:
        layers.place_terms = real


def test_our_own_queue_is_never_a_site_check_verdict_and_the_check_waits_for_its_network():
    """A check whose request was never sent (our queue for its shared network ran past its 10 s) leaves no verdict
    (two parallel trials on a copy had filed 10 such sites 'dead'); while a per-network spacing is set, a checked
    site waits for its network's room before its 10 s start."""
    import contextlib
    from dealfinder.atlas import verify
    con = fresh()
    lat, lon = 32.72, -117.17
    for i, h in enumerate(("sqsp-site0-0.test", "sqsp-site0-1.test")):
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) "
                    "VALUES (?, 'Lent Site Bar', 'lent site bar', 'bar', ?, ?, ?, ?, '1 Main St', 'overture')",
                    (f"ovt/{i}", lat, lon, store.cell_of(lat, lon), f"https://{h}/"))
    con.commit()
    box = (lat - 1e-3, lon - 1e-3, lat + 1e-3, lon + 1e-3)
    real_factory = layers._factory

    @contextlib.asynccontextmanager
    async def queue_full():
        async def get(url, deadline):
            p = verify._P(url, error="timeout")
            p.own_wait = True
            return p
        yield get
    layers._factory = queue_full
    try:
        out = layers.check_sites(con, box, time.monotonic() + 10)
        assert out["due"] == 2 and out["checked"] == 0 and not out["fail"], out
        assert layers.OWN_WAITS == {"ovt/0", "ovt/1"}
        assert not con.execute("SELECT COUNT(*) FROM venue_facts WHERE field='site_check'").fetchone()[0]
    finally:
        layers._factory = real_factory
        layers.OWN_WAITS.clear()
    # the network's two places are taken (two sites of it being read elsewhere): the check sends nothing and gives
    # no verdict; once they are free it checks both
    lf.NET_PACE_S = PACE
    try:
        lf._NET_SITES[PLATFORM_NET] = lf.NET_SITE_CONCURRENCY
        out = layers.check_sites(con, box, time.monotonic() + 3)
        assert out["checked"] == 0 and not WEB.log, (out, WEB.log)
        lf._NET_SITES[PLATFORM_NET] = 0
        out = layers.check_sites(con, box, time.monotonic() + 10)
        assert out["checked"] == 2 and not lf._NET_SITES.get(PLATFORM_NET), out
        g = gaps(t for t, _, _, n in WEB.log if n == PLATFORM_NET)
        assert min(g) >= PACE - JIT, g
    finally:
        lf.NET_PACE_S = 0.0


def test_a_site_that_only_waited_for_its_network_gets_no_verdict_and_no_strike():
    """(review) The network's places stay taken for a whole slice: its sites are never asked, get no verdict and no
    strike (two strikes would end their screen with 0 requests sent), and are read once there is room. The same for
    a website check that never got the one check place."""
    from dealfinder.atlas import screen
    con = fresh()
    real_wall = screen.CHUNK_WALL_S
    screen.CHUNK_WALL_S = 2.5
    try:
        lf._NET_SITES[PLATFORM_NET] = lf.NET_SITE_CONCURRENCY        # two of its sites "being read elsewhere"
        real_stop = onboard.Shared.claim

        def hold(self, site_key, area_key):                          # (keep the places taken through the run)
            lf._NET_SITES[PLATFORM_NET] = lf.NET_SITE_CONCURRENCY
            return real_stop(self, site_key, area_key)
        onboard.Shared.claim = hold
        try:
            out = onboard.run_parallel([SPECS[2]], 2, stop_at="none", report_dir=str(TMP / "r5"))
        finally:
            onboard.Shared.claim = real_stop
        plat = [h for h in HOSTS_OF[2] if h.startswith("sqsp-")]
        assert not [r for r in WEB.log if r[1] in plat], "nothing was sent to the waiting sites"
        st = screen.status("area2", con, slug="onboard-area2")
        assert not st.get("failed") and st["totals"].get("own_wait", 0) >= PLAT, st
        v = verdicts(con)
        assert not [u for u in v if any(h in u for h in plat)] and len(v) == OWN, v
        assert out["areas"][SPECS[2]]["status"] == "partial" and out["areas"][SPECS[2]]["sites_left"] == PLAT, out
        lf._NET_SITES[PLATFORM_NET] = 0
        again = onboard.run_parallel([SPECS[2]], 2, stop_at="none", report_dir=str(TMP / "r5"))
        assert again["areas"][SPECS[2]]["status"] == "complete", again
        assert {r[1] for r in WEB.log if r[2] == "/"} >= set(plat) and not lf._NET_SITES.get(PLATFORM_NET)
    finally:
        screen.CHUNK_WALL_S = real_wall
        lf._NET_SITES.clear()
    # every check place held by other slices' batches: marked as our wait, no verdict
    con = fresh()
    lat, lon = 32.72, -117.17
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('ovt/9', 'Lent Site Bar', 'lent site bar', 'bar', ?, ?, ?, 'https://own1-1.test/', '1 Main St', "
                "'overture')", (lat, lon, store.cell_of(lat, lon)))
    con.commit()
    for _ in range(layers.CHECK_CONCURRENCY):
        assert layers._check_slots.acquire(timeout=1)
    try:
        out = layers.check_sites(con, (lat - 1e-3, lon - 1e-3, lat + 1e-3, lon + 1e-3), time.monotonic() + 3)
        assert out["checked"] == 0 and layers.OWN_WAITS == {"ovt/9"} and not WEB.log, (out, layers.OWN_WAITS)
    finally:
        for _ in range(layers.CHECK_CONCURRENCY):
            layers._check_slots.release()
        layers.OWN_WAITS.clear()


def test_a_slow_check_holds_one_place_and_all_batches_share_the_ceiling():
    """(2026-12-22) The website checks of all slices share CHECK_CONCURRENCY places: one slow site no longer keeps the
    other places empty (one batch ran at a time), and batches at once never have more checks in flight than that. A
    network's own room is never held while its site waits for a check place, nor the other way round."""
    import contextlib
    from dealfinder.atlas import verify
    slow, state = threading.Event(), {"now": 0, "max": 0, "done": []}
    lock = threading.Lock()

    @contextlib.asynccontextmanager
    async def factory():
        async def get(url, deadline):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            try:
                while "slow" in url and not slow.is_set():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.3)
            finally:
                with lock:
                    state["now"] -= 1
                    state["done"].append(url)
            return verify._P(url, error="HTTP 404")
        yield get

    def batch(hosts, secs=20):
        lf.run(layers._fetch_all([{"venue_id": h, "url": f"https://{h}/", "name": h} for h in hosts],
                                 time.monotonic() + secs))
    real, layers._factory, lf.NET_PACE_S = layers._factory, factory, PACE
    fresh()
    try:
        first = threading.Thread(target=batch, args=(["slow.test"],))
        first.start()
        many = [threading.Thread(target=batch, args=([f"b{b}-{n}{'x' * n}.test" for n in range(5)],)) for b in range(6)]
        for t in many:
            t.start()
        for t in many:
            t.join(15)
        assert len(state["done"]) == 30 and first.is_alive(), f"the slow site held the others up: {len(state['done'])}"
        assert state["max"] == layers.CHECK_CONCURRENCY, state["max"]
        lf._NET_SITES[PLATFORM_NET] = lf.NET_SITE_CONCURRENCY         # its network is busy: no check place is taken
        batch(["sqsp-site0-0.test"], 1.5)
        assert "sqsp-site0-0.test" in layers.OWN_WAITS and len(state["done"]) == 30
        slow.set()
        first.join(5)
        assert layers._check_slots._value == layers.CHECK_CONCURRENCY, "every place given back"
        assert not {k: n for k, n in lf._NET_SITES.items() if n and k != PLATFORM_NET}
    finally:
        slow.set()
        layers._factory, lf.NET_PACE_S = real, 0.0
        lf._NET_SITES.clear()
        layers.OWN_WAITS.clear()


def test_places_that_follow_the_macs_room_read_every_area_and_never_a_network_faster():
    """(2026-12-22, atlas/room.py) A fed run with Slots: a step up during the run lets more areas read at once, never
    more than the places; every area is read, and the pace to a shared /24 is the one of any other run."""
    from dealfinder.atlas import room
    fresh()
    most, now, lock, step = [], [0], threading.Lock(), room.STEP_S

    class Counting(room.Slots):
        def __enter__(self):
            super().__enter__()
            with lock:
                now[0] += 1
                most.append((now[0], self.n))

        def __exit__(self, *e):
            with lock:
                now[0] -= 1
            super().__exit__(*e)
    slots, readings, left = Counting(1, 3), room.readings, iter(SPECS)
    room.readings, room.STEP_S = (lambda: {k: 0.0 for k in room.LIMITS}), 0.5
    try:
        out = onboard.run_parallel([], 1, stop_at="none", report_dir=str(TMP / "r8"), feed=lambda: next(left, None), slots=slots)
    finally:
        room.readings, room.STEP_S = readings, step
    assert len(out["areas"]) == N_AREAS and all(a["status"] == "complete" for a in out["areas"].values()), out
    assert slots.n == 3 and 1 < max(n for n, _ in most) <= 3 and most[0] == (1, 1), most
    check_host_and_net_limits(WEB.log, WEB.max_busy, "following the room", robots_too=True)
    assert min(gaps(t for t, _, _, n in WEB.log if n == PLATFORM_NET)) >= PACE - JIT


def test_a_fed_run_with_slots_holds_no_more_areas_than_places_and_ends_when_the_feed_fails():
    """(2026-12-22, review) the first list and the feed's workers started together: 10 areas in hand for 4 places. And a
    feed that raised left the parked workers waiting for the rest of the hold, with the morning lock held."""
    from dealfinder.atlas import room
    fresh()
    real, lock, now, most = onboard._onboard, threading.Lock(), [0], [0]

    def stub(*a, **k):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.2)
        with lock:
            now[0] -= 1
        return {"status": "complete", "screen": {}}

    def bad():
        raise OSError("database is locked")
    onboard._onboard = stub
    try:
        left = iter(SPECS[2:])
        out = onboard.run_parallel(SPECS[:2], 1, stop_at="none", feed=lambda: next(left, None), slots=room.Slots(1, 9))
        assert len(out["areas"]) == N_AREAS and 1 < most[0] <= 1 + onboard.MAP_AHEAD, (most, out)
        fresh()
        t = time.monotonic()
        out = onboard.run_parallel(SPECS[:1], 1, stop_at="none", feed=bad, slots=room.Slots(1, 9),
                                   stop_if=lambda: "never ended" if time.monotonic() - t > 8 else None)
        assert not out.get("stopped") and out["areas"][SPECS[0]]["status"] == "complete", out
    finally:
        onboard._onboard = real


def test_a_rest_that_begins_while_a_request_waits_keeps_it_home():
    """(2026-12-22, review) the look at the rests is part of the wait for a turn, not only of its start."""
    real, rest = (lf.NET_PACE_S, lf._net_key, lf.net_resting), []
    client = types.SimpleNamespace(_transport=types.SimpleNamespace(_pool=types.SimpleNamespace(
        _network_backend=lf.PublicOnlyBackend())))

    async def key(host):
        return "one resting net"

    async def ask(host):
        async with lf.net_slot(client, f"https://{host}/", time.monotonic() + 5) as ok:
            return bool(ok)

    async def both():
        first = await ask("rest-a.test")
        second = asyncio.create_task(ask("rest-b.test"))
        await asyncio.sleep(0.1)                       # it waits for its turn
        rest.append(1)
        return first, await second
    lf.NET_PACE_S, lf._net_key, lf.net_resting = 0.4, key, lambda k: bool(rest)
    try:
        assert asyncio.run(both()) == (True, False)
        assert not lf._NET_BUSY.get("one resting net"), "its place is given back"
    finally:
        lf.NET_PACE_S, lf._net_key, lf.net_resting = real


def test_a_contact_page_we_never_asked_leaves_no_verdict():
    """(2026-12-22) the home page names no place and the contact page was never sent (no room before our wall, or our own
    queue): our wait, not a site that belongs to someone else."""
    import contextlib
    from dealfinder.atlas import verify
    real = layers._factory, layers.page_verdict, layers.place_links
    slow = [0.0]

    @contextlib.asynccontextmanager
    async def factory():
        async def get(url, deadline):
            await asyncio.sleep(slow[0])
            p = verify._P(url, error="paced: our queue" if "contact" in url else None)
            p.own_wait = "contact" in url
            return p
        yield get
    layers._factory, layers.page_verdict = factory, lambda p, url, v: "fail:elsewhere"
    layers.place_links = lambda text, url: ["https://else.test/contact"]
    try:
        for slow[0], secs in ((0.0, 5.0), (0.8, 1.6)):
            layers.OWN_WAITS.clear()
            got = lf.run(layers._fetch_all([{"venue_id": "v", "url": "https://else.test/", "name": "x"}],
                                           time.monotonic() + secs))
            assert got == {} and layers.OWN_WAITS == {"v"}, (secs, got, layers.OWN_WAITS)
    finally:
        layers._factory, layers.page_verdict, layers.place_links = real
        layers.OWN_WAITS.clear()


def test_the_callers_stop_is_asked_during_a_hold_and_ends_it():
    """(2026-12-22) stop_if (the national loop's weekly share) is asked before slices, STOP_ASK_S apart at most: once it
    answers, no further slice or area starts and the run says why."""
    fresh()
    asked, passed = [], lambda: any(r[2] == "/" for r in WEB.log)     # the share is passed once a site was read
    real, onboard.STOP_ASK_S = onboard.STOP_ASK_S, 0.0
    try:
        out = onboard.run_parallel(SPECS, 2, stop_at="none", report_dir=str(TMP / "r7"), lanes=1,
                                   stop_if=lambda: asked.append(1) or ("weekly_share" if passed() else None))
        assert out["stopped"] == "weekly_share" and asked, out
        assert any(a.get("not_started") == "weekly_share" for a in out["areas"].values()), out
        onboard.STOP_ASK_S = 60.0
        asked.clear()
        shared = onboard.Shared(1, PACE, lambda: asked.append(1))
        assert [shared.stopped() for _ in range(5)] == [None] * 5 and len(asked) == 1, asked
    finally:
        onboard.STOP_ASK_S = real


def test_an_interrupt_stops_every_area_under_the_lock_and_the_spacing():
    """(review) Ctrl-C while areas are read: the others are told to stop, and the lock and the per-network spacing
    stay until every area thread has ended (before: restored at once, the threads fetching on without them)."""
    fresh()
    seen, real = [], onboard._onboard

    def stand_in(con, area, max_sites, usd, outside_circle, deadline, lanes, chunk, report_dir, log, save_pages=None,
                 shared=None):
        if area.name == "area0":
            time.sleep(0.2)
            raise KeyboardInterrupt
        t = time.monotonic()
        while not shared.stopped() and time.monotonic() - t < 5:
            time.sleep(0.02)
        time.sleep(0.3)                                    # (a slice in flight ends after the stop)
        seen.append((shared.stopped(), lf.NET_PACE_S, onboard.LOCK.is_dir()))
        raise RuntimeError("stopped")
    onboard._onboard = stand_in
    try:
        try:
            onboard.run_parallel(SPECS[:3], 3, stop_at="none", report_dir=str(TMP / "r6"))
            raise AssertionError("the interrupt was swallowed")
        except KeyboardInterrupt:
            pass
        assert seen == [("interrupted", PACE, True)] * 2, seen
        assert lf.NET_PACE_S == 0.0 and not onboard.LOCK.exists(), "given back once every area ended"
    finally:
        onboard._onboard = real
    # a ceiling in dollars is split between the areas, never more in all
    got = []
    onboard._onboard = lambda con, area, max_sites, usd, *a, **k: got.append(usd) or (_ for _ in ()).throw(RuntimeError("x"))
    try:
        onboard.run_parallel(SPECS[:3], 3, stop_at="none", usd=0.9)
        assert got == [0.3, 0.3, 0.3], got
    finally:
        onboard._onboard = real


def test_place_terms_reads_the_same_phones_from_the_box():
    """layers.PHONES_NEAR_SQL gives the rows the old query gave, in its order, below and above the 400 kept."""
    import random
    old = ("SELECT f.value FROM venue_facts f JOIN venues v ON v.venue_id=f.venue_id WHERE f.field='phone' AND "
           "v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ? LIMIT 400")
    con = fresh()
    rnd = random.Random(7)
    for i in range(1500):
        lat, lon = 40.70 + rnd.random() * 0.2, -74.05 + rnd.random() * 0.2
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, source) VALUES "
                    "(?, 'P', 'p', 'bar', ?, ?, ?, 'osm')", (f"node/p{i}", lat, lon, store.cell_of(lat, lon)))
    ids = [f"node/p{i}" for i in range(1500)]
    rnd.shuffle(ids)                                # facts are not written in venue order
    for n, vid in enumerate(ids):
        for layer in rnd.sample(["osm", "overture", "dohmh", "sla"], rnd.randint(0, 2)):
            con.execute("INSERT INTO venue_facts VALUES (?, 'phone', ?, ?, NULL, NULL, NULL)",
                        (vid, f"+1 {200 + n % 700} 555 {n:04d}", layer))
        con.execute("INSERT INTO venue_facts VALUES (?, 'website', 'https://x.test/', 'osm', NULL, NULL, NULL)", (vid,))
    con.commit()
    plan = " ".join(str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + old, (0, 1, 0, 1)))
    assert "venue_facts_field" in plan, f"the old form's order is the field index's: {plan}"
    sizes = set()
    for lat, lon, d in [(40.80, -73.95, 0.027), (40.80, -73.95, 0.2), (40.71, -74.04, 0.01), (40.75, -73.90, 0.06),
                        (41.5, -73.0, 0.027)]:
        box = (lat - d, lat + d, lon - 1.3 * d, lon + 1.3 * d)
        a, b = con.execute(old, box).fetchall(), con.execute(layers.PHONES_NEAR_SQL, box).fetchall()
        assert [tuple(r) for r in a] == [tuple(r) for r in b], (lat, lon, d, len(a), len(b))
        sizes.add(len(a))
    assert 400 in sizes and 0 in sizes and len(sizes) >= 4, sizes


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items(), key=lambda kv: kv[1].__code__.co_firstlineno
                                  if callable(kv[1]) and kv[0].startswith("test_") else 0)
             if k.startswith("test_") and callable(v)]
    ok = 0
    for t in tests:
        try:
            t()
            ok += 1
            print(f"ok   {t.__name__}")
        except Exception:  # noqa: BLE001
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{ok}/{len(tests)} passed")
    lf.client, lf._net_key, discover._extract_rows = REAL["client"], REAL["net"], REAL["extract"]
    sys.exit(0 if ok == len(tests) else 1)
