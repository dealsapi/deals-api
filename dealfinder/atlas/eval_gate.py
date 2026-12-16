"""The daily evaluation gate (2026-11-30; docs/eval/README.md, docs/eval/QUESTIONS_v2.md, docs/DECISIONS.md
"Evaluation gate v2").

The owner (2026-11-30): "test before implementing to ensure actual growth. Make sure our eval system is robust enough
to have concrete improve or not." This module turns the morning blind read into a repeatable measurement:

  jobs eval-packets    blind packets from a sqlite COPY of the store (read-only; the live file is refused): groups
                       S (served rows, NYC / San Diego / other), C (changed rows: rewritten, new, parser, newly held),
                       T (retired rows by reason), R (recall: venue pages read in the run, every real offer listed),
                       plus the fixed anchor set hidden among them. Full saved page text (no 9,000-character excerpt),
                       sibling pages, the venue's other rows; for a retirement the text it was decided on and the
                       venue's remaining active rows (the kept twin of a duplicate marked). Every packet goes to two
                       different reader slots. Strata, weights and slots are in key/ (never shown to readers).
  jobs eval-score      verdict files + key -> weighted estimates with 95% intervals per group, two-reader agreement
                       (raw, Cohen's kappa), the disagreements for a third (adjudicating) reader, anchor accuracy per
                       reader, the headline numbers, one line per day in SCOREBOARD.jsonl / SCOREBOARD.md (a folder
                       outside the repo) and improved / not improved / inconclusive against the previous day and a
                       named baseline day. --legacy-v1 re-scores the 2026-11-29 / 11-30 single-reader reads.
  jobs eval-anchors    the fixed anchor set, made once from a double-read day's agreed (or adjudicated) verdicts.
  jobs eval-spotcheck  an optional 20-row sheet for the owner's own check of the final verdicts.

No model call and no network anywhere here (the jobs run store-only, atlas/netguard.py). Deterministic for a seed."""
from __future__ import annotations

import collections
import hashlib
import json
import os
import random
import re
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import eval_stats as ST

QUESTIONS_VERSION = "v2"
QUESTIONS_DOC = "docs/eval/QUESTIONS_v2.md"
# (2026-12-01, docs/DECISIONS.md "Reader questions v2.1") a revision is a clarification of the same version: days of
# one version stay comparable, and a comparison across revisions prints a caveat. Days built before revisions were
# recorded are v2.0. Keep in step with the "Revision:" line of QUESTIONS_DOC (tests/atlas/test_eval_gate.py).
QUESTIONS_REVISION = "v2.1"
REVISION_NOTE = {"v2.1": "QUESTIONS_v2.md cases 12-20 and the (v2.1) sentences, from the 2026-12-01 disagreements"}


def questions_revision(x: dict) -> str | None:
    """The revision a day (its meta or its scoreboard line) was read under; v2 days from before revisions were
    recorded are v2.0."""
    if x.get("questions_revision"):
        return x["questions_revision"]
    return f"{x['questions']}.0" if x.get("questions") == "v2" else x.get("questions")


def revision_caveat(new: dict, old: dict) -> str | None:
    """Same version, different revisions: comparable, with a note of how many packets were decided under the earlier
    wording (the older day's packets)."""
    if new.get("questions") != old.get("questions"):
        return None
    rn, ro = questions_revision(new), questions_revision(old)
    if rn == ro:
        return None
    early, late = (old, new) if (ro or "") < (rn or "") else (new, old)
    re_, rl = questions_revision(early), questions_revision(late)
    return (f"{early.get('packets', '?')} packets on {early.get('day')} were decided under pre-clarification wording "
            f"({re_}); {late.get('day')} used {rl} ({REVISION_NOTE.get(rl, 'clarifications')}). Compared as the same "
            f"version: a difference may partly be the clarified wording")
DN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ROW_LABELS = ("correct", "everyday_deal", "terms_wrong", "not_a_deal", "wrong_venue", "stale", "unjudgeable")
LABELS = {
    "served_row": ROW_LABELS,
    "changed_row": ROW_LABELS,
    "held_row": ("right_to_hold", "wrong_to_hold", "unjudgeable"),
    "retired_row": ("right_retire", "wrong_retire", "unjudgeable"),
}
COVER = ("yes", "partly", "no")
# v1 (judging/morning-2026-11-29/QUESTIONS.md) spellings read by --legacy-v1
V1_LABEL = {"wrong_to_hold_real_offer_not_covered": "wrong_to_hold"}
GROUP_NAME = {"S": "served rows", "C": "changed rows", "H": "newly held rows", "T": "retirements", "R": "recall pages"}
DEFAULTS = dict(s_per_city=50, c_per_kind=25, c_held=25, t_quota="pageset_second_absence:70,parser:50,past_end:15,"
                "duplicate:15,other:10", r_per_city=20, readers=12, seed=None, sibling_max=8, sibling_days=7,
                allow_late_copy=False)
CITY_BOX = {"NYC": (40.49, 40.92, -74.27, -73.68), "SD": (32.53, 33.12, -117.30, -116.90)}
# smallest change worth calling a gain, per headline (metric units): used for "not improved" (docs/eval/README.md)
MIN_EFFECT = {"served_precision_strict": 0.02, "served_precision_everyday": 0.02, "recall_offers_covered": 0.02,
              "changed_precision": 0.03, "correct_served_offers": 0.02, "wrong_retirements_scaled": 0.02,
              "wrong_retirement_share": 0.02,
              "panel_first_row_correct": 0.02}
HEADLINES = (("served_precision_strict", True, "share"), ("served_precision_everyday", True, "share"),
             ("recall_offers_covered", True, "share"), ("correct_served_offers", True, "count"),
             ("wrong_retirements_scaled", False, "count"), ("wrong_retirement_share", False, "share"),
             ("changed_precision", True, "share"),
             ("panel_first_row_correct", True, "share"))
SITE_PAGE_MAX = 20_000       # site_pages.TEXT_MAX: a saved site page longer than this keeps its head and tail only
SITE_PAGE_SLACK_D = 7
ANCHOR_DRIFT_MIN = 0.85     # a reader below this on the anchors is flagged (its verdicts still count; see README)
BOOT_REPS = 2000


# ---------------------------------------------------------------- store access (read-only copies only)

def live_path() -> str:
    return os.path.realpath(str(Path(__file__).resolve().parent.parent.parent / "data" / "atlas.db"))


def refuse_live(path: str) -> None:
    """The live store is never opened here: a sqlite .backup copy in a scratch folder is required."""
    rp = os.path.realpath(path)
    if not os.path.exists(rp):
        raise SystemExit(f"no such database: {path}")
    if rp == live_path() or (os.path.basename(rp) == "atlas.db" and os.path.basename(os.path.dirname(rp)) == "data"):
        raise SystemExit(f"refused: {path} is the live store; make a copy first: "
                         f"sqlite3 data/atlas.db \".backup '<scratch>/post.db'\"")


def open_ro(path: str) -> sqlite3.Connection:
    refuse_live(path)
    rp = os.path.realpath(path)
    imm = "" if os.path.exists(rp + "-wal") else "&immutable=1"
    con = sqlite3.connect(f"file:{rp}?mode=ro{imm}", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _unz(b) -> str:
    if b is None:
        return ""
    if isinstance(b, str):
        return b
    try:
        return zlib.decompress(b).decode("utf-8", "ignore")
    except zlib.error:
        return bytes(b).decode("utf-8", "ignore")


def _alts(url: str) -> list[str]:
    from .still_on_page import _alts as alts
    return alts(url)


def city_of(lat, lon) -> str:
    if lat is None or lon is None:
        return "other"
    for c, (a, b, w, e) in CITY_BOX.items():
        if a <= lat <= b and w <= lon <= e:
            return c
    return "other"


class Store:
    """One read-only copy: row terms, page texts as of a time, venue pages. Indexes built once."""

    def __init__(self, con: sqlite3.Connection, asof: str, saved: str | None = None):
        self.con, self.asof = con, asof
        self._snap = self._dec = None
        self.saved = None
        if saved and os.path.exists(saved):
            self.saved = sqlite3.connect(f"file:{os.path.realpath(saved)}?mode=ro", uri=True)
        self._venue: dict = {}

    def _index(self):
        if self._snap is None:
            self._snap, self._dec = collections.defaultdict(list), collections.defaultdict(list)
            for h, u, at in self.con.execute("SELECT hash, url, at FROM page_snapshot"):
                if u:
                    self._snap[u].append((h, at))
            for h, u, at in self.con.execute("SELECT hash, url, at FROM decision_page"):
                self._dec[u].append((h, at))
            try:                        # (2026-12-06) chain pages (chain_page names the url; the snapshot has none)
                for h, u, at in self.con.execute("SELECT hash, url, read_at FROM chain_page"):
                    self._snap[u].append((h, at))
            except sqlite3.Error:
                pass
            # (2026-12-07, "Venue page store") every venue page text the refresh, rescreen and sweep kept (page_read
            # names the url; the snapshot has none). A text first read before `asof` and read again after it was the
            # page's text at `asof` as far as the store knows: dated by its first read then
            from . import page_store
            for u, h, at, first in page_store.versions(self.con):
                at, first = str(at or ""), str(first or "")
                self._snap[u].append((h, at if at <= self.asof + "~" else first))

    def venue(self, vid):
        if vid not in self._venue:
            r = self.con.execute("SELECT name, addr, website, lat, lon FROM venues WHERE venue_id=?", (vid,)).fetchone()
            self._venue[vid] = (dict(name=r["name"], address=r["addr"], website=r["website"]),
                                city_of(r["lat"], r["lon"])) if r else (dict(name=None, address=None, website=None), "other")
        return self._venue[vid]

    def page_text(self, url: str, since: str | None = None) -> dict | None:
        """The newest full text of the page read at or before `asof` (and at or after `since`): the stored body
        (page_raw), a stored visible text (page_snapshot, dated by its own time or the newest decision resting on it;
        a chain page's or a venue page's text dated by its read in chain_page / page_read),
        a saved identity page, or the morning's saved pages. Folded as a decision stores it (still_on_page.full_text);
        never cut below refresh.DECISION_CHARS."""
        from .still_on_page import full_text
        self._index()
        us = _alts(url)
        cands = []
        q = ",".join("?" * len(us))
        for u, raw, at in self.con.execute(f"SELECT url, raw, read_at FROM page_raw WHERE url IN ({q})", us):
            cands.append((str(at or ""), "stored body as fetched (page_raw)", lambda raw=raw: _unz(raw)))
        seen = {}
        for u in us:
            for h, at in self._snap.get(u, []):
                seen[h] = max(seen.get(h, ""), str(at or ""))
            for h, at in self._dec.get(u, []):
                if str(at or "") <= self.asof:
                    seen[h] = max(seen.get(h, ""), str(at or ""))
        for h, at in seen.items():
            def get(h=h):
                r = self.con.execute("SELECT text FROM page_snapshot WHERE hash=?", (h,)).fetchone()
                return _unz(r[0]) if r else ""
            cands.append((at, "stored visible text (page_snapshot)", get))
        for t, at in self.con.execute(f"SELECT text, read_at FROM site_page WHERE url IN ({q}) AND status='ok'", us):
            cands.append((str(at or ""), "saved site page (site_page)", lambda t=t: _unz(t)))
        if self.saved is not None:
            try:
                for t, at in self.saved.execute(f"SELECT text, at FROM page WHERE url IN ({q})", us):
                    cands.append((str(at or ""), "text saved by the run (--save-pages)", lambda t=t: t or ""))
            except sqlite3.Error:
                pass
        cands = [c for c in cands if c[0] and c[0] <= self.asof + "~" and (since is None or c[0] >= since)]
        cands.sort(key=lambda c: c[0], reverse=True)
        # a saved site page keeps at most site_pages.TEXT_MAX characters (head and tail): a whole text read within
        # SITE_PAGE_SLACK_D of it is preferred
        newest = cands[0][0] if cands else ""
        try:
            cut = (datetime.fromisoformat(newest.replace("Z", "+00:00")) - timedelta(days=SITE_PAGE_SLACK_D)).isoformat()
        except ValueError:
            cut = newest
        cands.sort(key=lambda c: (not c[1].startswith("saved site page") or c[0] < cut, c[0]), reverse=True)
        for at, src, get in cands:
            t = full_text(get())
            if t.strip():
                whole = not (src.startswith("saved site page") and len(t) >= SITE_PAGE_MAX - 10)
                return dict(url=url, read_at=at, source=src, chars=len(t), whole=whole, text=t)
        return None

    def venue_pages(self, vid: str) -> list[str]:
        us = set()
        for q in ("SELECT url FROM page_watch WHERE owner=? AND scope='venue'", "SELECT url FROM watch_subpage WHERE owner=?",
                  "SELECT url FROM site_page WHERE venue_id=?",
                  "SELECT r.url FROM deal_refresh r JOIN deals d USING(deal_id) WHERE d.venue_id=?",
                  "SELECT e.url FROM evidence e JOIN deals d USING(deal_id) WHERE d.venue_id=?"):
            try:
                us.update(u for (u,) in self.con.execute(q, (vid,)) if u)
            except sqlite3.Error:
                pass
        return sorted(us)

    def terms(self, did: str) -> dict | None:
        """The row as served, every field with one type: days a list of day names (every day = all seven, with
        days_note), items a list of {name, price, regular_price}, windows with list days."""
        d = self.con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone()
        if not d:
            return None
        try:
            days = json.loads(d["days"]) if d["days"] else None
        except ValueError:
            days = None
        if isinstance(days, list) and days:
            dl, note = [DN[i] for i in days if isinstance(i, int) and 0 <= i < 7], "listed"
        else:
            dl, note = list(DN), "every day (no days listed)"
        wins = []
        for r in self.con.execute("SELECT days, start_time, end_time, days_basis, hours_basis FROM time_window "
                                  "WHERE deal_id=? ORDER BY ord", (did,)):
            try:
                ds = json.loads(r["days"]) if r["days"] else None
            except ValueError:
                ds = None
            wd = list(DN) if r["days_basis"] == "daily" else \
                [DN[i] for i in ds if isinstance(i, int) and 0 <= i < 7] if isinstance(ds, list) else []
            wins.append(dict(days=wd, days_basis=r["days_basis"], start=r["start_time"], end=r["end_time"],
                             hours_basis=r["hours_basis"]))
        try:
            items = json.loads(d["items"] or "[]")
        except ValueError:
            items = []
        items = [dict(name=i.get("name"), price=i.get("price"), regular_price=i.get("regular_price"),
                      # (2026-12-06, atlas/price_terms.py) a stored range / floor is a stored field like the price
                      **({"price_max": i["price_max"]} if i.get("price_max") is not None else {}),
                      **({"price_from": True} if i.get("price_from") else {}))
                 if isinstance(i, dict) else dict(name=str(i), price=None, regular_price=None) for i in (items or [])]
        quotes = [dict(url=e["url"], quote=e["quote"]) for e in
                  self.con.execute("SELECT url, quote FROM evidence WHERE deal_id=? ORDER BY url", (did,))]
        everyday = self.con.execute("SELECT 1 FROM tags WHERE deal_id=? AND dim='basis' AND value='everyday_deal'",
                                    (did,)).fetchone() is not None
        t = dict(title=d["title"], summary=d["summary"], deal_type=d["deal_type"], days=dl, days_note=note,
                 start_time=d["start_time"], end_time=d["end_time"], per_day_windows=wins, price=d["price"],
                 regular_price=d["regular_price"], items=items, valid_from=d["valid_from"], valid_to=d["valid_to"],
                 channel=d["channel"], code=d["code"], marked="everyday deal" if everyday else "offer", quotes=quotes)
        # (2026-12-06, atlas/conditions.py) the row's stored conditions, a stored field like days or channel; the
        # key is absent while the store has none for the row, so a packet of a store without them reads as before
        from . import conditions as _conditions
        cs = _conditions.of(self.con, did)
        if cs:
            t = {**{k: v for k, v in t.items() if k not in ("marked", "quotes")}, "conditions": cs,
                 "marked": t["marked"], "quotes": t["quotes"]}
        rr = self.con.execute("SELECT url FROM deal_refresh WHERE deal_id=?", (did,)).fetchone()
        cited = [rr["url"]] if rr and rr["url"] else []
        cited += [q["url"] for q in quotes if q["url"] not in cited]
        return dict(terms=t, cited=cited, venue_id=d["venue_id"], status=d["status"])


def row_states(con, now: str) -> dict:
    """{deal_id: {status, venue_id, tier, hold}} of every venue row, served = active with a tier other than unserved
    (tiers.load with holds, as the read path serves; the same state dump the 11-29 / 11-30 reads used)."""
    from . import doubt, tiers
    rows = {r[0]: (r[1], r[2]) for r in con.execute("SELECT deal_id, status, venue_id FROM deals WHERE scope='venue'")}
    act = [d for d, (s, _) in rows.items() if s == "active"]
    t = tiers.load(con, act, now=now)
    dz = doubt.doubts(con, act, now)
    out = {}
    for d, (s, v) in rows.items():
        x = t.get(d) or {}
        out[d] = dict(status=s, venue_id=v, tier=x.get("tier") if s == "active" else None, hold=dz.get(d))
    return out


def served(x) -> bool:
    return bool(x) and x["status"] == "active" and x["tier"] not in (None, "unserved")


# ---------------------------------------------------------------- the run's changes (as diff2.py of 11-29 / 11-30)

def run_changes(con, pre: dict, post: dict, t0: str, t1: str) -> dict:
    """The run's retired, new, rewritten and newly held rows with the retirement path of each retired row."""
    chg = collections.defaultdict(list)
    for r in con.execute("SELECT * FROM deal_change WHERE at>=? AND at<=? ORDER BY at", (t0, t1)):
        chg[r["old_deal_id"]].append(dict(r))
    rr = {r["deal_id"]: dict(r) for r in con.execute(
        "SELECT deal_id, retired_at, url, rule, reason FROM refresh_retirement WHERE retired_at>=? AND retired_at<=?",
        (t0, t1))}
    from .store import meta_prefix
    meta = {k[4:]: v for k, v in meta_prefix(con, "rej:")}
    act_before = {d for d, x in pre.items() if x["status"] == "active"}
    act_after = {d for d, x in post.items() if x["status"] == "active"}
    ret = sorted(d for d in act_before if (post.get(d) or {}).get("status") != "active")

    def path(d):
        if d in rr:
            return "pageset_second_absence" if rr[d]["rule"] == "pageset" else "other"
        m = meta.get(d) or ""
        if m.startswith("pageset_duplicate"):
            return "duplicate"
        cs = [c for c in chg.get(d, []) if c["status"] in ("expired", "replaced")]
        src, reason = ((cs[-1]["source"] or ""), (cs[-1]["reason"] or "")) if cs else ("", "")
        if src.startswith("rolling"):
            return "parser"
        if "duplicate" in reason or "second row for the same slot" in reason:
            return "duplicate"
        if "past" in reason or "end date" in reason or m.startswith("past"):
            return "past_end"
        return "other"

    def twin(d):
        m = meta.get(d) or ""
        if m.startswith("pageset_duplicate:"):
            return m.split(":", 1)[1] or None
        for c in reversed(chg.get(d, [])):
            if c["status"] == "replaced" and c.get("new_deal_id") and c["new_deal_id"] != d:
                return c["new_deal_id"]
        return None
    new = sorted(d for d in act_after if d not in pre)
    rw = sorted(d for d, cs in chg.items() if any(c["status"] == "rewritten" for c in cs) and d in act_after)
    parser = set()
    for d, cs in chg.items():
        for c in cs:
            if (c["source"] or "").startswith("rolling") and c["status"] in ("created", "rewritten", "replaced"):
                for x in (c["old_deal_id"], c.get("new_deal_id")):
                    if x and (post.get(x) or {}).get("status") == "active":
                        parser.add(x)
    held = sorted(d for d in act_after if post[d]["hold"] and not (pre.get(d) or {}).get("hold"))
    return dict(retired=ret, path={d: path(d) for d in ret}, twin={d: twin(d) for d in ret}, new=new, rewritten=rw,
                parser=parser, newly_held=held, served_before={d for d, x in pre.items() if served(x)},
                retirement={d: rr.get(d) for d in ret})


# ---------------------------------------------------------------- reader slots

def assign_slots(pids: list[str], n_readers: int, seed: int) -> dict:
    """{pid: [first reader, second reader]}: every packet to two different slots R1..Rn, pairs and loads balanced
    (each slot reads about 2P/n packets, each pair of slots shares about 2P/(n(n-1)) packets)."""
    if n_readers < 2:
        raise ValueError("two-reader reading needs at least 2 reader slots")
    rnd = random.Random(seed * 7919 + 17)
    order = list(pids)
    rnd.shuffle(order)
    pairs = [(a, b) for a in range(n_readers) for b in range(n_readers) if a < b]
    rnd.shuffle(pairs)
    out = {}
    for i, pid in enumerate(order):
        a, b = pairs[i % len(pairs)]
        if (i // len(pairs)) % 2:
            a, b = b, a
        out[pid] = [f"R{a + 1}", f"R{b + 1}"]
    return out


# ---------------------------------------------------------------- packets

def _quota(spec: str) -> dict:
    out = collections.OrderedDict()
    for part in str(spec).split(","):
        if part.strip():
            k, _, n = part.partition(":")
            out[k.strip()] = int(n)
    return out


def _sample(rnd, pool: list, n: int) -> list:
    pool = sorted(pool)
    return rnd.sample(pool, min(n, len(pool)))


def build(post_db: str, out: str, t0: str, t1: str, pre_db: str | None = None, seed: int | None = None,
          anchors: str | None = None, saved_pages: str | None = None, day: str | None = None, **kw) -> dict:
    """Write the day's packets, index and key to `out` (must not exist or be empty). Returns the key meta."""
    o = {**DEFAULTS, **{k: v for k, v in kw.items() if v is not None}}
    day = day or t1[:10]
    seed = int(seed if seed is not None else int(day.replace("-", "")))
    refuse_live(post_db)
    if pre_db:
        refuse_live(pre_db)
    outp = Path(out)
    if outp.exists() and any(outp.iterdir()):
        raise SystemExit(f"refused: {out} is not empty (a day's packets are written once; pick a new folder)")
    con = open_ro(post_db)
    # (review of #94) the row states are the copy's, not "as of t1": a copy taken after other jobs wrote (a copy of
    # 11-30 taken at 18:54 held 349 rows created after the run ended at 17:09, and C:new grew from 133 to 482) would
    # mix their changes into C, H, T and the served total. Refused unless allowed, and counted either way.
    late = _late_changes(con, t1)
    if pre_db:
        early = _late_changes(open_ro(pre_db), t0)
        if any(early.values()):
            late["pre_copy_changes_after_t0"] = sum(early.values())
    if any(late.values()) and not o.get("allow_late_copy"):
        raise SystemExit(f"refused: the copies hold changes outside the run ({late}): the post copy must be taken when "
                         f"the run ends (t1) and the pre copy before it starts (t0); --allow-late-copy builds anyway "
                         f"and records the counts")
    (outp / "packets").mkdir(parents=True, exist_ok=True)
    (outp / "key").mkdir(exist_ok=True)
    rnd = random.Random(seed)
    st = Store(con, t1, saved_pages)
    post = row_states(con, t1)
    pre, pst = None, None
    if pre_db:
        pcon = open_ro(pre_db)
        pst = Store(pcon, t0)
        pre = row_states(pcon, t0)
    ch = run_changes(con, pre, post, t0, t1) if pre is not None else None
    served_ids = sorted(d for d, x in post.items() if served(x))
    by_venue_served = collections.defaultdict(list)
    by_venue_active = collections.defaultdict(list)
    for d, x in post.items():
        if x["status"] == "active":
            by_venue_active[x["venue_id"]].append(d)
            if served(x):
                by_venue_served[x["venue_id"]].append(d)
    since_sib = (datetime.fromisoformat(t1.replace("Z", "+00:00")) - timedelta(days=o["sibling_days"])).isoformat()
    limits = collections.Counter()
    items = []          # (group, question, deal_id or url, stratum, extra key)
    pops = collections.OrderedDict()

    def take(group, question, stratum, pool, n, extra=None):
        pops[stratum] = len(pool)
        s = _sample(rnd, pool, n)
        for x in s:
            items.append(dict(group=group, question=question, ref=x, stratum=stratum, stratum_pop=len(pool),
                              stratum_n=len(s), **((extra or {}).get(x, {}))))

    # S: served rows after the run, by city
    sc = collections.defaultdict(list)
    for d in served_ids:
        sc[st.venue(post[d]["venue_id"])[1]].append(d)
    for c in ("NYC", "SD", "other"):
        take("S", "served_row", "S:" + c, sc[c], o["s_per_city"])
    # C: changed rows (needs the pre-run copy)
    if ch is not None:
        changed = set(ch["new"]) | set(ch["rewritten"])
        cats = collections.OrderedDict(
            rewritten=sorted(d for d in ch["rewritten"] if d not in ch["new"] and d not in ch["parser"]),
            new=sorted(d for d in ch["new"] if d not in ch["parser"]),
            parser=sorted(d for d in ch["parser"] if d in changed))
        quota = {k: min(o["c_per_kind"], len(v)) for k, v in cats.items()}
        spare = o["c_per_kind"] * len(cats) - sum(quota.values())
        while spare > 0:
            grow = [k for k in cats if len(cats[k]) > quota[k]]
            if not grow:
                break
            for k in grow:
                if spare > 0:
                    quota[k] += 1
                    spare -= 1
        for k, v in cats.items():
            take("C", "changed_row", "C:" + k, v, quota[k])
        take("H", "held_row", "H:newly_held", ch["newly_held"], o["c_held"])
        # T: retirements by path
        for k, n in _quota(o["t_quota"]).items():
            pool = [d for d in ch["retired"] if ch["path"][d] == k]
            take("T", "retired_row", "T:" + k, pool, n,
                 {d: dict(path=k, served_before=d in ch["served_before"], twin=ch["twin"].get(d)) for d in pool})
    else:
        limits["no_pre_db: groups C, H and T not built"] += 1
    # R: venue pages read in the run, by city
    rpool = collections.defaultdict(list)
    for u, owner, outc in con.execute("SELECT url, owner, outcome FROM page_watch WHERE scope='venue' AND checked_at>=? "
                                      "AND checked_at<=?", (t0, t1)):
        if outc in ("failed", "refused", "skipped") or not owner:
            continue
        rpool[st.venue(owner)[1]].append(f"{owner}\t{u}")
    r_text = collections.OrderedDict()
    for c in ("NYC", "SD", "other"):
        # drawn in a seeded order until r_per_city pages with stored text are found (a page with no text cannot be
        # read). (review of #94) The replacement draws make this a simple random sample of the pages WITH text, so the
        # stratum's population is the census count of pages with text (every page of the pool is checked: about 5 s
        # for 14,500 pages on the 11-30 copy), not every page read; the pages without text are counted and reported
        # by the scorer (recall says nothing about them).
        pool = sorted(rpool[c])
        rnd.shuffle(pool)
        has = {x: bool(st.page_text(x.split("\t", 1)[1])) for x in pool}
        got, replaced = [], 0
        for x in pool:
            if len(got) >= o["r_per_city"]:
                break
            if has[x]:
                got.append(x)
            else:
                replaced += 1
                limits[f"R:{c}_drawn_without_text"] += 1
        with_text = sum(has.values())
        r_text[c] = dict(pages_read=len(pool), with_text=with_text, without_text=len(pool) - with_text,
                         drawn=len(got) + replaced, replaced=replaced)
        pops["R:" + c] = with_text
        for x in got:
            items.append(dict(group="R", question="page_offers", ref=x, stratum="R:" + c, stratum_pop=with_text,
                              stratum_n=len(got)))

    def other_rows(vid, exclude, ids, prefix):
        out, ref = [], {}
        for i, od in enumerate(sorted(x for x in ids if x not in exclude), 1):
            t = st.terms(od)
            if t:
                out.append(dict(id=f"{prefix}{i}", **t["terms"]))
                ref[f"{prefix}{i}"] = od
        return out, ref

    def pages_for(cited, vid, have=()):
        ps = []
        for i, u in enumerate(cited[:3]):
            p = st.page_text(u)
            if p:
                ps.append(dict(role="cited page" if i == 0 else "other page the row quotes", **p))
        got = {_canon(p["url"]) for p in ps} | {_canon(u) for u in have}
        sib = []
        for u in st.venue_pages(vid) if vid else []:
            if _canon(u) in got:
                continue
            p = st.page_text(u, since=since_sib)
            if p:
                got.add(_canon(u))
                sib.append(dict(role=f"other stored page of this venue read within {o['sibling_days']} days", **p))
        sib.sort(key=lambda p: p["read_at"], reverse=True)
        if len(sib) > o["sibling_max"]:
            limits["sibling_pages_cut"] += 1
        return ps, sib[:o["sibling_max"]]

    packets, keys = [], []
    for it in items:
        q, ref = it["question"], it["ref"]
        k = dict(group=it["group"], question=q, stratum=it["stratum"], stratum_pop=it["stratum_pop"],
                 stratum_n=it["stratum_n"], weight=round(it["stratum_pop"] / it["stratum_n"], 6) if it["stratum_n"] else 0)
        if q == "page_offers":
            vid, url = ref.split("\t", 1)
            v, city = st.venue(vid)
            p = st.page_text(url)
            if not p:
                limits["R_no_text"] += 1
            rows, rref = other_rows(vid, set(), by_venue_served.get(vid, []), "V")
            pk = dict(question=q, venue=v, page=p and dict(role="the page to read", **p), rows_served_for_this_venue=rows)
            k.update(url=url, venue_id=vid, city=city, row_ids=rref, n_rows=len(rows))
        elif q in ("served_row", "changed_row", "held_row"):
            t = st.terms(ref)
            before = None
            if q != "served_row" and pst is not None:
                b = pst.terms(ref)
                if b is None:
                    r = con.execute("SELECT old_deal_id FROM deal_change WHERE new_deal_id=? AND old_deal_id!=new_deal_id "
                                    "AND at>=? AND at<=? LIMIT 1", (ref, t0, t1)).fetchone()
                    b = pst.terms(r[0]) if r else None
                before = b and b["terms"]
            base = t or (pst.terms(ref) if pst else None)
            vid = base["venue_id"]
            v, city = st.venue(vid)
            ps, sib = pages_for(base["cited"], vid)
            if not ps:
                limits[f"{it['group']}_no_page"] += 1
            others, oref = other_rows(vid, {ref}, by_venue_served.get(vid, []), "O")
            pk = dict(question=q, venue=v, row=t and t["terms"], other_offers_served_for_this_venue=others,
                      pages=ps, sibling_pages=sib)
            if q != "served_row":
                pk["before"] = before
            k.update(deal_id=ref, venue_id=vid, city=city, tier=post.get(ref, {}).get("tier"),
                     hold=post.get(ref, {}).get("hold"), other_ids=oref)
        else:   # retired_row
            b = pst.terms(ref)
            vid = b["venue_id"]
            v, city = st.venue(vid)
            ps, src = [], None
            r = con.execute("SELECT url, retired_at, excerpt, text_kind FROM refresh_retirement WHERE deal_id=? AND "
                            "retired_at>=? AND retired_at<=? ORDER BY retired_at DESC", (ref, t0, t1)).fetchone()
            dps = con.execute("SELECT d.url, d.at, d.role, s.text FROM decision_page d JOIN page_snapshot s ON "
                              "s.hash=d.hash WHERE d.deal_id=? AND d.at>=? AND d.at<=? ORDER BY d.role, d.url",
                              (ref, t0, t1)).fetchall()
            cited_dp = [x for x in dps if (x["role"] or "cited") == "cited"]
            if cited_dp:
                x = cited_dp[0]
                t = _unz(x["text"])
                ps.append(dict(role="cited page", url=x["url"], read_at=x["at"],
                               source="text kept with the decision (decision_page)", chars=len(t), text=t))
                src = "decision_page"
            elif r and r["excerpt"]:
                t = _unz(r["excerpt"])
                ps.append(dict(role="cited page", url=r["url"], read_at=r["retired_at"],
                               source="text kept with the decision (refresh_retirement)", chars=len(t), text=t))
                src = "refresh_retirement"
            sib = [dict(role=f"other stored page of this venue read within {o['sibling_days']} days", url=x["url"],
                        read_at=x["at"],
                        source="text kept with the decision (decision_page)", chars=len(_unz(x["text"])),
                        text=_unz(x["text"])) for x in dps if x["role"] == "sibling"]
            if not ps:
                p = st.page_text(b["cited"][0]) if b["cited"] else None
                if p:
                    ps.append(dict(role="cited page", **p))
                    src = "latest_stored"
                else:
                    limits["T_no_page"] += 1
            more_ps, more_sib = pages_for([], vid, have=[p["url"] for p in ps + sib] + b["cited"][:1])
            sib = (sib + more_sib)[:max(o["sibling_max"], len(sib))]
            if not sib:
                limits["T_no_sibling"] += 1
            remaining, rref = other_rows(vid, {ref}, by_venue_active.get(vid, []), "A")
            tw = it.get("twin")
            for row in remaining:
                if tw and rref.get(row["id"]) == tw:
                    row["kept_in_place_of_the_retired_row"] = True
            # (v2.1, case 12) the run date: an offer whose stated end date is before it has ended
            pk = dict(question=q, venue=v, row=b["terms"], pages=ps, sibling_pages=sib,
                      remaining_active_rows_of_this_venue=remaining, run_date=day)
            k.update(deal_id=ref, venue_id=vid, city=city, path=it.get("path"), served_before=it.get("served_before"),
                     twin=tw, twin_shown=bool(tw and tw in rref.values()), page_source=src, remaining_ids=rref)
        pk["pages_read_on"] = sorted({p["read_at"][:10] for p in _all_pages(pk) if p.get("read_at")})
        packets.append(pk)
        keys.append(k)
    # anchors: the fixed set, hidden among the day's packets under fresh ids
    anchor_meta = None
    if anchors:
        an = [json.loads(line) for line in open(anchors) if line.strip()]
        anchor_meta = dict(file=os.path.realpath(anchors), sha256=_sha(Path(anchors).read_bytes()), n=len(an))
        for a in an:
            apk = dict(a["packet"])
            if apk.get("question") == "retired_row":
                # (review of #101) every retirement packet shows this run's date: an anchor without it, or with its
                # source day's date, would be told apart from the day's own retirements
                apk["run_date"] = day
            packets.append(apk)
            keys.append(dict(group="A", question=a["packet"]["question"], stratum="A:" + a["packet"]["question"],
                             stratum_pop=0, stratum_n=0, weight=0, anchor_id=a["anchor_id"], truth=a["truth"]))
    # opaque ids in shuffled order: a packet's id says nothing of its group
    order = list(range(len(packets)))
    rnd.shuffle(order)
    width = max(3, len(str(len(order))))
    pk_by_pid, key_rows = {}, []
    for n, i in enumerate(order, 1):
        pid = f"P{n:0{width}d}"
        pk_by_pid[pid] = {"pid": pid, **packets[i]}
        key_rows.append({"pid": pid, **keys[i]})
    slots_of = assign_slots(list(pk_by_pid), int(o["readers"]), seed)
    for k in key_rows:
        k["readers"] = slots_of[k["pid"]]
    for pid, pk in pk_by_pid.items():
        (outp / "packets" / f"{pid}.md").write_text(render(pk))
    with open(outp / "key" / "key.jsonl", "w") as f:
        for k in key_rows:
            f.write(json.dumps(k, default=str) + "\n")
    with open(outp / "key" / "packet_data.jsonl", "w") as f:
        for pid, pk in pk_by_pid.items():
            f.write(json.dumps(pk, default=str) + "\n")
    slots = collections.defaultdict(list)
    for pid, rs in slots_of.items():
        for r in rs:
            slots[r].append(pid)
    strata = collections.OrderedDict()
    for k in key_rows:
        if k["group"] != "A":
            strata.setdefault(k["stratum"], dict(pop=k["stratum_pop"], n=k["stratum_n"], weight=k["weight"]))
    meta = dict(day=day, seed=seed, t0=t0, t1=t1, questions=QUESTIONS_VERSION, questions_revision=QUESTIONS_REVISION,
                questions_doc=QUESTIONS_DOC, questions_sha256=_questions_sha(), code_sha256=code_sha(), built_at=_now(),
                post_db=dict(path=os.path.realpath(post_db), bytes=os.path.getsize(post_db)),
                pre_db=pre_db and dict(path=os.path.realpath(pre_db), bytes=os.path.getsize(pre_db)),
                served_total=len(served_ids), active_total=sum(1 for x in post.values() if x["status"] == "active"),
                retired_total=len(ch["retired"]) if ch else None, strata=strata, populations=dict(pops),
                r_text=dict(r_text), changes_after_t1=late,
                counts=dict(collections.Counter(k["group"] for k in key_rows)), limits=dict(limits),
                readers=int(o["readers"]), anchors=anchor_meta, options={k: o[k] for k in DEFAULTS if k != "seed"})
    json.dump(meta, open(outp / "key" / "meta.json", "w"), indent=1, default=str)
    index = dict(day=day, questions=QUESTIONS_DOC, packets="packets/<pid>.md",
                 slots={r: sorted(v) for r, v in sorted(slots.items(), key=lambda x: int(x[0][1:]))},
                 answer_files={r: f"verdicts_{r}.jsonl" for r in sorted(slots, key=lambda x: int(x[1:]))},
                 scratch_files={r: f"scratch_{r}.md" for r in sorted(slots, key=lambda x: int(x[1:]))},
                 adjudicator=dict(answer_file="verdicts_ADJ.jsonl", list="adjudicate.jsonl (written by eval-score)"))
    json.dump(index, open(outp / "index.json", "w"), indent=1)
    (outp / "README.md").write_text(_day_readme(meta, index))
    return meta


def _late_changes(con, t: str) -> dict:
    """Writes in a copy after time t: row changes, rows first seen, retirements (review of #94)."""
    out = {}
    for name, q in (("deal_change", "SELECT COUNT(*) FROM deal_change WHERE at>?"),
                    ("deals_first_seen", "SELECT COUNT(*) FROM deals WHERE first_seen>?"),
                    ("refresh_retirement", "SELECT COUNT(*) FROM refresh_retirement WHERE retired_at>?")):
        try:
            out[name] = con.execute(q, (t,)).fetchone()[0]
        except sqlite3.Error:
            out[name] = 0
    return out


def _canon(u: str) -> str:
    from .siblings import canon_url
    return canon_url(u)


def _all_pages(pk: dict) -> list[dict]:
    out = list(pk.get("pages") or []) + list(pk.get("sibling_pages") or [])
    if pk.get("page"):
        out.append(pk["page"])
    return out


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _repo() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _questions_sha() -> str | None:
    p = _repo() / QUESTIONS_DOC
    return _sha(p.read_bytes()) if p.exists() else None


def code_sha() -> str:
    h = hashlib.sha256()
    for name in ("eval_gate.py", "eval_stats.py", "eval_ab.py"):
        p = Path(__file__).resolve().parent / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()


QUESTION_TITLE = {"served_row": "a served row: is it a real offer with the right terms?",
                  "changed_row": "a row this run created or rewrote: judge the AFTER terms",
                  "held_row": "a row this run now holds back (not served): should it be held?",
                  "retired_row": "a row this run retired: was retiring it right?",
                  "page_offers": "one page: list every real offer on it and which served row covers it"}


def _compact(x) -> str:
    """A row (or a list of rows) one field per line, each value on one line."""
    def one(d, pad):
        if not isinstance(d, dict):
            return pad + json.dumps(d, ensure_ascii=False, default=str)
        body = (",\n").join(f'{pad} "{k}": ' + json.dumps(v, ensure_ascii=False, default=str) for k, v in d.items())
        return pad + "{\n" + body + "\n" + pad + "}"
    if isinstance(x, list):
        return "[\n" + ",\n".join(one(d, " ") for d in x) + "\n]"
    return one(x, "")


def jblock(x) -> str:
    return "```json\n" + _compact(x) + "\n```"


def render(pk: dict) -> str:
    """A packet as the reader sees it (Markdown; JSON blocks for rows, the page text whole)."""
    j = jblock
    L = [f"# Packet {pk['pid']}", "", f"**Question type:** `{pk['question']}`: {QUESTION_TITLE[pk['question']]}",
         f"Answer with the `{pk['question']}` rules of docs/eval/QUESTIONS_v2.md.", "",
         "Judge \"today\" as the date the page text was read (given with each page): "
         + ", ".join(pk.get("pages_read_on") or ["(no page text)"]) + "."]
    if pk.get("run_date"):
        L += ["", f"**Run date:** {pk['run_date']}. An offer whose stated end date is before the run date has ended "
                  "(case 12), whenever the page was read."]
    L += ["", "## Venue", j(pk.get("venue"))]
    if pk["question"] == "page_offers":
        L += ["", "## Rows served for this venue (ids V1, V2, ...)",
              j(pk.get("rows_served_for_this_venue")) if pk.get("rows_served_for_this_venue") else "(none)"]
    else:
        if "before" in pk:
            L += ["", "## Row BEFORE this run", j(pk["before"]) if pk["before"] else "(none: a new row)"]
        L += ["", "## The row" + (" AFTER this run" if "before" in pk else " (terms before it was retired)"
                                 if pk["question"] == "retired_row" else " (as served)"), j(pk.get("row"))]
        if "other_offers_served_for_this_venue" in pk:
            L += ["", "## Other offers served for this venue (ids O1, O2, ...)",
                  j(pk["other_offers_served_for_this_venue"]) if pk["other_offers_served_for_this_venue"] else "(none)"]
        if "remaining_active_rows_of_this_venue" in pk:
            L += ["", "## The venue's remaining active rows after this run (ids A1, A2, ...; "
                  "`kept_in_place_of_the_retired_row` marks the row kept as its twin)",
                  j(pk["remaining_active_rows_of_this_venue"]) if pk["remaining_active_rows_of_this_venue"] else "(none)"]
    pages = ([pk["page"]] if pk.get("page") else []) + list(pk.get("pages") or []) + list(pk.get("sibling_pages") or [])
    L += ["", "## Page text"]
    if not pages:
        L += ["(no stored text for this page: answer `unjudgeable` unless the rows alone decide it)"]
    for i, p in enumerate(pages, 1):
        # (review of #94) the stored source is not shown: on a retirement it named the retirement path (decision
        # text kept only on the page-set path), which is a stratum; it stays in key/packet_data.jsonl
        L += ["", f"### Page {i}: {p.get('role')}", f"- url: {p.get('url')}", f"- read at: {p.get('read_at')}",
              f"- characters: {p.get('chars')} " + ("(whole text, not cut)" if p.get("whole", True) else
                                                    "(a saved site page: its head and last 8,000 characters only)"),
              "", "```text",
              (p.get("text") or "").replace("```", "'''"), "```"]
    return "\n".join(L) + "\n"


def _day_readme(meta: dict, index: dict) -> str:
    rows = "\n".join(f"| {r} | {len(v)} | `{index['answer_files'][r]}` | `{index['scratch_files'][r]}` |"
                     for r, v in index["slots"].items())
    return f"""# Blind read {meta['day']} (questions {questions_revision(meta)}, seed {meta['seed']})

Built by `jobs eval-packets` from a read-only sqlite copy. Packets carry no tool verdicts, tiers, reasons, strata or
row ids; those are in `key/` (readers must NOT open `key/`). Questions: `{meta['questions_doc']}` in the repo
(sha256 {str(meta['questions_sha256'])[:12]}). How to run the day: docs/eval/README.md.

Every packet is in two slots. Read only the packets listed for your slot in `index.json` (files `packets/<pid>.md`),
write one JSON line per packet to your own answer file, keep notes only in your own scratch file, never open another
slot's files.

| slot | packets | answer file | scratch file |
|---|---|---|---|
{rows}

After both readers of every packet are done: `jobs eval-score --day-dir <this folder> ...` writes
`adjudicate.jsonl`; the adjudicator answers those in `verdicts_ADJ.jsonl`; score again.
"""


# ---------------------------------------------------------------- verdicts

def load_key(day_dir: str) -> tuple[dict, list[dict]]:
    d = Path(day_dir)
    meta = json.load(open(d / "key" / "meta.json"))
    keys = [json.loads(line) for line in open(d / "key" / "key.jsonl") if line.strip()]
    return meta, keys


def read_verdicts(path: Path) -> tuple[dict, list[str]]:
    out, bad = {}, []
    if not path.exists():
        return out, bad
    for n, line in enumerate(open(path), 1):
        if not line.strip():
            continue
        try:
            j = json.loads(line)
        except ValueError:
            bad.append(f"{path.name}:{n}: not JSON")
            continue
        pid = j.get("pid") or j.get("packet")
        if not pid:
            bad.append(f"{path.name}:{n}: no pid")
            continue
        out[pid] = j
    return out, bad


def norm_label(question: str, j: dict) -> str | None:
    lab = V1_LABEL.get(j.get("label"), j.get("label"))
    return lab if lab in LABELS.get(question, ()) else None


def offers_counts(j: dict) -> dict | None:
    """{offers, covered, partly, limited, limited_covered} of a page_offers answer, None when malformed."""
    offs = j.get("offers")
    if not isinstance(offs, list):
        return None
    c = collections.Counter()
    for x in offs:
        if not isinstance(x, dict):
            return None
        cov = str(x.get("covered") or "no").lower()
        if cov not in COVER:
            return None
        kind = str(x.get("kind") or "limited").lower()
        c["offers"] += 1
        c["covered"] += cov == "yes"
        c["partly"] += cov == "partly"
        if kind != "everyday":
            c["limited"] += 1
            c["limited_covered"] += cov == "yes"
    return {k: c.get(k, 0) for k in ("offers", "covered", "partly", "limited", "limited_covered")}


def resolve(day_dir: str, keys: list[dict], single: bool = False) -> dict:
    """Final verdict per packet: both readers agree, else the adjudicator's, else unresolved. Page-offer counts: the
    mean of the two readers when their counts are within 1, else the adjudicator's. Returns {final, pairs, problems,
    disagreements, by_reader}."""
    d = Path(day_dir)
    files = {}
    for p in sorted(d.glob("verdicts_*.jsonl")):
        files[p.stem[len("verdicts_"):]] = read_verdicts(p)
    problems = [b for _, (_, bad) in files.items() for b in bad]
    adj = files.pop("ADJ", ({}, []))[0]
    final, pairs, dis, by_reader = {}, collections.defaultdict(list), [], collections.defaultdict(dict)
    for k in keys:
        pid, q = k["pid"], k["question"]
        rs = k.get("readers") or []
        got = []
        for r in rs:
            j = files.get(r, ({}, []))[0].get(pid)
            if j is None:
                continue
            if q == "page_offers":
                v = offers_counts(j)
            else:
                v = norm_label(q, j)
            if v is None:
                problems.append(f"{r}:{pid}: answer missing a valid {'offers list' if q == 'page_offers' else 'label'}")
                continue
            got.append((r, v, j))
            by_reader[r][pid] = v
        for r in files:
            if r not in rs and pid in files[r][0]:
                problems.append(f"{r}:{pid}: answered a packet not in its slot (ignored)")
        if len(got) < (1 if single else 2):
            final[pid] = dict(status="missing", have=len(got))
            continue
        if single:
            final[pid] = dict(status="single", value=got[0][1])
            continue
        (ra, va, ja), (rb, vb, jb) = got[0], got[1]
        if q == "page_offers":
            pairs[k["group"]].append((va, vb))
            close = abs(va["offers"] - vb["offers"]) <= 1 and abs(va["covered"] - vb["covered"]) <= 1
            if close:
                final[pid] = dict(status="agreed", value={x: (va[x] + vb[x]) / 2 for x in va})
                continue
        else:
            pairs[k["group"]].append((va, vb))
            if va == vb:
                final[pid] = dict(status="agreed", value=va)
                continue
        adj_entry = adj.get(pid)
        av = (offers_counts(adj_entry) if q == "page_offers" else norm_label(q, adj_entry)) if adj_entry else None
        dis.append(dict(pid=pid, question=q, readers={ra: _brief(ja, q), rb: _brief(jb, q)}))
        final[pid] = dict(status="adjudicated", value=av) if av is not None else dict(status="unresolved")
    return dict(final=final, pairs=pairs, problems=problems, disagreements=dis, by_reader=by_reader)


def _brief(j: dict, q: str) -> dict:
    if q == "page_offers":
        return dict(offers=j.get("offers"), reason=j.get("reason"))
    return dict(label=j.get("label"), reason=j.get("reason"))


# ---------------------------------------------------------------- estimates

def _ok(v, labels):
    return v in labels


def group_estimates(keys: list[dict], final: dict, seed: int = 1) -> dict:
    """Weighted estimates per group with 95% intervals (bootstrap within strata; Wilson per stratum)."""
    units = collections.defaultdict(lambda: collections.defaultdict(list))
    pop = {}
    for k in keys:
        if k["group"] == "A":
            continue
        f = final.get(k["pid"]) or {}
        if f.get("status") not in ("agreed", "adjudicated", "single"):
            continue
        units[k["group"]][k["stratum"]].append(f["value"])
        pop[k["stratum"]] = k["stratum_pop"]
    out = {}

    # (review of #94) every interval below is the Rao-Wu rescaling bootstrap (finite-population corrected) over the
    # stratum means of numeric units: (judged, good) for a proportion, the four offer counts for recall
    def _w_ratio(s):
        num = den = 0.0
        for h, (mj, mg) in s.items():
            if mj > 0:
                num += pop[h] * mg / mj
                den += pop[h]
        return num / den if den else None

    def prop(group, good, judge=lambda v: v != "unjudgeable"):
        u = units.get(group) or {}
        num = {h: [(1.0 if judge(v) else 0.0, 1.0 if judge(v) and good(v) else 0.0) for v in vs] for h, vs in u.items()}
        r = ST.strat_boot_means(num, pop, _w_ratio, reps=BOOT_REPS, seed=seed)
        strata = {}
        for h, vs in sorted(u.items()):
            js = [v for v in vs if judge(v)]
            k_ = sum(1 for v in js if good(v))
            p, lo, hi = ST.wilson(k_, len(js))
            strata[h] = dict(k=k_, n=len(js), read=len(vs), pop=pop[h], p=p, lo=lo, hi=hi)
        r["strata"] = strata
        r["k"] = sum(s["k"] for s in strata.values())
        r["n"] = sum(s["n"] for s in strata.values())
        return r
    if units.get("S"):
        out["S_strict"] = prop("S", lambda v: v == "correct")
        out["S_everyday"] = prop("S", lambda v: v in ("correct", "everyday_deal"))
        out["S_labels"] = dict(collections.Counter(v for vs in units["S"].values() for v in vs))
    if units.get("C"):
        out["C_strict"] = prop("C", lambda v: v == "correct")
        out["C_everyday"] = prop("C", lambda v: v in ("correct", "everyday_deal"))
        out["C_labels"] = dict(collections.Counter(v for vs in units["C"].values() for v in vs))
    if units.get("H"):
        out["H_right"] = prop("H", lambda v: v == "right_to_hold")
        out["H_labels"] = dict(collections.Counter(v for vs in units["H"].values() for v in vs))
    if units.get("T"):
        out["T_wrong_share"] = prop("T", lambda v: v == "wrong_retire")
        u = units["T"]

        def scaled(s):
            return sum(pop[h] * mg / mj for h, (mj, mg) in s.items() if mj > 0)
        num = {h: [(0.0 if v == "unjudgeable" else 1.0, 1.0 if v == "wrong_retire" else 0.0) for v in vs]
               for h, vs in u.items()}
        sc = ST.strat_boot_means(num, pop, scaled, reps=BOOT_REPS, seed=seed)
        sc["population"] = sum(pop[h] for h in u)
        out["T_wrong_scaled"] = sc
        out["T_labels"] = dict(collections.Counter(v for vs in u.values() for v in vs))
    if units.get("R"):
        u = units["R"]

        fields = ("offers", "covered", "limited", "limited_covered")
        num = {h: [tuple(float(v[f]) for f in fields) for v in vs] for h, vs in u.items()}

        def ratio(i_num, i_den):
            def stat(s):
                n_ = sum(pop[h] * m[i_num] for h, m in s.items())
                d_ = sum(pop[h] * m[i_den] for h, m in s.items())
                return n_ / d_ if d_ else None
            return stat
        # one unit is one page with all its offers: this is the cluster (page-level) bootstrap the offers need
        out["R_recall"] = ST.strat_boot_means(num, pop, ratio(1, 0), reps=BOOT_REPS, seed=seed)
        out["R_recall_limited"] = ST.strat_boot_means(num, pop, ratio(3, 2), reps=BOOT_REPS, seed=seed)
        out["R_pages"] = sum(len(v) for v in u.values())
        out["R_offers_read"] = sum(v["offers"] for vs in u.values() for v in vs)
        out["R_pages_without_offers"] = sum(1 for vs in u.values() for v in vs if not v["offers"])
    return out


def agreement(pairs: dict) -> dict:
    out = {}
    for g, ps in sorted(pairs.items()):
        if g == "R":
            same = sum(1 for a, b in ps if a["offers"] == b["offers"] and a["covered"] == b["covered"])
            close = sum(1 for a, b in ps if abs(a["offers"] - b["offers"]) <= 1 and abs(a["covered"] - b["covered"]) <= 1)
            out[g] = dict(n=len(ps), same_counts=same, within_one=close,
                          raw=same / len(ps) if ps else None, kappa=None)
        else:
            out[g] = ST.kappa(ps)
            if g in ("S", "C", "A"):
                acc = lambda v: "acceptable" if v in ("correct", "everyday_deal") else "not"  # noqa: E731
                out[g]["accept_vs_not"] = ST.kappa([(acc(a), acc(b)) for a, b in ps])
    return out


def anchor_accuracy(keys: list[dict], by_reader: dict) -> dict:
    truth = {k["pid"]: k.get("truth") for k in keys if k["group"] == "A"}
    if not truth:
        return {}
    per = {}
    for r, got in sorted(by_reader.items()):
        hit = n = 0
        for pid, t in truth.items():
            if pid in got and isinstance(t, str):
                n += 1
                hit += got[pid] == t
        if n:
            p, lo, hi = ST.wilson(hit, n)
            per[r] = dict(n=n, right=hit, p=p, lo=lo, hi=hi, drift_flag=p < ANCHOR_DRIFT_MIN)
    tot_n = sum(x["n"] for x in per.values())
    tot_h = sum(x["right"] for x in per.values())
    p, lo, hi = ST.wilson(tot_h, tot_n)
    return dict(per_reader=per, all=dict(n=tot_n, right=tot_h, p=p, lo=lo, hi=hi), anchors=len(truth),
                flagged=[r for r, x in per.items() if x["drift_flag"]])


def _est(d: dict | None, scale: float = 1.0, n=None) -> dict | None:
    if not d or d.get("est") is None:
        return None
    f = lambda x: None if x is None else x * scale  # noqa: E731
    return dict(est=f(d["est"]), lo=f(d["lo"]), hi=f(d["hi"]), se=f(d["se"]), n=n if n is not None else d.get("n"))


def panel_rate(report: str | None) -> dict | None:
    """The panel's strict first-row-correct rate from a reconcile.py report.json (summary.overall.correct, e.g.
    "75% (69-80) 178/238"), as a Wilson estimate."""
    if not report:
        return None
    j = json.load(open(report))
    s = ((j.get("summary") or {}).get("overall") or {}).get("correct") or ""
    m = re.search(r"(\d+)\s*/\s*(\d+)", str(s))
    if not m:
        return None
    k, n = int(m.group(1)), int(m.group(2))
    p, lo, hi = ST.wilson(k, n)
    return dict(est=p, lo=lo, hi=hi, se=(p * (1 - p) / n) ** 0.5, n=n, k=k, source=os.path.realpath(report))


def headline(meta: dict, est: dict, panel: dict | None) -> dict:
    h = {}
    h["served_precision_strict"] = _est(est.get("S_strict"))
    h["served_precision_everyday"] = _est(est.get("S_everyday")) if meta.get("questions") == "v2" else None
    h["recall_offers_covered"] = _est(est.get("R_recall"), n=est.get("R_offers_read"))
    h["changed_precision"] = _est(est.get("C_everyday") if meta.get("questions") == "v2" else est.get("C_strict"))
    tot = meta.get("served_total")
    base = h["served_precision_everyday"] or h["served_precision_strict"]
    h["correct_served_offers"] = _est(base, scale=tot) if base and tot else None
    if h["correct_served_offers"]:
        h["correct_served_offers"]["basis"] = (f"{tot} served rows x precision "
                                               + ("accepting everyday deals" if h["served_precision_everyday"]
                                                  else "strict (v1 has no everyday label)"))
    t = est.get("T_wrong_scaled")
    h["wrong_retirements_scaled"] = _est(t, n=(est.get("T_wrong_share") or {}).get("n")) if t else None
    if h["wrong_retirements_scaled"]:
        h["wrong_retirements_scaled"]["of_retirements"] = t.get("population")
    h["wrong_retirement_share"] = _est(est.get("T_wrong_share"))
    h["panel_first_row_correct"] = panel
    return h


# ---------------------------------------------------------------- scoreboard

def board_paths(board_dir: str) -> tuple[Path, Path]:
    d = Path(board_dir)
    if str(d.resolve()).startswith(str(_repo())):
        raise SystemExit(f"refused: the scoreboard lives outside the repo (the audit folder), not {board_dir}")
    d.mkdir(parents=True, exist_ok=True)
    return d / "SCOREBOARD.jsonl", d / "SCOREBOARD.md"


def board_load(board_dir: str) -> list[dict]:
    p, _ = board_paths(board_dir)
    return [json.loads(line) for line in open(p) if line.strip()] if p.exists() else []


def board_put(board_dir: str, line: dict) -> list[dict]:
    """Append the day's line (a re-score of the same day and label replaces it) and re-render SCOREBOARD.md."""
    p, md = board_paths(board_dir)
    lines = [x for x in board_load(board_dir) if (x["day"], x.get("label")) != (line["day"], line.get("label"))]
    lines.append(line)
    lines.sort(key=lambda x: (x["day"], x.get("label") or ""))
    tmp = p.with_suffix(".jsonl.tmp")
    with open(tmp, "w") as f:
        for x in lines:
            f.write(json.dumps(x, default=str) + "\n")
    os.replace(tmp, p)
    md.write_text(render_board(lines))
    return lines


def _fmt(h: dict | None, kind: str) -> str:
    if not h or h.get("est") is None:
        return "n/a"
    if kind == "share":
        return f"{100 * h['est']:.1f}% ({100 * h['lo']:.1f}-{100 * h['hi']:.1f})" if h.get("lo") is not None else \
            f"{100 * h['est']:.1f}%"
    return f"{h['est']:,.0f} ({h['lo']:,.0f}-{h['hi']:,.0f})" if h.get("lo") is not None else f"{h['est']:,.0f}"


def render_board(lines: list[dict]) -> str:
    cols = [("served_precision_strict", "share", "served precision, strict"),
            ("served_precision_everyday", "share", "served precision, everyday accepted"),
            ("recall_offers_covered", "share", "recall: offers covered, right terms"),
            ("correct_served_offers", "count", "correct served offers (growth)"),
            ("wrong_retirements_scaled", "count", "wrong retirements, scaled"),
            ("wrong_retirement_share", "share", "wrong retirement share"),
            ("changed_precision", "share", "changed rows precision"),
            ("panel_first_row_correct", "share", "panel first row correct")]
    L = ["# Atlas scoreboard", "", "One line per scored day (`jobs eval-score`); 95% intervals in brackets. A difference "
         "counts only when the interval of the difference excludes zero (docs/eval/README.md).", "",
         "| day | label | method | " + " | ".join(c[2] for c in cols) + " | status |",
         "|---|---|---|" + "---|" * len(cols) + "---|"]
    for x in lines:
        h = x.get("headline") or {}
        L.append(f"| {x['day']} | {x.get('label') or ''} | {x.get('method')} | "
                 + " | ".join(_fmt(h.get(c), k) for c, k, _ in cols) + f" | {x.get('status')} |")
    L += ["", "## Verdicts against the previous day and the baseline", ""]
    for x in lines:
        for which in ("vs_previous", "vs_baseline"):
            v = x.get(which)
            if not v:
                continue
            parts = [f"{m}: {r['verdict']}" + (" (worse)" if r.get("worse") else "") for m, r in v["metrics"].items()]
            L.append(f"- {x['day']} {which.replace('_', ' ')} ({v['other']}): " + "; ".join(parts)
                     + (f". Caveat: {v['caveat']}" if v.get("caveat") else ""))
    return "\n".join(L) + "\n"


def comparison(line: dict, other: dict) -> dict:
    """improved / not improved / inconclusive per headline number, new = line, old = other."""
    res = {}
    comparable = line.get("questions") == other.get("questions")
    caveat = revision_caveat(line, other) if comparable else None
    for m, higher, kind in HEADLINES:
        a, b = (line.get("headline") or {}).get(m), (other.get("headline") or {}).get(m)
        diff = ST.diff_interval(a, b) if a and b else None
        eff = MIN_EFFECT[m] * (abs(b["est"]) if kind == "count" and b and b.get("est") else 1.0)
        r = ST.compare(diff, higher, eff)
        if diff:
            r.update(diff=diff["diff"], lo=diff["lo"], hi=diff["hi"])
        if not comparable and r["verdict"] != "inconclusive":
            r = dict(r, verdict="inconclusive", why=f"questions differ ({line.get('questions')} vs "
                                                    f"{other.get('questions')}): not comparable")
        if m == "wrong_retirements_scaled" and a and b and r["verdict"] != "inconclusive":
            na, nb = a.get("of_retirements") or 0, b.get("of_retirements") or 0
            if na and nb and max(na, nb) > 2 * min(na, nb):
                r = dict(r, verdict="inconclusive", why=f"the runs retired {na} and {nb} rows: the count follows the "
                                                        f"run's size; read wrong_retirement_share")
        res[m] = r
    out = dict(other=f"{other['day']} {other.get('label') or ''}".strip(), comparable=comparable, metrics=res)
    if caveat:
        out["caveat"] = caveat
    return out


def recall_coverage(meta: dict, keys: list[dict], final: dict) -> dict:
    """(review of #94) What recall leaves out: the pages read in the run with no stored text. Recall is measured on
    pages WITH text only (the builder replaces a drawn page without text by the next draw). Reports, per city and
    overall, the share of drawn pages replaced, the census share of pages read without text, and a floor: recall over
    every page read if the pages without text had as many offers per page as those read and none of them covered."""
    rt = meta.get("r_text") or {}
    if not rt:
        return {}
    sums = collections.defaultdict(lambda: [0.0, 0.0, 0])
    for k in keys:
        f = final.get(k["pid"]) or {}
        if k["group"] == "R" and f.get("status") in ("agreed", "adjudicated", "single"):
            s = sums[k["stratum"][2:]]
            s[0] += f["value"]["offers"]
            s[1] += f["value"]["covered"]
            s[2] += 1
    num = den_text = den_all = 0.0
    for c, x in rt.items():
        o_, c_, n_ = sums.get(c, (0, 0, 0))
        if n_:
            num += x["with_text"] * c_ / n_
            den_text += x["with_text"] * o_ / n_
            den_all += x["pages_read"] * o_ / n_
    drawn = sum(x["drawn"] for x in rt.values())
    read = sum(x["pages_read"] for x in rt.values())
    return dict(by_city=rt, drawn=drawn, replaced=sum(x["replaced"] for x in rt.values()),
                replaced_share=(sum(x["replaced"] for x in rt.values()) / drawn) if drawn else None,
                pages_read=read, without_text_share=(sum(x["without_text"] for x in rt.values()) / read) if read else None,
                recall_on_pages_with_text=(num / den_text) if den_text else None,
                recall_floor_all_pages=(num / den_all) if den_all else None)


def mde_note(est: dict) -> dict:
    """The smallest day-to-day change in served precision the day's sample can show (80% power, two days of the same
    size): what "inconclusive" means in points."""
    s = est.get("S_strict")
    if not s or not s.get("n"):
        return {}
    return dict(served_precision_mde_points=round(100 * ST.mde_two_prop(s["est"], s["n"], s["n"]), 1), n=s["n"])


# ---------------------------------------------------------------- scoring entry

def score(day_dir: str, board_dir: str | None = None, baseline_day: str | None = None, panel_report: str | None = None,
          label: str | None = None, legacy_v1: bool = False, write_board: bool = True, seed: int = 1) -> dict:
    if legacy_v1:
        meta, keys = legacy_key(day_dir)
    else:
        meta, keys = load_key(day_dir)
        rev = questions_revision(meta)
        if meta.get("questions") == QUESTIONS_VERSION and rev != QUESTIONS_REVISION:
            meta.setdefault("warnings", []).append(
                f"{len(keys)} packets on {meta.get('day')} were decided under pre-clarification wording ({rev}); the "
                f"questions are now {QUESTIONS_REVISION} ({REVISION_NOTE.get(QUESTIONS_REVISION, 'clarifications')})")
        elif meta.get("questions_sha256") and _questions_sha() and meta["questions_sha256"] != _questions_sha():
            meta.setdefault("warnings", []).append("QUESTIONS_v2.md changed since the packets were built")
    single = legacy_v1
    res = legacy_resolve(day_dir, keys) if legacy_v1 else resolve(day_dir, keys)
    final = res["final"]
    est = group_estimates(keys, final, seed=seed)
    agr = {} if single else agreement(res["pairs"])
    anc = {} if single else anchor_accuracy(keys, res["by_reader"])
    unresolved = [p for p, f in final.items() if f.get("status") == "unresolved"]
    missing = [p for p, f in final.items() if f.get("status") == "missing"]
    if res["disagreements"] and not single:
        with open(Path(day_dir) / "adjudicate.jsonl", "w") as f:
            for x in res["disagreements"]:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
    status = "final" if not unresolved and not missing else \
        f"provisional ({len(unresolved)} unresolved, {len(missing)} missing a reader)"
    h = headline(meta, est, panel_rate(panel_report))
    line = dict(day=meta["day"], label=label,
                method=("v1 questions, single reader" if legacy_v1 else f"{meta.get('questions')} questions, two readers"),
                questions=meta.get("questions"), questions_revision=questions_revision(meta), readers="single" if single else "two", status=status,
                scored_at=_now(), day_dir=os.path.realpath(day_dir), headline=h,
                groups={k: v for k, v in est.items()}, agreement=agr, anchors=anc,
                served_total=meta.get("served_total"), packets=len(keys), problems=res["problems"][:50],
                n_problems=len(res["problems"]), disagreements=len(res["disagreements"]), unresolved=len(unresolved),
                sample_power=mde_note(est), code_sha256=code_sha(), warnings=meta.get("warnings") or [],
                recall_coverage=recall_coverage(meta, keys, final), changes_after_t1=meta.get("changes_after_t1"))
    if board_dir:
        # (fix/listed-stop-rule) a listed-only line has no headline: not a day to compare against
        prior = [x for x in board_load(board_dir) if x["day"] < line["day"] and x.get("headline")]
        if prior:
            line["vs_previous"] = comparison(line, prior[-1])
        if baseline_day:
            base = [x for x in board_load(board_dir) if x["day"] == baseline_day and x.get("headline")]
            if base and baseline_day != line["day"]:
                line["vs_baseline"] = comparison(line, base[-1])
        if write_board:
            board_put(board_dir, line)
    return line


def summary_text(line: dict) -> str:
    h = line["headline"]
    out = [f"{line['day']} [{line['method']}] {line['status']}"]
    for m, _, kind in HEADLINES:
        out.append(f"  {m}: {_fmt(h.get(m), kind)}")
    if line.get("agreement"):
        for g, a in line["agreement"].items():
            k = a.get("kappa")
            out.append(f"  agreement {g}: raw {a.get('raw') and round(100 * a['raw'], 1)}% kappa "
                       f"{'n/a' if k is None else round(k, 2)} (n {a.get('n')})")
    if line.get("anchors"):
        a = line["anchors"]["all"]
        out.append(f"  anchors: {a['right']}/{a['n']} right; flagged readers: {line['anchors']['flagged'] or 'none'}")
    rc = line.get("recall_coverage") or {}
    if rc.get("drawn"):
        f_ = lambda x: "n/a" if x is None else f"{100 * x:.1f}%"  # noqa: E731
        out.append(f"  recall covers pages with stored text only: {rc['replaced']} of {rc['drawn']} drawn pages "
                   f"({f_(rc['replaced_share'])}) were replaced for lack of text; {f_(rc['without_text_share'])} of the "
                   f"{rc['pages_read']} pages read have none; floor over all pages read (none of theirs covered): "
                   f"{f_(rc['recall_floor_all_pages'])}")
    for w in line.get("warnings") or []:
        out.append(f"  NOTE: {w}")
    if any((line.get("changes_after_t1") or {}).values()):
        out.append(f"  WARNING: the copies hold changes outside the run: {line['changes_after_t1']}")
    if line.get("sample_power"):
        out.append(f"  smallest day-to-day change in served precision this sample shows: "
                   f"{line['sample_power']['served_precision_mde_points']} points")
    for which in ("vs_previous", "vs_baseline"):
        v = line.get(which)
        if v:
            out.append(f"  {which} ({v['other']}):")
            if v.get("caveat"):
                out.append(f"    CAVEAT: {v['caveat']}")
            for m, r in v["metrics"].items():
                d = f" diff {r['diff']:+.3g} ({r['lo']:+.3g} to {r['hi']:+.3g})" if "diff" in r else ""
                out.append(f"    {m}: {r['verdict']}{' (worse)' if r.get('worse') else ''}{d}"
                           + (f" [{r['why']}]" if r.get("why") else ""))
    if line.get("disagreements"):
        out.append(f"  {line['disagreements']} disagreements listed in adjudicate.jsonl; {line['unresolved']} unresolved")
    if line.get("n_problems"):
        out.append(f"  {line['n_problems']} answer problems (first: {line['problems'][:3]})")
    return "\n".join(out)


# ---------------------------------------------------------------- legacy v1 reads (2026-11-29, 2026-11-30)

def legacy_key(day_dir: str) -> tuple[dict, list[dict]]:
    """The key of a v1 morning read (judging/morning-2026-11-29 or -11-30) in this module's form. Read-only: the
    verdict and key files are not changed."""
    d = Path(day_dir)
    meta1 = json.load(open(d / "key" / "meta.json"))
    raw = [json.loads(line) for line in open(d / "key" / "key_by_pid.jsonl") if line.strip()]
    kinds = {}
    with open(d / "packets" / "C.jsonl") as f:
        for line in f:
            if line.strip():
                j = json.loads(line)
                kinds[j["pid"]] = j.get("kind")
    index = json.load(open(d / "index.json"))
    slot = {pid: r for r, pids in (index.get("batches") or {}).items() for pid in pids}
    keys = []
    for k in raw:
        pid, g = k["pid"], k["pid"][0]
        if g == "S":
            s = k.get("stratum") or ""
            stratum = s if s.startswith("S:") else "S:" + s
            pop = k["stratum_pop"]
            question = "served_row"
        elif g == "C":
            held = kinds.get(pid) == "held"
            g = "H" if held else "C"
            question = "held_row" if held else "changed_row"
            cat = (k.get("stratum") or "").split(":", 1)[-1] or k.get("category")
            stratum = ("H:" if held else "C:") + cat
            pop = k.get("stratum_pop") or k.get("category_pop")
        else:
            question = "retired_row"
            if k.get("stratum"):
                stratum, pop = k["stratum"], k["stratum_pop"]
            else:
                stratum, pop = "T:random", meta1["T"]["retired"]
        keys.append(dict(pid=pid, group=g, question=question, stratum=stratum, stratum_pop=pop,
                         readers=[slot.get(pid)], deal_id=k.get("deal_id")))
    n = collections.Counter(k["stratum"] for k in keys)
    for k in keys:
        k["stratum_n"] = n[k["stratum"]]
        k["weight"] = k["stratum_pop"] / k["stratum_n"]
    meta = dict(day=d.name.replace("morning-", ""), questions="v1", served_total=meta1["S"]["served"],
                retired_total=meta1["T"]["retired"], seed=meta1.get("seed"), source=os.path.realpath(day_dir))
    return meta, keys


def legacy_resolve(day_dir: str, keys: list[dict]) -> dict:
    d = Path(day_dir)
    got, problems = {}, []
    for p in sorted(d.glob("verdicts_R*.jsonl")):
        v, bad = read_verdicts(p)
        problems += bad
        got.update({pid: (p.stem[len("verdicts_"):], j) for pid, j in v.items()})
    final, by_reader = {}, collections.defaultdict(dict)
    for k in keys:
        x = got.get(k["pid"])
        lab = norm_label(k["question"], x[1]) if x else None
        if lab is None:
            final[k["pid"]] = dict(status="missing", have=0)
            if x:
                problems.append(f"{k['pid']}: label {x[1].get('label')!r} not valid for {k['question']}")
            continue
        final[k["pid"]] = dict(status="single", value=lab)
        by_reader[x[0]][k["pid"]] = lab
    return dict(final=final, pairs={}, problems=problems, disagreements=[], by_reader=by_reader)


# ---------------------------------------------------------------- anchors and the owner's spot check

ANCHOR_TARGET = {"served_row": 25, "changed_row": 10, "held_row": 8, "retired_row": 17}


def make_anchors(day_dirs: list[str], out: str, target: dict | None = None, seed: int = 60) -> dict:
    """The fixed anchor set (made once): packets of double-read days whose two readers agreed, or whose disagreement
    an adjudicator settled, never unjudgeable; about 60, spread over the question types and, within each, over the
    labels (no label more than half of its type). Writes `out` (anchors JSONL: anchor_id, packet, truth, from)."""
    if os.path.exists(out):
        raise SystemExit(f"refused: {out} exists (the anchor set is made once; version a new file instead)")
    target = target or ANCHOR_TARGET
    pool = collections.defaultdict(list)
    for dd in day_dirs:
        meta, keys = load_key(dd)
        res = resolve(dd, keys)
        data = {}
        with open(Path(dd) / "key" / "packet_data.jsonl") as f:
            for line in f:
                j = json.loads(line)
                data[j["pid"]] = j
        for k in keys:
            f_ = res["final"].get(k["pid"]) or {}
            q = k["question"]
            if k["group"] == "A" or q not in target or f_.get("status") not in ("agreed", "adjudicated"):
                continue
            if f_["value"] == "unjudgeable":
                continue
            pk = {x: y for x, y in data[k["pid"]].items() if x != "pid"}
            pool[q].append(dict(packet=pk, truth=f_["value"], how=f_["status"], src=f"{meta['day']}:{k['pid']}"))
    rnd = random.Random(seed)
    chosen = []
    for q, n in target.items():
        by_lab = collections.defaultdict(list)
        for x in pool[q]:
            by_lab[x["truth"]].append(x)
        for v in by_lab.values():
            rnd.shuffle(v)
        cap = max(1, n // 2)
        pick, labs = [], sorted(by_lab)
        while len(pick) < n and any(by_lab[lab] for lab in labs):
            for lab in labs:
                if by_lab[lab] and len(pick) < n and sum(1 for p in pick if p["truth"] == lab) < cap:
                    pick.append(by_lab[lab].pop())
            if all(not by_lab[lab] or sum(1 for p in pick if p["truth"] == lab) >= cap for lab in labs):
                break
        chosen += pick
    with open(out, "w") as f:
        for i, x in enumerate(chosen, 1):
            f.write(json.dumps(dict(anchor_id=f"A{i:03d}", packet=x["packet"], truth=x["truth"], how=x["how"],
                                    src=x["src"]), default=str) + "\n")
    return dict(out=out, n=len(chosen), by_question=dict(collections.Counter(x["packet"]["question"] for x in chosen)),
                by_truth=dict(collections.Counter(x["truth"] for x in chosen)))


def spotcheck(day_dir: str, out_dir: str, n: int = 20, seed: int = 20) -> dict:
    """OPTIONAL: a sheet of n resolved packets for the owner's own check (a human outside the readers' model family).
    Writes HUMAN_SHEET_<day>.csv (pid, question, venue, page url, the row; empty owner columns) and HUMAN_KEY_<day>.json
    (the final verdicts, opened only after the sheet is filled). `jobs eval-score --human-sheet` reads both back."""
    import csv
    meta, keys = load_key(day_dir)
    res = resolve(day_dir, keys)
    data = {}
    with open(Path(day_dir) / "key" / "packet_data.jsonl") as f:
        for line in f:
            j = json.loads(line)
            data[j["pid"]] = j
    ok = [k for k in keys if k["group"] != "A" and k["question"] in LABELS
          and (res["final"].get(k["pid"]) or {}).get("status") in ("agreed", "adjudicated")]
    rnd = random.Random(seed)
    by_q = collections.defaultdict(list)
    for k in sorted(ok, key=lambda k: k["pid"]):
        by_q[k["question"]].append(k)
    pick = []
    while len(pick) < n and any(by_q.values()):
        for q in sorted(by_q):
            if by_q[q] and len(pick) < n:
                pick.append(by_q[q].pop(rnd.randrange(len(by_q[q]))))
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    sheet = Path(out_dir) / f"HUMAN_SHEET_{meta['day']}.csv"
    with open(sheet, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["pid", "question", "venue", "page_url", "row_title", "row_days", "row_hours", "row_price",
                    "allowed_labels", "owner_label", "owner_note"])
        for k in pick:
            pk = data[k["pid"]]
            row = pk.get("row") or {}
            url = ((pk.get("pages") or [{}])[0] or {}).get("url") or k.get("url")
            w.writerow([k["pid"], k["question"], (pk.get("venue") or {}).get("name"), url, row.get("title"),
                        ",".join(row.get("days") or []), f"{row.get('start_time') or ''}-{row.get('end_time') or ''}",
                        row.get("price"), "|".join(LABELS[k["question"]]), "", ""])
    keyp = Path(out_dir) / f"HUMAN_KEY_{meta['day']}.json"
    json.dump({k["pid"]: res["final"][k["pid"]]["value"] for k in pick}, open(keyp, "w"), indent=1)
    return dict(sheet=str(sheet), key=str(keyp), n=len(pick))


def human_agreement(sheet: str, key: str) -> dict:
    import csv
    truth = json.load(open(key))
    pairs = []
    for r in csv.DictReader(open(sheet)):
        lab = (r.get("owner_label") or "").strip()
        if lab and r["pid"] in truth:
            pairs.append((lab, truth[r["pid"]]))
    agree = sum(1 for a, b in pairs if a == b)
    p, lo, hi = ST.wilson(agree, len(pairs))
    return dict(n=len(pairs), agree=agree, p=p, lo=lo, hi=hi,
                below_85=p is not None and p < 0.85, disagreements=[(a, b) for a, b in pairs if a != b])


# ---------------------------------------------------------------- CLI (jobs eval-*)

def add_parser(sub) -> None:
    x = sub.add_parser("eval-packets", help="(2026-11-30, atlas/eval_gate.py) the day's blind packets (S, C, H, T, R and "
                                            "the anchor set) from a sqlite COPY (read-only; the live file is refused); "
                                            "every packet to two reader slots; key/ for scoring only; store-only")
    x.add_argument("--db", required=True, help="the post-run copy (sqlite3 data/atlas.db \".backup ...\")")
    x.add_argument("--pre-db", default=None, help="a copy of the store before the run (groups C, H, T need it)")
    x.add_argument("--t0", required=True, help="run start, ISO UTC")
    x.add_argument("--t1", required=True, help="run end, ISO UTC (states and texts are read as of this time)")
    x.add_argument("--out", required=True, help="a new folder for the day (in the audit folder, outside the repo)")
    x.add_argument("--day", default=None)
    x.add_argument("--seed", type=int, default=None, help="default: the day as YYYYMMDD")
    x.add_argument("--anchors", default=None, help="the fixed anchor set (JSONL from jobs eval-anchors)")
    x.add_argument("--saved-pages", default=None, help="the run's --save-pages SQLite, if kept")
    x.add_argument("--readers", type=int, default=None, help=f"reader slots (default {DEFAULTS['readers']})")
    x.add_argument("--s-per-city", type=int, default=None)
    x.add_argument("--c-per-kind", type=int, default=None)
    x.add_argument("--c-held", type=int, default=None)
    x.add_argument("--t-quota", default=None, help=f"default {DEFAULTS['t_quota']}")
    x.add_argument("--r-per-city", type=int, default=None)
    x.add_argument("--allow-late-copy", action="store_true",
                   help="build although the post copy holds changes after --t1 (or the pre copy after --t0); counted")
    x = sub.add_parser("eval-score", help="(2026-11-30) score a day's verdict files against its key: weighted "
                                          "estimates with 95%% intervals, two-reader agreement, anchors, the "
                                          "scoreboard line and improved / not improved / inconclusive; store-only")
    x.add_argument("--day-dir", required=True)
    x.add_argument("--scoreboard", default=None, help="folder of SCOREBOARD.jsonl / .md (outside the repo)")
    x.add_argument("--baseline-day", default=None, help="a scored day to compare with (YYYY-MM-DD)")
    x.add_argument("--panel-report", default=None, help="a panel reconcile.py report.json of the same day")
    x.add_argument("--label", default=None)
    x.add_argument("--legacy-v1", action="store_true", help="a v1 single-reader read (2026-11-29 / 11-30 layout)")
    x.add_argument("--no-write", action="store_true", help="print only; do not touch the scoreboard")
    x.add_argument("--human-sheet", default=None, help="a filled HUMAN_SHEET csv (with --human-key)")
    x.add_argument("--human-key", default=None)
    x.add_argument("--json", action="store_true")
    x = sub.add_parser("eval-anchors", help="(2026-11-30) make the fixed anchor set once from double-read days' agreed "
                                            "or adjudicated verdicts; store-only")
    x.add_argument("--day-dir", action="append", required=True)
    x.add_argument("--out", required=True)
    x = sub.add_parser("eval-spotcheck", help="(2026-11-30) OPTIONAL: a 20-row sheet of a scored day for the owner's own "
                                              "check; store-only")
    x.add_argument("--day-dir", required=True)
    x.add_argument("--out", required=True)
    x.add_argument("--n", type=int, default=20)
    from . import eval_ab
    eval_ab.add_parser(sub)


def cli(a) -> int:
    if a.cmd == "eval-packets":
        meta = build(a.db, a.out, a.t0, a.t1, pre_db=a.pre_db, seed=a.seed, anchors=a.anchors,
                     saved_pages=a.saved_pages, day=a.day, readers=a.readers, s_per_city=a.s_per_city,
                     c_per_kind=a.c_per_kind, c_held=a.c_held, t_quota=a.t_quota, r_per_city=a.r_per_city,
                     allow_late_copy=a.allow_late_copy or None)
        print(json.dumps({k: meta[k] for k in ("day", "seed", "counts", "populations", "served_total", "limits",
                                               "r_text", "changes_after_t1", "readers")}, indent=1, default=str))
        return 0
    if a.cmd == "eval-score":
        if a.human_sheet:
            print(json.dumps(human_agreement(a.human_sheet, a.human_key), indent=1))
            return 0
        line = score(a.day_dir, a.scoreboard, a.baseline_day, a.panel_report, a.label, a.legacy_v1,
                     write_board=not a.no_write)
        print(json.dumps(line, indent=1, default=str) if a.json else summary_text(line))
        return 0
    if a.cmd == "eval-anchors":
        print(json.dumps(make_anchors(a.day_dir, a.out), indent=1))
        return 0
    if a.cmd == "eval-spotcheck":
        print(json.dumps(spotcheck(a.day_dir, a.out, a.n), indent=1))
        return 0
    from . import eval_ab
    return eval_ab.cli(a)
