#!/bin/zsh
# Rebuild dealsapi.dev (developer docs + the NYC and city food-deal pages and the /nyc map's data) from today's store and deploy it to the Cloudflare
# Worker `dealsapi-site` (site/wrangler.jsonc). Meant to run after the morning job, once the public API answers again
# (the build reads the live /tools.json, /openapi.json and one example ask):
#
#   [ "$job" = morning ] && { zsh ops/site-deploy.sh >> $log 2>&1 || notify "dealsapi.dev rebuild failed after $job"; }
#
# Order: the store is read first and a thin store (< geopages.FLOOR listed NYC deals) stops the build; then the live
# API documents; then the pages are written into data/bot-site/; then the output is checked; only then `wrangler
# deploy` (static assets, Workers free tier). Any failure exits non-zero before the deploy, and the last good deploy
# stays live. Exit 90: nothing crashed, but the store holds too little for the site (a minimum below or in the build).
# The Cloudflare token comes from the login Keychain (service cloudflare-site-token, account deals-api;
# docs/VERIFIED-BOT.md) and is passed in the environment of the wrangler process only.
#
#   SITE_DEPLOY_DRY_RUN=1   build and check, do not deploy
#   SITE_DEPLOY_OFFLINE=1   with a dry run: this checkout answers for the API, no network (the trial build in ops/ship.sh's checks)
#   SITE_MIN_NYC_PAGES=N    fewer NYC pages than N: do not deploy (default 20)
#   SITE_MIN_CITY_PAGES=N   fewer city pages (/<state>/<city>) than N: do not deploy (default 100)
#   SITE_DEPLOY_BUSY_EXIT=N exit code when another run holds the lock (default 0; ops/ship.sh waits and tries again)
#   SITE_INDEXNOW=0         after the deploy, do not ping IndexNow (default: ping the changed URLs)
set -eu
REPO="${SITE_DEPLOY_REPO:-${0:A:h:h}}"
HERE="${0:A:h}"
# the real folder: ops/ship.sh runs this in a worktree whose data/ entries are links into production's, and `find` and
# `du` on a link see nothing. The site state (bot-site.seo.json) and the lock sit beside the real folder, so both share them
OUT="$REPO/data/bot-site"; OUT="${OUT:A}"
LOCK="${OUT:h}/site-build.lock"        # not site-deploy.lock: before 2026-12-22 that was a folder
MIN="${SITE_MIN_NYC_PAGES:-20}"
MIN_CITY="${SITE_MIN_CITY_PAGES:-100}"
log(){ print -r -- "$(date -u +%Y-%m-%dT%H:%M:%SZ) site-deploy: $*"; }

cd "$REPO"
# held by this process until it ends, however it ends: nothing to clean up and nothing left behind by a crash. The file
# itself stays; never open it again below, since closing it would let go of the lock
zmodload zsh/system
: >> "$LOCK"
zsystem flock -t 0 "$LOCK" || { log "another run holds $LOCK; skipping"; exit "${SITE_DEPLOY_BUSY_EXIT:-0}"; }

log "build start ($(git log --oneline -1 | cut -c1-60))"
.venv/bin/python -m dealfinder.geopages build ${SITE_DEPLOY_OFFLINE:+--offline} --out "$OUT"

# the output check: the hub, the sitemap entries and enough neighbourhood pages
n=$(ls "$OUT"/nyc/*.html 2>/dev/null | wc -l | tr -d ' ')
[[ -s "$OUT/nyc.html" && -s "$OUT/index.html" && -s "$OUT/llms.txt" ]] || { log "missing pages in $OUT"; exit 1; }
grep -q "<loc>https://dealsapi.dev/nyc</loc>" "$OUT/sitemap.xml" || { log "sitemap lacks /nyc"; exit 1; }
(( n >= MIN )) || { log "only $n NYC pages (min $MIN); not deploying"; exit 90; }
c=$(find "$OUT"/[a-z][a-z] -name "*.html" 2>/dev/null | wc -l | tr -d " ")
[[ -s "$OUT/cities.html" ]] || { log "missing cities.html in $OUT"; exit 1; }
(( c >= MIN_CITY )) || { log "only $c city pages (min $MIN_CITY); not deploying"; exit 90; }
# the /nyc map: its data (rebuilt with the pages) must parse and hold venues; its script and library must be there
for f in nyc/deals.json nyc/areas.json nyc/landmarks.json assets/map.js assets/maplibre-gl-worker.mjs us.json assets/near.js style.css; do
  [[ -s "$OUT/$f" ]] || { log "missing $f in $OUT"; exit 1; }
done
mv=$(.venv/bin/python -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["counts"]["venues"])' "$OUT/nyc/deals.json") \
  || { log "nyc/deals.json does not parse"; exit 1; }
(( mv >= 100 )) || { log "nyc/deals.json holds only $mv venues; not deploying"; exit 90; }
big=$(find "$OUT" -type f -size +24M | head -1)
[[ -z "$big" ]] || { log "$big is over the Workers static-asset cap (25 MiB a file); not deploying"; exit 1; }
files=$(find "$OUT" -type f | wc -l | tr -d ' ')
(( files > n + c )) || { log "the file checks saw only $files files in $OUT; not deploying"; exit 1; }
size=$(du -sk "$OUT" | cut -f1)
log "built: $n NYC pages under /nyc, $c city pages, map data for $mv venues ($(wc -c < "$OUT/nyc/deals.json" | tr -d ' ') bytes), $files files, ${size} KB"

if [[ "${SITE_DEPLOY_DRY_RUN:-0}" == 1 ]]; then
  log "dry run: not deploying"; exit 0
fi
token="$(zsh "$HERE/keychain.sh" cloudflare-site-token)" || { log "not deployed: no token (see the line above)"; exit 1; }
(cd site && CLOUDFLARE_API_TOKEN="$token" zsh "$HERE/wrangler.sh" deploy)
unset token
code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' https://dealsapi.dev/nyc)
log "deployed; https://dealsapi.dev/nyc answered $code"
[[ "$code" == 200 ]] || exit 1

# IndexNow (Bing, Yandex, Seznam, Naver, Yep; not Google): the URLs whose content changed since the last successful
# ping (dealfinder/seo.py). No account; the key file is part of the deploy. A failed ping keeps its URLs queued for
# the next run and never fails the deploy. SITE_INDEXNOW=0 turns it off.
if [[ "${SITE_INDEXNOW:-1}" == 1 ]]; then
  log "indexnow: $(.venv/bin/python -m dealfinder.seo indexnow --out "$OUT" 2>&1 | tail -1)"
fi
