# Deals API

Food and drink deals near a place (happy hours, breakfast and lunch specials, weekly nights, chain offers) at US
restaurants and bars, for AI agents and for people. This repository is the source code of the service.

**The main way to use it is the hosted API at [dealsapi.dev](https://dealsapi.dev)**: free, no key, with an MCP
server at `https://api.dealsapi.dev/mcp` and a plain HTTP endpoint (`/v2/deals`). The hosted service has the data;
this repository has the code only. Deal content is not in the repository (see "Data" below).

Building something with this? Tell me what you're making and what's missing: hello@dealsapi.dev. If it got a bar
near you wrong, send the link and I'll fix it.

## What it does

- **Map.** Venues come from OpenStreetMap, Overture Maps, Foursquare OS Places and city open data (see `NOTICE`).
- **Reading.** For each venue the crawler reads the venue's own public website once, with an honest User-Agent
  (`dealfinder-live`), robots.txt obeyed, per-host pacing, and a permanent opt-out (see
  [docs/CRAWL-RULES.md](docs/CRAWL-RULES.md) and the bot page at <https://dealsapi.dev/bot>). A model reads each
  candidate page into structured deals (items, prices, days, hours, conditions); rules at the write point hold
  anything that is not a real, current offer. Every row keeps its source URL and a short quote.
- **Store and ontology.** SQLite as the system of record, with a typed graph projection and a declared ontology
  (`dealfinder/atlas/ontology.json`, `dealfinder/atlas/objects.py`).
- **Answers.** Asks read the store in milliseconds; nothing is fetched at ask time. Ranking is certainty first, then
  distance, then value; a deal is "on" only inside its own window and the venue's opening hours.

## Run it locally

Python 3.12.

```
python3.12 -m venv .venv && .venv/bin/pip install -e .
PORT=8791 .venv/bin/python -m dealfinder.mcp_server --http
```

Then open <http://127.0.0.1:8791/app>. The same server has the API (`/v2/deals`), the MCP endpoint (`/mcp`),
`llms.txt` and `openapi.json`. It binds 127.0.0.1; any other `HOST` needs `ATLAS_TOKEN` (Bearer header).
`DEALFINDER_PUBLIC=1` is the hardened read-only mode (stored data only, no outbound calls).

A fresh checkout has an **empty store**: you build your own data by onboarding an area
(`.venv/bin/python -m dealfinder.atlas.jobs onboard "<City, ST>"`), which reads venue websites and calls a model
(the `claude` CLI by default). Please keep the crawl rules if you run the crawler: honest identity, robots.txt,
pacing, and stop when asked.

## Tests

Plain asserts, offline, no model and no network; run each file as a script against an empty store:

```
for t in tests/atlas/test_*.py tests/test_*.py; do DEALFINDER_ATLAS_DB=/dev/null .venv/bin/python "$t" || echo "FAIL $t"; done
```

## Data

- **Deal content is not in the repository, and the code licence does not cover data or deal content.** Deal text,
  prices and quotes belong to the venues and brands that published them; the hosted service's stored dataset is not
  part of this repository and is not licensed by it. Use of the hosted API is governed by its terms: <https://dealsapi.dev/terms>.
- The reference files in `data/seed/` carry their own licences (US Census public domain, OpenStreetMap ODbL 1.0,
  NYC Open Data terms): see [DATA-LICENSES.md](DATA-LICENSES.md) and `NOTICE`.
- Code comments sometimes cite internal design notes (for example `docs/DECISIONS.md`, `docs/ATLAS.md`) that are
  not published here.

## Licence

Copyright (c) 2026 Creosote LLC. The code is licensed under the GNU Affero General Public License v3.0 (`AGPL-3.0-only`); see
[LICENSE](LICENSE) and [NOTICE](NOTICE).
If you run a modified version as a network service, the AGPL requires you to offer its source to its users.

Data and deal content are **not** covered by this licence (see "Data").

Brand names are trademarks of their owners; no affiliation or endorsement implied.

## Security

See [SECURITY.md](SECURITY.md). Please report vulnerabilities privately to support@dealsapi.dev, not in public issues.

## Contributing

Issues are welcome. Outside pull requests are not applied for now (no contributor licence agreement yet); see
[CONTRIBUTING.md](CONTRIBUTING.md). This repository is a published snapshot of the code behind dealsapi.dev, synced
from our working repository.
