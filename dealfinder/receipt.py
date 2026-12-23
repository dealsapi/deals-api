"""The receipt look of dealsapi.dev: the small template pieces that go with site/style.css. Nothing here adds a word to
a page: every piece is an empty element or an attribute, and its words (the hour scale, the key, the printed copy of the
example) come from the stylesheet. So what an assistant or a search engine reads stays what the page modules wrote.
To change the look, change site/style.css; to drop a piece, return "" here.
"""
from __future__ import annotations

import html
import re

OPEN, SHUT = 11 * 60, 23 * 60      # the bar's scale: 11 am to 11 pm
NIGHT = 5 * 60                     # a time before 5 am belongs to the evening before it
STEPS = 24                         # half hours on the scale: classes s0..s24 (start) and w1..w24 (width) in style.css


def _min(t: str | None) -> int | None:
    m = re.match(r"^(\d{1,2}):(\d{2})", t or "")
    return int(m[1]) * 60 + int(m[2]) if m else None


def bar_classes(start: str | None, end: str | None) -> str:
    """Classes of the hours bar, "" when the deal has no hours. The scale is linear and stops at 11 am and 11 pm: a bar
    that goes on past an edge is cut there and marked (`lt`: before 11 am, `gt`: after 11 pm), and a deal wholly
    outside the scale has the mark and no bar, never a bar in the wrong place. `ns` / `ne`: no start / end is given."""
    s, e = _min(start), _min(end)
    if s is None and e is None:
        return ""
    if s is not None and s < NIGHT:
        s += 1440
    if e is not None and (e <= s if s is not None else e < NIGHT):
        e += 1440
    a, b = OPEN if s is None else s, SHUT if e is None else e
    out = ["b"] + (["ns"] if s is None else []) + (["ne"] if e is None else [])
    if a < OPEN or b <= OPEN:
        out.append("lt")
    if b > SHUT or a >= SHUT:
        out.append("gt")
    lo, hi = max(OPEN, min(a, SHUT)), max(OPEN, min(b, SHUT))
    if hi > lo:
        s0 = min(STEPS - 1, round((lo - OPEN) / 30))
        out += [f"s{s0}", f"w{max(1, min(STEPS, round((hi - OPEN) / 30)) - s0)}"]
    return " ".join(out)


def hours_cell(text: str, start: str | None, end: str | None) -> str:
    """The Hours cell: its text, then the bar."""
    bar = bar_classes(start, end)
    return (f"<td data-l=Hours><span class=h>{html.escape(text)}</span>"
            + (f'<span class="{bar}"></span>' if bar else "") + "</td>")


def scale() -> str:
    """11am 1 3 5 7 9 11pm over a table's bars; goes in its Hours heading."""
    return "<span class=scale aria-hidden=true>" + "<span></span>" * 7 + "</span>"


def key() -> str:
    """How to read a bar. The hours are always text in the row, so the key says nothing a listener misses."""
    return "<div class=key aria-hidden=true>" + "<span></span>" * 4 + "</div>"


def strips(secs: list[tuple[str, int]]) -> str:
    """Sections side by side on a wide screen: (html, rows) in reading order, cut once where the two strips come out
    most alike. One strip under the other on a phone, in the same order."""
    total, best, cut, run = sum(n for _, n in secs), None, len(secs), 0
    for i, (_, n) in enumerate(secs):
        run += n
        if i + 1 < len(secs) and (best is None or abs(total - 2 * run) < best):
            best, cut = abs(total - 2 * run), i + 1
    parts = [p for p in ("".join(h for h, _ in secs[:cut]), "".join(h for h, _ in secs[cut:])) if p]
    return "<div class=strips>" + "".join(f"<div class=strip>{p}</div>" for p in parts) + "</div>"


def example(ans: dict, ask: dict) -> str:
    """The example answer printed as a receipt for people, right above the same answer as JSON. The words sit in
    attributes, drawn by the stylesheet: a reader of the page's text gets each deal once, from the JSON."""
    a = lambda x: html.escape(str(x), quote=True)  # noqa: E731
    line = lambda l, r="", c="": f'<p{f" class={c}" if c else ""} data-l="{a(l)}" data-r="{a(r)}"></p>'  # noqa: E731
    deals = [d for d in ans.get("deals") or [] if isinstance(d, dict)]
    if not deals:
        return ""
    out = [line("near", (ans.get("location") or {}).get("label", "")), line("q", ask.get("q", "")), line("at", ask.get("at", ""))]
    for d in deals:
        v = d.get("venue") or {}
        out += [line(v.get("name", ""), f"{v['walk_min']} min walk" if v.get("walk_min") else "", "v"), line(d.get("title", ""), c="d"),
                line((d.get("when") or {}).get("text", ""), f"checked {d['page_checked']}" if d.get("page_checked") else "")]
    return "<div class=slip aria-hidden=true>" + "".join(out) + line("Cost of this call", "$0.00", "sum") + "</div>"
