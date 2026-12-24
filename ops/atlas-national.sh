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
#   ATLAS_NATIONAL_PLIST=<installed plist> zsh ops/atlas-national.sh   # a scheduled run (ops/after-job.sh)
# A scheduled run waits for the morning sequence to end instead of giving up its hours, and stops
# ATLAS_NATIONAL_MARGIN_MIN (20) minutes before the plist's next start, which launchd would otherwise skip; with less
# than ATLAS_NATIONAL_MIN_HOURS (0.5) left it leaves the work to that start.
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
# (2026-12-22, docs/DECISIONS.md "Signing on, with a stop") signed, until sites refuse more often than ATLAS_WBA_USUAL
export ATLAS_WEB_BOT_AUTH="${ATLAS_WEB_BOT_AUTH:-1}" ATLAS_WBA_USUAL=0.04
export ATLAS_WBA_GUARD="${TMPDIR:-/tmp}/atlas-signing-off.$$"; rm -f "$ATLAS_WBA_GUARD"
export ATLAS_WBA_AGENT="${ATLAS_WBA_AGENT:-https://dealsapi.dev}"
WBA_KEY="${ATLAS_WBA_KEY:-$HOME/Library/Application Support/deals-api-data/web-bot-auth/ed25519.pem}"
say() { print -r -- "== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
if [[ "$ATLAS_WEB_BOT_AUTH" == 1 && ! -r "${~WBA_KEY}" ]]; then
  say "WARNING: no Web Bot Auth key at $WBA_KEY: this run is UNSIGNED"
  export ATLAS_WEB_BOT_AUTH=0
fi
HOURS="${ATLAS_NATIONAL_HOURS:-6}"
PLIST="${ATLAS_NATIONAL_PLIST:-}"
OPTS=()
[[ -n "${ATLAS_NATIONAL_PARALLEL:-}" ]] && OPTS+=(--parallel "$ATLAS_NATIONAL_PARALLEL")
[[ -n "${ATLAS_NATIONAL_LANES:-}" ]] && OPTS+=(--lanes "$ATLAS_NATIONAL_LANES")
# the script itself, not a shell, editor or agent whose command line only names it: a scheduled run waits on this
MORNING="${ATLAS_NATIONAL_MORNING_PATTERN:-^([^ ]*/)?zsh ([^ ]*/)?atlas-morning\.sh( |$)}"
BACKOFF="${ATLAS_NATIONAL_BACKOFF_S:-60}"
MAX_RESTARTS="${ATLAS_NATIONAL_MAX_RESTARTS:-8}"
IDLE_S="${ATLAS_NATIONAL_IDLE_S:-1800}"
fails=0
waited=0
cd "$REPO" || exit 1
while true; do
  # the morning sequence's store-only steps after its fetching ones take the morning lock themselves: a national
  # batch holding it then would make them exit Busy. So no run while the sequence runs (it can run the loop itself
  # at its end, ATLAS_NATIONAL_HOURS)
  if pgrep -f "$MORNING" >/dev/null; then
    if [[ -n "$PLIST" ]]; then
      (( waited++ )) || say "the morning sequence is running: waiting for it to end"
      sleep "${ATLAS_NATIONAL_POLL_S:-60}"; continue
    fi
    say "the morning sequence is running: not starting"
    [[ "${ATLAS_NATIONAL_LOOP:-0}" == "1" ]] || exit 0
    sleep "$IDLE_S"; continue
  fi
  hours="$HOURS"
  if [[ -n "$PLIST" ]]; then
    if ! hours=$("$PY" ops/next_start.py "$PLIST" "$HOURS" "${ATLAS_NATIONAL_MARGIN_MIN:-20}"); then
      say "no start times in $PLIST: running $HOURS hours"
      hours="$HOURS"
    elif (( hours < ${ATLAS_NATIONAL_MIN_HOURS:-0.5} )); then
      say "the next scheduled run starts shortly: leaving the work to it"
      exit 0
    fi
  fi
  ARGS=(--hours "$hours" $OPTS)
  say "national run start (${ARGS[*]})"
  # (2026-12-22) always behind the live API on this Mac; its model calls inherit it
  out=$(nice -n 10 "$PY" -m dealfinder.atlas.jobs national run "${ARGS[@]}")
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
