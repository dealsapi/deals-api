#!/bin/zsh
# Rebuild dealsapi.dev (developer docs + the NYC happy-hour pages and the /nyc map's data) from today's store and deploy it to the Cloudflare
# Worker `dealsapi-site` (site/wrangler.jsonc). Meant to run after the morning job, once the public API answers again
# (the build reads the live /tools.json, /openapi.json and one example ask):
#
#   [ "$job" = morning ] && { zsh ops/site-deploy.sh >> $log 2>&1 || notify "dealsapi.dev rebuild failed after $job"; }
#
# Order: the store is read first and a thin store (< geopages.FLOOR listed NYC deals) stops the build; then the live
# API documents; then the pages are written into data/bot-site/; then the output is checked; only then `wrangler
# deploy` (static assets, Workers free tier). Any failure exits non-zero before the deploy, and the last good deploy
# stays live. The Cloudflare token comes from the login Keychain (service cloudflare-site-token, account deals-api;
# docs/VERIFIED-BOT.md) and is passed in the environment of the wrangler process only.
#
#   SITE_DEPLOY_DRY_RUN=1   build and check, do not deploy
#   SITE_MIN_NYC_PAGES=N    fewer NYC pages than N: do not deploy (default 20)
#   SITE_INDEXNOW=0         after the deploy, do not ping IndexNow (default: ping the changed URLs)
set -eu
REPO="${SITE_DEPLOY_REPO:-${0:A:h:h}}"
OUT="$REPO/data/bot-site"
LOCK="$REPO/data/site-deploy.lock"
MIN="${SITE_MIN_NYC_PAGES:-20}"
log(){ print -r -- "$(date -u +%Y-%m-%dT%H:%M:%SZ) site-deploy: $*"; }

cd "$REPO"
if ! mkdir "$LOCK" 2>/dev/null; then
  log "another run holds $LOCK; skipping"; exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT INT TERM

log "build start ($(git log --oneline -1 | cut -c1-60))"
.venv/bin/python -m dealfinder.geopages build

# the output check: the hub, the sitemap entries and enough neighbourhood pages
n=$(ls "$OUT"/nyc/*.html 2>/dev/null | wc -l | tr -d ' ')
[[ -s "$OUT/nyc.html" && -s "$OUT/index.html" && -s "$OUT/llms.txt" ]] || { log "missing pages in $OUT"; exit 1; }
grep -q "<loc>https://dealsapi.dev/nyc</loc>" "$OUT/sitemap.xml" || { log "sitemap lacks /nyc"; exit 1; }
(( n >= MIN )) || { log "only $n NYC pages (min $MIN); not deploying"; exit 1; }
# the /nyc map: its data (rebuilt with the pages) must parse and hold venues; its script and library must be there
for f in nyc/deals.json nyc/areas.json nyc/landmarks.json assets/map.js assets/maplibre-gl-worker.mjs; do
  [[ -s "$OUT/$f" ]] || { log "missing $f in $OUT"; exit 1; }
done
mv=$(.venv/bin/python -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["counts"]["venues"])' "$OUT/nyc/deals.json") \
  || { log "nyc/deals.json does not parse"; exit 1; }
(( mv >= 100 )) || { log "nyc/deals.json holds only $mv venues; not deploying"; exit 1; }
big=$(find "$OUT" -type f -size +24M | head -1)
[[ -z "$big" ]] || { log "$big is over the Workers static-asset cap (25 MiB a file); not deploying"; exit 1; }
files=$(find "$OUT" -type f | wc -l | tr -d ' ')
size=$(du -sk "$OUT" | cut -f1)
log "built: $n NYC pages under /nyc, map data for $mv venues ($(wc -c < "$OUT/nyc/deals.json" | tr -d ' ') bytes), $files files, ${size} KB"

if [[ "${SITE_DEPLOY_DRY_RUN:-0}" == 1 ]]; then
  log "dry run: not deploying"; exit 0
fi
token="$(security find-generic-password -a deals-api -s cloudflare-site-token -w)" \
  || { log "no cloudflare-site-token in the Keychain"; exit 1; }
(cd site && CLOUDFLARE_API_TOKEN="$token" npx -y wrangler@4 deploy)
unset token
code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' https://dealsapi.dev/nyc)
log "deployed; https://dealsapi.dev/nyc answered $code"
[[ "$code" == 200 ]] || exit 1

# IndexNow (Bing, Yandex, Seznam, Naver, Yep; not Google): the URLs whose content changed since the last successful
# ping (dealfinder/seo.py). No account; the key file is part of the deploy. A failed ping keeps its URLs queued for
# the next run and never fails the deploy. SITE_INDEXNOW=0 turns it off.
if [[ "${SITE_INDEXNOW:-1}" == 1 ]]; then
  log "indexnow: $(.venv/bin/python -m dealfinder.seo indexnow 2>&1 | tail -1)"
fi
