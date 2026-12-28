#!/bin/zsh
# Atlas morning sequence (docs/DECISIONS.md 2026-11-20 "Morning refresh"; ops/README.md). Run by hand once a day: its
# plist is installed but disabled until the pipeline is optimized (owner decision 2026-12-04). Safe to run by hand
# from any directory.
#
#   1. jobs refresh                    the day's backup (data/backups/) and deals past their end date expired, then
#                                      every stored local deal re-read on its page (one fetch per page), no LLM
#                                      except new offer blocks that pass the noise filter
#   2. jobs watch --chains --due --extract   chain pages; a brand job only when an offer block changed
#   3. jobs chain-review               the chain offer table's daily settle and the owner's diff file
#   4. jobs tiers --no-fetch           tiers for rows nothing re-read (new rows, rule changes); no fetch: step 1 re-tiered
#                                      every deal on the pages it read
#   5. jobs catch-up                   (2026-11-27) every model reading step 1 left (a failed call, an operator's cap,
#                                      the usage limit) made from the bodies step 1 stored: no fetch, many model
#                                      calls at once; it can also run on its own around the clock (`--loop`). Runs
#                                      after the lock is released (review of #84): it fetches nothing
#   (2026-12-07) between 4 and 5, after the lock is released: the store-only repairs chain-repair, not-deals,
#                                      hold-unpriced and unpriced-fill, each --apply --log (see below)
#   (2026-12-10) after 5: jobs row-check --exit-zero  the row check of every row steps 1-5 created (held until it passes)
#   (2026-12-11) then: jobs adjudicate --apply   held rows that waited for a human read, decided by two machine readers
#   (2026-12-10) then: jobs carried-recheck --n 300 --apply  carried rows' terms read by two readers; a page whose
#                                      row both readers fault is queued for the next refresh's re-read
#   6. jobs refresh-status             one page, also kept as data/reports/refresh-status-<UTC day>.txt
#   (2026-12-15) then: jobs coverage, and jobs request-log-prune (request log / seen past 30 days deleted)
#
# One run at a time (a lock directory with the holder's PID; a dead holder's lock is taken over) for steps 1-4. Every step is
# logged with its start, end and exit code to ~/Library/Logs/deals-api/morning.log; a failed step does not stop the
# later ones (the exit code says one failed), except a failed backup: then refresh exits 2 having written nothing,
# and the sequence stops there (no step writes without the day's copy).
# (2026-11-27, docs/DECISIONS.md "Pacing limits removed"; docs/LIMITS.md) No spend ceiling, no wall and no page cap:
# model calls run on the owner's fixed-price subscription, so the morning reads every due page and extracts every
# queued one, and a failing model is stopped by the consecutive-failure guard (atlas/modelpool.py), not by dollars.
# What protects the sites is unchanged and not set here: per-host pacing, robots.txt, the per-/24 caps, the refusal
# ladder, each shared with the national job, which runs beside this one from 07:00 (docs/LIMITS.md B30). To bound one run by hand, export ATLAS_REFRESH_USD,
# ATLAS_REFRESH_WALL_S, ATLAS_PAGE_SET_MAX or ATLAS_UPKEEP_DAILY_USD before running it.
set -u
REPO=${0:A:h:h}
PY="${ATLAS_PYTHON:-$REPO/.venv/bin/python}"
LOG_DIR="${ATLAS_LOG_DIR:-$HOME/Library/Logs/deals-api}"
LOG="$LOG_DIR/morning.log"
LOCK="${ATLAS_MORNING_LOCK:-$REPO/data/.morning.lock}"
mkdir -p "$LOG_DIR" "$REPO/data/reports"
exec >>"$LOG" 2>&1

export PYTHONUNBUFFERED=1
# (2026-12-21, dealfinder/usage.py) the call ledger's job label; each step below sets ATLAS_USAGE_STEP to its name
export ATLAS_USAGE_JOB=morning
# (2026-12-08) The switches adopted after their blind reads (ATLAS_DEEP_FIND, ATLAS_CENT_PRICES, ATLAS_OFFER_TERMS,
# ATLAS_NOT_DEAL, ATLAS_CHAIN_TERMS, ATLAS_CHAIN_FIXES, ATLAS_PAGE_STORE) are code defaults now; this script no longer
# exports them. An operator can still turn one off by exporting it as 0 before the run (docs/DECISIONS.md 2026-12-08
# "Adopted switches become code defaults").
# optional hand bounds for one run (unset: none)
REFRESH_ARGS=()
[[ -n "${ATLAS_REFRESH_USD:-}" ]] && REFRESH_ARGS+=(--usd "$ATLAS_REFRESH_USD")
[[ -n "${ATLAS_REFRESH_WALL_S:-}" ]] && REFRESH_ARGS+=(--wall "$ATLAS_REFRESH_WALL_S")
REVIEW_ARGS=()
[[ -n "${ATLAS_REVIEW_USD:-}" ]] && REVIEW_ARGS+=(--usd "$ATLAS_REVIEW_USD")
# (2026-11-26) the rescreen of no-offer sites at the end of step 1 (atlas/rescreen.py). Off until an operator has
# watched a hand run (a correctness gate, docs/LIMITS.md class C: docs/DECISIONS.md "Rescreen of no-offer sites");
# set 1 here to turn it on. Its run caps are gone (2026-11-27); its per-site period, per-host and per-/24 limits stay
# (2026-12-14, docs/DECISIONS.md "No-offer sites: the rescreen reads the sitemap") on: the ~21,500 no-offer sites were
# never re-read while it was off. A 400-site NYC + San Diego run on a copy of the store (12-14) sent 2,246 requests in
# 16 minutes with no outage, throttle or refusal stop and 12 model calls; each site comes round every 30 days
export ATLAS_RESCREEN="${ATLAS_RESCREEN:-1}"
# (2026-11-27, owner's decision on Nominatim) a scheduled job never asks Nominatim: typed places in asks only
# (thirdparty.POLICY already refuses every batch purpose; this makes the cap 0 for the whole run)
export ATLAS_NOMINATIM_RUN_CAP=0
# (2026-12-22, docs/DECISIONS.md "Signing on, with a stop") signed, until sites refuse more often than ATLAS_WBA_USUAL
export ATLAS_WEB_BOT_AUTH="${ATLAS_WEB_BOT_AUTH:-1}" ATLAS_WBA_USUAL=0.01
export ATLAS_WBA_GUARD="${TMPDIR:-/tmp}/atlas-signing-off.$$"; rm -f "$ATLAS_WBA_GUARD"
export ATLAS_WBA_AGENT="${ATLAS_WBA_AGENT:-https://dealsapi.dev}"
WBA_KEY="${ATLAS_WBA_KEY:-$HOME/Library/Application Support/deals-api-data/web-bot-auth/ed25519.pem}"
if [[ "$ATLAS_WEB_BOT_AUTH" == 1 && ! -r "${~WBA_KEY}" ]]; then
  print -r -- "== $(date -u +%Y-%m-%dT%H:%M:%SZ) WARNING: no Web Bot Auth key at $WBA_KEY: this run is UNSIGNED (python -m dealfinder.webbotauth keygen, then rebuild and redeploy the site)"
  export ATLAS_WEB_BOT_AUTH=0
fi
# (2026-11-27) the page-set cap of 40 a morning is gone, and the review of #81's one-time trial is cleared by the
# 2026-11-27 blind A/B (atlas/page_set.py TRIAL_EVIDENCE; review of #84). `jobs page-set-trial --arm --note ...` starts
# a new 40-read trial for a model or prompt change. ATLAS_PAGE_SET_MAX, if exported, still bounds one run by hand

say() { print -r -- "== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

# (2026-12-15, review of #257) a job holding the lock (an onboarding by hand) is waited for, up to ATLAS_MORNING_WAIT_S
# (default 1 h), instead of skipping the morning. (2026-12-26) The national job holds its own and runs beside this one
WAIT_S="${ATLAS_MORNING_WAIT_S:-3600}"
waited=0
while ! mkdir "$LOCK" 2>/dev/null; do
  holder=$(cat "$LOCK/pid" 2>/dev/null)
  if [[ -z "$holder" ]] || ! kill -0 "$holder" 2>/dev/null; then
    say "taking over a stale lock (pid ${holder:-unknown} is gone)"
    rm -rf "$LOCK" && mkdir "$LOCK" || { say "cannot take the lock"; exit 1; }
    break
  fi
  if (( waited >= WAIT_S )); then
    say "another job holds $LOCK (pid $holder) after ${waited}s of waiting: not starting"
    exit 0
  fi
  (( waited == 0 )) && say "another job holds $LOCK (pid $holder): waiting up to ${WAIT_S}s"
  sleep 30
  waited=$(( waited + 30 ))
done
print -r -- $$ > "$LOCK/pid"
# INT and TERM end the script, once the step that is running has ended (2026-12-22: they removed the lock and went on)
trap 'rm -rf "$LOCK"' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM

failed=0
last_rc=0
step() {
  local name=$1; shift
  say "start $name: $*"
  ATLAS_USAGE_STEP="$name" "$PY" -m dealfinder.atlas.jobs "$@"
  local rc=$?
  say "end $name (exit $rc)"
  (( rc != 0 )) && failed=1
  last_rc=$rc
  return 0
}

cd "$REPO" || exit 1
say "morning sequence start (no spend ceiling, wall or page cap; hand bounds: ${REFRESH_ARGS[*]:-none})"
step refresh refresh "${REFRESH_ARGS[@]}"
if (( last_rc == 2 )); then
  # the day's backup failed (disk full, unwritable data/backups/): the refresh wrote nothing, and no later step may
  # write without that copy either (review of #62)
  say "the day's backup failed: no further step runs (see the refresh's prelude.errors above)"
  exit 2
fi
step chains watch --chains --due --extract
# (2026-12-15, docs/DECISIONS.md "Chain promos from their marketing emails") the chains' marketing emails: pull new
# messages from the promos-inbox Worker (Keychain promos-inbox-token; no Gmail connector) into the private inbox
# folder, then propose their offers to the chain table, so chain-review below settles them. Non-fatal; no site is
# fetched. ATLAS_CHAIN_EMAIL=0 skips it
if [[ "${ATLAS_CHAIN_EMAIL:-1}" != "0" ]]; then
  say "start chain-email: pull + ingest"
  ATLAS_USAGE_STEP=chain-email "$PY" -m dealfinder.atlas.chain_email morning
  rc=$?
  say "end chain-email (exit $rc)"
  (( rc != 0 )) && failed=1
fi
# (2026-12-23, offer_checks.closed_sites) venues whose own stored pages say they closed for good leave the answers; one
# whose page no longer says so comes back. About a minute; no fetch, no LLM; non-fatal
step closed-sites closed-sites
step chain-review chain-review "${REVIEW_ARGS[@]}"
# (2026-12-22, atlas/chain_lists.py) three of the chains' own branch lists a day (each about monthly), then every venue of
# those chains against them: one that is not on its chain's list gets no chain offers. No LLM; non-fatal
step chain-lists chain-lists
# (2026-12-23, atlas/menu_items.py) stored menu prices against the pages the refresh just read: gone lines and closed or
# moved venues go. No LLM, no fetch; nothing to do while no item is stored; non-fatal
step menu-items menu-items --recheck
# (2026-12-16, docs/DECISIONS.md "Event-trigger sponsor deals") after the chain steps, before serving is rebuilt:
# yesterday's finals (each team's own time zone) from the scores provider (Keychain balldontlie-api-key; none: logged
# and skipped), the sponsor rules evaluated, one dated deal per rule that fired, past windows expired. Idempotent,
# non-fatal, no venue or chain site fetched. ATLAS_EVENT_TRIGGERS=0 skips it
if [[ "${ATLAS_EVENT_TRIGGERS:-1}" != "0" ]]; then
  say "start event-triggers"
  ATLAS_USAGE_STEP=event-triggers "$PY" -m dealfinder.atlas.event_triggers morning
  rc=$?
  say "end event-triggers (exit $rc)"
  (( rc != 0 )) && failed=1
fi
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
step tiers tiers --no-fetch
# (review of #84) the fetching is over: the lock is released before catch-up, which sends no request and may run for
# hours with no cap. Held, it would make the next morning (and the weekly audit) find the lock and not start
rm -rf "$LOCK"
trap - EXIT INT TERM
# (2026-12-07, unpriced-fix review) these store-only, idempotent jobs take the morning lock themselves, so they run
# after the script releases it (inside it they exit Busy and apply nothing). Chain rules (#149/#152/#155) on offers
# the chain cycle read; the non-deal hold (#147) on rows written by paths that bypass writer.write_local; the
# no_stated_offer hold (#157) on served rows that state no price. Undo each with --undo --log <same file>.
step chain-repair chain-repair --apply --log "$REPO/data/logs/chain-repair-$STAMP.jsonl"
step not-deals not-deals --apply --log "$REPO/data/logs/not-deals-$STAMP.jsonl"
step hold-unpriced hold-unpriced --apply --log "$REPO/data/logs/hold-unpriced-$STAMP.jsonl"
# (2026-12-22) sites that gave no answer and are due another try: name lookups only; those that resolve go to the national loop
step unreached unreached --apply --no-backup --log "$REPO/data/logs/unreached-$STAMP.jsonl"
# (2026-12-22) Sundays: 200 random labelled sites asked once, for the share we mark falsely (in the coverage report below)
[[ "$(date +%u)" == 7 ]] && step falsely-marked unreached --sample 200
# (2026-12-07, unpriced-fix) the held happy hours whose stored page prints a price near "happy hour": the page-set
# reader (claude -p, no fetch) over those stored pages, each row filled from its priced happy hour and released
# (a page read before from the same text is not read again; a usage limit stops it with nothing applied).
# It runs after the lock is released (it fetches nothing and takes the morning lock itself: under the script's
# lock its own morning_lock would be Busy). UNPRICED_FILL=0 skips it. Undo: unpriced-fill --undo --log <same file>
if [[ "${UNPRICED_FILL:-1}" != "0" ]]; then
  step unpriced-fill unpriced-fill --apply --log "$REPO/data/logs/unpriced-fill-$STAMP.jsonl"
fi
step catch-up catch-up --no-tiers
# (2026-12-14, docs/DECISIONS.md "Stale websites: the finder follows a rebrand, and its finds stay") the site finder
# over every onboarded area's stale websites (dead, parked, another business's or branch's page), one wall for all
# (ATLAS_FIND_SITES_WALL, default 1800 s), each venue at most once in 30 days; it takes the morning lock itself, so
# it runs after the script released it. Renames only with the venue's phone on the new name's site (--renames
# phone). Non-fatal: a failure is logged and the sequence goes on. ATLAS_FIND_SITES=0 skips it
# (2026-12-21, docs/DECISIONS.md "A faster crawl and morning") it runs beside the row check, adjudicate and
# carried-recheck (which fetch nothing and take no lock), after every step that takes the lock (chain-repair to
# catch-up), and is waited for before the graph is built: it is the only fetching job then, as before
FIND_PID=
if [[ "${ATLAS_FIND_SITES:-1}" != "0" ]]; then
  ( step find-sites find-sites --stale --all-areas --apply --renames phone --wall "${ATLAS_FIND_SITES_WALL:-1800}"
    exit $last_rc ) &
  FIND_PID=$!
fi
# (2026-12-10, docs/DECISIONS.md "Row check on by default") every row the steps above CREATED is held pending its row
# check (atlas/row_check.py, ATLAS_ROW_CHECK default on): one `claude -p` call per new row on the subscription, no
# fetch (about 120-270 a morning on the 12-04..12-07 runs, against 500-1,000 extraction calls). Pass: served; fail:
# held, then decided by the adjudicate step below (no human read); no verdict (usage limit): stays held for the next run.
# Store-only. ATLAS_ROW_CHECK=0 stops new rows being staged; this step then settles only rows left from before
step row-check row-check --exit-zero
# (2026-12-11, docs/DECISIONS.md "Held rows adjudicated by machine readers") no human read: every servable row held only
# because it waited for one (still on page, an unlocated rewrite, an unapplied verdict, a row-check fail or another
# job's own mark) is read by two independent machine readers on its stored page text (atlas/adjudicate.py): both serve
# -> served; both reject -> dropped with its reason (stays held; read again in 14 days or when the page text changes);
# else held. Two `claude -p` calls per row on the subscription, no fetch. ADJUDICATE=0 skips it
if [[ "${ADJUDICATE:-1}" != "0" ]]; then
  step adjudicate adjudicate --apply --exit-zero --report "$REPO/data/logs/adjudicate-$STAMP.jsonl"
fi
# (2026-12-10, docs/DECISIONS.md "Carried-deal audit") 300 carried served rows a day (each at most every 30 days, so the
# ~13k pool turns over in about six weeks) read on their stored page text by two readers; both finding the terms
# differ from the page queues that page for the next refresh's full re-read (the row keeps serving meanwhile). About
# 300-320 `claude -p` calls on the subscription, no fetch. CARRIED_RECHECK=0 skips it
if [[ "${CARRIED_RECHECK:-1}" != "0" ]]; then
  step carried-recheck carried-recheck --n 300 --apply
fi
if [[ -n "$FIND_PID" ]]; then
  wait $FIND_PID || failed=1
fi
# (2026-12-27) the reads are done: is each new or reworded offer alcohol only? Only /mcp/chatgpt-directory reads the
# answer (an offer without one is not shown there). Haiku, many rows a call; non-fatal
step only-alcohol only-alcohol --usd 1
# (plan PR 24) the graph is rebuilt last, from a snapshot of what every step above wrote; it writes only data/graph/.
# The ask path reads its candidates from it (plan PR 27: on by default, ATLAS_GRAPH_READ=0 off). A failed check keeps
# yesterday's build; with no build, or one older than 36 h, the store's own read serves (trace.read says why).
step graph-build graph-build --parity sample
"$PY" -m dealfinder.atlas.jobs refresh-status | tee "$REPO/data/reports/refresh-status-$(date -u +%F).txt"
# (2026-12-14, docs/DECISIONS.md "Foursquare OS Places layer and the national onboarding loop") the coverage report
# (store-only: data/reports/coverage-<day>.md and .json; its one line goes in this log)
step coverage coverage
# (2026-12-15, docs/DECISIONS.md "Request log kept 30 days, deleted every morning") the retention the privacy page
# states (https://dealsapi.dev/privacy): `requests` and `seen` rows older than 30 days, `demand_cell` past 90, deleted
# from the live store. Store-only, a few deletes. Non-fatal: a failure is logged and the sequence goes on. The public
# server's snapshot (ops/atlas-public-snapshot.sh, run after this job) is copied from the live store, so it inherits it
step request-log-prune request-log-prune
# ... and, when ATLAS_NATIONAL_HOURS is set (> 0), that many hours of the national onboarding loop after the morning
# (atlas/national.py: next areas of the queue, its own backup, the morning lock per batch). ops/atlas-national.sh runs
# the same loop on its own
if [[ -n "${ATLAS_NATIONAL_HOURS:-}" && "${ATLAS_NATIONAL_HOURS}" != "0" ]]; then
  step national national run --hours "$ATLAS_NATIONAL_HOURS" --quiet off
fi
# (2026-12-15) the open-source repo sync, last: it exits 0 at once unless enabled in its own config outside the repo, and a
# refusal (any scanner finding) fails this sequence so it is seen. Its own script says what it checks
if [[ -x "$REPO/ops/public-sync.sh" ]]; then
  zsh "$REPO/ops/public-sync.sh" || { say "public-sync failed"; failed=1; }
fi
# (2026-12-21, dealfinder/usage.py) the day's usage line for the owner, last: weekly % used (the CLI's own reading),
# projected % at reset and the top 3 consumers; also written to deals-api-data/usage/today.json. Non-fatal
usage_line=$(ATLAS_USAGE_STEP=usage "$PY" -m dealfinder.atlas.jobs usage --today 2>/dev/null | tail -1)
# (2026-12-21, atlas/growth_report.py) the growth report: external clients, asks, MCP clients and channels from the
# public server's attribution files, site views and crawler hits from Cloudflare when its token exists. No model call;
# writes deals-api-data/growth/today.json and the week's markdown. Non-fatal
growth_line=$("$PY" -m dealfinder.atlas.jobs growth --days 7 2>/dev/null | tail -1)
say "morning sequence end (failed=$failed) | ${usage_line:-usage: not read} | ${growth_line:-growth: not read}"
exit $failed
