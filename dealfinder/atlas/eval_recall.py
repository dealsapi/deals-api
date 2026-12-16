"""Recall in the change test (2026-12-04; docs/eval/README.md "Change test", docs/DECISIONS.md "Serving stored rows").

Why: the retirement and hold rules of 2026-11-29 / 11-30 were adopted on served precision alone. Over the same days
the black-box recall benchmark fell from 128 to 110 of 201, and nobody looked until 12-04
(docs/RECALL-2026-12-04.md). A serving, hold, retirement or refresh rule is now scored on both: the blind precision
read (atlas/eval_ab.py) and this paired recall comparison on the two black-box truth sets (the 201-deal benchmark of
2026-11-17 and the fresh 84-deal sample of 2026-12-04; both live in the audit folder, outside the repo, and are never
read by anything that writes the store).

Input: the `results-<label>.json` files the recall runner writes (`run_recall_fast.py` in the audit folder's
`recall/` and `recall/fresh-2026-12-04/`; `ops/recall_measure.sh` runs both against a server on a copy), one per
truth set and side. A deal counts as found when its `best` is "found-exact" (the same deal returned for any of the
three asks at a moment it is on).

What counts as a truth deal (the owner's decision of 2026-12-04, docs/DECISIONS.md "Owner decisions", item 1): a
happy hour with stated days and hours but no price is not a deal and not a recall miss. `--exclude` names the file
listing those truth deals (the audit folder's `recall/times-only-happy-hours-2026-12-04.json`: 32 of the 285, each
read by hand; a truth deal with no price list that states a discount or a freebie is a deal and stays). The
headline is recall without them; recall over every truth deal is printed beside it, for comparison with runs before
12-04. Without `--exclude` only the latter is printed, marked as the old definition.

Output per truth set and pooled: found before and after, the deals lost and gained, the paired difference with a
95% interval from a bootstrap that resamples venues (a venue's deals stand or fall together), and a verdict in the
gate's words: improved (the interval is above zero), worse (below zero), not improved (it rules out a gain of
`min_effect`), else inconclusive. `guard_holds` is the change test's recall guard: the difference's lower bound is
not below minus `max_drop`. Verdict and guard are the headline's. The two sides must hold the same truth deals (a
run cut short is refused, not compared on what it has). Exit code: 0, 1 when the pooled guard fails, 2 on bad input.

No model, no network, no store: it reads result files only."""
from __future__ import annotations

import json
import random

FOUND = "found-exact"
MIN_EFFECT = 0.02       # the smallest gain worth calling a gain (the gate's figure for a share)
MAX_DROP = 0.02         # the recall guard: a change may not lose more than this (lower bound of the difference)
BOOT_REPS = 4000


def load(path: str) -> dict[str, dict]:
    """{tid: {found, venue key, city}} of one results file."""
    with open(path) as f:
        j = json.load(f)
    rows = j.get("results") if isinstance(j, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{path}: no `results` list (not a recall runner's results file, or an empty run)")
    out = {}
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("tid"), str):
            raise ValueError(f"{path}: a result with no `tid`")
        if r["tid"] in out:
            raise ValueError(f"{path}: truth deal {r['tid']} is listed twice")
        out[r["tid"]] = {"found": r.get("best") == FOUND, "venue": (r.get("point"), r.get("venue")),
                         "city": r.get("city"), "tid": r["tid"]}
    return out


def load_exclude(path: str | None) -> set[str]:
    """The truth deals left out of the headline: a JSON list of ids, or an object whose `exclude` is a list or an
    object keyed by id (the audit folder's times-only-happy-hours file). Empty without a path."""
    if not path:
        return set()
    with open(path) as f:
        j = json.load(f)
    if isinstance(j, dict):
        j = j.get("exclude", j)
    if not isinstance(j, (list, dict)) or not all(isinstance(x, str) for x in j):
        raise ValueError(f"{path}: expected a list of truth ids, or an object with `exclude`")
    return set(j)


def paired(old: dict[str, dict], new: dict[str, dict], seed: int = 20261204, reps: int = BOOT_REPS) -> dict:
    """The paired comparison of one truth set (or several pooled: pass merged dicts with distinct tids). Pure."""
    tids = sorted(set(old) & set(new))
    n = len(tids)
    if not n:
        return {"n": 0}
    by: dict = {}
    for t in tids:
        by.setdefault(old[t]["venue"], []).append((int(old[t]["found"]), int(new[t]["found"])))
    vs = list(by.values())
    rng = random.Random(seed)
    diffs = []
    for _ in range(reps):
        s = [rng.choice(vs) for _ in vs]
        m = sum(len(x) for x in s)
        diffs.append(sum(b - a for x in s for a, b in x) / m if m else 0.0)
    diffs.sort()
    lo, hi = diffs[int(0.025 * reps)], diffs[min(reps - 1, int(0.975 * reps))]
    fo, fn = sum(old[t]["found"] for t in tids), sum(new[t]["found"] for t in tids)
    return {"n": n, "venues": len(vs), "found_old": fo, "found_new": fn, "recall_old": round(fo / n, 4),
            "recall_new": round(fn / n, 4), "diff": round((fn - fo) / n, 4), "ci95": [round(lo, 4), round(hi, 4)],
            "lost": [t for t in tids if old[t]["found"] and not new[t]["found"]],
            "gained": [t for t in tids if not old[t]["found"] and new[t]["found"]]}


def verdict(p: dict, min_effect: float = MIN_EFFECT, max_drop: float = MAX_DROP) -> dict:
    """improved | worse | not improved | inconclusive, and the recall guard. Pure."""
    if not p.get("n"):
        return {"verdict": "no deals in common", "guard_holds": False}
    lo, hi = p["ci95"]
    v = "improved" if lo > 0 else "worse" if hi < 0 else "not improved" if hi <= min_effect else "inconclusive"
    return {"verdict": v, "guard_holds": lo >= -max_drop}


def _both(o: dict, n: dict, exclude: set[str], min_effect: float, max_drop: float) -> dict:
    """The headline (without the excluded truth deals) and `all_truth` (every truth deal) of one pairing."""
    keep = lambda d: {t: v for t, v in d.items() if v["tid"] not in exclude}       # noqa: E731
    h = paired(keep(o), keep(n))
    a = paired(o, n)
    return {**h, **verdict(h, min_effect, max_drop), "excluded": sum(1 for v in o.values() if v["tid"] in exclude),
            "all_truth": {**a, **verdict(a, min_effect, max_drop)}}


def compare(old_files: list[str], new_files: list[str], min_effect: float = MIN_EFFECT,
            max_drop: float = MAX_DROP, exclude: set[str] | None = None) -> dict:
    """One entry per truth set (old_files[i] against new_files[i]) and `pooled` over all of them. Each carries the
    headline numbers (truth deals in `exclude` left out) and, under `all_truth`, the same over every truth deal."""
    if len(old_files) != len(new_files) or not old_files:
        raise ValueError("give the same number of --old and --new result files, in the same order")
    exclude = set(exclude or ())
    out = {"sets": [], "min_effect": min_effect, "max_drop": max_drop,
           "definition": "without the excluded truth deals" if exclude else
           "every truth deal (the definition before 2026-12-04: no exclusion list given)"}
    po: dict = {}
    pn: dict = {}
    seen: set[str] = set()
    for i, (a, b) in enumerate(zip(old_files, new_files)):
        o, n = load(a), load(b)
        if set(o) != set(n):
            # (review of #121) a truth deal one side did not ask is not "no change": comparing the rest printed
            # "improved" for a run cut short. Both sides answer the same truth set, or nothing is compared
            raise ValueError(f"{a} and {b} do not hold the same truth deals ({len(set(o) - set(n))} only in the old "
                             f"file, {len(set(n) - set(o))} only in the new): run both sides on the whole set")
        seen |= set(o)
        out["sets"].append({"old": a, "new": b, **_both(o, n, exclude, min_effect, max_drop)})
        po.update({(i, t): dict(v, venue=(i,) + tuple(v["venue"])) for t, v in o.items()})
        pn.update({(i, t): dict(v, venue=(i,) + tuple(v["venue"])) for t, v in n.items()})
    out["pooled"] = _both(po, pn, exclude, min_effect, max_drop)
    out["excluded_unknown"] = sorted(exclude - seen)       # ids in the list that no result file has (a typo, a set
    return out                                              # not given): printed, never silently dropped


def _line(s: dict) -> str:
    return (f"found {s['found_old']}/{s['n']} ({s['recall_old']:.1%}) -> {s['found_new']}/{s['n']} "
            f"({s['recall_new']:.1%}); difference {s['diff']:+.1%} [{s['ci95'][0]:+.1%}, {s['ci95'][1]:+.1%}]")


def text(c: dict) -> str:
    L = [f"recall, {c['definition']}"]
    for s in c["sets"] + [dict(c["pooled"], old="pooled", new="")]:
        if not s.get("n"):
            L.append(f"{s['old']}: no deals in common")
            continue
        L.append(f"{s['old']} -> {s['new']}".rstrip(" ->"))
        L.append(f"  {_line(s)} (venues resampled, {s['venues']} venues): {s['verdict']}; recall guard "
                 f"{'holds' if s['guard_holds'] else 'FAILS'} (max drop {c['max_drop']:.0%})")
        if s.get("excluded"):
            a = s["all_truth"]
            L.append(f"  every truth deal, {s['excluded']} excluded ones included (the definition before 2026-12-04): "
                     f"{_line(a)}: {a['verdict']}")
        if s.get("old") != "pooled" and (s["lost"] or s["gained"]):
            L.append(f"  lost {len(s['lost'])}: {' '.join(s['lost'])}")
            L.append(f"  gained {len(s['gained'])}: {' '.join(s['gained'])}")
    if c.get("excluded_unknown"):
        L.append(f"WARNING: {len(c['excluded_unknown'])} excluded ids are in no result file: "
                 f"{' '.join(c['excluded_unknown'][:10])}")
    return "\n".join(L)


def add_parser(sub) -> None:
    x = sub.add_parser("eval-recall", help="(2026-12-04, atlas/eval_recall.py) the change test's recall half: the "
                                           "recall runner's results-<label>.json of the old and the new side, paired "
                                           "by deal, with a venue bootstrap and the gate's verdicts; reads files only")
    x.add_argument("--old", required=True, help="results file(s) of the old side, comma-separated, one per truth set")
    x.add_argument("--new", required=True, help="results file(s) of the new side, in the same order")
    x.add_argument("--exclude", default=None,
                   help="JSON file of truth ids left out of the headline (the audit folder's "
                        "recall/times-only-happy-hours-2026-12-04.json: happy hours with times and no price, not "
                        "deals by the owner's decision); recall over every truth deal is printed beside it")
    x.add_argument("--min-effect", type=float, default=MIN_EFFECT)
    x.add_argument("--max-drop", type=float, default=MAX_DROP)
    x.add_argument("--out", default=None, help="write the whole comparison to this JSON file")


def cli(a) -> int:
    for v in (a.min_effect, a.max_drop):
        if not 0 <= v < 1:
            print(json.dumps({"error": "--min-effect and --max-drop are shares (0.02 for 2 points)"}))
            return 2
    try:
        c = compare([x for x in a.old.split(",") if x], [x for x in a.new.split(",") if x], a.min_effect, a.max_drop,
                    load_exclude(a.exclude))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as ex:
        print(json.dumps({"error": str(ex)}))
        return 2
    if not c["pooled"].get("n"):
        print(json.dumps({"error": "no truth deal left to compare (every one excluded?)"}))
        return 2
    if a.out:
        with open(a.out, "w") as f:
            json.dump(c, f, indent=1)
    print(text(c))
    return 0 if c["pooled"]["guard_holds"] else 1
