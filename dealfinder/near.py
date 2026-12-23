"""The home page's near-me part: a search on top of a map of the United States. It is /app's own search (its script,
atlas/static/app.js, and its answer block, atlas/webapp.py ANSWER) beside the city pages' own map (site/assets/map.js),
so there is one of each. Here are only the form, the map's data (one count per city, written in the morning build) and
the small file that puts /app's answer block in the page.

Without script the form opens /app on the API's host with the words typed. Nothing is asked of the API and no position is
read until the person presses a button; the position goes only into that one search.
"""
from __future__ import annotations

import html
import json
import os

from . import devsite as D

DATA = "/us.json"
APP_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "atlas", "static", "app.js")
JUMP = "<p class=tonear><a href=\"#near\">Deals near me</a></p>\n"        # near the top: on a phone the search is far down
VIEW = [[-125.0, 24.4], [-66.5, 49.5]]          # the 48 states: what the map shows first; it moves on to the others


def block() -> str:
    from .geopages import MAP_CSS, MAP_JS
    return MAP_CSS + f"""<section class=near id=near aria-labelledby=near-h>
<form id=where class=find action="{D.API}/app" method=get data-api="{D.API}" data-ref=site>
<h2 id=near-h>Deals near me</h2>
<button type=button id=locate class=pill hidden>Use my location</button>
<label class=f1><span>City, neighborhood or ZIP</span><input id=place name=place type=text autocomplete=off autocapitalize=words spellcheck=false maxlength=120 enterkeyhint=search></label>
<label class=f2><span>Anything specific?</span><input id=q name=q type=text autocomplete=off maxlength=120 placeholder="tacos, lunch" enterkeyhint=search></label>
<button class=pill>Search</button>
</form>
<div class=mapbox id=app data-us="{DATA}">
<div id=map class=map role=region aria-label="Map of the United States with the number of deals per city" hidden></div>
<div id=maphint class=hint role=status hidden></div>
</div>
<div id=answer class=answer></div>
</section>
<script src="/assets/near.js" defer fetchpriority=low></script>""" + MAP_JS


def script() -> str:
    """/assets/near.js: /app's answer block put in place, then /app's script as it is."""
    from . import geopages
    from .atlas import webapp
    with open(APP_JS) as f:
        app = f.read()
    return ("// Built from dealfinder/atlas/webapp.py (ANSWER) and dealfinder/atlas/static/app.js: the search of /app.\n"
            f"document.getElementById(\"answer\").innerHTML = {json.dumps(geopages.switches([]).replace("class=fd", "class=fd hidden") + webapp.ANSWER)};\n"
            'document.getElementById("locate").hidden = false;\n' + app)


def us_doc(nyc: dict, cities: dict) -> dict:
    """Every city with a listed deal on today: [name, lat, lon, deals on today, its page or ""]."""
    from . import geopages as G
    paged = {c["path"] for c in cities["pages"]}
    rows = [[f'{c["name"]}, {c["state"]}', round(c["lat"], 2), round(c["lon"], 2), len(c["today"]),
             c["path"] if c["path"] in paged else ""] for c in cities["cities"] if c["today"]]
    ds = G.todays(G.every_deal(nyc), nyc["today"])
    if ds:
        rows.append(["New York, NY", round(sum(d["lat"] for d in ds) / len(ds), 2),
                     round(sum(d["lon"] for d in ds) / len(ds), 2), len(ds), "/nyc"])
    rows.sort(key=lambda r: (-r[3], r[0]))
    return {"as_of": cities["now"].isoformat(timespec="minutes"), "view": VIEW, "cities": rows}
