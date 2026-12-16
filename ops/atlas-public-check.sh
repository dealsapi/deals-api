#!/bin/zsh
# Our own check of the public API: one ask, prints the HTTP status. It sends X-Dealsapi-Internal with the secret
# from the owner's Keychain (ops/atlas-public-snapshot.sh makes it and writes its sha256 where the server reads it),
# so the server answers it as usual but does not bank it as demand (dealfinder/atlas/market.py "Not banked").
# Use it instead of a bare curl in the health check, after-job.sh and any snapshot check:
#   c=$(zsh ops/atlas-public-check.sh)            # e.g. 200
# Overrides: ATLAS_CHECK_URL (default a public Times Square ask), ATLAS_INTERNAL_KEYCHAIN_SERVICE.
set -u
URL="${ATLAS_CHECK_URL:-https://api.dealsapi.dev/v2/deals?lat=40.758&lon=-73.985&limit=1}"
KC_S="${ATLAS_INTERNAL_KEYCHAIN_SERVICE:-dealsapi-internal-check}"
key="$(security find-generic-password -a deals-api -s "$KC_S" -w 2>/dev/null || true)"
# a loopback URL needs no secret: "1" counts there when the request carries no forwarding header
[[ -z "$key" && "$URL" == http://127.0.0.1:* ]] && key=1
# the header goes through a config on stdin, never the command line (`ps` shows arguments to every local process)
if [[ -n "$key" ]]; then
  print -r -- "header = \"X-Dealsapi-Internal: $key\"" | curl -s -o /dev/null -m 20 -w '%{http_code}' -K - "$URL"
else
  curl -s -o /dev/null -m 20 -w '%{http_code}' "$URL"
fi
