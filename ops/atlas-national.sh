#!/bin/zsh
# National onboarding loop (docs/DECISIONS.md 2026-12-14 "Foursquare OS Places layer and the national onboarding
# loop"; atlas/national.py). Run by hand, in a loop, or by its LaunchAgent template (com.dealsapi.atlas.national.plist,
# NOT installed). Each run: no start while the morning sequence runs, inside the quiet window (ATLAS_NATIONAL_QUIET,
# default 02:30-06:00 local) or while the morning script waits for the lock; else the store is backed up (once a UTC
# day), and the next areas of the national queue are onboarded, ATLAS_NATIONAL_PARALLEL at a time, holding the morning
# lock for at most ATLAS_NATIONAL_HOLD_MIN (30) minutes per batch, for ATLAS_NATIONAL_HOURS hours (default 6); then the
# coverage report. Once every queue area is onboarded, a run is maintenance instead (rescreen slice, stale-site
# finder, areas with new venues) within ATLAS_NATIONAL_MAINT_HOURS (3) a day, and ends early. Every crawl rule is in the code (robots.txt, honest signed User-Agent, per-host pace and
# Crawl-delay, per-/24 slots and spacing, the refusal ladder, opt-outs); nothing here changes them. Model calls:
# `claude -p` on the subscription; its usage limit stops a run (exit 3).
#
#   zsh ops/atlas-national.sh                         # one run
#   ATLAS_NATIONAL_LOOP=1 zsh ops/atlas-national.sh   # run after run until the queue is done
# In the loop a failed run (nonzero exit) is retried after ATLAS_NATIONAL_BACKOFF_S (60) seconds, doubling each time
# up to an hour, and the loop ends after ATLAS_NATIONAL_MAX_RESTARTS (8) failures in a row.
set -u
REPO=${0:A:h:h}
PY="${ATLAS_PYTHON:-$REPO/.venv/bin/python}"
LOG_DIR="${ATLAS_LOG_DIR:-$HOME/Library/Logs/deals-api}"
LOG="$LOG_DIR/national.log"
mkdir -p "$LOG_DIR" "$REPO/data/reports"
exec >>"$LOG" 2>&1
export PYTHONUNBUFFERED=1
export ATLAS_NOMINATIM_RUN_CAP=0          # a scheduled job never asks Nominatim (LIMITS B51)
# (2026-12-21, dealfinder/usage.py) the call ledger's job label. The loop stops its Claude work once the week's use
# passes ATLAS_NATIONAL_WEEKLY_SHARE (default 60%); ATLAS_LOCAL_FALLBACK=1 goes on with the local model instead
export ATLAS_USAGE_JOB=national ATLAS_USAGE_STEP=national
# (2026-12-15, review of #257) signed like the morning job (docs/VERIFIED-BOT.md): Web Bot Auth on with our key, the
# User-Agent linking the bot page; without the key file the run is unsigned and the log says so
# (2026-12-15, docs/DECISIONS.md "Signing off until our bot is verified") OFF by default until Cloudflare verifies our
# signed agent: unverified signed agents get challenged. Of 190 venue hosts that had answered our unsigned fetch with
# 200 hours before, 8 refused the signed fetch with 403 (7 of the 51 on Cloudflare); the unsigned morning refresh
# had 15 refusals over 12,091 hosts. Export ATLAS_WEB_BOT_AUTH=1 to sign; flip this default back to 1 once verified
export ATLAS_WEB_BOT_AUTH="${ATLAS_WEB_BOT_AUTH:-0}"
export ATLAS_WBA_AGENT="${ATLAS_WBA_AGENT:-https://dealsapi.dev}"
WBA_KEY="${ATLAS_WBA_KEY:-$HOME/Library/Application Support/deals-api-data/web-bot-auth/ed25519.pem}"
say() { print -r -- "== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
if [[ "$ATLAS_WEB_BOT_AUTH" == 1 && ! -r "${~WBA_KEY}" ]]; then
  say "WARNING: no Web Bot Auth key at $WBA_KEY: this run is UNSIGNED"
  export ATLAS_WEB_BOT_AUTH=0
fi
HOURS="${ATLAS_NATIONAL_HOURS:-6}"
ARGS=(--hours "$HOURS")
[[ -n "${ATLAS_NATIONAL_PARALLEL:-}" ]] && ARGS+=(--parallel "$ATLAS_NATIONAL_PARALLEL")
[[ -n "${ATLAS_NATIONAL_LANES:-}" ]] && ARGS+=(--lanes "$ATLAS_NATIONAL_LANES")
BACKOFF="${ATLAS_NATIONAL_BACKOFF_S:-60}"
MAX_RESTARTS="${ATLAS_NATIONAL_MAX_RESTARTS:-8}"
IDLE_S="${ATLAS_NATIONAL_IDLE_S:-1800}"
fails=0
cd "$REPO" || exit 1
while true; do
  # the morning sequence's store-only steps after its fetching ones take the morning lock themselves: a national
  # batch holding it then would make them exit Busy. So no run while the sequence runs (it can run the loop itself
  # at its end, ATLAS_NATIONAL_HOURS)
  if pgrep -f "${ATLAS_NATIONAL_MORNING_PATTERN:-ops/atlas-morning.sh}" >/dev/null; then
    say "the morning sequence is running: not starting"
    [[ "${ATLAS_NATIONAL_LOOP:-0}" == "1" ]] || exit 0
    sleep "$IDLE_S"; continue
  fi
  say "national run start (${ARGS[*]})"
  out=$("$PY" -m dealfinder.atlas.jobs national run "${ARGS[@]}")
  rc=$?
  print -r -- "$out" | tail -40
  say "national run end (exit $rc)"
  [[ "${ATLAS_NATIONAL_LOOP:-0}" == "1" ]] || exit $rc
  if (( rc != 0 )); then
    fails=$(( fails + 1 ))
    if (( fails >= MAX_RESTARTS )); then
      say "$fails failed runs in a row: the loop stops"
      exit $rc
    fi
    wait_s=$(( BACKOFF * (1 << (fails - 1)) ))
    (( wait_s > 3600 )) && wait_s=3600
    say "failed run $fails of $MAX_RESTARTS: retrying in ${wait_s}s"
    sleep "$wait_s"
    continue
  fi
  fails=0
  if print -r -- "$out" | grep -q '"stopped": "queue done"'; then exit 0; fi
  # (2026-12-15) maintenance mode: the day's budget is spent or its steps are done; the next window starts it again
  if print -r -- "$out" | grep -q '"stopped": "maintenance'; then exit 0; fi
  if print -r -- "$out" | grep -qE '"stopped": "(busy|quiet window|the morning job|weekly_share)'; then sleep "$IDLE_S"; fi
done
