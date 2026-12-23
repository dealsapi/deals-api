#!/bin/zsh
# Our own check of the public API: one ask, prints the HTTP status. It sends X-Dealsapi-Internal with the secret
# from the owner's Keychain (ops/atlas-public-snapshot.sh makes it and writes its sha256 where the server reads it),
# so the server answers it as usual but does not bank it as demand (dealfinder/atlas/market.py "Not banked").
# Use it instead of a bare curl in the health check, after-job.sh and any snapshot check:
#   c=$(zsh ops/atlas-public-check.sh)            # e.g. 200 (stderr: why the key could not be read, if so)
# With --state: one word, why, and an exit code that tells "still warming" from "broken" (2026-12-21):
#   ok (0)        answers, and no warm-up is running in the server that is in service
#   warming (3)   the server in service is still filling its caches (only after a cold start: a reboot, a crash, an
#                 install). Slow or missing answers are expected; wait, do not roll back
#   broken (1)    no good answer and no warm-up to explain it
#   Where it looks: the answer itself, and the supervisor's own report ($ATLAS_PUBLIC_DATA/../logs/public-status.json)
# Overrides: ATLAS_CHECK_URL (default a public Times Square ask), ATLAS_INTERNAL_KEYCHAIN_SERVICE.
set -u
if [[ "${1:-}" == --state ]]; then
  c="$(zsh "${0:A}")"
  s="$(zsh "${0:A:h}/public-switch.sh" --warm-state 2>/dev/null)"      # "ready", "warming 120/267", "starting", "none"
  case "$s" in
    warming*|starting*) print -r -- "warming: HTTP $c, $s"; exit 3 ;;
  esac
  [[ "$c" == 200 ]] && { print -r -- "ok: HTTP 200, server $s"; exit 0 }
  print -r -- "broken: HTTP $c, server $s"; exit 1
fi
URL="${ATLAS_CHECK_URL:-https://api.dealsapi.dev/v2/deals?lat=40.758&lon=-73.985&limit=1}"
KC_S="${ATLAS_INTERNAL_KEYCHAIN_SERVICE:-dealsapi-internal-check}"
# (2026-12-22) first a plain request, which needs no key: when the API is down, that is the answer, whatever state the
# Keychain is in. robots.txt is neither a search nor banked, and a "bot" is not counted as a client (dealfinder/growth.py)
host="${URL#*://}"
c="$(curl -s -o /dev/null -m 20 -w '%{http_code}' -A 'dealsapi-health-bot/1 (+https://dealsapi.dev/bot)' "${URL%%://*}://${host%%/*}/robots.txt")"
[[ "$c" == 200 ]] || { print -r -- "$c"; exit 1 }
# a key that cannot be read is named on stderr (ops/healthcheck.sh alerts on it) and the ask goes out without it
key="$(zsh "${0:A:h}/keychain.sh" "$KC_S" || true)"
# a loopback URL needs no secret: "1" counts there when the request carries no forwarding header
[[ -z "$key" && "$URL" == http://127.0.0.1:* ]] && key=1
# the header goes through a config on stdin, never the command line (`ps` shows arguments to every local process)
if [[ -n "$key" ]]; then
  print -r -- "header = \"X-Dealsapi-Internal: $key\"" | curl -s -o /dev/null -m 20 -w '%{http_code}' -K - "$URL"
else
  curl -s -o /dev/null -m 20 -w '%{http_code}' "$URL"
fi
