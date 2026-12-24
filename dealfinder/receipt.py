"""The receipt look of dealsapi.dev: the small template pieces that go with site/style.css. Nothing here adds a word to
a page: every piece is an empty element or an attribute, and its words (the printed copy of the example) come from the stylesheet. So what an assistant or a search engine reads stays what the page modules wrote.
To change the look, change site/style.css; to drop a piece, return "" here.
"""
from __future__ import annotations

import html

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
