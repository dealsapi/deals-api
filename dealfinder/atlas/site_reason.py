"""Why a venue's site gave no deal: the two facts the screen lost (docs/DECISIONS.md 2026-12-22, "One stored reason per
site"): the pages it did not reach, and the rules that dropped the site's rows. `jobs city-health --area` shows them
beside what is stored elsewhere (the verdict, the tier, the hold)."""
from __future__ import annotations

import json
from collections import Counter

DDL = "CREATE TABLE IF NOT EXISTS site_reason (key TEXT PRIMARY KEY, at TEXT NOT NULL, detail TEXT)"


def keep(con, s: dict, now: str) -> None:
    """s: a discover.read_venue_sites summary; its error is kept when the site was not judged. Caller commits."""
    from . import discover
    seen = {p[0] for p in s.get("pages_seen") or []}
    d = {"error": str(s.get("error") or s.get("model_error") or "")[:120],
         "not_read": [u for u, *_ in s.get("read_order") or [] if u not in seen][:5],
         "dropped": dict(sum((Counter(p.get("dropped") or {}) for p in s.get("pages") or []), Counter()))}
    con.execute(DDL)
    con.execute("INSERT OR REPLACE INTO site_reason VALUES (?,?,?)", (
        discover._site_key(s["url"]), now, json.dumps({k: v for k, v in d.items() if v})))
