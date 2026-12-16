"""Change tests (2026-11-30; docs/eval/README.md "Change test", docs/DECISIONS.md "Evaluation gate v2").

A proposed change is adopted only on a paired blind read registered before anyone reads:

  jobs eval-ab register   REGISTRATION.json, written once and never overwritten: the hypothesis, the primary metric
                          (offers_covered or precision), the effect the test is powered for, the adopt threshold, the
                          precision guard, the pages used while developing the change (tuning URLs, never held out),
                          the held-out share and the minimum held-out sample from a printed power calculation
                          (Connor 1987 for paired proportions, times a design effect for offers clustered on pages).
  jobs eval-ab build      paired packets from the SAME pages under old and new code: two sqlite copies of one base,
                          each produced by one side's code. Pages whose served rows differ are the units (identical
                          pages cannot change a paired comparison). Each packet shows the page whole, the rows both
                          sides serve once, and each side's own rows as set X / set Y, sides drawn at random per page;
                          which side is X is in key/ only. Every page goes to two reader slots. Each page is in the
                          tuning half or the held-out half (seeded; tuning URLs always tuning). Refused without a
                          registration.
  jobs eval-ab score      paired bootstrap over pages (and exact McNemar on offers) for precision and offers covered,
                          per half. The adopt verdict reads the held-out half only and is refused when the held-out
                          half is below the registered minimum, when it was scored under more than one build of the
                          packets or more often than registered (SCORINGS.jsonl counts every scoring), when a held-out
                          page was a tuning page, or when the registration was written after the packets or verdicts.

No model call and no network (store-only jobs). Deterministic for a seed."""
from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import random
from datetime import datetime, timezone
from pathlib import Path

from . import eval_gate as G
from . import eval_stats as ST

PRIMARY = ("offers_covered", "precision")
SIG_FIELDS = ("title", "deal_type", "days", "start_time", "end_time", "per_day_windows", "price", "regular_price",
              "items", "valid_from", "valid_to", "channel", "code", "marked")
ACCEPT = ("correct", "everyday_deal")
# (review of #94) a registered effect can be set so large that the power calculation asks for a handful of pages; a
# percentile bootstrap over so few pages under-covers. Whatever the calculation says, the held-out half needs this many.
MIN_HELDOUT_FLOOR = 30


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha_obj(o) -> str:
    return hashlib.sha256(json.dumps(o, sort_keys=True, default=str).encode()).hexdigest()


# ---------------------------------------------------------------- registration

def power(primary: str, min_effect: float, discordant: float, baseline: float, alpha: float, pw: float,
          per_page: float, design_effect: float) -> dict:
    """Minimum held-out pages for the registered effect. offers_covered: offers are paired (covered by old / new),
    n_offers from Connor's formula, pages = n_offers / offers per page x design effect (offers of one page are not
    independent). precision: rows per side for a difference of two proportions, pages = rows / rows per page x
    design effect (conservative: rows both sides serve are shared and cancel)."""
    if primary == "offers_covered":
        n_units = ST.n_paired(min_effect, discordant, alpha, pw)
        unit = "offers"
    else:
        n_units = ST.n_two_prop(baseline, min(0.999, baseline + min_effect), alpha, pw)
        unit = "rows per side"
    pages = math.ceil(n_units / per_page * design_effect)
    return dict(unit=unit, n_units=n_units, per_page=per_page, design_effect=design_effect, min_heldout_pages=pages,
                formula=("Connor 1987: n = (z_a/2 sqrt(psi) + z_b sqrt(psi - d^2))^2 / d^2" if primary == "offers_covered"
                         else "n = (z_a/2 + z_b)^2 (p1 q1 + p2 q2) / d^2"),
                inputs=dict(min_effect=min_effect, discordant=discordant, baseline=baseline, alpha=alpha, power=pw))


def register(d: str, name: str, hypothesis: str, primary: str, min_effect: float, adopt_threshold: float = 0.0,
             discordant: float = 0.3, baseline: float = 0.85, alpha: float = 0.05, pw: float = 0.8,
             per_page: float | None = None, design_effect: float = 1.5, max_precision_drop: float = 0.02,
             tuning_urls: list[str] | None = None, heldout_share: float = 0.5, seed: int = 1,
             max_heldout_scorings: int = 2, min_heldout_floor: int = MIN_HELDOUT_FLOOR,
             max_coverage_drop: float = 0.02) -> dict:
    if primary not in PRIMARY:
        raise SystemExit(f"--primary must be one of {PRIMARY}")
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    reg = p / "REGISTRATION.json"
    if reg.exists():
        raise SystemExit(f"refused: {reg} exists; a registration is never rewritten (start a new folder)")
    if any(p.glob("verdicts_*.jsonl")) or (p / "key").exists():
        raise SystemExit(f"refused: {d} already has packets or verdicts; register BEFORE building and reading")
    per_page = per_page or (2.5 if primary == "offers_covered" else 2.2)
    pc = power(primary, min_effect, discordant, baseline, alpha, pw, per_page, design_effect)
    if pc["min_heldout_pages"] < min_heldout_floor:
        pc["floor_applied"] = f"{pc['min_heldout_pages']} raised to the floor of {min_heldout_floor} held-out pages"
        pc["min_heldout_pages"] = min_heldout_floor
    body = dict(name=name, created_at=_now(), hypothesis=hypothesis, primary=primary, min_effect=min_effect,
                adopt_threshold=adopt_threshold, power=pc,
                # (review of #94) the guard is the OTHER metric: a precision change (holds) must not lose offers, a
                # coverage change must not lose precision; the old guard was precision even for a precision primary
                guard=dict(metric=_guard_metric(primary), max_precision_drop=max_precision_drop,
                           max_coverage_drop=max_coverage_drop),
                min_heldout_pages=pc["min_heldout_pages"], heldout_share=heldout_share, seed=seed,
                tuning_urls=sorted(set(tuning_urls or [])), max_heldout_scorings=max_heldout_scorings,
                min_heldout_floor=min_heldout_floor,
                questions=G.QUESTIONS_DOC, questions_revision=G.QUESTIONS_REVISION, questions_sha256=G._questions_sha(), code_sha256=G.code_sha(),
                rule=("adopt only if, on the held-out half: the primary difference (new - old) has a 95% interval whose "
                      "lower bound exceeds adopt_threshold; the guard metric's (the other of precision and "
                      "offers_covered) difference has a lower bound above minus its max drop; held-out pages >= "
                      "min_heldout_pages; the held-out half was scored under one build of the packets and showed its "
                      "estimates at most max_heldout_scorings times"))
    body["sha256"] = _sha_obj(body)
    reg.write_text(json.dumps(body, indent=1))
    os.chmod(reg, 0o444)
    return body


def _guard_metric(primary: str) -> str:
    return "offers_covered" if primary == "precision" else "precision"


def _guard(reg: dict) -> tuple[str, float]:
    g = reg["guard"]
    m = g.get("metric") or "precision"
    return m, (g.get("max_coverage_drop", 0.02) if m == "offers_covered" else g["max_precision_drop"])


def load_registration(d: str) -> dict:
    reg = Path(d) / "REGISTRATION.json"
    if not reg.exists():
        raise SystemExit(f"refused: no {reg}; run `jobs eval-ab register` first (before any packet is built or read)")
    body = json.loads(reg.read_text())
    sha = body.pop("sha256", None)
    if sha != _sha_obj(body):
        raise SystemExit(f"refused: {reg} was edited after it was written (sha256 mismatch)")
    body["sha256"] = sha
    return body


# ---------------------------------------------------------------- build

def _sig(t: dict) -> str:
    return _sha_obj({k: t.get(k) for k in SIG_FIELDS})


def served_by_page(path: str, asof: str) -> tuple[G.Store, dict, dict]:
    con = G.open_ro(path)
    st = G.Store(con, asof)
    states = G.row_states(con, asof)
    pages = collections.defaultdict(dict)
    owner = {}
    for did, x in states.items():
        if not G.served(x):
            continue
        t = st.terms(did)
        if not t or not t["cited"]:
            continue
        url = t["cited"][0]
        pages[url][_sig(t["terms"])] = dict(deal_id=did, terms=t["terms"])
        owner.setdefault(url, t["venue_id"])
    return st, pages, owner


def half_of(url: str, seed: int, share: float, tuning: set, venue: str | None = None,
            tuning_venues: set = frozenset()) -> str:
    """The page's half. (review of #94) Split by VENUE when the venue is known: the pages of one venue share its rows,
    so tuning on one of them and holding out another would leak; a venue with any tuning URL is all tuning."""
    if url in tuning or G._canon(url) in tuning or (venue and venue in tuning_venues):
        return "tuning"
    unit = f"venue:{venue}" if venue else G._canon(url)
    h = int(hashlib.sha256(f"{seed}:{unit}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "heldout" if h < share else "tuning"


def build(d: str, old_db: str, new_db: str, asof: str, pages: int | None = None, readers: int = 12,
          seed: int | None = None) -> dict:
    reg = load_registration(d)
    p = Path(d)
    if (p / "key").exists():
        raise SystemExit(f"refused: {d}/key exists (packets are built once per registration)")
    seed = reg["seed"] if seed is None else seed
    rnd = random.Random(seed)
    # (review of #94) the halves always come from the REGISTERED seed: a build seed only reorders draws and sides
    sto, po, own_o = served_by_page(old_db, asof)
    stn, pn, own_n = served_by_page(new_db, asof)
    tuning = set(reg["tuning_urls"]) | {G._canon(u) for u in reg["tuning_urls"]}
    allp = sorted(set(po) | set(pn))
    disc = [u for u in allp if set(po.get(u, {})) != set(pn.get(u, {}))]
    venue_of = {u: own_n.get(u) or own_o.get(u) for u in disc}
    tuning_venues = {venue_of.get(u) or own_n.get(u) or own_o.get(u) for u in allp
                     if u in tuning or G._canon(u) in tuning} - {None}
    halves = {u: half_of(u, reg["seed"], reg["heldout_share"], tuning, venue_of[u], tuning_venues) for u in disc}
    want = pages or math.ceil(reg["min_heldout_pages"] / max(0.01, reg["heldout_share"]))
    # (review of #94) without --pages, draw until the held-out half reaches the registered minimum plus 10% (pages
    # left unresolved or missing a reader drop out), however many tuning pages that takes
    want_held = 0 if pages else math.ceil(1.1 * reg["min_heldout_pages"])
    order = sorted(disc)
    rnd.shuffle(order)
    chosen, keys, packets = [], [], []
    n_held = 0
    for u in order:
        if len(chosen) >= want and n_held >= want_held:
            break
        if len(chosen) >= want and halves[u] != "heldout":
            continue
        pg = stn.page_text(u) or sto.page_text(u)
        if not pg:
            continue
        chosen.append(u)
        n_held += halves[u] == "heldout"
        a, b = po.get(u, {}), pn.get(u, {})
        both = sorted(set(a) & set(b))
        only_o, only_n = sorted(set(a) - set(b)), sorted(set(b) - set(a))
        x_is = rnd.choice(["old", "new"])
        xs, ys = (only_o, only_n) if x_is == "old" else (only_n, only_o)
        xsrc, ysrc = (a, b) if x_is == "old" else (b, a)
        vid = own_n.get(u) or own_o.get(u)
        venue, city = stn.venue(vid) if vid else (None, "other")
        rows = dict(rows_both=[dict(id=f"B{i}", **(b.get(s) or a.get(s))["terms"]) for i, s in enumerate(both, 1)],
                    rows_X=[dict(id=f"X{i}", **xsrc[s]["terms"]) for i, s in enumerate(xs, 1)],
                    rows_Y=[dict(id=f"Y{i}", **ysrc[s]["terms"]) for i, s in enumerate(ys, 1)])
        pk = dict(question="ab_page", venue=venue, page=dict(role="the page to read", **pg), **rows,
                  pages_read_on=[pg["read_at"][:10]])
        packets.append(pk)
        keys.append(dict(url=u, venue_id=vid, city=city, half=halves[u], x_is=x_is,
                         ids={**{f"B{i}": "both" for i in range(1, len(both) + 1)},
                              **{f"X{i}": x_is for i in range(1, len(xs) + 1)},
                              **{f"Y{i}": ("new" if x_is == "old" else "old") for i in range(1, len(ys) + 1)}}))
    order2 = list(range(len(packets)))
    rnd.shuffle(order2)
    (p / "packets").mkdir(parents=True, exist_ok=True)
    (p / "key").mkdir()
    width = max(3, len(str(len(order2))))
    key_rows = []
    for n, i in enumerate(order2, 1):
        pid = f"P{n:0{width}d}"
        (p / "packets" / f"{pid}.md").write_text(render({"pid": pid, **packets[i]}))
        key_rows.append({"pid": pid, **keys[i]})
    slots_of = G.assign_slots([k["pid"] for k in key_rows], readers, seed)
    for k in key_rows:
        k["readers"] = slots_of[k["pid"]]
    with open(p / "key" / "key.jsonl", "w") as f:
        for k in key_rows:
            f.write(json.dumps(k, default=str) + "\n")
    meta = dict(built_at=_now(), registration_sha256=reg["sha256"], asof=asof, seed=seed,
                old_db=os.path.realpath(old_db), new_db=os.path.realpath(new_db), pages_with_rows=len(allp),
                discordant_pages=len(disc), discordant_heldout=sum(1 for h in halves.values() if h == "heldout"),
                chosen=len(chosen), heldout=sum(1 for k in key_rows if k["half"] == "heldout"),
                tuning=sum(1 for k in key_rows if k["half"] == "tuning"), readers=readers, code_sha256=G.code_sha())
    json.dump(meta, open(p / "key" / "meta.json", "w"), indent=1)
    slots = collections.defaultdict(list)
    for pid, rs in slots_of.items():
        for r in rs:
            slots[r].append(pid)
    json.dump(dict(questions=G.QUESTIONS_DOC + " (ab_page)", packets="packets/<pid>.md",
                   slots={r: sorted(v) for r, v in sorted(slots.items(), key=lambda x: int(x[0][1:]))},
                   answer_files={r: f"verdicts_{r}.jsonl" for r in slots},
                   scratch_files={r: f"scratch_{r}.md" for r in slots},
                   adjudicator=dict(answer_file="verdicts_ADJ.jsonl", list="adjudicate.jsonl")),
              open(p / "index.json", "w"), indent=1)
    return meta


def render(pk: dict) -> str:
    j = G.jblock
    pg = pk["page"]
    L = [f"# Packet {pk['pid']}", "", "**Question type:** `ab_page`: label every row (B, X and Y) and list every real offer "
         "on the page with whether set X and set Y cover it (docs/eval/QUESTIONS_v2.md, `ab_page`).", "",
         f"Judge \"today\" as the date the page was read: {pg.get('read_at', '')[:10]}.", "", "## Venue", j(pk.get("venue")),
         "", "## Rows both sets serve (B1, B2, ...)", j(pk["rows_both"]) if pk["rows_both"] else "(none)",
         "", "## Rows only set X serves (X1, X2, ...)", j(pk["rows_X"]) if pk["rows_X"] else "(none)",
         "", "## Rows only set Y serves (Y1, Y2, ...)", j(pk["rows_Y"]) if pk["rows_Y"] else "(none)",
         "", "## Page text", f"- url: {pg.get('url')}", f"- read at: {pg.get('read_at')}", f"- source: {pg.get('source')}",
         f"- characters: {pg.get('chars')} " + ("(whole text, not cut)" if pg.get("whole", True) else
                                               "(a saved site page: its head and last 8,000 characters only)"),
         "", "```text", (pg.get("text") or "").replace("```", "'''"),
         "```"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- score

def _counts(j: dict, x_is: str) -> dict | None:
    offs = j.get("offers")
    if not isinstance(offs, list):
        return None
    c = collections.Counter()
    flags = []
    for o in offs:
        if not isinstance(o, dict):
            return None
        xv, yv = str(o.get("X") or "no").lower(), str(o.get("Y") or "no").lower()
        if xv not in G.COVER or yv not in G.COVER:
            return None
        old, new = (xv, yv) if x_is == "old" else (yv, xv)
        c["offers"] += 1
        c["old"] += old == "yes"
        c["new"] += new == "yes"
        flags.append((old == "yes", new == "yes"))
    return dict(offers=c["offers"], old=c["old"], new=c["new"], flags=flags)


def _row_labels(j: dict, ids: dict) -> dict | None:
    rows = j.get("rows")
    if not isinstance(rows, dict):
        return None
    out = {}
    for rid in ids:
        v = rows.get(rid)
        lab = (v or {}).get("label") if isinstance(v, dict) else v
        if lab not in G.ROW_LABELS:
            return None
        out[rid] = lab
    return out


def resolve(d: str, keys: list[dict]) -> dict:
    files = {pth.stem[len("verdicts_"):]: G.read_verdicts(pth)[0] for pth in sorted(Path(d).glob("verdicts_*.jsonl"))}
    adj = files.pop("ADJ", {})
    units, dis, problems = [], [], []
    mcn = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0]))
    for k in keys:
        got = []
        for r in k["readers"]:
            j = files.get(r, {}).get(k["pid"])
            if j is None:
                continue
            labs, cnt = _row_labels(j, k["ids"]), _counts(j, k["x_is"])
            if labs is None or cnt is None:
                problems.append(f"{r}:{k['pid']}: rows or offers missing or malformed")
                continue
            got.append((r, labs, cnt, j))
            for o, n in cnt["flags"]:
                mcn[k["half"]][r][0] += n and not o
                mcn[k["half"]][r][1] += o and not n
                mcn[k["half"]][r][2] += 1
        if len(got) < 2:
            units.append(dict(pid=k["pid"], half=k["half"], venue_id=k.get("venue_id"), status="missing"))
            continue
        (ra, la, ca, ja), (rb, lb, cb, jb) = got
        adj_entry = adj.get(k["pid"])
        alabs = _row_labels(adj_entry, k["ids"]) if adj_entry and isinstance(adj_entry.get("rows"), dict) else None
        acnt = _counts(adj_entry, k["x_is"]) if adj_entry and isinstance(adj_entry.get("offers"), list) else None
        labels, unresolved = {}, False
        for rid in k["ids"]:
            if la[rid] == lb[rid]:
                labels[rid] = la[rid]
            elif alabs and rid in alabs:
                labels[rid] = alabs[rid]
            else:
                unresolved = True
        close = all(abs(ca[f] - cb[f]) <= 1 for f in ("offers", "old", "new"))
        if close:
            cnt = {f: (ca[f] + cb[f]) / 2 for f in ("offers", "old", "new")}
        elif acnt:
            cnt = {f: acnt[f] for f in ("offers", "old", "new")}
        else:
            cnt, unresolved = None, True
        if any(la[r] != lb[r] for r in k["ids"]) or not close:
            dis.append(dict(pid=k["pid"], rows={r: [la[r], lb[r]] for r in k["ids"] if la[r] != lb[r]},
                            offers={ra: ja.get("offers"), rb: jb.get("offers")} if not close else None))
        if unresolved:
            units.append(dict(pid=k["pid"], half=k["half"], venue_id=k.get("venue_id"), status="unresolved"))
            continue
        side = k["ids"]
        u = dict(pid=k["pid"], half=k["half"], venue_id=k.get("venue_id") or k["pid"], status="ok", offers=cnt["offers"],
                 cov_old=cnt["old"], cov_new=cnt["new"])
        for s in ("old", "new"):
            mine = [labels[r] for r, w in side.items() if w in (s, "both")]
            js = [x for x in mine if x != "unjudgeable"]
            u[f"{s}_judged"] = len(js)
            u[f"{s}_ok"] = sum(1 for x in js if x in ACCEPT)
            u[f"{s}_strict"] = sum(1 for x in js if x == "correct")
        units.append(u)
    return dict(units=units, disagreements=dis, problems=problems,
                mcnemar={h: {r: tuple(v) for r, v in x.items()} for h, x in mcn.items()})


def paired(units: list[dict], seed: int = 1) -> dict:
    ok = [u for u in units if u["status"] == "ok"]

    def prec(field):
        def f(us):
            on, od = sum(u["new_" + field] for u in us), sum(u["new_judged"] for u in us)
            oo, odd = sum(u["old_" + field] for u in us), sum(u["old_judged"] for u in us)
            return (on / od - oo / odd) if od and odd else None
        return f

    def cov(us):
        n = sum(u["offers"] for u in us)
        return (sum(u["cov_new"] for u in us) - sum(u["cov_old"] for u in us)) / n if n else None
    # (review of #94) resampled by venue, not by page: two pages of one venue share its rows (and often its offers),
    # so a page bootstrap understates the interval when a venue has several discordant pages; `by_page` is kept to
    # show how much
    venue = lambda u: u.get("venue_id") or u["pid"]  # noqa: E731
    out = dict(pages=len(ok), venues=len({venue(u) for u in ok}), offers=sum(u["offers"] for u in ok),
               offers_per_page=(sum(u["offers"] for u in ok) / len(ok)) if ok else None,
               precision=ST.paired_bootstrap(ok, prec("ok"), seed=seed, cluster=venue),
               precision_strict=ST.paired_bootstrap(ok, prec("strict"), seed=seed, cluster=venue),
               offers_covered=ST.paired_bootstrap(ok, cov, seed=seed, cluster=venue))
    out["by_page"] = {m: ST.paired_bootstrap(ok, f, seed=seed) for m, f in (("precision", prec("ok")),
                                                                           ("offers_covered", cov))}
    for s in ("old", "new"):
        jd = sum(u[f"{s}_judged"] for u in ok)
        out[f"precision_{s}"] = ST.wilson(sum(u[f"{s}_ok"] for u in ok), jd)
        n = sum(u["offers"] for u in ok)
        out[f"covered_{s}"] = (sum(u[f"cov_{s}"] for u in ok) / n) if n else None
    return out


def score(d: str, label_half: str | None = None) -> dict:
    reg = load_registration(d)
    p = Path(d)
    meta = json.load(open(p / "key" / "meta.json"))
    keys = [json.loads(line) for line in open(p / "key" / "key.jsonl") if line.strip()]
    refusals = []
    if meta.get("registration_sha256") != reg["sha256"]:
        refusals.append("the packets were built under another registration")
    if reg["created_at"] > meta["built_at"]:
        refusals.append("the registration is newer than the packets")
    vfiles = sorted(p.glob("verdicts_*.jsonl"))
    reg_t = datetime.fromisoformat(reg["created_at"]).timestamp()
    if any(os.path.getmtime(f) < reg_t for f in vfiles):
        refusals.append("a verdict file is older than the registration")
    res = resolve(d, keys)
    key_sha = G._sha((p / "key" / "key.jsonl").read_bytes())
    ver_sha = hashlib.sha256(b"".join(f.name.encode() + f.read_bytes() for f in vfiles)).hexdigest()
    log = p / "SCORINGS.jsonl"
    prior = [json.loads(line) for line in open(log)] if log.exists() else []
    # (review of #94) only scorings that SHOWED held-out estimates spend the half (a refused scoring shows counts only,
    # below), so "score, adjudicate, score" works even when a reader finished late; entries older than this field
    # count as shown
    shown_before = {(x["key_sha"], x["verdicts_sha"]) for x in prior if x.get("half") == "heldout" and x.get("shown", True)}
    states = shown_before | {(key_sha, ver_sha)}
    builds = {s[0] for s in states}
    halves = {}
    for h in ("tuning", "heldout"):
        halves[h] = paired([u for u in res["units"] if u["half"] == h], seed=reg["seed"])
    held = halves["heldout"]
    tun = {G._canon(u) for u in reg["tuning_urls"]}
    tun_venues = {k.get("venue_id") for k in keys if G._canon(k["url"]) in tun} - {None}
    leaked = [k["pid"] for k in keys if k["half"] == "heldout" and (G._canon(k["url"]) in tun
                                                                   or k.get("venue_id") in tun_venues)]
    if leaked:
        refusals.append(f"held-out pages were tuning pages: {leaked[:5]}")
    if held["pages"] < reg["min_heldout_pages"]:
        refusals.append(f"held-out pages scored {held['pages']} < registered minimum {reg['min_heldout_pages']}")
    if len(builds) > 1:
        refusals.append(f"the held-out half was scored under {len(builds)} builds of the packets (rebuilt after "
                        f"reading): register a fresh held-out sample")
    if len(states) > reg["max_heldout_scorings"]:
        refusals.append(f"the held-out half has been scored in {len(states)} states (> {reg['max_heldout_scorings']} "
                        f"registered): it is spent")
    unresolved = sum(1 for u in res["units"] if u["status"] in ("unresolved", "missing") and u["half"] == "heldout")
    if unresolved:
        refusals.append(f"{unresolved} held-out pages unresolved or missing a reader (adjudicate first)")
    prim = held.get(reg["primary"]) or {}
    gm, gdrop = _guard(reg)
    guard = held.get(gm) or {}
    if refusals:
        verdict = "no verdict (refused)"
    elif prim.get("lo") is None:
        verdict = "inconclusive"
    elif prim["lo"] > reg["adopt_threshold"] and guard.get("lo") is not None and guard["lo"] > -gdrop:
        verdict = "adopt"
    elif prim["hi"] <= reg["adopt_threshold"] or (guard.get("hi") is not None and guard["hi"] < -gdrop):
        verdict = "do not adopt"
    else:
        verdict = "inconclusive"
    with open(log, "a") as f:
        f.write(json.dumps(dict(at=_now(), half="heldout", key_sha=key_sha, verdicts_sha=ver_sha, verdict=verdict,
                                shown=not refusals)) + "\n")
    if res["disagreements"]:
        with open(p / "adjudicate.jsonl", "w") as f:
            for x in res["disagreements"]:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
    # (review of #94) a refused scoring does not show the held-out estimates: reading them and then fixing what made
    # the scoring refused (more pages, a rebuild) is the peeking the registration exists to stop. Counts only.
    shown = held if not refusals else dict(pages=held["pages"], venues=held.get("venues"), offers=held["offers"],
                                           withheld="refused: held-out estimates are not shown")
    # McNemar per reader on the held-out offers only. Offers are treated as independent, which they are not (one page
    # holds several), so its p is too small; it is a reader-level cross-check, never the verdict.
    mc = {r: dict(new_only=b, old_only=c, offers=n, discordant_share=(b + c) / n if n else None,
                  p=ST.mcnemar_exact(b, c)) for r, (b, c, n) in (res["mcnemar"].get("heldout") or {}).items()}
    out = dict(name=reg["name"], primary=reg["primary"], verdict=verdict, refusals=refusals, heldout=shown,
               tuning=halves["tuning"], mcnemar_heldout_per_reader=None if refusals else mc,
               observed=dict(offers_per_page=held.get("offers_per_page"),
                             discordant_share=(sum(x["new_only"] + x["old_only"] for x in mc.values())
                                               / max(1, sum(x["offers"] for x in mc.values()))) if mc else None,
                             note="use these as --per-page and --discordant in the next registration")
               if not refusals else None,
               heldout_scorings=len(shown_before | ({(key_sha, ver_sha)} if not refusals else set())),
               disagreements=len(res["disagreements"]), problems=res["problems"][:20],
               registration=dict(min_heldout_pages=reg["min_heldout_pages"], adopt_threshold=reg["adopt_threshold"],
                                 guard_metric=gm, guard_max_drop=gdrop))
    if label_half == "tuning":
        out["tuning_units"] = [u for u in res["units"] if u["half"] == "tuning"]
    return out


# ---------------------------------------------------------------- CLI

def add_parser(sub) -> None:
    x = sub.add_parser("eval-ab", help="(2026-11-30, atlas/eval_ab.py) a change test: register (before reading), build "
                                       "paired blind packets from two copies, score with a paired test; store-only")
    s = x.add_subparsers(dest="ab_cmd", required=True)
    r = s.add_parser("register")
    r.add_argument("--dir", required=True)
    r.add_argument("--name", required=True)
    r.add_argument("--hypothesis", required=True)
    r.add_argument("--primary", choices=PRIMARY, required=True)
    r.add_argument("--min-effect", type=float, required=True, help="the gain the test is powered for (0.05 = 5 points)")
    r.add_argument("--adopt-threshold", type=float, default=0.0, help="the primary difference's lower bound must exceed it")
    r.add_argument("--discordant", type=float, default=0.3, help="expected share of offers covered by one side only")
    r.add_argument("--baseline", type=float, default=0.85, help="expected old-side precision (precision primary)")
    r.add_argument("--alpha", type=float, default=0.05)
    r.add_argument("--power", type=float, default=0.8)
    r.add_argument("--per-page", type=float, default=None, help="offers (or rows) per page")
    r.add_argument("--design-effect", type=float, default=1.5)
    r.add_argument("--max-precision-drop", type=float, default=0.02)
    r.add_argument("--tuning-urls", default=None, help="file: pages used while developing the change, one per line")
    r.add_argument("--heldout-share", type=float, default=0.5)
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--max-heldout-scorings", type=int, default=2, help="2 = before and after adjudication")
    r.add_argument("--max-coverage-drop", type=float, default=0.02,
                   help="guard for a precision primary: offers covered may not fall by more")
    b = s.add_parser("build")
    b.add_argument("--dir", required=True)
    b.add_argument("--old-db", required=True)
    b.add_argument("--new-db", required=True)
    b.add_argument("--asof", required=True, help="ISO time: states and texts as of it")
    b.add_argument("--pages", type=int, default=None, help="default: min held-out pages / held-out share")
    b.add_argument("--readers", type=int, default=12)
    c = s.add_parser("score")
    c.add_argument("--dir", required=True)
    c.add_argument("--show-tuning", action="store_true", help="also list the tuning half's pages (free to read)")


def cli(a) -> int:
    if a.ab_cmd == "register":
        urls = [u.strip() for u in open(a.tuning_urls)] if a.tuning_urls else []
        body = register(a.dir, a.name, a.hypothesis, a.primary, a.min_effect, a.adopt_threshold, a.discordant,
                        a.baseline, a.alpha, a.power, a.per_page, a.design_effect, a.max_precision_drop,
                        [u for u in urls if u], a.heldout_share, a.seed, a.max_heldout_scorings,
                        max_coverage_drop=a.max_coverage_drop)
        print(json.dumps(dict(registered=str(Path(a.dir) / "REGISTRATION.json"), power=body["power"],
                              min_heldout_pages=body["min_heldout_pages"],
                              pages_to_build=math.ceil(body["min_heldout_pages"] / body["heldout_share"])), indent=1))
        return 0
    if a.ab_cmd == "build":
        print(json.dumps(build(a.dir, a.old_db, a.new_db, a.asof, a.pages, a.readers), indent=1))
        return 0
    print(json.dumps(score(a.dir, "tuning" if a.show_tuning else None), indent=1, default=str))
    return 0
