"""Event-trigger sponsor deals (2026-12-16; docs/DECISIONS.md "2026-12-16: Event-trigger sponsor deals").

A team's sponsor runs a deal that turns on when something happens in a game: "Padres win -> free medium fries in the
app the next day", "Dodgers score 6+ runs -> free nuggets". The deals table cannot hold these (its region is a state
list and it has no trigger), so they live here:

    event_rule   one row per sponsor rule (synced from the rules seed on every run; the seed is the record)
    event_deal   one dated deal per rule and game day the rule fired: the reason, the market, the redemption window

    python -m dealfinder.atlas.event_triggers morning     # yesterday's finals -> dated deals (ops/atlas-morning.sh)
    python -m dealfinder.atlas.event_triggers rules       # the rules as loaded, each with why it is (not) usable
    python -m dealfinder.atlas.event_triggers status      # deals by status, rules by source kind

Rules (where a rule may come from, and what is never read):
- A rule is usable only when its source is one we may use, marked by `source.kind`:
    chain_page     the chain's own page (one of its own domains), read by our own fetcher, while the chain's read
                   policy allows a read (verify.brand_read_block: not `stop`, and the global switch or consent)
    chain_email    the chain's own marketing email to our business inbox (atlas/chain_email.py), unless `stop`
    team_consent   a team or league that agreed in writing: needs `consent_at` and `consent_proof` (a reference;
                   the proof itself is kept outside the repo, like brand_policy's consents)
  Anything else is not loaded; a candidate we cannot source so goes on the seed's `needs_consent` list instead.
- League and team sites (NEVER_READ_HOSTS) are never a source and never fetched by this module (owner decision
  2026-12-16): a rule citing one is refused.
- A chain whose read policy is `stop` gets nothing: no new deal, its deals withdrawn on the next run, and serving
  drops them at once (served()).
- Scores are read from one scores adapter (ScoresAdapter; BallDontLie is the one implementation). Scores are used
  only to decide whether a rule fired and to say why in the deal's reason ("Padres won 5-3 last night"). They are
  never served as data: no endpoint, object type or field lists games or scores (the provider's terms let us use
  its data commercially but not to run a substitute sports-data feed). Finals are not stored beyond the reason.
- Market: a list of circles (centre and radius in km) and/or polygons ([[lat, lon], ...]) around the metro. A deal
  is attached only to a branch of its chain inside its market (rank.attach_brand_deals), so an ask outside the
  market never sees it.
- Idempotent: one deal per (rule, game day); a second run the same morning writes nothing new.
- ATLAS_EVENT_TRIGGERS=0 turns the step off (nothing fetched, nothing written; served rows stay until they expire).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..switches import switch as _switch

SEED = Path(__file__).resolve().parents[2] / "data" / "seed" / "event_rules.json"
KEYCHAIN = ("deals-api", "balldontlie-api-key")
ON = _switch("ATLAS_EVENT_TRIGGERS")
# serving reads the dated deals unless ATLAS_EVENT_TRIGGERS_SERVE=0 (the morning switch above stops new ones only)
SERVE = _switch("ATLAS_EVENT_TRIGGERS_SERVE")
SOURCE_KINDS = ("chain_page", "chain_email", "team_consent")
# evidence kind of a served row, by rule source kind (chain_offers.OWN_SOURCE_KINDS reads the first two as the chain's own)
EVIDENCE_KIND = {"chain_page": "brand_site", "chain_email": "email", "team_consent": "team_consent"}
NEVER_READ_HOSTS = ("mlb.com", "nhl.com", "nba.com", "wnba.com")
CONDITIONS = ("win", "home_win", "away_win", "stat_at_least")
STATS = ("runs", "hits", "strikeouts", "points", "goals")
CHANNELS = ("app", "in_store", "code")
LEAGUES = ("mlb", "nfl", "nba", "nhl", "mls")
FREE_LEAGUES = ("mlb", "nfl")         # the provider's free tier; nba / nhl / mls only when ATLAS_BDL_LEAGUES names them
STAT_WORDS = {"runs": "scored {n} runs", "hits": "had {n} hits", "strikeouts": "pitchers struck out {n}",
              "points": "scored {n} points", "goals": "scored {n} goals"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_rule (
  rule_id TEXT PRIMARY KEY, team TEXT NOT NULL, league TEXT NOT NULL, brand_key TEXT NOT NULL,
  condition TEXT NOT NULL,              -- JSON {"kind": win|home_win|away_win|stat_at_least, "stat", "n"}
  reward TEXT NOT NULL, min_purchase REAL,
  redemption TEXT NOT NULL,             -- JSON {"starts_days_after": 1, "days": 1, "until": "23:59"}
  channel TEXT NOT NULL, code TEXT,     -- app | in_store | code (with the code)
  market TEXT NOT NULL,                 -- JSON {"name", "circles": [{"lat","lon","radius_km"}], "polygons": [[[lat,lon],...]]}
  season_start TEXT NOT NULL, season_end TEXT NOT NULL,
  source_url TEXT NOT NULL, source_kind TEXT NOT NULL, verified_at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, updated_at TEXT);
CREATE TABLE IF NOT EXISTS event_deal (
  deal_id TEXT PRIMARY KEY,             -- sha of rule_id + game day: one deal per rule and day (idempotent)
  rule_id TEXT NOT NULL, brand_key TEXT NOT NULL, team TEXT NOT NULL, game_id TEXT, game_day TEXT NOT NULL,
  title TEXT NOT NULL, reason TEXT NOT NULL, channel TEXT NOT NULL, code TEXT, market TEXT NOT NULL,
  valid_from TEXT NOT NULL, valid_to TEXT NOT NULL, until TEXT, tz TEXT NOT NULL,
  source_url TEXT NOT NULL, source_kind TEXT NOT NULL, verified_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', -- active | expired | withdrawn
  created_at TEXT NOT NULL, updated_at TEXT);
CREATE INDEX IF NOT EXISTS event_deal_brand ON event_deal(brand_key, status);
"""


def log(msg: str) -> None:
    print(f"event-triggers: {msg}", file=sys.stderr, flush=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(con) -> None:
    con.executescript(SCHEMA)


def _host(u: str) -> str:
    u = str(u or "").lower().strip().split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return u[4:] if u.startswith("www.") else u


def _under(host: str, dom: str) -> bool:
    return bool(host) and (host == dom or host.endswith("." + dom))


def never_read(url: str) -> bool:
    """A league or team site this module never reads or cites."""
    return any(_under(_host(url), d) for d in NEVER_READ_HOSTS)


# ------------------------------------------------------------------------------------------------------ rules
def seed_path() -> Path:
    p = os.environ.get("ATLAS_EVENT_RULES")
    return Path(p) if p else SEED


def load_seed(path: Path | None = None) -> dict:
    try:
        return json.loads((path or seed_path()).read_text())
    except (OSError, ValueError):
        return {}


def _chain_domains(brand_key: str) -> list[str]:
    from . import verify
    src = verify._brand_sources().get("pages", {}).get(verify._squash(brand_key)) or {}
    doms = [_host(d) for d in src.get("domains") or [] if d]
    from . import chain_offers
    sc = chain_offers.seed_chains().get(verify.alias_key(brand_key)) or {}
    doms += [_host(x) for x in [sc.get("domain"), sc.get("website"), *(sc.get("domains") or [])] if x]
    return sorted({d for d in doms if d})


def source_problem(rule: dict) -> str | None:
    """Why a rule's source may not be used today (None: it may). Pure but for the read policy and the seeds."""
    from . import brand_policy
    src = rule.get("source") or {}
    kind, url, bk = src.get("kind"), str(src.get("url") or ""), rule.get("brand_key")
    if kind not in SOURCE_KINDS:
        return f"source kind must be one of {SOURCE_KINDS}"
    if not url or not src.get("verified_at"):
        return "source needs url and verified_at"
    if never_read(url):
        return "league or team site: never a source"
    pol = brand_policy.policy(bk)
    if pol == "stop":
        return "brand_policy_stop"
    if kind == "chain_page":
        doms = _chain_domains(bk)
        if not any(_under(_host(url), d) for d in doms):
            return "chain_page source is not on the chain's own domains"
        from . import discover, verify
        block = verify.brand_read_block(bk, discover._brand_policy_flag(bk))
        if block:
            return block
    elif kind == "chain_email":
        if not url.startswith("email:"):
            return "chain_email source must be an email: source id (atlas/chain_email.py)"
    elif kind == "team_consent":
        if not (src.get("consent_at") and src.get("consent_proof")):
            return "team_consent needs consent_at and consent_proof"
    return None


def _market(rule: dict, seed: dict) -> dict | None:
    m = rule.get("market")
    if isinstance(m, str):
        m = (seed.get("markets") or {}).get(m)
    if m is None:
        t = (seed.get("teams") or {}).get(rule.get("team")) or {}
        m = (seed.get("markets") or {}).get(t.get("market"))
    return m if isinstance(m, dict) and (m.get("circles") or m.get("polygons")) else None


def rule_problem(rule: dict, seed: dict) -> str | None:
    """Why a rule is not well formed (None: it is)."""
    teams = seed.get("teams") or {}
    for k in ("rule_id", "team", "brand_key", "reward", "channel", "season"):
        if not rule.get(k):
            return f"missing {k}"
    if rule["team"] not in teams:
        return f"unknown team {rule['team']}"
    if teams[rule["team"]].get("league") not in LEAGUES:
        return "team league unknown"
    c = rule.get("condition") or {}
    if c.get("kind") not in CONDITIONS:
        return f"condition kind must be one of {CONDITIONS}"
    if c["kind"] == "stat_at_least" and (c.get("stat") not in STATS or not isinstance(c.get("n"), int)):
        return "stat_at_least needs stat and an integer n"
    if rule["channel"] not in CHANNELS:
        return f"channel must be one of {CHANNELS}"
    if rule["channel"] == "code" and not rule.get("code"):
        return "channel code needs the code"
    s = rule["season"]
    try:
        if date.fromisoformat(s["start"]) > date.fromisoformat(s["end"]):
            return "season start after end"
    except (KeyError, TypeError, ValueError):
        return "season needs start and end (YYYY-MM-DD)"
    if not _market(rule, seed):
        return "no market (circles or polygons)"
    return None


def rules(seed: dict | None = None) -> list[dict]:
    """Every rule of the seed with `problem` (None: usable), its team record and resolved market."""
    seed = seed if seed is not None else load_seed()
    out = []
    for r in seed.get("rules") or []:
        if not isinstance(r, dict):
            continue
        p = rule_problem(r, seed) or source_problem(r)
        team = (seed.get("teams") or {}).get(r.get("team")) or {}
        out.append({**r, "league": team.get("league"), "team_info": team, "market_resolved": _market(r, seed),
                    "problem": p})
    return out


def sync_rules(con, rs: list[dict]) -> int:
    """The usable rules into event_rule (upsert); a rule no longer usable or no longer in the seed is set inactive."""
    ensure(con)
    now = _now_iso()
    live = set()
    for r in rs:
        if r["problem"]:
            continue
        live.add(r["rule_id"])
        red = {"starts_days_after": 1, "days": 1, "until": "23:59", **(r.get("redemption") or {})}
        src = r["source"]
        con.execute("INSERT OR REPLACE INTO event_rule VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (r["rule_id"], r["team"], r["league"], r["brand_key"], json.dumps(r["condition"]), r["reward"],
                     r.get("min_purchase"), json.dumps(red), r["channel"], r.get("code"),
                     json.dumps(r["market_resolved"]), r["season"]["start"], r["season"]["end"], src["url"],
                     src["kind"], src["verified_at"], 1, now))
    for (rid,) in con.execute("SELECT rule_id FROM event_rule WHERE active=1").fetchall():
        if rid not in live:
            con.execute("UPDATE event_rule SET active=0, updated_at=? WHERE rule_id=?", (now, rid))
    con.commit()
    return len(live)


# ----------------------------------------------------------------------------------------------------- market
def _haversine_km(a_lat, a_lon, b_lat, b_lon) -> float:
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


def _in_polygon(lat: float, lon: float, poly: list) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        (y1, x1), (y2, x2) = poly[i], poly[(i + 1) % n]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / ((y2 - y1) or 1e-12) + x1:
            inside = not inside
    return inside


def in_market(market, lat, lon) -> bool:
    """The point is inside one of the market's circles or polygons. A market that cannot be read holds nowhere."""
    if isinstance(market, str):
        try:
            market = json.loads(market)
        except ValueError:
            return False
    if not isinstance(market, dict) or lat is None or lon is None:
        return False
    lat, lon = float(lat), float(lon)
    for c in market.get("circles") or []:
        try:
            if _haversine_km(lat, lon, float(c["lat"]), float(c["lon"])) <= float(c["radius_km"]):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return any(len(p) >= 3 and _in_polygon(lat, lon, p) for p in market.get("polygons") or [])


# ----------------------------------------------------------------------------------------------------- scores
class ScoresAdapter:
    """Finals of one league on one local day. finals() returns [] for a league it does not cover (and says why in
    `skipped`). A final: {"game_id", "league", "day" (local YYYY-MM-DD), "start_local" (ISO), "home": {"name",
    "abbr", "score"}, "away": {...}, "stats": {"home": {stat: n}, "away": {...}}} where score is the team's runs,
    points or goals. Stats beyond the score are filled only when the adapter can read them (stat(game, side, stat))."""
    name = "abstract"

    def __init__(self):
        self.skipped: dict[str, str] = {}

    def available(self) -> str | None:
        """None when the adapter can run; else why not (logged by the caller)."""
        return None

    def leagues(self) -> set[str]:
        return set()

    def finals(self, league: str, day: str, tz: str) -> list[dict]:
        raise NotImplementedError

    def stat(self, game: dict, side: str, stat: str) -> int | None:
        return (game.get("stats") or {}).get(side, {}).get(stat)


def keychain_key() -> str | None:
    """The provider key from the login Keychain (never printed or logged); None when there is none."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-a", KEYCHAIN[0], "-s", KEYCHAIN[1], "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


class BallDontLie(ScoresAdapter):
    """balldontlie.io (https://www.balldontlie.io/terms, read 2026-12-16). Free tier: MLB and NFL games, 5 requests a
    minute; NBA, NHL and MLS games are paid and stay off unless ATLAS_BDL_LEAGUES names them (e.g. "mlb,nfl,mls"). MLB
    strikeouts need the paid stats endpoint: without it a strikeout rule reads "stat unavailable" and does not fire.
    One request per league and day (two dates, as a night game's UTC date is the next day)."""
    name = "balldontlie"
    BASE = "https://api.balldontlie.io"
    PATHS = {"mlb": "/mlb/v1/games", "nfl": "/nfl/v1/games", "nba": "/v1/games", "nhl": "/nhl/v1/games",
             "mls": "/mls/v1/matches"}
    GAP_S = 13.0                       # 5 requests a minute on the free tier
    UA = "dealsapi-scores/1 (+https://dealsapi.dev/bot)"

    def __init__(self, key: str | None = None, http=None, leagues: set[str] | None = None, gap_s: float | None = None):
        super().__init__()
        self._key = key
        self._key_read = key is not None
        self.http = http or self._http
        env = os.environ.get("ATLAS_BDL_LEAGUES")
        self._leagues = leagues or ({x.strip().lower() for x in env.split(",") if x.strip()} if env else set(FREE_LEAGUES))
        self.gap_s = self.GAP_S if gap_s is None else gap_s
        self._last = 0.0
        self.requests = 0

    @property
    def key(self) -> str | None:
        if not self._key_read:
            self._key, self._key_read = keychain_key(), True
        return self._key

    def available(self) -> str | None:
        if not self.key:
            return (f"no {KEYCHAIN[1]} in the macOS Keychain (account {KEYCHAIN[0]}); skipped. Add it with: security "
                    f"add-generic-password -a {KEYCHAIN[0]} -s {KEYCHAIN[1]} -w")
        return None

    def leagues(self) -> set[str]:
        return {x for x in self._leagues if x in self.PATHS}

    def _http(self, url: str, headers: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(url, headers={**headers, "User-Agent": self.UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""
        except (urllib.error.URLError, OSError):
            return 0, b""

    def _get(self, path: str, params: list[tuple[str, str]]) -> dict | None:
        wait = self.gap_s - (time.monotonic() - self._last)
        if self._last and wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        self.requests += 1
        st, body = self.http(f"{self.BASE}{path}?{urllib.parse.urlencode(params)}", {"Authorization": self.key or ""})
        if st != 200:
            self.skipped[path] = f"HTTP {st}" + (" (not on this plan)" if st in (401, 403) else "")
            return None
        try:
            return json.loads(body or b"{}")
        except ValueError:
            self.skipped[path] = "not JSON"
            return None

    def finals(self, league: str, day: str, tz: str) -> list[dict]:
        if league not in self.leagues():
            self.skipped[league] = "league not enabled (ATLAS_BDL_LEAGUES)" if league in self.PATHS else "no adapter"
            return []
        d0 = date.fromisoformat(day)
        params = [("dates[]", day), ("dates[]", (d0 + timedelta(days=1)).isoformat()), ("per_page", "100")]
        games, cursor = [], None
        for _ in range(5):
            got = self._get(self.PATHS[league], params + ([("cursor", str(cursor))] if cursor else []))
            if got is None:
                break
            games += got.get("data") or []
            cursor = (got.get("meta") or {}).get("next_cursor")
            if not cursor:
                break
        out = []
        for g in games:
            f = normalize(league, g, tz)
            if f and f["day"] == day:
                out.append(f)
        return out


def _local(iso: str | None, tz: str) -> datetime | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    return t.astimezone(ZoneInfo(tz))


def normalize(league: str, g: dict, tz: str) -> dict | None:
    """One provider game as a final (None: not final, or unreadable). Field names per the provider's docs
    (mlb/nfl/nhl.balldontlie.io, read 2026-12-16; NBA per the v1 docs)."""
    if str(g.get("status_state") or "").lower() != "final" and str(g.get("status") or "") not in ("Final", "STATUS_FINAL"):
        return None
    if league == "mlb":
        ht, at = g.get("home_team") or {}, g.get("away_team") or {}
        hd, ad = g.get("home_team_data") or {}, g.get("away_team_data") or {}
        home = {"name": ht.get("display_name") or g.get("home_team_name"), "abbr": ht.get("abbreviation"),
                "score": hd.get("runs")}
        away = {"name": at.get("display_name") or g.get("away_team_name"), "abbr": at.get("abbreviation"),
                "score": ad.get("runs")}
        stats = {"home": {"runs": hd.get("runs"), "hits": hd.get("hits")},
                 "away": {"runs": ad.get("runs"), "hits": ad.get("hits")}}
        start = g.get("date")
    elif league in ("nfl", "nba"):
        ht, at = g.get("home_team") or {}, g.get("visitor_team") or {}
        home = {"name": ht.get("full_name"), "abbr": ht.get("abbreviation"), "score": g.get("home_team_score")}
        away = {"name": at.get("full_name"), "abbr": at.get("abbreviation"), "score": g.get("visitor_team_score")}
        stats = {"home": {"points": home["score"]}, "away": {"points": away["score"]}}
        start = g.get("datetime") if league == "nba" else g.get("date")
    elif league == "nhl":
        ht, at = g.get("home_team") or {}, g.get("away_team") or {}
        home = {"name": ht.get("full_name"), "abbr": ht.get("tricode"), "score": g.get("home_score")}
        away = {"name": at.get("full_name"), "abbr": at.get("tricode"), "score": g.get("away_score")}
        stats = {"home": {"goals": home["score"]}, "away": {"goals": away["score"]}}
        start = g.get("start_time_utc")
    elif league == "mls":
        # (matches carry team ids only; the names are in `name`: "<away> at <home>")
        away_n, _, home_n = str(g.get("name") or "").partition(" at ")
        home = {"name": home_n.strip() or None, "abbr": None, "id": g.get("home_team_id"), "score": g.get("home_score")}
        away = {"name": away_n.strip() or None, "abbr": None, "id": g.get("away_team_id"), "score": g.get("away_score")}
        stats = {"home": {"goals": home["score"]}, "away": {"goals": away["score"]}}
        start = g.get("date")
    else:
        return None
    if not isinstance(home["score"], int) or not isinstance(away["score"], int):
        return None
    t = _local(start, tz)
    if t is None:
        if league == "nba" and g.get("date"):
            day = str(g["date"])[:10]      # (a date-only game: the league's own calendar date)
        else:
            return None
    else:
        day = t.date().isoformat()
    return {"game_id": f"{league}:{g.get('id')}", "league": league, "day": day,
            "start_local": t.isoformat() if t else None, "home": home, "away": away, "stats": stats}


# --------------------------------------------------------------------------------------------------- evaluate
def side_of(game: dict, team: dict) -> str | None:
    """'home' / 'away' when the team played in the game (matched by provider name, then abbreviation)."""
    names = {str(x).lower() for x in [team.get("provider_name"), team.get("name")] if x}
    pid = team.get("provider_id")
    for side in ("home", "away"):
        if pid is not None and game[side].get("id") == pid:
            return side
    for side in ("home", "away"):
        if str(game[side].get("name") or "").lower() in names:
            return side
    ab = str(team.get("abbr") or "").upper()
    for side in ("home", "away"):
        if ab and str(game[side].get("abbr") or "").upper() == ab:
            return side
    return None


def fired(rule: dict, game: dict, side: str, adapter: ScoresAdapter) -> tuple[bool, str | None]:
    """(fired, why-not). why-not is 'stat_unavailable' when the adapter cannot give the stat."""
    c = rule["condition"] if isinstance(rule["condition"], dict) else json.loads(rule["condition"])
    other = "away" if side == "home" else "home"
    won = game[side]["score"] > game[other]["score"]
    k = c["kind"]
    if k == "win":
        return won, None
    if k == "home_win":
        return won and side == "home", None
    if k == "away_win":
        return won and side == "away", None
    if k == "stat_at_least":
        if c.get("home_only") and side != "home":
            return False, None
        v = adapter.stat(game, side, c["stat"])
        if v is None:
            return False, "stat_unavailable"
        return v >= int(c["n"]), None
    return False, "bad_condition"


def _md(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def reason(rule: dict, team: dict, chain: str, game: dict, side: str, valid_from: date, valid_to: date,
           today: date | None = None) -> str:
    """"Padres won 5-3 last night; free medium fries in the McDonald's app today, $2 minimum"."""
    other = "away" if side == "home" else "home"
    short = team.get("short") or team.get("name")
    us, them = game[side]["score"], game[other]["score"]
    c = rule["condition"] if isinstance(rule["condition"], dict) else json.loads(rule["condition"])
    t = _local(game.get("start_local"), team["tz"]) if game.get("start_local") else None
    when = "yesterday" if t is not None and t.hour < 16 else "last night"
    if c["kind"] == "stat_at_least":
        n = (game.get("stats") or {}).get(side, {}).get(c["stat"])
        head = f"{short} {STAT_WORDS[c['stat']].format(n=n)} {when}"
    else:
        verb = "won" if us > them else "lost"
        where = " at home" if c["kind"] == "home_win" else " on the road" if c["kind"] == "away_win" else ""
        head = f"{short} {verb} {us}-{them}{where} {when}"
    reward = str(rule["reward"]).strip()
    ch = rule["channel"]
    how = f"in the {chain} app" if ch == "app" else f"at {chain} with code {rule.get('code')}" if ch == "code" \
        else f"in store at {chain}"
    today = today or valid_from
    span = ("today" if valid_from == today else f"on {_md(valid_from)}") if valid_from == valid_to else \
        f"through {_md(valid_to)}"
    red = rule.get("redemption") or {}
    if isinstance(red, str):
        red = json.loads(red)
    until = red.get("until")
    if until and until not in ("23:59", "24:00") and valid_from == valid_to:
        span += f" until {_clock(until)}"
    mp = rule.get("min_purchase")
    tail = f", ${mp:g} minimum" if isinstance(mp, (int, float)) and mp > 0 else ""
    return f"{head}; {reward} {how} {span}{tail}"


def _clock(hm: str) -> str:
    h, m = (int(x) for x in hm.split(":"))
    ap = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}{':%02d' % m if m else ''}{ap}"


def deal_id(rule_id: str, day: str) -> str:
    return "ev_" + hashlib.sha256(f"{rule_id}|{day}".encode()).hexdigest()[:16]


def chain_display(brand_key: str) -> str:
    from . import chain_offers, verify
    try:
        info = verify.brand_info(brand_key)
        if info.get("known") and info.get("name"):
            return info["name"]
        return (chain_offers.seed_chains().get(verify.alias_key(brand_key)) or {}).get("name") or brand_key.title()
    except Exception:  # noqa: BLE001
        return brand_key.title()


# ------------------------------------------------------------------------------------------------------- run
def expire(con, now: datetime) -> dict:
    """Active deals past their redemption window (in their own time zone) -> expired; deals of chains set to stop ->
    withdrawn."""
    from . import brand_policy, verify
    ensure(con)
    out = {"expired": 0, "withdrawn": 0}
    stop = brand_policy.stopped()
    ts = _now_iso()
    for did, bk, vt, until, tz in con.execute("SELECT deal_id, brand_key, valid_to, until, tz FROM event_deal "
                                               "WHERE status='active'").fetchall():
        if verify._squash(bk) in stop:
            con.execute("UPDATE event_deal SET status='withdrawn', updated_at=? WHERE deal_id=?", (ts, did))
            out["withdrawn"] += 1
            continue
        local = now.astimezone(ZoneInfo(tz))
        end = datetime.combine(date.fromisoformat(vt), datetime.strptime(until or "23:59", "%H:%M").time(),
                               ZoneInfo(tz)) + timedelta(minutes=1 if (until or "23:59") == "23:59" else 0)
        if local >= end:
            con.execute("UPDATE event_deal SET status='expired', updated_at=? WHERE deal_id=?", (ts, did))
            out["expired"] += 1
    con.commit()
    return out


def run(con=None, adapter: ScoresAdapter | None = None, now: datetime | None = None, seed: dict | None = None) -> dict:
    """The morning step: sync rules, expire old deals, read yesterday's finals for every in-season rule's team (in
    the team's own time zone) and write one dated deal per rule that fired. Idempotent."""
    from . import brand_policy, store
    if not ON:
        log("ATLAS_EVENT_TRIGGERS=0: skipped")
        return {"skipped": "ATLAS_EVENT_TRIGGERS=0"}
    con = con or store.connect()
    ensure(con)
    now = now or datetime.now(timezone.utc)
    seed = seed if seed is not None else load_seed()
    rs = rules(seed)
    res = {"rules": len(rs), "usable": sync_rules(con, rs), "unusable": {r["rule_id"]: r["problem"] for r in rs
                                                                        if r["problem"]},
           **expire(con, now), "written": 0, "already": 0, "not_fired": 0, "no_game": 0, "stat_unavailable": 0,
           "out_of_season": 0, "requests": 0, "skipped": {}}
    for rid, why in res["unusable"].items():
        log(f"rule {rid} not used: {why}")
    adapter = adapter or BallDontLie()
    todo = [r for r in rs if not r["problem"]]
    if not todo:
        return res
    why = adapter.available()
    if why:
        log(why)
        res["skipped"]["adapter"] = why
        return res
    cache: dict = {}
    for r in todo:
        team = r["team_info"]
        tz = team["tz"]
        today = now.astimezone(ZoneInfo(tz)).date()
        day = today - timedelta(days=1)
        if not (r["season"]["start"] <= day.isoformat() <= r["season"]["end"]):
            res["out_of_season"] += 1
            continue
        if brand_policy.policy(r["brand_key"]) == "stop":
            continue
        did = deal_id(r["rule_id"], day.isoformat())
        if con.execute("SELECT 1 FROM event_deal WHERE deal_id=?", (did,)).fetchone():
            res["already"] += 1
            continue
        key = (r["league"], day.isoformat(), tz)
        if key not in cache:
            cache[key] = adapter.finals(r["league"], day.isoformat(), tz)
        games = [(g, side_of(g, team)) for g in cache[key]]
        games = [(g, s) for g, s in games if s]
        if not games:
            res["no_game"] += 1
            continue
        hit = None
        for g, s in games:                      # (a doubleheader: the first game that fires)
            ok, why_not = fired(r, g, s, adapter)
            if why_not == "stat_unavailable":
                res["stat_unavailable"] += 1
                log(f"rule {r['rule_id']}: {r['condition'].get('stat')} not available from {adapter.name}")
            if ok:
                hit = (g, s)
                break
        if not hit:
            res["not_fired"] += 1
            continue
        g, s = hit
        red = {"starts_days_after": 1, "days": 1, "until": "23:59", **(r.get("redemption") or {})}
        vf = day + timedelta(days=int(red["starts_days_after"]))
        vt = vf + timedelta(days=max(1, int(red["days"])) - 1)
        chain = chain_display(r["brand_key"])
        why_text = reason({**r, "redemption": red}, team, chain, g, s, vf, vt, today)
        title = str(r["reward"]).strip()
        title = title[:1].upper() + title[1:] + f" ({team.get('short') or team['name']} " + \
            ("win" if r["condition"]["kind"] != "stat_at_least" else
             f"{r['condition']['n']}+ {r['condition']['stat']}") + ")"
        src = r["source"]
        con.execute("INSERT OR IGNORE INTO event_deal VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (did, r["rule_id"], r["brand_key"], r["team"], g["game_id"], day.isoformat(), title[:110],
                     why_text, r["channel"], r.get("code"), json.dumps(r["market_resolved"]), vf.isoformat(),
                     vt.isoformat(), red.get("until"), tz, src["url"], src["kind"], src["verified_at"], "active",
                     _now_iso(), None))
        res["written"] += 1
    con.commit()
    res["requests"] = getattr(adapter, "requests", 0)
    res["skipped"].update(getattr(adapter, "skipped", {}) or {})
    return res


# ----------------------------------------------------------------------------------------------------- serve
def _source_label(r: dict) -> str:
    from . import chain_offers
    kind, chain = r["source_kind"], chain_display(r["brand_key"])
    when = chain_offers._long_date(r["verified_at"]) or r["verified_at"]
    if kind == "chain_page":
        return f"rule per {chain}'s own page, checked {when}"
    if kind == "chain_email":
        return f"rule per {chain}'s marketing email of {when}"
    return f"rule shared with us by the team, {when}"


def served(con, brand_keys, today: str | None = None) -> list[dict]:
    """Active event deals of these chains as the ranker's brand-deal rows (chain_offers.as_deal's shape), each with
    its `market` (rank.attach_brand_deals attaches it only to a branch inside it). A chain set to stop gets none."""
    from . import brand_policy, chain_offers, verify
    keys = list(brand_keys or [])
    if not keys:
        return []
    stop = brand_policy.stopped()
    today = today or datetime.now(timezone.utc).date().isoformat()
    out = []
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        try:
            rows = con.execute(f"SELECT * FROM event_deal WHERE status='active' AND brand_key IN "
                               f"({','.join('?' * len(chunk))})", chunk).fetchall()
        except Exception:  # noqa: BLE001 - a store (or read-only snapshot) without the table: none
            return out
        for row in rows:
            r = dict(row)
            if verify._squash(r["brand_key"]) in stop:
                continue
            # (a day's margin either way: rank judges the window in the venue's own time zone)
            if r["valid_to"] < (date.fromisoformat(today[:10]) - timedelta(days=1)).isoformat():
                continue
            out.append(as_deal(r, chain_offers))
    return out


def as_deal(r: dict, chain_offers=None) -> dict:
    if chain_offers is None:
        from . import chain_offers
    ek = EVIDENCE_KIND.get(r["source_kind"], "other")
    o = {"offer_id": r["deal_id"], "brand_key": r["brand_key"], "title": r["title"], "terms": r["reason"],
         "price": None, "items": None,
         "windows": json.dumps([{"days": None, "start_time": None,
                                 "end_time": r["until"] if r.get("until") not in (None, "23:59") else None}]),
         "valid_from": r["valid_from"], "valid_to": r["valid_to"],
         "channel": "app" if r["channel"] == "app" else "in_store" if r["channel"] == "in_store" else None,
         "code": r.get("code"), "deal_type": "free_item", "offer_kind": "lto", "status": "active",
         "confidence": "high", "gates": json.dumps(["app"] if r["channel"] == "app" else
                                                   ["code"] if r["channel"] == "code" else []),
         "categories": json.dumps(["food"]), "dayparts": "[]", "audience": "[]", "tags": "{}",
         "sources": json.dumps([{"url": r["source_url"], "kind": ek, "quote": None, "source_date": r["verified_at"],
                                 "checked_at": r["verified_at"], "page_confirmed": 1}]),
         "checked_at": r["verified_at"], "first_seen": r["created_at"], "participating": 1}
    d = chain_offers.as_deal(o)
    label = {"app": "in the app", "in_store": "in store", "code": f"with code {r.get('code')}"}[r["channel"]]
    d.update(market=r["market"], event_rule=r["rule_id"],
             trust_label=f"Sponsor deal: {r['reason']}. {_source_label(r)[0].upper() + _source_label(r)[1:]}",
             trigger={"reason": r["reason"], "team": r["team"], "channel": r["channel"], "redeem": label,
                      "source_kind": r["source_kind"], "rule_verified": r["verified_at"]})
    return d


# ----------------------------------------------------------------------------------------------------- report
def status(con=None) -> dict:
    from . import store
    con = con or store.connect()
    ensure(con)
    return {"deals": dict(con.execute("SELECT status, COUNT(*) FROM event_deal GROUP BY status").fetchall()),
            "rules": dict(con.execute("SELECT source_kind, COUNT(*) FROM event_rule WHERE active=1 GROUP BY "
                                      "source_kind").fetchall())}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else ""
    if cmd == "morning":
        try:
            print(json.dumps(run(), default=str))
        except Exception as e:  # noqa: BLE001 - logged; the morning sequence goes on
            log(f"failed: {type(e).__name__}: {str(e)[:160]}")
            return 1
        return 0
    if cmd == "rules":
        seed = load_seed()
        print(json.dumps({"rules": [{"rule_id": r.get("rule_id"), "team": r.get("team"), "brand_key": r.get("brand_key"),
                                     "problem": r["problem"]} for r in rules(seed)],
                          "needs_consent": seed.get("needs_consent") or []}, indent=1))
        return 0
    if cmd == "status":
        print(json.dumps(status(), indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
