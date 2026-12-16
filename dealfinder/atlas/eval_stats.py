"""Statistics for the blind-read evaluation (2026-11-30; docs/eval/README.md, docs/DECISIONS.md "Evaluation gate v2").

Pure functions, standard library only, deterministic (every resampling takes a seed). Used by atlas/eval_gate.py (the
daily gate) and atlas/eval_ab.py (change tests). No model, no network, no database.

  wilson            Wilson score interval of one proportion
  strat_prop        stratified (population-weighted) proportion with its normal standard error
  strat_bootstrap   percentile interval of any statistic of stratified units (resampled within each stratum)
  strat_boot_means  the same with the finite-population correction (Rao-Wu rescaling), for statistics of stratum means
  paired_bootstrap  percentile interval of a statistic of paired units (pages), resampled as units or as clusters
  kappa             Cohen's kappa of two readers' labels on the same items (with raw agreement)
  mcnemar_exact     two-sided exact McNemar p from the discordant counts
  n_paired          pairs needed for a paired test of proportions (Connor 1987)
  n_two_prop        units per arm for a difference of two proportions
  mde_two_prop      smallest difference two independent samples of these sizes detect
  compare           improved / not improved / inconclusive for a difference with its interval
"""
from __future__ import annotations

import collections
import math
import random
from statistics import NormalDist

Z95 = 1.959963984540054


def z(q: float) -> float:
    return NormalDist().inv_cdf(q)


def wilson(k: float, n: float, zz: float = Z95) -> tuple[float | None, float | None, float | None]:
    """(p, lo, hi) of k successes in n; (None, None, None) when n is 0."""
    if not n:
        return (None, None, None)
    p = k / n
    d = 1 + zz * zz / n
    c = (p + zz * zz / (2 * n)) / d
    h = zz * math.sqrt(p * (1 - p) / n + zz * zz / (4 * n * n)) / d
    return (p, max(0.0, c - h), min(1.0, c + h))


def strat_prop(strata: list[tuple[float, float, float]]) -> tuple[float | None, float | None]:
    """(estimate, standard error) of a proportion over strata given as (population N_h, successes k_h, judged n_h).
    Strata with n_h = 0 are left out (their weight is spread over the others). With a finite-population correction."""
    use = [(N, k, n) for N, k, n in strata if n]
    tot = sum(N for N, _, _ in use)
    if not tot:
        return (None, None)
    est = sum(N * k / n for N, k, n in use) / tot
    var = 0.0
    for N, k, n in use:
        p = k / n
        fpc = max(0.0, 1 - n / N) if N else 0.0
        var += (N / tot) ** 2 * fpc * p * (1 - p) / (n - 1 if n > 1 else 1)
    return (est, math.sqrt(var))


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if not xs:
        return float("nan")
    i = q * (len(xs) - 1)
    lo, hi = int(math.floor(i)), int(math.ceil(i))
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def strat_bootstrap(units: dict, stat, reps: int = 2000, seed: int = 1) -> dict:
    """Percentile 95% interval of stat(units) where units = {stratum: [unit, ...]}; each replicate resamples every
    stratum with replacement at its own size. Returns {est, lo, hi, se} (None when the statistic is undefined)."""
    est = stat(units)
    if est is None:
        return {"est": None, "lo": None, "hi": None, "se": None}
    rnd = random.Random(seed)
    keys = sorted(units)
    vals = []
    for _ in range(reps):
        s = {k: [rnd.choice(units[k]) for _ in units[k]] if units[k] else [] for k in keys}
        v = stat(s)
        if v is not None:
            vals.append(v)
    if not vals:
        return {"est": est, "lo": None, "hi": None, "se": None}
    m = sum(vals) / len(vals)
    se = math.sqrt(sum((v - m) ** 2 for v in vals) / max(1, len(vals) - 1))
    return {"est": est, "lo": _pct(vals, 0.025), "hi": _pct(vals, 0.975), "se": se}


def paired_bootstrap(units: list, stat, reps: int = 4000, seed: int = 1, cluster=None) -> dict:
    """Percentile 95% interval of stat(units) for paired units (each unit carries both arms), resampled as units, or,
    with `cluster` (a function unit -> cluster key, e.g. the venue), resampled as whole clusters (review of #94: two
    pages of one venue share its rows and are not independent)."""
    if cluster is None:
        return strat_bootstrap({"all": list(units)}, lambda u: stat(u["all"]), reps=reps, seed=seed)
    groups = collections.defaultdict(list)
    for u in units:
        groups[cluster(u)].append(u)
    cl = [groups[k] for k in sorted(groups, key=str)]
    return strat_bootstrap({"all": cl}, lambda s: stat([u for c in s["all"] for u in c]), reps=reps, seed=seed)


def strat_boot_means(units: dict, pops: dict, stat, reps: int = 2000, seed: int = 1) -> dict:
    """(review of #94) Stratified bootstrap with the finite-population correction: the Rao-Wu (1988, JASA 83:231)
    rescaling bootstrap for a sample drawn without replacement in each stratum.

    units = {stratum: [tuple of numbers, ...]}, pops = {stratum: N_h}; stat({stratum: mean tuple}) -> number or None.
    Every statistic of the gate (a weighted proportion, a scaled total, a ratio of two weighted totals) is a function
    of the stratum means, so this replaces strat_bootstrap there. Each replicate draws m_h = n_h - 1 units with
    replacement in each stratum and rescales its mean: mean_h + sqrt(1 - f_h) (mean*_h - mean_h), f_h = n_h / N_h.
    For a linear statistic the bootstrap variance is then exactly sum W_h^2 (1 - f_h) s_h^2 / n_h; a census stratum
    (n_h = N_h) adds no variance, which the plain bootstrap overstated (C:parser 24 of 24 and T:pageset 70 of 80 on
    2026-11-30). A stratum with one unit adds none either (no estimate of its spread; listed in `single_unit`)."""
    means = {}
    for h, us in units.items():
        if us:
            k = len(us[0])
            means[h] = tuple(sum(u[i] for u in us) / len(us) for i in range(k))
    est = stat(means)
    if est is None:
        return {"est": None, "lo": None, "hi": None, "se": None}
    rnd = random.Random(seed)
    keys = sorted(means)
    lam = {}
    for h in keys:
        n, N = len(units[h]), pops.get(h) or len(units[h])
        f = min(1.0, n / N) if N else 1.0
        lam[h] = math.sqrt(max(0.0, 1 - f)) if n > 1 else 0.0
    vals = []
    for _ in range(reps):
        rep = {}
        for h in keys:
            us, m = units[h], means[h]
            if lam[h] == 0.0:
                rep[h] = m
                continue
            draw = [us[rnd.randrange(len(us))] for _ in range(len(us) - 1)]
            rep[h] = tuple(m[i] + lam[h] * (sum(u[i] for u in draw) / len(draw) - m[i]) for i in range(len(m)))
        v = stat(rep)
        if v is not None:
            vals.append(v)
    if not vals:
        return {"est": est, "lo": None, "hi": None, "se": None}
    mu = sum(vals) / len(vals)
    se = math.sqrt(sum((v - mu) ** 2 for v in vals) / max(1, len(vals) - 1))
    return {"est": est, "lo": _pct(vals, 0.025), "hi": _pct(vals, 0.975), "se": se,
            "single_unit": sorted(h for h in keys if len(units[h]) == 1)}


def kappa(pairs: list[tuple[str, str]]) -> dict:
    """{n, agree, raw, kappa} of two readers' labels on the same items. kappa is None when it is undefined (one label
    only on both sides: chance agreement 1)."""
    n = len(pairs)
    if not n:
        return {"n": 0, "agree": 0, "raw": None, "kappa": None}
    agree = sum(1 for a, b in pairs if a == b)
    po = agree / n
    labels = sorted({x for p in pairs for x in p})
    pe = sum((sum(1 for a, _ in pairs if a == lab) / n) * (sum(1 for _, b in pairs if b == lab) / n) for lab in labels)
    k = None if abs(1 - pe) < 1e-12 else (po - pe) / (1 - pe)
    return {"n": n, "agree": agree, "raw": po, "kappa": k}


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p: discordant pairs b (only the new arm right) and c (only the old arm right)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def n_paired(delta: float, discordant: float, alpha: float = 0.05, power: float = 0.8) -> int:
    """Pairs needed to detect a paired difference `delta` (p_new_only - p_old_only) when the discordant share is
    `discordant` (Connor 1987, Biometrics 43:207): n = (z_a/2 sqrt(psi) + z_b sqrt(psi - delta^2))^2 / delta^2."""
    if delta <= 0 or discordant <= 0 or delta * delta >= discordant:
        raise ValueError("need 0 < delta and delta^2 < discordant share")
    za, zb = z(1 - alpha / 2), z(power)
    return math.ceil((za * math.sqrt(discordant) + zb * math.sqrt(discordant - delta * delta)) ** 2 / delta ** 2)


def n_two_prop(p1: float, p2: float, alpha: float = 0.05, power: float = 0.8) -> int:
    """Units per arm to tell p1 from p2 with two independent samples (normal approximation)."""
    d = abs(p2 - p1)
    if d <= 0:
        raise ValueError("p1 and p2 must differ")
    za, zb = z(1 - alpha / 2), z(power)
    return math.ceil((za + zb) ** 2 * (p1 * (1 - p1) + p2 * (1 - p2)) / d ** 2)


def mde_two_prop(p: float, n1: float, n2: float, alpha: float = 0.05, power: float = 0.8) -> float | None:
    """Smallest difference from a rate p that two independent samples of n1 and n2 detect (normal approximation)."""
    if not n1 or not n2:
        return None
    return (z(1 - alpha / 2) + z(power)) * math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))


def diff_interval(new: dict, old: dict) -> dict | None:
    """Difference new - old of two independent estimates {est, se} with a normal 95% interval."""
    if not new or not old or new.get("est") is None or old.get("est") is None or new.get("se") is None \
            or old.get("se") is None:
        return None
    d = new["est"] - old["est"]
    se = math.sqrt(new["se"] ** 2 + old["se"] ** 2)
    return {"diff": d, "lo": d - Z95 * se, "hi": d + Z95 * se, "se": se}


def compare(diff: dict | None, higher_better: bool, min_effect: float) -> dict:
    """The verdict on one difference (new - old) with its 95% interval:
      improved      the interval excludes zero on the good side
      not improved  the interval rules out a gain of at least `min_effect` (this includes a significant loss,
                    flagged worse=True)
      inconclusive  otherwise: the interval holds zero and a gain of at least `min_effect`
    `min_effect` is in the metric's own units (0.02 = 2 points for a proportion)."""
    if diff is None:
        return {"verdict": "inconclusive", "why": "no interval (missing on one side)"}
    lo, hi = (diff["lo"], diff["hi"]) if higher_better else (-diff["hi"], -diff["lo"])
    if lo > 0:
        return {"verdict": "improved", "worse": False}
    if hi < min_effect:
        return {"verdict": "not improved", "worse": hi < 0}
    return {"verdict": "inconclusive", "worse": False}
