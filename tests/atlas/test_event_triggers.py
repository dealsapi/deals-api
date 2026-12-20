"""Offline tests for event-trigger sponsor deals (2026-12-16; atlas/event_triggers.py, docs/DECISIONS.md
"2026-12-16: Event-trigger sponsor deals"): rule sources (own page, email, consent; league sites refused; a stopped
chain refused), markets, the scores adapter against provider-shaped fixtures (no key: skipped with a log line; free
leagues only by default), the morning run (reason text, redemption window, idempotent, expiry, the off switch) and
serving (inside the market only, labelled, nothing for a stopped chain). No network, no LLM; a temporary store and
policy file.

    .venv/bin/python tests/atlas/test_event_triggers.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import socket
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_event_triggers_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_BRAND_POLICY_FILE"] = str(TMP / "brand_read_policy.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_BDL_LEAGUES", None)
os.environ.pop("ATLAS_EVENT_TRIGGERS", None)
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))


def _no_net(*a, **k):
    raise AssertionError("a real network call in a unit test")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = _no_net

from dealfinder.atlas import brand_policy as BP, event_triggers as E, rank, store  # noqa: E402

E.keychain_key = lambda: None          # never the real Keychain in a test
CHAIN = "jack in the box"              # a registry chain with its own domain (jackinthebox.com)
PT = "America/Los_Angeles"
_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def reset_policy():
    p = Path(os.environ["ATLAS_BRAND_POLICY_FILE"])
    if p.exists():
        p.unlink()
    BP._CACHE.update(path=None, mtime=None, data={})


SD = {"name": "San Diego test", "circles": [{"lat": 32.7157, "lon": -117.1611, "radius_km": 45}]}


def seed(**over):
    rule = {"rule_id": "padres-win-jitb", "team": "padres", "brand_key": CHAIN, "condition": {"kind": "win"},
            "reward": "free medium fries", "min_purchase": 2, "redemption": {"starts_days_after": 1, "days": 1},
            "channel": "app", "market": "san_diego", "season": {"start": "2026-03-26", "end": "2026-10-31"},
            "source": {"url": "https://www.jackinthebox.com/padres", "kind": "chain_page", "verified_at": "2026-04-01"}}
    rule.update(over)
    return {"teams": {"padres": {"league": "mlb", "name": "San Diego Padres", "short": "Padres", "abbr": "SD",
                                 "tz": PT, "market": "san_diego"},
                      "rangers": {"league": "nhl", "name": "New York Rangers", "short": "Rangers", "abbr": "NYR",
                                  "tz": "America/New_York", "market": "san_diego"}},
            "markets": {"san_diego": SD}, "rules": [rule]}


def mlb_game(home=5, away=3, status="final", when="2026-06-11T02:10:00.000Z", gid=1):
    """Provider-shaped MLB game (mlb.balldontlie.io, 2026-12-16). 02:10Z on Jun 11 = 7:10pm PDT Jun 10."""
    return {"id": gid, "date": when, "status": "STATUS_FINAL" if status == "final" else "STATUS_SCHEDULED",
            "status_state": status, "home_team_name": "San Diego Padres", "away_team_name": "Los Angeles Dodgers",
            "home_team": {"id": 25, "abbreviation": "SD", "display_name": "San Diego Padres"},
            "away_team": {"id": 14, "abbreviation": "LAD", "display_name": "Los Angeles Dodgers"},
            "home_team_data": {"runs": home, "hits": 9, "errors": 0}, "away_team_data": {"runs": away, "hits": 7}}


class Fake(E.ScoresAdapter):
    name = "fake"

    def __init__(self, games, leagues=("mlb", "nfl")):
        super().__init__()
        self.games, self._l, self.calls = games, set(leagues), []

    def leagues(self):
        return self._l

    def finals(self, league, day, tz):
        self.calls.append((league, day))
        return [f for f in (E.normalize(league, g, tz) for g in self.games) if f and f["day"] == day]


NOW = datetime(2026, 6, 11, 10, 0, tzinfo=timezone.utc)      # 3am PDT on Jun 11: yesterday is Jun 10


def test_sources():
    reset_policy()
    rs = E.rules(seed())
    assert rs[0]["problem"] is None, rs[0]["problem"]
    bad = E.rules(seed(source={"url": "https://www.mlb.com/padres/apps/partners", "kind": "chain_page",
                               "verified_at": "2026-04-01"}))[0]["problem"]
    assert bad == "league or team site: never a source", bad
    assert "not on the chain's own domains" in E.rules(seed(source={"url": "https://news.example.com/x",
                                                                     "kind": "chain_page", "verified_at": "2026-04-01"}))[0]["problem"]
    assert "source kind" in E.rules(seed(source={"url": "https://news.example.com/x", "kind": "news",
                                                 "verified_at": "2026-04-01"}))[0]["problem"]
    tc = {"url": "https://example.org/consent", "kind": "team_consent", "verified_at": "2026-04-01"}
    assert "consent_proof" in E.rules(seed(source=tc))[0]["problem"]
    assert E.rules(seed(source={**tc, "consent_at": "2026-04-01", "consent_proof": "consents/x.eml"}))[0]["problem"] is None
    em = {"url": "email:jackinthebox/2026-04-01/abcdef123456", "kind": "chain_email", "verified_at": "2026-04-01"}
    assert E.rules(seed(source=em))[0]["problem"] is None
    assert "email: source id" in E.rules(seed(source={**em, "url": "https://x.example/y"}))[0]["problem"]
    BP.set_policy(CHAIN, "stop", note="test")
    assert E.rules(seed())[0]["problem"] == "brand_policy_stop"
    reset_policy()
    assert "condition" in E.rules(seed(condition={"kind": "homer"}))[0]["problem"]
    assert "integer n" in E.rules(seed(condition={"kind": "stat_at_least", "stat": "runs"}))[0]["problem"]
    assert "needs the code" in E.rules(seed(channel="code"))[0]["problem"]
    assert E.never_read("https://www.nhl.com/ducks/fans") and E.never_read("https://nba.com/x")
    assert not E.never_read("https://www.campero.com/news/x")


def test_market():
    assert E.in_market(SD, 32.75, -117.15)                         # North Park
    assert not E.in_market(SD, 34.05, -118.24)                     # downtown LA
    assert E.in_market(json.dumps(SD), 32.75, -117.15)
    sq = {"polygons": [[[40.0, -75.0], [40.0, -73.0], [41.0, -73.0], [41.0, -75.0]]]}
    assert E.in_market(sq, 40.7, -74.0) and not E.in_market(sq, 39.9, -74.0)
    assert not E.in_market({}, 32.75, -117.15) and not E.in_market("not json", 1, 1)
    assert not E.in_market(SD, None, None)


def test_normalize():
    f = E.normalize("mlb", mlb_game(), PT)
    assert f["day"] == "2026-06-10" and f["home"]["score"] == 5 and f["away"]["abbr"] == "LAD", f
    assert E.normalize("mlb", mlb_game(status="scheduled"), PT) is None
    nfl = {"id": 7, "date": "2026-09-14T00:20:00.000Z", "status": "Final", "status_state": "final",
           "home_team": {"full_name": "Los Angeles Rams", "abbreviation": "LAR"},
           "visitor_team": {"full_name": "New York Jets", "abbreviation": "NYJ"},
           "home_team_score": 27, "visitor_team_score": 20}
    f = E.normalize("nfl", nfl, PT)
    assert f["day"] == "2026-09-13" and f["stats"]["home"]["points"] == 27
    nhl = {"id": 9, "start_time_utc": "2026-11-02T23:00:00.000Z", "status_state": "final",
           "home_team": {"full_name": "New York Rangers", "tricode": "NYR"},
           "away_team": {"full_name": "New Jersey Devils", "tricode": "NJD"}, "home_score": 4, "away_score": 2}
    f = E.normalize("nhl", nhl, "America/New_York")
    assert f["day"] == "2026-11-02" and f["stats"]["home"]["goals"] == 4
    mls = {"id": 3, "name": "Toronto FC at New York City FC", "date": "2026-07-04T23:30:00.000Z",
           "status_state": "final", "home_team_id": 11, "away_team_id": 20, "home_score": 2, "away_score": 1}
    f = E.normalize("mls", mls, "America/New_York")
    assert f["home"]["name"] == "New York City FC" and E.side_of(f, {"name": "New York City FC"}) == "home"


def test_adapter_no_key_and_tiers():
    a = E.BallDontLie()
    why = a.available()
    assert "balldontlie-api-key" in why and "deals-api" in why and "skipped" in why, why
    assert a.leagues() == {"mlb", "nfl"}, "free tier only by default"
    assert a.finals("nba", "2026-06-10", PT) == [] and "not enabled" in a.skipped["nba"]
    os.environ["ATLAS_BDL_LEAGUES"] = "mlb,nhl"
    try:
        assert E.BallDontLie(key="k").leagues() == {"mlb", "nhl"}
    finally:
        os.environ.pop("ATLAS_BDL_LEAGUES")
    seen = []

    def http(url, headers):
        seen.append((url, headers))
        return 200, json.dumps({"data": [mlb_game(), mlb_game(when="2026-06-12T02:10:00.000Z", gid=2)],
                                "meta": {}}).encode()
    b = E.BallDontLie(key="secret-k", http=http, gap_s=0)
    got = b.finals("mlb", "2026-06-10", PT)
    assert [g["game_id"] for g in got] == ["mlb:1"], got            # the next day's game is not yesterday's
    url, h = seen[0]
    assert url.startswith("https://api.balldontlie.io/mlb/v1/games?") and "dates%5B%5D=2026-06-10" in url and \
        "dates%5B%5D=2026-06-11" in url and h["Authorization"] == "secret-k", seen
    c = E.BallDontLie(key="k", http=lambda u, h: (401, b""), gap_s=0)
    assert c.finals("mlb", "2026-06-10", PT) == [] and "not on this plan" in c.skipped["/mlb/v1/games"]


def test_run_without_key_skips():
    reset_policy()
    con = fresh_db()
    res = E.run(con, E.BallDontLie(), NOW, seed())
    assert "balldontlie-api-key" in res["skipped"]["adapter"] and res["written"] == 0, res
    assert con.execute("SELECT COUNT(*) FROM event_deal").fetchone()[0] == 0


def test_run_writes_reason_window_idempotent():
    reset_policy()
    con = fresh_db()
    fake = Fake([mlb_game()])
    res = E.run(con, fake, NOW, seed())
    assert res["written"] == 1 and res["usable"] == 1, res
    r = dict(con.execute("SELECT * FROM event_deal").fetchone())
    assert r["reason"] == "Padres won 5-3 last night; free medium fries in the Jack in the Box app today, $2 minimum", r["reason"]
    assert (r["valid_from"], r["valid_to"], r["game_day"], r["tz"]) == ("2026-06-11", "2026-06-11", "2026-06-10", PT), r
    assert json.loads(r["market"]) == SD and r["source_kind"] == "chain_page"
    assert fake.calls == [("mlb", "2026-06-10")]
    res2 = E.run(con, Fake([mlb_game()]), NOW, seed())
    assert res2["written"] == 0 and res2["already"] == 1, res2
    assert con.execute("SELECT COUNT(*) FROM event_deal").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM event_rule WHERE active=1").fetchone()[0] == 1
    # the window ends at 11:59pm local on Jun 11: still active at 11pm PDT, expired at 12:01am Jun 12
    E.run(con, Fake([]), datetime(2026, 6, 12, 6, 0, tzinfo=timezone.utc), seed())
    assert con.execute("SELECT status FROM event_deal").fetchone()[0] == "active"
    E.run(con, Fake([]), datetime(2026, 6, 12, 7, 1, tzinfo=timezone.utc), seed())
    assert con.execute("SELECT status FROM event_deal").fetchone()[0] == "expired"


def test_conditions():
    reset_policy()
    con = fresh_db()
    assert E.run(con, Fake([mlb_game(home=2, away=4)]), NOW, seed())["not_fired"] == 1
    con = fresh_db()
    assert E.run(con, Fake([mlb_game()]), NOW, seed(condition={"kind": "home_win"}))["written"] == 1
    con = fresh_db()
    res = E.run(con, Fake([mlb_game(home=6, away=7)]), NOW,
                seed(condition={"kind": "stat_at_least", "stat": "runs", "n": 6}, reward="free nuggets",
                     channel="code", code="GOPADRES", redemption={"days": 2}))
    assert res["written"] == 1, res
    r = dict(con.execute("SELECT reason, valid_to FROM event_deal").fetchone())
    assert r["reason"] == "Padres scored 6 runs last night; free nuggets at Jack in the Box with code GOPADRES through Jun 12, $2 minimum", r
    con = fresh_db()
    res = E.run(con, Fake([mlb_game()]), NOW, seed(condition={"kind": "stat_at_least", "stat": "strikeouts", "n": 7}))
    assert res["stat_unavailable"] == 1 and res["written"] == 0, res
    con = fresh_db()
    res = E.run(con, Fake([mlb_game()]), datetime(2026, 12, 1, 11, tzinfo=timezone.utc), seed())
    assert res["out_of_season"] == 1 and res["written"] == 0, res
    con = fresh_db()                                                  # the team did not play
    assert E.run(con, Fake([]), NOW, seed())["no_game"] == 1


def test_off_switch():
    con = fresh_db()
    E.ON = False
    try:
        assert E.run(con, Fake([mlb_game()]), NOW, seed()) == {"skipped": "ATLAS_EVENT_TRIGGERS=0"}
    finally:
        E.ON = True


def _venue(vid, lat, lon, d):
    return {"venue_id": vid, "name": "Jack in the Box", "lat": lat, "lon": lon, "distance_m": d, "branch_of": CHAIN,
            "addr": "x, CA 92104"}


def test_serving_market_and_stop():
    reset_policy()
    con = fresh_db()
    E.run(con, Fake([mlb_game()]), NOW, seed())
    rows = E.served(con, [CHAIN], "2026-06-11")
    assert len(rows) == 1, rows
    d = rows[0]
    assert d["scope"] == "brand" and d["channel"] == "app" and d["valid_from"] == "2026-06-11"
    assert d["trigger"]["redeem"] == "in the app" and d["trigger"]["source_kind"] == "chain_page"
    assert d["trust_label"].startswith("Sponsor deal: Padres won 5-3") and "own page, checked" in d["trust_label"], d
    assert d["evidence"][0]["url"] == "https://www.jackinthebox.com/padres" and d["evidence"][0]["kind"] == "brand_site"
    assert "app" in d["tags"]["gate"]
    inside, outside = _venue("node/1", 32.75, -117.15, 900), _venue("node/2", 33.20, -117.35, 300)
    got = rank.attach_brand_deals(rows, [outside, inside], "CA", "US")
    assert [x["venue"]["venue_id"] for x in got] == ["node/1"], "the nearest branch INSIDE the market"
    assert rank.attach_brand_deals(rows, [outside], "CA", "US") == [], "never outside the market"
    assert E.served(con, [CHAIN], "2026-06-14") == [], "past its window"
    BP.set_policy(CHAIN, "stop", note="test")
    assert E.served(con, [CHAIN], "2026-06-11") == [], "a stopped chain gets nothing"
    E.run(con, Fake([]), NOW, seed())
    assert con.execute("SELECT status FROM event_deal").fetchone()[0] == "withdrawn"
    reset_policy()


def test_shape_says_trigger():
    from dealfinder.atlas import search
    reset_policy()
    con = fresh_db()
    E.run(con, Fake([mlb_game()]), NOW, seed())
    d = {**E.served(con, [CHAIN], "2026-06-11")[0], "venue": _venue("node/1", 32.75, -117.15, 900),
         "when": {"text": "today"}, "why": {"value": 1.0}, "score": 1.0}
    out = search._shape(d, d["evidence"], {})
    assert out.get("ref") is None and out["trigger"]["channel"] == "app", out
    assert out["sources"] == ["https://www.jackinthebox.com/padres"]
    assert "5-3" in out["trust_label"]
    slim = search._shape(d, d["evidence"], {}, slim=True)
    assert slim["trigger"]["redeem"] == "in the app"


def test_seed_file():
    s = E.load_seed()
    rs = E.rules(s)
    assert rs and all(r["problem"] is None or r["problem"] == "brand_policy_stop" for r in rs), \
        [(r["rule_id"], r["problem"]) for r in rs]
    for r in rs:
        assert not E.never_read(r["source"]["url"]) and r["source"]["kind"] in E.SOURCE_KINDS
    nc = s.get("needs_consent") or []
    assert nc and all(x.get("team") in s["teams"] and x.get("chain") for x in nc), nc
    for x in nc:
        assert not any(E.never_read(u) for u in x.get("seen_in") or []), x
    for t in s["teams"].values():
        assert t["league"] in E.LEAGUES and t["market"] in s["markets"]


def test_morning_wiring():
    src = (ROOT / "ops" / "atlas-morning.sh").read_text()
    assert "dealfinder.atlas.event_triggers morning" in src and "ATLAS_EVENT_TRIGGERS" in src
    assert src.index("step chain-review") < src.index("event_triggers morning") < src.index("step tiers"), \
        "after the chain steps, before serving is rebuilt"


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print("ok", name)
    print(f"{n} passed")
