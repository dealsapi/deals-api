# Crawl rules

The rules every fetch of ours follows. Adopted 2026-12-11; rule 4's robots.txt exception switched off 2026-12-14.
Public data only, no scraping behind logins.

Code: `dealfinder/livefetch.py` (`blocked`, `Robots`, `robots_override`), `dealfinder/atlas/verify.py` (`_get`, the
one page fetcher; every job reads through it, read on ask included: `atlas/ask_read.py` runs the onboarding screen), `dealfinder/atlas/thirdparty.py` (`_gate`, API hosts), and `dealfinder/crawl_rules.py` (the lists
and the crawl log). Tests: `tests/atlas/test_crawl_rules.py`.

## The rules

1. **Identity.** Every request carries our real User-Agent (`livefetch.UA`, product token `dealfinder-live`), which
   links to our bot page (`docs/bot/`). With Web Bot Auth on, the request is also signed (VERIFIED-BOT.md).
   We never pose as a browser, another crawler or a person.
2. **No access controls defeated.** No logins and no accounts. No CAPTCHA or challenge solving, no bot-wall
   workarounds, no proxies or IP rotation to get past a block or rate limit, and no vendor that does any of this.
   **No archive copy instead of a refusal (2026-12-15).** A page whose site refused us (a 401, 403, 406 or 451, a
   challenge, a robots.txt rule, a registry `archive` mark) is never read from the Wayback Machine or any other
   archive: `verify.archive_refused` blocks the capture in `verify._get` before anything is sent. An archive copy may
   stand in only for a page that is gone (the name does not resolve, the connection is refused, or a page we read
   before answers 404 or 410: `verify.page_dead`); its row cites the capture and is served as "archived copy of
   <date>; not checked live". Rows that rested only on a capture taken after a refusal are expired by the next
   morning refresh (`discover.withdraw_archive_after_refusal`, reason `archive_after_refusal`); a row that also
   cites another source stays on that source.
3. **Stop means stop. Automated, permanent, no person in the loop.**
   - A 401, 403 or 406 rests the host on the refusal ladder: 72 h, then 30 days, then do not ask
     (`livefetch.LADDER_S`), as `/bot` promises. (2026-12-22) A step is never forgotten. A 451 or a refusal whose words
     tell bots or us to stay away is do not ask from the first (`livefetch.hold_of`). An "are you human" page or a
     firewall's page: no job asks again until the site or its builder says yes ("waiting: wall", `jobs walls`). A 429, or a 503 with Retry-After, pauses the host for the time asked
     (`livefetch.throttle`).
   - **Opt-out list**, checked before every fetch on every path (`livefetch.blocked` on the first URL, on each
     redirect hop and on robots.txt; `thirdparty._gate`). A parent domain covers its subdomains. It lives in two
     places: `data/seed/opt_out_hosts.txt` (committed, one host per line) and the crawl log's `opt_out` table
     (written by machine). The code never removes an entry.
   - **Automatic opt-out from robots.txt.** If a robots.txt group names our token (`dealfinder-live`,
     `dealfinder-atlas` or `dealfinder`) and disallows `/`, the host is recorded in `opt_out` the moment we read the
     file. It stays there even if the rule is later removed.
   - The token is documented on the bot page under "To block or limit it".
4. **robots.txt. Obeyed as written, `*` groups included (2026-12-14).** No page that robots.txt refuses is read.
   The exception below is **off** and stays in the code behind the switch `ATLAS_ROBOTS_OVERRIDE` (default off;
   `crawl_rules.override_on`).
   - With the switch off, no page is overridden and nothing is written to the override log.
   - A robots.txt rest holds for every page, covered pages included.
   - The rescreen does not take robots.txt sites back.

   Why it is off: Cloudflare's verified-bot bar is "obeys `robots.txt`", and the exception's yield was small:
   most of the 296 hosts it reopened looked dead or parked.

   *The exception, kept for the record, applies only when the switch is on.* A page that robots.txt refuses may
   still be read when all of these hold:
   - the refusing rule comes from the `User-agent: *` group, and no group in the file names our token. A group that
     names us is obeyed exactly as written.
   - the robots.txt was read and parsed. One that failed (5xx, timeout) or is over the size or rule cap is never
     overridden.
   - the host is not a third-party platform (`crawl_rules.third_party`). Excluded hosts:
     - social, including all of Meta
     - review and directory sites
     - delivery and ordering platforms
     - reservation and ticketing
     - link-in-bio (linktr.ee and the like)
     - site-builder and hosting tenant subdomains (wixsite, squarespace.com, godaddysites and similar)
     - white-label platform subdomains (`order.`, `reservations.`, `shop.` and similar)
     - every chain's own domains (`data/seed/brand_pages.json`)
     - deal aggregators and coupon sites
     - the Atlas source lists (`verify.SOCIAL_HOSTS`, `DIRECTORY_HOSTS`, `DEAL_LISTING_HOSTS` and the others)
   - the page is the venue's **home page** or a **menu, specials, happy-hour or events page**: a path word such as
     menu, special, happy, hour, event, calendar, drink, food, brunch or deal (`crawl_rules.OVERRIDE_PATH`).
   - at most **once a day per page** (`crawl_rules.override_due`).
   - each read is **logged** as it is sent, with host, path, the rule overridden and the time, in the crawl log's
     `robots_override` table. Query it with `python -m dealfinder.crawl_rules overrides [days]` or with sqlite.
     If the log cannot be written, no override is made.
   - Crawl-delay and the per-host and per-network pacing still apply to an overridden page.

   An overridden page never climbs the refusal ladder. A robots.txt rest recorded before 2026-12-11 is lifted for a
   covered page only, and its robots.txt decides again. Other pages of the host stay refused. Headless rendering
   (`atlas/render.py`) never uses the exception, and neither do third-party API hosts (`thirdparty.py`).
   **API hosts (`thirdparty.py`, 2026-12-15).** Every API or data host we call directly has its robots.txt read and
   obeyed (`thirdparty.ROBOTS` "honour"), with one exception, stated publicly on the bot page and `/data`:
   - **Nominatim** (`nominatim.openstreetmap.org`) is "api-client". Its robots.txt (read 2026-12-15) disallows
     `/search`, `/reverse`, `/lookup`, `/details` and `/status` for `*`; `/search` is its documented geocoding API,
     and the OSM Foundation governs API use through its usage policy
     (https://operations.osmfoundation.org/policies/nominatim/, read 2026-12-15). We meet every requirement of it:
     - "an absolute maximum of 1 request per second": `GAP_S` 1.1 s across all our processes (floor 1.0 s), plus
       at most 10 a minute and 50 a day (`CEILING`), 50 per run (`RUN_CAP_DEFAULT`), one thread.
     - "a valid HTTP Referer or User-Agent identifying the application": `dealfinder-atlas/0.1 (Deals API; looks up
       public map and place data; +https://dealsapi.dev/bot)`, never a library default.
     - "Results must be cached on your side": every typed place's answer, misses included, is kept for good
       (`venues._search_places`, meta `geo5:`), so a place costs one request ever.
     - no bulk or systematic geocoding, no periodic requests: only a place a person typed in an ask is sent
       (`POLICY` = `geocode-typed`); no venue address, area label or grid; jobs, replays and DB copies send nothing
       (`run_cap` 0); a typed ZIP is answered from the Census file and never sent.
     - no autocomplete: there is no suggest endpoint; one search per submitted question.
     - "Clearly display attribution": every answer carries "© OpenStreetMap contributors" (`search.ATTRIBUTION`).
     - switch the service at their request without a software update: `ATLAS_NOMINATIM_RUN_CAP=0` in the server's
       environment, or an opt-out entry in the crawl log, stops it; a 403 / 429 rests the host on the ladder.
     Why the exception stands: robots.txt addresses crawlers; Nominatim's operators set the terms for API clients in
     the usage policy, and our use is interactive geocoding within it. If any of the above stops being true,
     Nominatim goes back to "honour".
   - **Geofabrik** (`download.geofabrik.de`) is "honour" again (it was "api-client" for the US PBF from 2026-11-27).
     Its robots.txt disallows `*.osm.pbf` and `*.md5`, so nothing is sent there. The OSM extract now comes from the
     planet on AWS Open Data (`osm-pds.s3.amazonaws.com`, robots.txt 404 = nothing disallowed), read anonymously
     with no AWS credentials, and the US is cut out locally (`atlas/osm_extract.py`).
5. **Meta.** No automated fetch of any Meta property, anywhere in the pipeline, without Meta's written permission.
   This covers instagram.com, facebook.com, fb.com, fb.me, threads.net, threads.com, messenger.com, whatsapp,
   cdninstagram.com, fbcdn.net and the others in `crawl_rules.META_HOSTS`. No Meta developer app for the product.
   `livefetch.blocked` refuses these hosts on every hop and `thirdparty._gate` refuses them too.
   Test: `test_meta_properties_are_never_fetched_anywhere`.
6. **Load.** Pacing per host and per network (LIMITS.md B1-B66). We never degrade a site.
7. **Output.** We serve facts, a short quote and a source link. Page text stays internal, images are discarded
   after OCR, and we hold no personal data.
8. **Bought data.** Only under terms that allow storage and resale, with the seller's written statement that the
   data was lawfully collected.

9. **Per-brand read policy (2026-12-15).** Which chains are marked is configured privately. What is read is decided by:
   - **`ATLAS_BRAND_READ_POLICY`** (`verify.READ_POLICY`), one global switch: `=0` stops every automated read of the marked
     chains' domains and of Wayback captures of them, in every job (`verify._get` refuses it as
     `blocked: brand read policy`).
   - **Per-chain read policy** (`atlas/brand_policy.py`): `read` (default), `stop` or `consented`, kept in a private
     file outside the repo and the public export. **A chain that tells us to stop is stopped the same day**: `stop`
     takes effect at once whatever the switch says, and the next morning refresh withdraws its served
     rows (`discover.withdraw_stopped_brands`: brand deals expired `brand_policy_stop`, chain-table offers ended).
     `consented` reads it whatever the switch says and needs the date and a reference to the consent proof, which is
     kept outside the repo. Set with `python -m dealfinder.atlas.brand_policy set <brand> stop|consented|read`.
   - **Granted feeds** (`feeds` in brand_pages.json): a feed a chain gave us in writing is read whatever the switch.

## The crawl log

The crawl log is a SQLite file outside every store:
`~/Library/Application Support/deals-api-data/crawl_rules.db`, beside the shared rest file.
- `ATLAS_CRAWL_LOG` overrides the path. If unset, the log sits beside `ATLAS_REST_FILE` when that is set, so tests
  move both.
- `off` turns the log off, and every override with it.
- Tables:
  - `robots_override(host, path, rule, url, status, at, at_iso, job)`
  - `opt_out(host, source, note, at)`
- `ATLAS_OPT_OUT_FILE` overrides the committed opt-out file (used by tests).

## Measured (2026-12-11)

- (With the exception on, as it was 12-11 to 12-14.) The exception reopens 296 of the 373 hosts the store records as refused by robots.txt.
- The dry-run read of 12-11 stored no rows because of a bug, since fixed. Its deal count and blind precision wait
  for a re-run after 12-12 19:25 UTC.
- Details: DECISIONS.md "2026-12-11: Crawl rules amended".
