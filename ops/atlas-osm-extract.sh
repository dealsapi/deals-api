#!/bin/zsh
# Atlas local OSM extract rebuild (docs/DECISIONS.md "2026-12-15: Crawl compliance: osm-pds, Nominatim, chain terms"; ops/README.md). Template
# ops/com.dealsapi.atlas.osm-planet.plist (weekly, Saturdays 01:10; NOT installed by this repo: the coordinator
# installs it). Safe to run by hand from any directory; extra arguments go to `python -m dealfinder.atlas.osm_extract
# run` (--force, --no-switch, --pbf FILE, ...), and `ops/atlas-osm-extract.sh rollback` points the map back at the
# previous extract.
#
# When the current extract's OSM data is 30 days old or older (ATLAS_OSM_MIN_AGE_DAYS), atlas/osm_extract.py:
#   1. within its persisted limits (one successful download per 6 days, one attempt per 24 h: osm/download-state.json)
#      picks the newest dated OSM planet on AWS Open Data (osm-pds: 2026/planet-YYMMDD.osm.pbf, ~96 GB; one anonymous
#      bucket listing, or the .part an earlier attempt left), fetches its .md5 once and downloads it on one connection
#      through atlas/thirdparty.py (plain HTTPS, honest User-Agent, robots.txt obeyed, pace, refusal ladder, request
#      log; never AWS credentials or a profile), resuming a .part; a 403 / 429 / refused connection rests the host,
#      and it or a network error stops the run (exit 3), nothing is retried;
#   2. checks the published .md5, cuts the US out with osmium-tool and data/seed/us.poly (us-YYMMDD.osm.pbf, ~14 GB),
#      deletes the planet, and builds the new extract beside the old one as
#      ~/Library/Application Support/deals-api-data/osm/extracts/osm_extract-YYMMDD.sqlite (pyosmium side python);
#   3. validates it: venues in every onboarded area's tiles (data/atlas.db onboarded_area, read-only) and in the whole
#      file down no more than 5% (ATLAS_OSM_MAX_DROP_PCT) from the current extract, data not older; else exit 1 and
#      the link is left alone;
#   4. only then points data/cache/osm_extract.sqlite at the new file with one atomic rename. The server picks it up
#      at its next tile load (no restart). The previous extract is kept; older extracts and older PBFs are deleted.
# Geofabrik is no longer asked: its robots.txt disallows *.osm.pbf and *.md5 (thirdparty.ROBOTS "honour").
#
# No LLM, no write to data/atlas.db. Needs ~110 GB free at the peak (checked before the download). Logs (one JSON line
# per step, sizes, timings) to ~/Library/Logs/deals-api/osm-extract.log; a report per build in .../osm/extracts/.
set -u
REPO=${0:A:h:h}
PY="${ATLAS_PYTHON:-$REPO/.venv/bin/python}"
LOG_DIR="${ATLAS_LOG_DIR:-$HOME/Library/Logs/deals-api}"
LOG="$LOG_DIR/osm-extract.log"
LOCK="${ATLAS_OSM_LOCK:-$REPO/data/.osm-extract.lock}"
mkdir -p "$LOG_DIR"
[[ -n "${ATLAS_OSM_LOG_STDOUT:-}" ]] || exec >>"$LOG" 2>&1

export PYTHONUNBUFFERED=1
# never an AWS profile or key of this machine (they belong to another business); the bucket is read anonymously
unset AWS_PROFILE AWS_DEFAULT_PROFILE AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
say() { print -r -- "== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

if ! mkdir "$LOCK" 2>/dev/null; then
  holder=$(cat "$LOCK/pid" 2>/dev/null)
  if [[ -n "$holder" ]] && kill -0 "$holder" 2>/dev/null; then
    say "another extract run holds $LOCK (pid $holder): not starting"
    exit 0
  fi
  say "taking over a stale lock (pid ${holder:-unknown} is gone)"
  rm -rf "$LOCK" && mkdir "$LOCK" || { say "cannot take the lock"; exit 1; }
fi
print -r -- $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM

cd "$REPO" || exit 1
if [[ "${1:-}" == rollback ]]; then
  shift
  say "start rollback"
  "$PY" -m dealfinder.atlas.osm_extract rollback "$@"
  rc=$?
else
  say "start osm extract (repo $REPO, df: $(df -h "$HOME" | awk 'NR==2 {print $4}') free)"
  "$PY" -m dealfinder.atlas.osm_extract run "$@"
  rc=$?
fi
say "end osm extract (exit $rc)"
exit $rc
