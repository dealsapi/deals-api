"""The carried-deal audit (`jobs carried-audit`; docs/DECISIONS.md 2026-12-10 "Carried-deal audit").

The morning refresh confirms a deal with no text check when its page hashes the same as the read that last found it
(or answers 304): `carried`. The hash is blind to what watch.normalise drops (footer, nav, iframes, selects, junk
tokens) and to a block that moves or repeats, while the quote matcher reads the whole page. So a deal whose terms
changed in a part the hash ignores is still confirmed every morning. This job measures how often that is wrong:

1. **Sample**: N (default 100) seeded random active, served (tier confirmed / stated) venue deals whose refresh link
   says `carried` / `present`.
2. **Read fresh**, unconditional, through `watch.fetch` -> `verify._get` (honest User-Agent, robots.txt on every hop,
   per-host pace, shared rest file, `watch.rest_skip`). Refused / failed / thin reads are reported, left out of the rate.
3. **Two checks per deal**: the refresh's own full matcher (`refresh.judge_deal` on the whole page, as a changed page
   is judged) and a blind model read (`claude -p`, subscription): the page text with footer and nav kept
   (`refresh.verdict_blocks`) and the stored offer, never told it was carried or what the matcher said. The reader
   answers same / changed / absent / unclear.
4. **Report**: stale = blind `changed` or `absent`; rate with a Wilson 95% interval, split by whether the page still
   hashes as stored (the blind spot proper) or changed since the last refresh read (the next run decides).

Writes nothing to the store. Output: <out>/carried-audit-<day>.jsonl (+ .md)."""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from pathlib import Path

from . import plain, refresh, store, verify, watch
from .refresh_audit import wilson

N = 100
PAGE_CHARS = 24_000

SAMPLE_SQL = ("SELECT d.deal_id, r.url, r.page_hash, r.confirmed_at, d.venue_id, w.changed_at, w.page_hash AS w_hash "
              "FROM deal_refresh r JOIN deals d USING(deal_id) JOIN deal_tier t USING(deal_id) "
              "LEFT JOIN page_watch w ON w.url=r.url "
              "WHERE r.how='carried' AND r.verdict='present' AND r.blocked IS NULL AND d.status='active' "
              "AND d.scope='venue' AND t.tier IN ('confirmed','stated') ORDER BY d.deal_id")

PROMPT = """You check a restaurant or bar's own web page for one offer. Today is {today}.

Venue: {venue}
Page: {url}

The offer as we have it stored:
{offer}

Read the page text below and answer:
- "same": the page states this offer now, with the same terms (price, items, days, hours) as stored. Minor wording \
differences do not matter; a stored field that is missing ("no hours stored") is not a difference.
- "changed": the page states this offer but at least one stored term differs (another price, other days or hours, \
other items), or the page dates it as over.
- "absent": the page does not state this offer.
- "unclear": the text is not enough to tell (cut off, garbled).
Quote the page words you rely on (empty if absent) and say in one line what differs, if anything.

PAGE TEXT:
{text}
"""

SCHEMA = {"type": "object",
          "properties": {"verdict": {"type": "string", "enum": ["same", "changed", "absent", "unclear"]},
                         "quote": {"type": "string"}, "note": {"type": "string"}},
          "required": ["verdict", "quote", "note"]}


def sample(con, n: int = N, seed: int = 20261210) -> tuple[list[dict], int]:
    rows = [dict(r) for r in con.execute(SAMPLE_SQL)]
    rng = random.Random(seed)
    return rng.sample(rows, min(n, len(rows))), len(rows)


def page_excerpt(raw: str, quote: str | None, limit: int = PAGE_CHARS) -> str:
    """The page's visible blocks with footer and nav kept; a long page is cut to a window around the stored quote's
    words (else its start), so the reader sees the place the offer was found."""
    looks_html = "<" in (raw or "")[:5000] and "</" in (raw or "")[:200_000]
    text = "\n".join(refresh.verdict_blocks(raw)) if looks_html else (raw or "")
    if len(text) <= limit:
        return text
    pos = -1
    q = verify._fold(quote or "")
    for k in (q[:60], q[:30], " ".join(q.split()[:3])):
        if k and (pos := text.lower().find(k)) >= 0:
            break
    start = max(0, pos - limit // 2) if pos >= 0 else 0
    return text[start:start + limit]


def blind_read(deal: dict, venue: str, url: str, raw: str, quote: str | None, model: str = "sonnet") -> dict:
    from .. import llm
    prompt = PROMPT.format(today=datetime.now(timezone.utc).strftime("%A %Y-%m-%d"), venue=venue, url=url,
                           offer=refresh._offer_line(1, deal).replace("[o1] ", ""),
                           text=page_excerpt(raw, quote))
    try:
        return llm.extract(prompt, SCHEMA, model=model, timeout=240, offpath=True)
    except Exception as ex:  # noqa: BLE001 - no read: unclear
        return {"verdict": "unclear", "quote": "", "note": f"error {type(ex).__name__}: {str(ex)[:120]}"}


def run(con, n: int = N, seed: int = 20261210, out_dir: str | None = None, read: bool = True,
        parallel: int = 4) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    picked, pool = sample(con, n, seed)
    got = watch.fetch([{"url": u, "etag": None, "last_modified": None} for u in dict.fromkeys(p["url"] for p in picked)],
                      skip=watch.rest_skip(con), net_cap=None, net_count={})
    work = []
    for p in picked:
        d = dict(con.execute("SELECT d.*, (SELECT e.quote FROM evidence e WHERE e.deal_id=d.deal_id AND e.url=?) "
                             "AS r_quote FROM deals d WHERE deal_id=?", (p["url"], p["deal_id"])).fetchone())
        v = con.execute("SELECT name FROM venues WHERE venue_id=?", (d.get("venue_id"),)).fetchone()
        p["venue"], p["title"], p["quote"] = (v[0] if v else "?"), d.get("title"), d.get("r_quote")
        g = got.get(p["url"]) or {"status": 0, "error": "not fetched"}
        raw = g.get("text") if g.get("status") == 200 else None
        blocks = watch.normalise(raw) if raw else []
        if not raw or g.get("cut") or sum(len(b) for b in blocks) < watch.MIN_CHARS:
            p["readable"] = False
            p["why_unread"] = ("refused" if g.get("refused") else "skipped" if g.get("skipped") else
                               "cut" if g.get("cut") else "failed" if not raw else "thin")
            p["error"] = (g.get("error") or "")[:120]
            continue
        p["readable"] = True
        p["hash_now"] = watch.page_hash(blocks)
        p["same_hash"] = p["hash_now"] == p["page_hash"]
        text = verify.page_text(raw)
        ok, how, reason = refresh.judge_deal(d, d.get("r_quote"), raw, text, verify._tight(text), "\n".join(blocks),
                                             None, refresh.fields_on_page(
                                                 refresh.lineage.fields_for(con, [d["deal_id"]]), p["url"]).get(d["deal_id"]))
        p["matcher"] = {"present": ok, "how": how, "reason": reason}
        work.append((p, d, raw))
    if read:
        with ThreadPoolExecutor(max_workers=parallel) as ex:
            for p, b in zip([w[0] for w in work],
                            ex.map(lambda w: blind_read(w[1], w[0]["venue"], w[0]["url"], w[2], w[1].get("r_quote")),
                                   work)):
                p["blind"] = b
    s = summarise(picked, pool)
    day = store.now_iso()[:10]
    folder = Path(out_dir) if out_dir else Path(store.DB).parent / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"carried-audit-{day}"
    with open(str(stem) + ".jsonl", "w") as f:
        for p in picked:
            f.write(json.dumps(p, default=str) + "\n")
    Path(str(stem) + ".md").write_text(report_md(s, picked))
    s["files"] = [str(stem) + ".jsonl", str(stem) + ".md"]
    return s


def stale(p: dict) -> bool | None:
    b = (p.get("blind") or {}).get("verdict")
    return None if b in (None, "unclear") else b in ("changed", "absent")


def summarise(picked: list[dict], pool: int) -> dict:
    read = [p for p in picked if p.get("readable")]
    judged = [p for p in read if stale(p) is not None]
    k = sum(1 for p in judged if stale(p))
    out = {"pool": pool, "sampled": len(picked), "readable": len(read), "judged": len(judged), "stale": k,
           "stale_rate": round(k / len(judged), 4) if judged else None, "ci95": wilson(k, len(judged)),
           "unread": {}, "blind": {}, "matcher_absent": sum(1 for p in read if not p["matcher"]["present"])}
    for p in picked:
        if not p.get("readable"):
            out["unread"][p["why_unread"]] = out["unread"].get(p["why_unread"], 0) + 1
        elif p.get("blind"):
            v = p["blind"]["verdict"]
            out["blind"][v] = out["blind"].get(v, 0) + 1
    for tag, sub in (("same_hash", [p for p in judged if p.get("same_hash")]),
                     ("hash_changed", [p for p in judged if not p.get("same_hash")])):
        ks = sum(1 for p in sub if stale(p))
        out[tag] = {"n": len(sub), "stale": ks, "ci95": wilson(ks, len(sub))}
    # agreement of the refresh's own full matcher with the blind read
    out["matcher_vs_blind"] = {f"{'present' if p['matcher']['present'] else 'absent'}/{p['blind']['verdict']}": 0
                               for p in judged}
    for p in judged:
        out["matcher_vs_blind"][f"{'present' if p['matcher']['present'] else 'absent'}/{p['blind']['verdict']}"] += 1
    return out


def report_md(s: dict, picked: list[dict]) -> str:
    lo, hi = s["ci95"]
    pct = (lambda x: "n/a" if x is None else f"{100 * x:.1f}%")
    lines = [f"# Carried-deal audit {store.now_iso()[:10]}", "",
             f"Pool {s['pool']} carried served deals; sampled {s['sampled']}, readable {s['readable']}, "
             f"judged {s['judged']}. **Stale {s['stale']}/{s['judged']} = {pct(s['stale_rate'])} "
             f"(Wilson 95% {pct(lo)}-{pct(hi)})**.", "",
             f"- unread: {s['unread']}", f"- blind verdicts: {s['blind']}",
             f"- page still hashes as stored: {s['same_hash']}", f"- page changed since: {s['hash_changed']}",
             f"- refresh's full matcher vs blind: {s['matcher_vs_blind']}", "", "## Not same", ""]
    for p in picked:
        b = p.get("blind") or {}
        if p.get("readable") and b.get("verdict") != "same":
            lines.append(f"- {p['deal_id']} {p['venue']} | {p['title']} | {p['url']} | blind {b.get('verdict')}: "
                         f"{b.get('note', '')[:200]} | matcher {p['matcher']} | same_hash {p.get('same_hash')}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------ the re-check
# (2026-12-10) the audit's stale rows were all wrong terms from the first read (the quote is on the page word for word,
# the stored days / items / condition are not what it says), which no hash or matcher can see. `jobs carried-recheck`
# reads a rotating slice of carried served rows on their page's STORED text (page_store; no fetch) with two
# independent readers: this module's blind reader, then, only when it says changed / absent, row_check's checker
# (its own prompt). Both against the row -> its page is queued for the next refresh's full re-read
# (refresh.request_reread: one extraction call that rewrites the row's terms from the page), and the row keeps serving
# meanwhile: on a 150-row dry run 3 of the 7 rows both readers objected to were narrower than the page (Tuesday left
# out of a Mon/Wed/Fri happy hour), true as stored, so holding them would cost recall. hold=True instead holds them
# (not_deal class carried_check, by carried-recheck: a job's own mark, kept until the adjudicator serves it: atlas/adjudicate.py).
# Either reader content -> nothing changes. Each row is re-checked every
# RECHECK_DAYS at most (meta carried_check:<id>). Dry run unless apply.
RECHECK_SOURCE = "carried-recheck"
RECHECK_CLASS = "carried_check"
RECHECK_DAYS = 30


def recheck_targets(con, n: int, seed: int | None = None) -> list[dict]:
    from datetime import timedelta
    cut = (datetime.now(timezone.utc) - timedelta(days=RECHECK_DAYS)).isoformat(timespec="seconds")
    done = {r[0][len("carried_check:"):] for r in con.execute(
        "SELECT k FROM meta WHERE k LIKE 'carried_check:%' AND json_extract(v, '$.at') >= ?", (cut,))}
    rows = [dict(r) for r in con.execute(SAMPLE_SQL) if r["deal_id"] not in done]
    random.Random(seed if seed is not None else int(store.now_iso()[:10].replace("-", ""))).shuffle(rows)
    return rows[:n]


def recheck_one(con, row: dict) -> dict:
    """{blind, row_check, held: bool} for one carried row, on its page's stored text. Reads only (model calls)."""
    from . import page_store, row_check
    d = con.execute("SELECT d.*, (SELECT e.quote FROM evidence e WHERE e.deal_id=d.deal_id AND e.url=?) AS r_quote, "
                    "v.name AS vname FROM deals d LEFT JOIN venues v ON v.venue_id=d.venue_id WHERE d.deal_id=?",
                    (row["url"], row["deal_id"])).fetchone()
    if d is None:
        return {"verdict": "none", "why": "no row"}
    d = dict(d)
    try:
        text, _h = page_store.stored_text(con, row["url"])
    except Exception:  # noqa: BLE001
        text = None
    if not text:
        return {"verdict": "none", "why": "no stored page text"}
    b = blind_read(d, d.get("vname") or "?", row["url"], text, d.get("r_quote"))
    out = {"had_hours": bool(d.get("start_time") or d.get("end_time")), "blind": b.get("verdict"), "blind_note": (b.get("note") or "")[:200]}
    if b.get("verdict") not in ("changed", "absent"):
        out["verdict"] = "pass" if b.get("verdict") == "same" else "none"
        return out
    c = row_check.check_row(con, row["deal_id"])
    out["row_check"], out["rc_reason"] = c.get("verdict"), str(c.get("reason") or "")[:200]
    out["verdict"] = "fail" if c.get("verdict") == "fail" else ("pass" if c.get("verdict") == "pass" else "none")
    return out


def recheck(con, n: int = 300, apply: bool = False, workers: int = 4, seed: int | None = None,
            hold: bool = False) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    from . import not_deal
    rows = recheck_targets(con, n, seed)

    def one(r):
        try:
            return r, recheck_one(store.connect(), r)
        except Exception as ex:  # noqa: BLE001 - no verdict
            return r, {"verdict": "none", "why": f"{type(ex).__name__}: {str(ex)[:120]}"}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        got = list(ex.map(one, rows))
    res = {"checked": len(got), "pass": 0, "fail": 0, "none": 0, "held": 0, "reread_asked": 0, "apply": apply,
           "rows": []}
    now = store.now_iso()
    for r, o in got:
        v = o.get("verdict") or "none"
        res[v] = res.get(v, 0) + 1
        res["rows"].append({"deal_id": r["deal_id"], **o})
        if not apply:
            continue
        if v == "fail" and hold:
            not_deal._mark(con, r["deal_id"], {"class": RECHECK_CLASS, "why": "carried re-check: " + (
                o.get("blind_note") or "") + " | " + (o.get("rc_reason") or "")}, RECHECK_SOURCE, at=now)
            res["held"] += 1
        elif v == "fail":
            q = refresh.request_reread(con, [r["url"]], RECHECK_SOURCE, "carried re-check: terms differ from the page",
                                       deal_id=r["deal_id"])
            res["reread_asked"] += q.get("asked", 0)
        if v != "none":
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                        (f"carried_check:{r['deal_id']}", json.dumps({"verdict": v, "at": now, **{
                            k: o.get(k) for k in ("blind", "row_check", "had_hours")},
                            **({"times": plain.times_note(o.get("blind_note"), o.get("rc_reason"))} if v == "fail" else {})})))
    if apply:
        con.commit()
    return res


def main(argv=None) -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="carried_audit")
    ap.add_argument("--n", type=int, default=N)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-read", action="store_true")
    a = ap.parse_args(argv)
    con = store.connect()
    print(json.dumps(run(con, a.n, a.seed, a.out, read=not a.no_read), indent=1, default=str))


if __name__ == "__main__":
    main()
