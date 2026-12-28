"""Atlas store: the venue-deal graph (docs/ATLAS.md). One SQLite file, data/atlas.db (gitignored).

Nodes: cells (map squares), venues (OpenStreetMap, the seeded map layer), brands, deals, evidence pages, each
deal's time windows (time_window: atlas/windows.py), each deal's dish links (deal_dish: atlas/dishes.py) and each
deal's conditions (deal_condition: atlas/conditions.py).
Edges: venue -> cell (venues.cell), venue -> brand (venues.brand_key), deal -> venue or deal -> brand (deals.scope),
deal -> evidence (evidence.deal_id), deal -> any dimension (tags: daypart, category, cuisine, item, gate).
Nothing here is seeded with deals: deals arrive only from discovery jobs (atlas/discover.py), each tied to the
cell or brand whose search found it (jobs).

This module is the shared contract. Other atlas modules read and write through these tables and helpers; they do not
ALTER the schema (ask the orchestrator: bump SCHEMA_VERSION here instead).
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB = Path(os.environ.get("DEALFINDER_ATLAS_DB") or Path(__file__).resolve().parent.parent.parent / "data" / "atlas.db")
SCHEMA_VERSION = 21                 # 2: time_window (atlas/windows.py); 3: deal_dish (atlas/dishes.py); 4: deal_tier;
                                      # 5: deal_refresh + page_watch.mblocks (atlas/refresh.py); 6: onboarded_area
                                      # 7: watch_subpage (atlas/refresh.py); 8: site_page (atlas/site_pages.py)
                                      # 9: refresh_retirement (atlas/refresh.py)
                                      # 10: refresh_restoration, deal_change (atlas/refresh.py)
                                      # 11: deal_override (atlas/overrides.py)
                                      # 12: page_snapshot, deal_field, deal_change.page_hash / extractor
                                      #     (atlas/lineage.py, atlas/writer.py: evidence v2)
                                      # 13: deal_triggers dropped when empty (drop_empty_triggers)
                                      # 14: decision_page (atlas/refresh.py: full page text of each decision)
                                      # 15: page_reread (atlas/refresh.py: requested re-reads, always one LLM call)
                                      # 16: rescreen_site (atlas/rescreen.py: the no-offer sites' rescreen cycle)
                                      # 17: rolling_entry, rolling_cache, rolling_page (atlas/rolling.py)
                                      # 18: page_raw (atlas/catchup.py; review of #84: CREATE IF NOT EXISTS, so
                                      #     the first connect of new code adds it, older code ignores it)
                                      # 19: demand_cell (atlas/venue_state.py; CREATE IF NOT EXISTS as 18)
                                      # 21: row_mark + its triggers (graph read's change marker, below)
                                      # 20: fetch_cause (atlas/fetch_cause.py; CREATE IF NOT EXISTS as 18)
                                      # (2026-12-06, no bump) deal_condition (atlas/conditions.py; CREATE IF NOT
                                      #     EXISTS as 18: the first connect of new code adds it, older code ignores it)
                                      # (2026-12-06, no bump) chain_page (atlas/chain_offers.py: the text of every
                                      #     chain page a brand job or chain check read; CREATE IF NOT EXISTS as 18)
                                      # (2026-12-09, no bump) hold, venue_hours, venue_closure, venue_closed_days,
                                      #     venue_closed + the meta_* triggers (graph plan PR 20: TYPED_DDL)
                                      # (2026-12-09, no bump) chain_offer_window / _item / _dish / _source + the
                                      #     chain_offer triggers (graph plan PR 22: CHAIN_TYPED_DDL)
                                      # (2026-12-09, no bump) venues.h3: the venue's H3 cell (graph plan PR 19;
                                      #     ALTER on connect, NULL until `jobs h3-backfill` or the next write)
                                      # (2026-12-07, no bump) page_read (atlas/page_store.py: the text of every
                                      #     venue page read, switch ATLAS_PAGE_STORE; CREATE IF NOT EXISTS as 18)
                                      # (2026-12-16, no bump) event_rule, event_deal (atlas/event_triggers.py:
                                      #     sponsor deals a game turns on; created there by ensure(), as 18)

# ---- vocabulary (the graph's dimensions) ----
DAYPARTS = ("breakfast", "brunch", "lunch", "happy_hour", "dinner", "late_night")
CATEGORIES = ("drinks", "food", "coffee", "dessert")
DEAL_TYPES = ("price_point", "percent_off", "amount_off", "bogo", "free_item", "bundle", "happy_hour", "special")
GATES = ("app", "loyalty", "code", "dine_in", "pickup_only", "delivery_only", "min_spend", "new_customer",
         "student", "senior", "military", "kids", "bar_only", "membership", "card")
TRUST = ("confirmed", "corroborated", "reported")  # see docs/ATLAS.md "Trust"
TOPICS = ("drinks", "day_food", "night_food")       # discovery passes per cell
EVIDENCE_KINDS = ("venue_site", "brand_site", "press", "editorial", "directory", "social", "other")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

-- seeded map layer (OpenStreetMap, ODbL). source: 'osm' | 'agent' (a venue a discovery agent found that OSM lacks,
-- geocoded from its street address) | 'overture' (an Overture Maps place OSM lacks: atlas/layers.py).
CREATE TABLE IF NOT EXISTS venues (
  venue_id TEXT PRIMARY KEY,            -- 'node/123' | 'way/45' | 'agent/<sha12>'
  name TEXT NOT NULL, norm_name TEXT, brand_key TEXT, amenity TEXT, cuisine TEXT,
  lat REAL NOT NULL, lon REAL NOT NULL, cell TEXT NOT NULL,
  website TEXT, opening_hours TEXT, addr TEXT, source TEXT DEFAULT 'osm', fetched_at TEXT,
  h3 TEXT);                             -- (2026-12-09, graph plan PR 19) H3 cell, resolution H3_RES: h3_cell(lat, lon)
CREATE INDEX IF NOT EXISTS venues_latlon ON venues(lat, lon);
CREATE INDEX IF NOT EXISTS venues_cell ON venues(cell);
CREATE INDEX IF NOT EXISTS venues_brand ON venues(brand_key);

-- facts about a venue from the open-data venue layers (atlas/layers.py), one row per venue, field and layer, so
-- each layer's work can be told apart and reversed. field: website (also written to venues.website, only where it
-- was empty) | phone | socials | added (the layer created the venue) | last_inspected | possibly_closed | alcohol |
-- site_check ('ok' | 'fail:<why>' for the venue's Overture website; release = the address checked, ref = status and
-- final URL). layer: overture | dohmh | sla | sitecheck. release: the dataset's release or pull date. ref: the
-- record's id in that dataset.
CREATE TABLE IF NOT EXISTS venue_facts (
  venue_id TEXT NOT NULL, field TEXT NOT NULL, value TEXT, layer TEXT NOT NULL, release TEXT, ref TEXT, at TEXT,
  PRIMARY KEY (venue_id, field, layer));
CREATE INDEX IF NOT EXISTS venue_facts_field ON venue_facts(field, layer);

-- which OSM tiles are loaded (venues are fetched lazily, one tile at a time, anywhere in the world)
CREATE TABLE IF NOT EXISTS venue_tiles (
  tile TEXT PRIMARY KEY, fetched_at TEXT, n INTEGER, status TEXT, error TEXT);

CREATE TABLE IF NOT EXISTS brands (
  brand_key TEXT PRIMARY KEY, name TEXT, domains TEXT,   -- JSON list of the brand's own hosts
  deals_url TEXT, n_venues INTEGER DEFAULT 0);

CREATE TABLE IF NOT EXISTS deals (
  deal_id TEXT PRIMARY KEY,             -- deal_key(): stable across re-discovery and rewording
  scope TEXT NOT NULL,                  -- 'venue' | 'brand'
  venue_id TEXT, brand_key TEXT,        -- exactly one is set, by scope
  regions TEXT,                         -- brand deals: JSON list of US state codes, NULL = national
  title TEXT NOT NULL,                  -- <= 110 chars, concrete: "$5 drafts, $7 margaritas, half-off oysters"
  summary TEXT,                         -- one sentence a person can act on
  items TEXT,                           -- JSON [{"name","price","regular_price"}] (prices may be null)
  deal_type TEXT,                       -- DEAL_TYPES
  days TEXT,                            -- JSON list Mon=0..Sun=6; NULL = every day
  start_time TEXT, end_time TEXT,       -- 'HH:MM' local 24h; NULL start + NULL end = all day (opening hours)
  valid_from TEXT, valid_to TEXT,       -- ISO dates inclusive; NULL = standing
  code TEXT, channel TEXT,              -- channel: in_store | app | online | delivery | pickup | any
  price REAL, regular_price REAL,       -- headline item, when known
  savings_abs REAL, savings_pct REAL,   -- estimated from items / text; NULL when unknown
  value REAL DEFAULT 0,                 -- 0..1 deal-quality score (atlas/rank.py: value_of), stored at upsert
  trust TEXT NOT NULL,                  -- TRUST
  status TEXT DEFAULT 'active',         -- active | expired | rejected
  first_seen TEXT, last_checked TEXT, last_confirmed TEXT,
  found_by TEXT);                       -- job key that last found it
CREATE INDEX IF NOT EXISTS deals_venue ON deals(venue_id);
CREATE INDEX IF NOT EXISTS deals_brand ON deals(brand_key);

-- the multidimensional part: every deal is tagged along each dimension it has
CREATE TABLE IF NOT EXISTS tags (
  deal_id TEXT NOT NULL, dim TEXT NOT NULL, value TEXT NOT NULL,   -- dim: daypart | category | cuisine | item | gate
  PRIMARY KEY (deal_id, dim, value));
CREATE INDEX IF NOT EXISTS tags_dim ON tags(dim, value);

CREATE TABLE IF NOT EXISTS evidence (
  deal_id TEXT NOT NULL, url TEXT NOT NULL, host TEXT, kind TEXT,  -- EVIDENCE_KINDS
  quote TEXT,                           -- <= 160 chars from the page; never whole-page text
  source_date TEXT,                     -- date the page gives for itself, when any
  page_confirmed INTEGER DEFAULT 0,     -- 1: we fetched the page ourselves and the deal's key facts are on it
  checked_at TEXT,
  PRIMARY KEY (deal_id, url));

-- discovery jobs. key: 'cell:<cell>:<topic>' | 'brand:<brand_key>'
CREATE TABLE IF NOT EXISTS jobs (
  key TEXT PRIMARY KEY, kind TEXT, status TEXT,   -- queued | running | done | failed
  queued_at TEXT, started_at TEXT, finished_at TEXT,
  n_found INTEGER, n_stored INTEGER, model TEXT, cost_usd REAL, wall_s REAL, error TEXT, priority INTEGER DEFAULT 0);

-- novelty: what a client (opaque id chosen by the caller, stored hashed) has already been shown
CREATE TABLE IF NOT EXISTS seen (
  client TEXT NOT NULL, deal_id TEXT NOT NULL, first_shown TEXT, last_shown TEXT, n INTEGER DEFAULT 1,
  PRIMARY KEY (client, deal_id));

-- request log for demand and evals: coordinates rounded to 2 decimals, no IPs, no free text
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, lat2 REAL, lon2 REAL, cell TEXT, intent TEXT, n_deals INTEGER,
  coverage TEXT, wall_ms INTEGER);
-- (schema 19, atlas/venue_state.py) demand where the map has venue websites nobody has read: one row per 0.1-degree
-- grid square (cell '<i>_<j>', about 11 km), UTC day and kind of ask (a closed vocabulary: any | a daypart | a category
-- | item; never the person's words, an item's name, an IP, a client id or a time of day); asks counted, unread = the
-- most unread venue sites one ask's circle held. Rows older than venue_state.DEMAND_KEEP_DAYS (90) are deleted.
CREATE TABLE IF NOT EXISTS demand_cell (
  cell TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL, asks INTEGER NOT NULL DEFAULT 0, unread INTEGER,
  PRIMARY KEY (cell, day, kind));

-- (schema 20, 2026-12-04, atlas/fetch_cause.py) why a fetch verdict was refused / failed / unreadable: one row per
-- address and source (the latest wins), written beside the verdict (page_watch refused / failed / screened_none, the
-- site check's fail:*), from what that fetch already had in hand. Record only: nothing reads it to decide a fetch.
-- source 'site_check' | 'screen' | 'refresh'; verdict the verdict as stored ('refused', 'failed', 'fail:blocked', ...);
-- basis 'fetch' (this process made the fetch), 'host' (the last fetch on that host), 'reused:<source>' (the verdict
-- was reused from an earlier row) or 'none' (no fetch seen); stage where the fetch stopped (robots, resting,
-- blocked_host, paced, no_slot, exception, http, challenge, pdf, image, redirects); robots allowed | disallowed |
-- disallowed_cap | http_<n> | unreachable | busy | redirect_refused | not_checked; net_error dns | non_public |
-- connect_timeout | connect_refused | tls | read_timeout | protocol | connect_error | other:<type>; edge the CDN /
-- firewall from the headers; challenge the challenge vendor seen (header or page); body empty | js_shell. No page text.
CREATE TABLE IF NOT EXISTS fetch_cause (
  url TEXT NOT NULL, source TEXT NOT NULL, owner TEXT, verdict TEXT, at TEXT, basis TEXT,
  stage TEXT, status INTEGER, server TEXT, edge TEXT, challenge TEXT, robots TEXT, net_error TEXT,
  content_type TEXT, body TEXT, error TEXT,
  PRIMARY KEY (url, source));

-- when a deal runs, one row per window (atlas/windows.py: the columns, how they are derived, the "unknown" state).
-- Derived from the deals row (and its own words) at upsert and by `python -m dealfinder.atlas.jobs windows`.
CREATE TABLE IF NOT EXISTS time_window (
  deal_id TEXT NOT NULL, ord INTEGER NOT NULL,
  days TEXT, days_basis TEXT NOT NULL CHECK (days_basis IN ('stated','daily','unstated','event')),
  start_time TEXT, end_time TEXT,
  hours_basis TEXT NOT NULL CHECK (hours_basis IN ('stated','start_only','end_only','all_day','unstated','event')),
  crosses_midnight INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL CHECK (source IN ('row','text')), source_text TEXT, sig TEXT NOT NULL,
  PRIMARY KEY (deal_id, ord));
-- a change of the row's days or hours, by any writer, drops its windows (windows.set_row writes the new ones)
CREATE TRIGGER IF NOT EXISTS schedule_moved AFTER UPDATE OF days, start_time, end_time ON deals
WHEN OLD.days IS NOT NEW.days OR OLD.start_time IS NOT NEW.start_time OR OLD.end_time IS NOT NEW.end_time BEGIN
  DELETE FROM time_window WHERE deal_id = NEW.deal_id;
END;

-- what a deal is for: its title / items linked to Dish objects (ontology.json item facet + branded; atlas/dishes.py:
-- the columns, provenance, the explicit unlinked state). Derived at upsert and by `python -m dealfinder.atlas.jobs dishes`.
CREATE TABLE IF NOT EXISTS deal_dish (
  deal_id TEXT NOT NULL, ord INTEGER NOT NULL, name TEXT NOT NULL,
  dish_id TEXT,                                          -- NULL = explicitly unlinked
  via TEXT NOT NULL CHECK (via IN ('rule','curated','model','none')),
  words TEXT, sig TEXT NOT NULL,
  CHECK ((dish_id IS NULL) = (via = 'none') OR via = 'curated'));
CREATE INDEX IF NOT EXISTS deal_dish_deal ON deal_dish(deal_id);
CREATE INDEX IF NOT EXISTS deal_dish_dish ON deal_dish(dish_id);

-- "did this help": one row per MCP log_outcome call (the owner's own words only); `jobs outcomes` sums it
CREATE TABLE IF NOT EXISTS outcome_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, deal_id TEXT, used INTEGER, saved REAL, note TEXT);

-- change detection (atlas/watch.py, `jobs watch`): one row per page we re-check. Hashes of the page's normalised main
-- text, never the text itself. outcome: new | unchanged_304 | unchanged_hash | changed | thin | refused | failed | skipped
CREATE TABLE IF NOT EXISTS page_watch (
  url TEXT PRIMARY KEY, scope TEXT, owner TEXT,            -- scope 'brand' (owner = brand_key) | 'venue' (owner = venue_id)
  etag TEXT, last_modified TEXT,                           -- the page's validators, sent back as a conditional GET
  page_hash TEXT, blocks TEXT, chars INTEGER, bytes INTEGER,   -- blocks: JSON list of per-block hashes
  status INTEGER, outcome TEXT, checked_at TEXT, changed_at TEXT,
  checks INTEGER DEFAULT 0, changes INTEGER DEFAULT 0, new_blocks INTEGER, gone_blocks INTEGER,
  needs_extract INTEGER DEFAULT 0,                         -- 1: an offer block changed since the last extraction
  extracted_hash TEXT, extracted_at TEXT, interval_h REAL, next_due TEXT, error TEXT,
  norm_v INTEGER,                                          -- watch.NORM_V the hashes were made with
  offers_stated INTEGER, offers_found INTEGER,             -- (local screen) offers the page states / the rows covered
  mblocks TEXT);                                           -- (refresh) per-block hashes with dates masked (date rolls)
-- (local screen, atlas/screen.py) outcome 'screened_none': the site was read once and posts nothing we store; error
-- holds why (no_offers | dead | parked | refused | script_only | robots | not_own_site ...); the cell sweep skips it
-- until next_due (30 days)

-- chain offers as a first-class table (atlas/chain_offers.py; the read path for chain offers): one row per national
-- chain offer, joined to branches by brand_key at ask time. status: active | uncertain (served labelled, never
-- leading) | excluded (sign-up / new-customer / paid membership: kept, never served) | ended | rejected.
-- confidence: high | medium | low (from its sources' kind and age). offer_kind: lto | standing | happy_hour | NULL (unknown).
CREATE TABLE IF NOT EXISTS chain_offer (
  offer_id TEXT PRIMARY KEY, brand_key TEXT NOT NULL, title TEXT NOT NULL, terms TEXT, price REAL,
  items TEXT, dishes TEXT, windows TEXT, dayparts TEXT,  -- JSON: items, Dish ids, typed windows, dayparts
  offer_kind TEXT, deal_type TEXT, code TEXT, regular_price REAL, categories TEXT,  -- (review of #37: what the ranker reads)
  tags TEXT, savings_abs REAL, savings_pct REAL,          -- (chain table PR) every other tag dim + savings: nothing lost
  serves TEXT, min_qty INTEGER,                           -- (2026-11-20) one | group, and "2 or more": by rule from its terms
  valid_from TEXT, valid_to TEXT, gates TEXT, audience TEXT, channel TEXT, participating INTEGER DEFAULT 0,
  regions TEXT, sources TEXT,                             -- JSON [{url, kind, quote, source_date, checked_at, page_confirmed}]
  checked_at TEXT, confidence TEXT, status TEXT NOT NULL, first_seen TEXT, updated_at TEXT, from_deal TEXT);
CREATE INDEX IF NOT EXISTS chain_offer_brand ON chain_offer(brand_key, status);
-- serving tier of a venue deal (atlas/tiers.py, one function decides it): confirmed (may lead, "per the venue's site,
-- checked <page_checked>") | stated (a lead, never first over a confirmed or chain row, never "on now") | unserved
-- (never returned). reasons: the rules that kept it out of the tier above; features: the checked facts (JSON); url:
-- the page judged; page_checked: when that page was read; src: page | osm (OpenStreetMap happy_hours); rule_v: tiers.RULE_V
CREATE TABLE IF NOT EXISTS deal_tier (
  deal_id TEXT PRIMARY KEY, tier TEXT NOT NULL CHECK (tier IN ('confirmed','stated','unserved')), reasons TEXT,
  features TEXT, url TEXT, page_checked TEXT, src TEXT NOT NULL DEFAULT 'page', rule_v INTEGER, at TEXT);
-- whose site it is (atlas/tiers.py site_identity, rule v4): one row per (venue, site) from the site's saved pages.
-- identity: matches (the venue's street or phone is on the site) | multi_location (several places on the site, or
-- other stored venues list it) | contradicts (another area's or another stored venue's site: its rows unserved) |
-- unknown. site_elsewhere: contradicts AND the site is the venue's website on file (that website prints only another
-- place: usually another branch's page, rarely another business's; kept, not
-- deleted). detail: the signals (JSON)
CREATE TABLE IF NOT EXISTS venue_site_identity (
  venue_id TEXT NOT NULL, site TEXT NOT NULL, identity TEXT NOT NULL, why TEXT, site_elsewhere INTEGER DEFAULT 0,
  detail TEXT, at TEXT, PRIMARY KEY (venue_id, site));
-- the refresh link of a stored local deal (atlas/refresh.py, `jobs refresh`): the one page that supports it (its
-- cited own-site page, enrolled in page_watch) and the last morning read's verdict. verdict: present | absent (one
-- or more misses; expires only on a second miss on a later run) | expired | NULL (not read yet). how: quote |
-- normalised | facts:<match> | carried (304 or same page hash as the read that found it). blocked: why the page
-- cannot be refreshed (the screen's verdict: refused, dead ...); such rows stay on upkeep's per-deal recheck.
CREATE TABLE IF NOT EXISTS deal_refresh (
  deal_id TEXT PRIMARY KEY, url TEXT NOT NULL, linked_at TEXT, blocked TEXT,
  verdict TEXT, how TEXT, page_hash TEXT, confirmed_at TEXT, checked_at TEXT,
  misses INTEGER DEFAULT 0, first_miss_at TEXT, last_miss_at TEXT, reason TEXT, verdict_at TEXT);
CREATE INDEX IF NOT EXISTS deal_refresh_url ON deal_refresh(url);
CREATE INDEX IF NOT EXISTS evidence_url ON evidence(url);
-- the evidence of every retirement the morning refresh makes (atlas/refresh.py settle, 2026-11-23 "Retirement fails
-- safe"): the page text the re-read verdict was made on (excerpt: zlib, at most refresh.VERDICT_CHARS characters), the
-- verdict (gone | changed, with the deciding quote and note), the matcher rule that missed (rule: past_dated |
-- quote_gone | price_changed ...), the time, and the deal's refresh state before it (prior, JSON), so a retirement can
-- be audited and undone with no fetch (`jobs refresh-reeval`). restored_at / restored_by: set when it was undone.
CREATE TABLE IF NOT EXISTS refresh_retirement (
  deal_id TEXT NOT NULL, retired_at TEXT NOT NULL, url TEXT, rule TEXT, reason TEXT, verdict TEXT, verdict_quote TEXT,
  verdict_note TEXT, model TEXT, page_hash TEXT, text_kind TEXT, page_chars INTEGER, excerpt BLOB, prior TEXT,
  restored_at TEXT, restored_by TEXT, PRIMARY KEY (deal_id, retired_at));
-- (2026-11-23, op55) the evidence of every restoration `jobs refresh-reeval --apply` makes, as a retirement keeps its
-- own: the page text the decision was made on (excerpt: zlib, at most refresh.VERDICT_CHARS), where it came from
-- (text_from: saved_pages | fetched | retirement_evidence), the action and why (matcher rule, or the verdict with its
-- quote and note), the model, and the call's cost; retired_at names the retirement it undid
CREATE TABLE IF NOT EXISTS refresh_restoration (
  deal_id TEXT NOT NULL, restored_at TEXT NOT NULL, retired_at TEXT, url TEXT, action TEXT, how TEXT, verdict TEXT,
  verdict_quote TEXT, verdict_note TEXT, model TEXT, text_kind TEXT, text_from TEXT, page_chars INTEGER, excerpt BLOB,
  cost_usd REAL, PRIMARY KEY (deal_id, restored_at));
-- (2026-11-23, op55) a stored offer whose page now states it with other terms. status: replaced (a new row,
-- new_deal_id; the old one retired; since 2026-11-27 also a page-set duplicate retired beside the row kept) | updated |
-- invalid | split (rows of the verdict's replacement path, removed 2026-11-27: atlas/page_set.py rewrites in place
-- through the one writer, deal_change `rewritten`; the old rows stay). old_terms / new_terms: JSON; excerpt: the page
-- text the verdict read (zlib, at most refresh.VERDICT_CHARS; review of #57)
CREATE TABLE IF NOT EXISTS deal_change (
  old_deal_id TEXT NOT NULL, at TEXT NOT NULL, new_deal_id TEXT, url TEXT, source TEXT, status TEXT, reason TEXT,
  verdict_quote TEXT, verdict_note TEXT, old_terms TEXT, new_terms TEXT, excerpt BLOB, PRIMARY KEY (old_deal_id, at));
CREATE INDEX IF NOT EXISTS deal_change_new ON deal_change(new_deal_id);
-- a venue's linked happy-hour / specials page the morning refresh enrolled itself (atlas/refresh.py `enrol_subpages`):
-- at most refresh.SUBPAGES_PER_SITE per site (registrable domain), same site only; parent: the watched page linking it
CREATE TABLE IF NOT EXISTS watch_subpage (
  url TEXT PRIMARY KEY, site TEXT NOT NULL, parent TEXT, owner TEXT, enrolled_at TEXT);
CREATE INDEX IF NOT EXISTS watch_subpage_site ON watch_subpage(site);
-- a venue site's home or contact page as last read (atlas/site_pages.py): the evidence venue identity reads
-- (tiers.site_identity), so `jobs tiers` and the refresh judge identity with no fetch. text: zlib-compressed visible
-- text (bounded, head + tail) with its JSON-LD address / telephone after tiers.LD_MARK; NULL until first read.
-- src: watch (saved when the morning refresh reads it anyway) | identity (enrolled for identity: first read spread
-- over mornings, re-read monthly at due_at). status: ok | enrolled | failed | refused
CREATE TABLE IF NOT EXISTS site_page (
  url TEXT PRIMARY KEY, site TEXT NOT NULL, role TEXT, venue_id TEXT, text BLOB, chars INTEGER, read_at TEXT,
  due_at TEXT, src TEXT NOT NULL, status TEXT, tries INTEGER DEFAULT 0, prio INTEGER, checked_at TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS site_page_site ON site_page(site);
CREATE INDEX IF NOT EXISTS site_page_due ON site_page(src, due_at);
-- (2026-12-21, docs/DECISIONS.md "A faster crawl and morning") siblings.candidates asks by venue, once per page decided
CREATE INDEX IF NOT EXISTS site_page_venue ON site_page(venue_id);
CREATE INDEX IF NOT EXISTS page_watch_owner ON page_watch(owner);
-- an area `jobs onboard` covered (atlas/onboard.py): its boundary's source and box, the map tiles it touches (how
-- `jobs refresh-status` finds the area's pages), counts at the last run, and status complete | partial | running
CREATE TABLE IF NOT EXISTS onboarded_area (
  area_key TEXT PRIMARY KEY, name TEXT, source TEXT, geoid TEXT, bbox TEXT, tiles TEXT, status TEXT,
  venues INTEGER, sites INTEGER, screened INTEGER, offer_sites INTEGER, deals INTEGER, cost_usd REAL,
  first_at TEXT, last_run_at TEXT, last_report TEXT);
-- every proposed change to a chain offer: who proposed it, the rule that settled it, or the reviewer who decided
CREATE TABLE IF NOT EXISTS chain_offer_change (
  change_id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, at TEXT, offer_id TEXT, brand_key TEXT,
  kind TEXT,                                              -- add | update | end
  before TEXT, after TEXT, proposed_by TEXT,              -- page_reader | press | archive | newsletter | migration
  evidence TEXT, rule TEXT,
  verdict TEXT,                                           -- auto_applied | queued | approved | rejected
  reviewer TEXT, note TEXT, decided_at TEXT);             -- reviewer: rules | agent | owner
-- the owner's hand corrections of local (venue) deals, `jobs deal-override` (atlas/overrides.py): a change log, one row
-- per decision, the latest row per deal in force. status: rejected | unserved | restore (lifts the one before).
-- before: the deal's status and tier when decided (JSON); url / quote: the cited page line the decision rests on, so a
-- row re-read from the same line under another id gets the same decision (inherited_from: the decided deal)
CREATE TABLE IF NOT EXISTS deal_override (
  change_id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, deal_id TEXT NOT NULL, venue_id TEXT,
  status TEXT NOT NULL CHECK (status IN ('rejected','unserved','restore')), reason TEXT, by TEXT, before TEXT,
  url TEXT, quote TEXT, inherited_from TEXT);
CREATE INDEX IF NOT EXISTS deal_override_deal ON deal_override(deal_id);
CREATE INDEX IF NOT EXISTS deal_override_venue ON deal_override(venue_id);
-- (schema 12, evidence v2: atlas/lineage.py) a page's normalised visible text as read (verify.page_text, <= 300k
-- characters), stored once per content: hash = sha256 of the text (32 hex), text zlib. norm: how it was normalised.
-- url / at: where and when it was first stored (one text may be several URLs' or reads')
CREATE TABLE IF NOT EXISTS page_snapshot (
  hash TEXT PRIMARY KEY, text BLOB NOT NULL, chars INTEGER, norm TEXT, url TEXT, at TEXT);
-- (2026-12-21) siblings.held_text looks a page's saved text up by url: without this each look read all 120,000 rows
-- (80 ms, ~19 a decided page: most of the refresh's 47 minutes of page-set writing on 12-21)
-- url alone, not (url, at): two texts of one url with the same `at` then still sort first stored first, as before
CREATE INDEX IF NOT EXISTS page_snapshot_url ON page_snapshot(url);
-- (schema 14, 2026-11-25 "Dated listings") the full text of every page a refresh decision rested on: a retirement, a
-- "changed" replacement, a re-point or a sibling confirmation, each page (role: cited | sibling) as a page_snapshot
-- (content-hashed, so a page read for several decisions is stored once; at most refresh.DECISION_CHARS characters).
-- kind: retired | replaced | updated | repointed | sibling_confirmed. Never deleted by lineage.drop_unreferenced.
CREATE TABLE IF NOT EXISTS decision_page (
  deal_id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL, role TEXT, hash TEXT NOT NULL,
  chars INTEGER, PRIMARY KEY (deal_id, at, url));
CREATE INDEX IF NOT EXISTS decision_page_hash ON decision_page(hash);
-- (2026-12-06, chain precision) every chain page the brand job, the chain table's daily check or its reviewer read:
-- one row per (url, page_snapshot hash), dated by the newest read of that text; the text is a page_snapshot (visible
-- text, content-hashed and compressed, at most chain_offers.CHAIN_PAGE_CHARS). chain_offers.store_pages keeps the
-- CHAIN_PAGE_KEEP newest texts of a url; lineage.drop_unreferenced never drops a hash this table names. Read by the
-- audits (eval_gate.Store.page_text and chain_repair.stored_page find it by its url in page_snapshot).
CREATE TABLE IF NOT EXISTS chain_page (
  url TEXT NOT NULL, hash TEXT NOT NULL, brand_key TEXT, read_at TEXT NOT NULL, first_read TEXT, job TEXT,
  PRIMARY KEY (url, hash));
CREATE INDEX IF NOT EXISTS chain_page_hash ON chain_page(hash);
-- (2026-12-07, docs/DECISIONS.md "Venue page store"; atlas/page_store.py, switch ATLAS_PAGE_STORE, default on since 12-08) the
-- visible text of every venue page the refresh, the rescreen and the sweep / screen read: one row per (url,
-- page_snapshot hash), first and newest read of that text (a 304 re-dates the current text when page_watch.page_hash
-- still equals watch_hash). The snapshot has no url (as chain_page). page_store.KEEP newest texts per url; a text not
-- read for page_store.RETAIN_D days is pruned. Internal, for audits and re-extraction only, never served.
CREATE TABLE IF NOT EXISTS page_read (
  url TEXT NOT NULL, hash TEXT NOT NULL, owner TEXT, read_at TEXT NOT NULL, first_read TEXT NOT NULL, job TEXT,
  watch_hash TEXT, chars INTEGER, PRIMARY KEY (url, hash));
CREATE INDEX IF NOT EXISTS page_read_hash ON page_read(hash);
CREATE INDEX IF NOT EXISTS page_read_at ON page_read(read_at);
-- (schema 15, 2026-11-26) a re-read someone asked for (an operator's or reviewer's list, `jobs reread`, the refresh
-- audit, a tiers schedule conflict, a refresh verdict whose new terms could not be stored): the next refresh sends the
-- page's offer blocks to the extraction once, even when stored quotes already cover them (page_watch.needs_extract
-- alone is the automatic retry, which skips covered blocks). done_at NULL = pending; result: what the call did;
-- last_try: why the latest run did not do it (unreadable page, no room under the caps). A new ask re-opens the row.
-- (review of #71) fails: runs where the page itself failed (the 3rd closes the ask, result 'gave up ...'); held: JSON
-- [{deal_id, changed}] of the owner-held rows on the page when the re-read ran (refresh._held_after)
CREATE TABLE IF NOT EXISTS page_reread (
  url TEXT PRIMARY KEY, asked_at TEXT NOT NULL, asked_by TEXT, reason TEXT, deal_id TEXT,
  done_at TEXT, result TEXT, tries INTEGER DEFAULT 0, last_try_at TEXT, last_try TEXT, fails INTEGER DEFAULT 0,
  held TEXT);
-- (schema 16, 2026-11-26) the rescreen of no-offer sites (atlas/rescreen.py): per site (page_watch url of its
-- screened_none / no_offers row) the rescreens that ended in a verdict (cycles), failed reads in a row (fails: the
-- MAX_FAILS-th records the site `failed`), the last try and its result, when it was last screened by the rescreen,
-- how often it went to the full screen (escalations) and how often its home page text had changed (home_changes),
-- and the happy-hour / specials links (link tier 3) its home page showed (deal_links, JSON). page_watch.checked_at
-- stays the site's last screen, which coverage reads.
CREATE TABLE IF NOT EXISTS rescreen_site (
  url TEXT PRIMARY KEY, owner TEXT, cycles INTEGER DEFAULT 0, fails INTEGER DEFAULT 0, last_try_at TEXT,
  last_result TEXT, screened_at TEXT, escalations INTEGER DEFAULT 0, home_changes INTEGER DEFAULT 0, deal_links TEXT,
  looked_links TEXT);
-- (schema 12) per-field evidence of a local deal: for each of price(s), item(s), days, hours, conditions and venue, the
-- span of the snapshot that states it as a W3C Web Annotation TextQuoteSelector (exact, prefix, suffix) with its
-- TextPositionSelector (pos_start, pos_end), the stored value it supports (value; days and hours in OSM opening_hours syntax), how it was
-- found (quote | near | model | page | none = not located), agrees (the span states the stored value), the page
-- (url, page_hash -> page_snapshot, fetched_at), the extractor and locator versions, written at; checked_at: the last
-- refresh read that found every located field (atlas/writer.py writes it; refresh.judge_deal checks it)
CREATE TABLE IF NOT EXISTS deal_field (
  deal_id TEXT NOT NULL, field TEXT NOT NULL, ord INTEGER NOT NULL DEFAULT 0, value TEXT,
  exact TEXT, prefix TEXT, suffix TEXT, pos_start INTEGER, pos_end INTEGER, how TEXT NOT NULL, agrees INTEGER DEFAULT 0,
  url TEXT, page_hash TEXT, fetched_at TEXT, extractor TEXT, locator_v INTEGER, at TEXT, checked_at TEXT,
  PRIMARY KEY (deal_id, field, ord));
CREATE INDEX IF NOT EXISTS deal_field_page ON deal_field(page_hash);
-- (schema 17, 2026-11-27) rolling day-by-day specials pages (atlas/rolling.py). rolling_entry: per page (canonical URL)
-- and entry (key: hash of its normalised words) the accumulated state (JSON: text, weekdays with their windows and the
-- date each was last listed, dates listed, first / last seen, ended) and the deals written for it. rolling_cache: per
-- site and entry the reading of its words (JSON: kind offer | menu_item | event | other, deal_type, items, label),
-- from the model or seeded from a stored row (src). rolling_page: per page its last read (kind list | today | home,
-- the venue-local read date, the dates in view, entries, live offers, rows stored, why it did not fit).
CREATE TABLE IF NOT EXISTS rolling_entry (
  url TEXT NOT NULL, key TEXT NOT NULL, site TEXT, state TEXT NOT NULL, deal_ids TEXT, updated_at TEXT,
  PRIMARY KEY (url, key));
CREATE TABLE IF NOT EXISTS rolling_cache (
  site TEXT NOT NULL, key TEXT NOT NULL, text TEXT, cls TEXT NOT NULL, src TEXT, at TEXT, PRIMARY KEY (site, key));
CREATE TABLE IF NOT EXISTS rolling_page (
  url TEXT PRIMARY KEY, site TEXT, owner TEXT, kind TEXT, read_on TEXT, view_from TEXT, view_to TEXT, entries INTEGER,
  offers INTEGER, rows INTEGER, misfit TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS rolling_page_site ON rolling_page(site, kind);
-- (2026-11-27, atlas/catchup.py, docs/DECISIONS.md "Pacing limits removed"; schema 18 since the review of #84, still
-- CREATE IF NOT EXISTS on every first connect and ignored by older code) the body of the newest read of a page
-- the refresh queued for a model reading (raw = zlib of the HTML as fetched, at most 1.5 MB before compression;
-- page_hash = the page_watch.page_hash of that read). With ATLAS_PAGE_RAW=all, every readable page with stored deals.
-- Read by `jobs catch-up`, which uses a row only while its page_hash is the page's current one (a later read that
-- changed the page makes it wait for that read's own extraction). ps_hash: the page_hash a page-set read last decided
-- on (catch-up --all-pages skips those). page_set.prune_raw (end of every refresh and catch-up, and `jobs housekeep`)
-- drops a body of a version the page no longer has or whose page was not confirmed for 72 h: one row per url at most.
CREATE TABLE IF NOT EXISTS page_raw (
  url TEXT PRIMARY KEY, owner TEXT, page_hash TEXT, raw BLOB NOT NULL, bytes INTEGER, read_at TEXT, ps_hash TEXT);
-- (2026-11-27, atlas/scope.py; in the schema since the review of #76, no version bump: CREATE IF NOT EXISTS on every
-- first connect) a venue outside the 50 US states and DC, marked by `jobs drop-non-us`: deals = the deal ids it
-- retired (JSON), pages = [url, outcome, error, needs_extract] of each page it took off the refresh (JSON)
CREATE TABLE IF NOT EXISTS venue_out_of_scope (
  venue_id TEXT PRIMARY KEY, country TEXT, marked_at TEXT, deals TEXT, pages TEXT);
-- (2026-11-27, atlas/venues.py _store_tiles; no version bump, CREATE IF NOT EXISTS like the table above) an OSM venue a
-- map reload no longer has (closed or deleted in OSM, or its tags changed) that is HELD because deal rows hang on it:
-- the venue row and its deals are left as they were and listed here for the owner (`venues map-gone`); the row goes
-- when a later load has the venue again. data_at: the map data that lacked it; deals_active / deals_total at the check
-- (review of #83) why: 'gone' (not in the map data) | 'renamed' (same OSM id, a different business name: on the
-- 2026-11-27 reload 30 of 32 renames were another business at the same node, e.g. Burger King -> Chipotle); old_name:
-- the name before the rename; refs: JSON list of what kept the row (deals, override, website, site_page, identity,
-- watch, rescreen, rolling, subpage). A venue listed here has its deal rows held from serving (atlas/doubt.py
-- map_gone / map_renamed), a derived hold that clears by itself (doubt.py module doc).
""" + "\n" + (MAP_GONE_DDL := """CREATE TABLE IF NOT EXISTS venue_map_gone (
  venue_id TEXT PRIMARY KEY, name TEXT, tile TEXT, first_at TEXT, checked_at TEXT, data_at TEXT,
  deals_active INTEGER, deals_total INTEGER, why TEXT DEFAULT 'gone', old_name TEXT, refs TEXT, new_id TEXT);""") + "\n" + (CONDITION_DDL := """
-- (2026-12-06, atlas/conditions.py) who can get a deal and what it needs, one row per condition: the columns, the
-- kinds, how they are derived from the row's own words and gates, and the sig a reader checks.
CREATE TABLE IF NOT EXISTS deal_condition (
  deal_id TEXT NOT NULL, ord INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('discount','min_spend','audience','with_purchase','location_in_venue',
                                     'dine_in_only','day_part','during_event','limit')),
  value TEXT, amount REAL, applies_to TEXT, text TEXT,
  source TEXT NOT NULL CHECK (source IN ('quote','summary','title')), sig TEXT NOT NULL,
  PRIMARY KEY (deal_id, ord));""") + "\n"
# ---- typed holds and venue facts (2026-12-09, graph plan PR 20; docs/ONTOLOGY.md migration step 4) ----
# Serving holds and venue facts were JSON under meta keys ('hold_terms:<deal_id>', 'hours:<venue_id>' ...). Each family
# now also has a typed row: `hold` (deals, chain offers, venues) and venue_hours / venue_closure / venue_closed_days /
# venue_closed. PR 20 = write both, read the old: triggers on meta keep the typed rows equal to the meta rows for every
# writer (old code, a job, a hand edit), so no write site can be missed; `detail` keeps the whole JSON value, the
# typed columns are read from it. `jobs typed-facts` copies what meta held before the triggers existed and compares
# the two (0 differences before plan PR 21 switches the hold read). Readers still read meta.
# (meta prefix, table, key columns and their values, typed columns read from the JSON value)
TYPED_FAMILIES = (
    ("hold_unpriced:", "hold", ("subject", "kind"), ("deal", "unpriced")),
    ("hold_terms:", "hold", ("subject", "kind"), ("deal", "terms")),
    ("hold_not_deal:", "hold", ("subject", "kind"), ("deal", "not_deal")),
    ("hold_branch:", "hold", ("subject", "kind"), ("deal", "branch")),
    ("hold_programme:", "hold", ("subject", "kind"), ("deal", "programme")),       # residue: nothing reads it
    ("hold_venue_closed:", "hold", ("subject", "kind"), ("venue", "venue_closed")),  # residue: nothing reads it
    ("chain_hold:", "hold", ("subject", "kind"), ("chain_offer", "chain")),
    ("hold_price:", "hold", ("subject", "kind"), ("price", "takedown")),   # menu_items.takedown: <place_id>:<name printed>
    ("hours:", "venue_hours", (), ()),
    ("closure:", "venue_closure", (), ()),
    ("closed_days:", "venue_closed_days", (), ()),
    ("closed:", "venue_closed", (), ()),
)
_TYPED_ID = {"hold": "subject_id", "venue_hours": "venue_id", "venue_closure": "venue_id",
             "venue_closed_days": "venue_id", "venue_closed": "venue_id"}
_TYPED_COLS = {          # column -> JSON path(s) of the meta value, first present wins
    "hold": (("why", ("$.why",)), ("cause", ("$.cause", "$.class", "$.kind")), ("url", ("$.url",)), ("at", ("$.at",)),
             ("by", ("$.by",))),
    "venue_hours": (("basis", ("$.src",)), ("url", ("$.url",)), ("osm", ("$.osm",)), ("at", ("$.at",))),
    "venue_closure": (("from_date", ("$.from",)), ("to_date", ("$.to",)), ("quote", ("$.quote",)), ("url", ("$.url",)),
                      ("at", ("$.at",))),
    "venue_closed_days": (("days", ("$.days",)), ("url", ("$.url",)), ("at", ("$.at",))),
    "venue_closed": (("permanent", ("$.permanent",)), ("quote", ("$.quote",)), ("src", ("$.src",)), ("url", ("$.url",)),
                     ("at", ("$.at",))),
}
TYPED_DDL = """
-- (2026-12-09, plan PR 20) a serving hold, typed. subject deal | chain_offer | venue | price; kind: the meta family (unpriced,
-- terms, not_deal, branch, programme, venue_closed, chain); cause: the family's own class / cause / kind field;
-- detail: the whole JSON value as written. Kept equal to meta by the meta_* triggers until plan PR 21.
CREATE TABLE IF NOT EXISTS hold (
  subject TEXT NOT NULL, subject_id TEXT NOT NULL, kind TEXT NOT NULL, why TEXT, cause TEXT, url TEXT, at TEXT,
  by TEXT, detail TEXT, PRIMARY KEY (subject, subject_id, kind));
CREATE INDEX IF NOT EXISTS hold_kind ON hold(kind, subject);
-- (plan PR 20) who says a venue's hours (basis: site | osm | site_doubt; osm: the map's value the site replaced)
CREATE TABLE IF NOT EXISTS venue_hours (
  venue_id TEXT PRIMARY KEY, basis TEXT, url TEXT, osm TEXT, at TEXT, detail TEXT);
-- (plan PR 20) a span of dates the venue's own site says it is closed
CREATE TABLE IF NOT EXISTS venue_closure (
  venue_id TEXT PRIMARY KEY, from_date TEXT, to_date TEXT, quote TEXT, url TEXT, at TEXT, detail TEXT);
-- (plan PR 20) weekdays the venue's site says it is closed (days: JSON list, Monday = 0)
CREATE TABLE IF NOT EXISTS venue_closed_days (
  venue_id TEXT PRIMARY KEY, days TEXT, url TEXT, at TEXT, detail TEXT);
-- (plan PR 20) the venue closed for good (permanent: 1), with the words and page that say so
CREATE TABLE IF NOT EXISTS venue_closed (
  venue_id TEXT PRIMARY KEY, permanent INTEGER, quote TEXT, src TEXT, url TEXT, at TEXT, detail TEXT);
-- (2026-12-22, no bump) a chain's own list of its branches (atlas/chain_lists.py; entries: JSON [state, town, number, street])
CREATE TABLE IF NOT EXISTS chain_list (
  brand_key TEXT PRIMARY KEY, n INTEGER NOT NULL, held INTEGER DEFAULT 0, entries TEXT NOT NULL,
  read_at TEXT NOT NULL, tried_at TEXT NOT NULL,
  missing TEXT);                        -- entries the last read no longer had: a second read without one says it left
"""


def _typed_select(prefix: str, table: str, kcols: tuple, kvals: tuple, row: str) -> tuple[str, str]:
    """(column list, value expressions) of one family's typed row from meta row `row` (NEW / OLD / m)."""
    n = len(prefix)
    cols = list(kcols) + [_TYPED_ID[table]] + [c for c, _ in _TYPED_COLS[table]] + ["detail"]
    vals = [f"'{v}'" for v in kvals] + [f"substr({row}.k, {n + 1})"]
    for _, paths in _TYPED_COLS[table]:
        ex = ", ".join(f"json_extract({row}.v, '{p}')" for p in paths)
        vals.append(f"CASE WHEN json_valid({row}.v) THEN {'coalesce(' + ex + ')' if len(paths) > 1 else ex} END")
    vals.append(f"{row}.v")
    return ", ".join(cols), ", ".join(vals)


def _typed_where(prefix: str, row: str) -> str:
    return f"substr({row}.k, 1, {len(prefix)}) = '{prefix}'"


def _typed_match(prefix: str, table: str, kcols: tuple, kvals: tuple, row: str) -> str:
    return " AND ".join([f"{c} = '{v}'" for c, v in zip(kcols, kvals)]
                        + [f"{_TYPED_ID[table]} = substr({row}.k, {len(prefix) + 1})"])


def _typed_triggers_all() -> str:
    """Every family's triggers, holds included: what PR 20 created (the rollback test makes them again)."""
    return _typed_triggers(holds=True)


def _typed_triggers(holds: bool = False) -> str:
    out = []
    for i, (prefix, table, kcols, kvals) in enumerate(TYPED_FAMILIES):
        if table == "hold" and not holds:
            continue            # (plan PR 21) holds are written to `hold` only: no trigger (migrate_holds drops PR 20's)
        name = re.sub(r"\W", "", prefix)
        cols, new = _typed_select(prefix, table, kcols, kvals, "NEW")
        out.append(f"CREATE TRIGGER IF NOT EXISTS meta_ins_{name} AFTER INSERT ON meta WHEN {_typed_where(prefix, 'NEW')} "
                   f"BEGIN INSERT OR REPLACE INTO {table} ({cols}) VALUES ({new}); END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS meta_del_{name} AFTER DELETE ON meta WHEN {_typed_where(prefix, 'OLD')} "
                   f"BEGIN DELETE FROM {table} WHERE {_typed_match(prefix, table, kcols, kvals, 'OLD')}; END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS meta_upd_{name} AFTER UPDATE ON meta "
                   f"WHEN {_typed_where(prefix, 'OLD')} OR {_typed_where(prefix, 'NEW')} BEGIN "
                   f"DELETE FROM {table} WHERE {_typed_where(prefix, 'OLD')} AND "
                   f"{_typed_match(prefix, table, kcols, kvals, 'OLD')}; "
                   f"INSERT OR REPLACE INTO {table} ({cols}) SELECT {new} WHERE {_typed_where(prefix, 'NEW')}; END;")
    return "\n".join(out) + "\n"


SCHEMA += TYPED_DDL + _typed_triggers()
# (2026-12-11, atlas/adjudicate.py; docs/DECISIONS.md "Held rows adjudicated by machine readers") the machine verdict
# on a held row: serve | drop | split | none, with both readers' answers. A `serve` made after a hold began lifts it
# (doubt.doubts) for the hold kinds that waited on a reading; drop / split stay held and are read again on a schedule.
ADJ_DDL = """
CREATE TABLE IF NOT EXISTS adjudication (
  deal_id TEXT PRIMARY KEY, reason TEXT, verdict TEXT NOT NULL, why TEXT, url TEXT, page_hash TEXT,
  a_verdict TEXT, a_reason TEXT, b_verdict TEXT, b_reason TEXT, b_quote TEXT, by TEXT, at TEXT NOT NULL);
"""
SCHEMA += ADJ_DDL
# (2026-12-23, atlas/menu_items.py; docs/DECISIONS.md "Menu prices as dated rows") one row per price *period* of a priced
# thing at a place, never overwritten: a new price ends the row (`ended_at`, `end_why`) and opens another. `source` says
# who stated it; the licence of the place's own data is looked up from venues.source, never copied here. `printed` and
# `price_first` are how the page prints the name, so a later read can find it. `created_at` is the run (undo by it).
PRICE_DDL = """
CREATE TABLE IF NOT EXISTS price_seen (
  price_id INTEGER PRIMARY KEY, place_id TEXT NOT NULL, kind TEXT NOT NULL,          -- kind: menu_item
  name TEXT NOT NULL, section TEXT, daypart TEXT, diet TEXT NOT NULL DEFAULT '[]', price REAL NOT NULL,
  url TEXT NOT NULL, quote TEXT, printed TEXT NOT NULL, price_first INTEGER NOT NULL DEFAULT 0, page_hash TEXT NOT NULL,
  source TEXT NOT NULL, extractor TEXT NOT NULL,                                     -- venue_site; haiku+code | code
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, created_at TEXT NOT NULL,
  ended_at TEXT, end_why TEXT);                                                      -- changed | gone | place | rule
CREATE INDEX IF NOT EXISTS price_seen_place ON price_seen(place_id);
"""
SCHEMA += PRICE_DDL
# (2026-12-23, docs/DECISIONS.md "Facts we overwrote are kept") what a place's own page changed, never updated or deleted.
# field hours: the same page gives other hours, both readings believed | closure: a dated closure announced (after) or over
# (before) | branch: an entry added to (after) or gone from (before) a chain's own list, place_id its brand_key.
SCHEMA += """
CREATE TABLE IF NOT EXISTS place_change (
  change_id INTEGER PRIMARY KEY, place_id TEXT NOT NULL, field TEXT NOT NULL, before TEXT, after TEXT, url TEXT,
  before_at TEXT, at TEXT NOT NULL);    -- before_at: the last read that gave `before`, when known
"""


def place_change(con, place_id: str, field: str, before, after, url: str | None, at: str | None = None,
                 before_at: str | None = None) -> None:
    """Caller commits."""
    before, after = (x if x is None or isinstance(x, str) else json.dumps(x) for x in (before, after))
    con.execute("INSERT INTO place_change (place_id, field, before, after, url, before_at, at) VALUES (?,?,?,?,?,?,?)",
                (place_id, field, before, after, url, before_at, at or now_iso()))


HOLDS_MARK = "typed_holds"            # meta key: the hold read moved to `hold` (plan PR 21) on this store


def _drop_hold_triggers(con: sqlite3.Connection) -> int:
    """PR 20's meta -> hold triggers, dropped: holds are written to `hold` only. Returns how many were there."""
    n = 0
    for prefix, table, *_ in TYPED_FAMILIES:
        if table != "hold":
            continue
        name = re.sub(r"\W", "", prefix)
        for t in ("ins", "del", "upd"):
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (f"meta_{t}_{name}",)).fetchone():
                con.execute(f"DROP TRIGGER meta_{t}_{name}")
                n += 1
    return n


def migrate_holds(con: sqlite3.Connection) -> dict | None:
    """(2026-12-09, plan PR 21) Once per store: copy every meta hold row into `hold` (INSERT OR REPLACE: the meta row
    was the one read until now) and mark the store. The meta hold rows are left as they were (frozen: nothing reads or
    writes them any more), so code from before PR 21 run against this store still finds the holds it knew.
    PR 20's hold triggers are dropped on EVERY call (review of #207: code from before PR 21 recreates them on its
    connect, so a rollback and back left 21 stale triggers copying meta writes into `hold`). Returns the counts when
    the copy ran, None when the store was already moved. Caller commits."""
    _drop_hold_triggers(con)
    if con.execute("SELECT 1 FROM meta WHERE k=?", (HOLDS_MARK,)).fetchone():
        return None
    out = {}
    for prefix, table, kcols, kvals in TYPED_FAMILIES:
        if table != "hold":
            continue
        hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        cols, vals = _typed_select(prefix, table, kcols, kvals, "m")
        out[prefix] = con.execute(f"INSERT OR REPLACE INTO hold ({cols}) SELECT {vals} FROM meta m WHERE m.k >= ? AND "
                                  f"m.k < ?", (prefix, hi)).rowcount
    con.execute("INSERT INTO meta VALUES (?, ?)", (HOLDS_MARK, json.dumps({"at": now_iso(), "copied": out})))
    return out


def _hold_counts(con) -> dict:
    have = {(s, k): n for s, k, n in con.execute("SELECT subject, kind, COUNT(*) FROM hold GROUP BY subject, kind")}
    return {p: have.get(kv, 0) for p, table, kc, kv in TYPED_FAMILIES if table == "hold"}


# (2026-12-09, GRAPH-ARCHITECTURE 3.5 as amended) the change marker of a venue deal's content. Every write to the deal
# row or to the rows that make its served content (tags, evidence, time windows, dish links, conditions) sets
# row_mark.seq to one more than the highest seq so far: one writer at a time, so seq follows commit order. A graph.db
# build records the highest seq of the snapshot it was built from (build_meta row_mark_seq); a deal whose seq is above
# it changed after the snapshot and is read wholly from the store (search._deal_content), every other deal's content
# is the build's. Deleted rows are marked too (a deleted deal is then not found and not served).
ROW_MARK_TABLES = ("deals", "tags", "evidence", "time_window", "deal_dish", "deal_condition")


ROW_MARK_VERSION = "rm2"     # in each trigger's body: a trigger of an older body is replaced (ensure_row_mark)


def _row_mark_ddl() -> str:
    # seq: one more than the highest so far, and never below the clock in microseconds (review of #225): a store
    # restored from an older backup, or a row_mark emptied by hand, restarts the counter low, and an edit made then
    # must still read as newer than any build made before (a clock set back by hand is the one case this misses)
    mark = ("INSERT INTO row_mark (deal_id, seq) VALUES ({x}.deal_id, (SELECT max(coalesce(max(seq), 0) + 1, "
            "CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)) FROM row_mark)) "
            "ON CONFLICT(deal_id) DO UPDATE SET seq = excluded.seq; -- " + ROW_MARK_VERSION + "\n")
    out = ["CREATE TABLE IF NOT EXISTS row_mark (deal_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);",
           "CREATE INDEX IF NOT EXISTS row_mark_seq ON row_mark(seq);"]
    for t in ROW_MARK_TABLES:
        out.append(f"CREATE TRIGGER IF NOT EXISTS row_mark_{t}_ins AFTER INSERT ON {t} BEGIN {mark.format(x='NEW')} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS row_mark_{t}_del AFTER DELETE ON {t} BEGIN {mark.format(x='OLD')} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS row_mark_{t}_upd AFTER UPDATE ON {t} BEGIN {mark.format(x='OLD')} "
                   f"{mark.format(x='NEW')} END;")
    return "\n".join(out) + "\n"


ROW_MARK_TRIGGERS = tuple(f"row_mark_{t}_{k}" for t in ROW_MARK_TABLES for k in ("ins", "del", "upd"))


def _row_mark_have(con) -> dict:
    return {r[0]: r[1] or "" for r in con.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'row_mark_%'")}


def row_mark_ready(con) -> bool:
    """Every row_mark trigger is in this store, of the current body. Only the present state: a gap in the past is
    caught by the epoch (ensure_row_mark, row_mark_epoch)."""
    have = _row_mark_have(con)
    return all(ROW_MARK_VERSION in have.get(t, "") for t in ROW_MARK_TRIGGERS)


def row_mark_epoch(con) -> str | None:
    """meta row_mark_epoch: a new token each time ensure_row_mark had to (re)create a trigger or the table. Writes
    made while a trigger was missing are unmarked for good, so a build is trusted only within the epoch it was made in
    (review of #225)."""
    r = con.execute("SELECT v FROM meta WHERE k='row_mark_epoch'").fetchone()
    return r[0] if r else None


def ensure_row_mark(con) -> bool:
    """The row_mark table and every trigger of the current body; when any was missing (or of an older body) they are
    all made again and the epoch changes. Returns True when it changed anything. Commits."""
    import uuid
    has_table = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='row_mark'").fetchone() is not None
    if has_table and row_mark_ready(con) and row_mark_epoch(con):
        return False
    for t in _row_mark_have(con):
        con.execute(f"DROP TRIGGER IF EXISTS {t}")
    con.executescript(_row_mark_ddl())
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('row_mark_epoch', ?)", (uuid.uuid4().hex,))
    con.commit()
    return True


def typed_facts(con: sqlite3.Connection, apply: bool = False, show: int = 20) -> dict:
    """The compare report of plan PR 20: per meta family, the meta rows and the typed rows, and every difference
    (missing in the typed table, extra there, a different value). apply=True first copies meta into the typed tables
    (rows meta held before the triggers, and any difference) and commits; the report is then made after. Idempotent."""
    if apply:
        for prefix, table, kcols, kvals in TYPED_FAMILIES:
            if table == "hold":
                continue
            hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
            cols, vals = _typed_select(prefix, table, kcols, kvals, "m")
            con.execute(f"DELETE FROM {table} WHERE " + " AND ".join(
                [f"{c} = '{v}'" for c, v in zip(kcols, kvals)] + [
                    f"NOT EXISTS (SELECT 1 FROM meta m WHERE m.k = '{prefix}' || {table}.{_TYPED_ID[table]})"]))
            con.execute(f"INSERT OR REPLACE INTO {table} ({cols}) SELECT {vals} FROM meta m "
                        f"WHERE m.k >= ? AND m.k < ?", (prefix, hi))
        con.commit()
    out = {"families": {}, "differences": 0,
           "holds": {p: n for p, n in _hold_counts(con).items()},
           "note": "holds are read and written in `hold` only (plan PR 21); meta's hold rows are frozen, not compared"}
    for prefix, table, kcols, kvals in TYPED_FAMILIES:
        if table == "hold":
            continue
        hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        n = len(prefix)
        meta = {k[n:]: v for k, v in con.execute("SELECT k, v FROM meta WHERE k >= ? AND k < ?", (prefix, hi))}
        where = " AND ".join(f"{c} = ?" for c in kcols) or "1"
        typed = {r[0]: r[1] for r in con.execute(f"SELECT {_TYPED_ID[table]}, detail FROM {table} WHERE {where}", kvals)}
        missing = sorted(set(meta) - set(typed))
        extra = sorted(set(typed) - set(meta))
        changed = sorted(k for k in set(meta) & set(typed) if meta[k] != typed[k])
        d = len(missing) + len(extra) + len(changed)
        out["differences"] += d
        out["families"][prefix] = {"meta": len(meta), "typed": len(typed), "missing": len(missing),
                                   "extra": len(extra), "changed": len(changed),
                                   **({"examples": {"missing": missing[:show], "extra": extra[:show],
                                                    "changed": changed[:show]}} if d else {})}
    return out


# ---- chain offers on the typed links (2026-12-09, graph plan PR 22; docs/ONTOLOGY.md migration step 5) ----
# A chain offer's windows, priced lines, dishes and sources were JSON columns of chain_offer only (the typed rows
# time_window / deal_dish / evidence existed for the old brand-scope rows of `deals`, not for the offers). These tables
# are the typed copies, kept equal to the JSON by triggers on chain_offer for every writer; `ord` is the position in
# the JSON list. A value that is not a JSON list gives no rows and never blocks the chain_offer write.
def _arr(col: str) -> str:
    return f"(CASE WHEN json_valid(NEW.{col}) AND json_type(NEW.{col}) = 'array' THEN NEW.{col} ELSE '[]' END)"


def _obj(path: str) -> str:
    return f"CASE WHEN json_type(j.value) = 'object' THEN json_extract(j.value, '{path}') END"


CHAIN_TYPED = {
    "chain_offer_window": ("windows", "offer_id, ord, days, days_basis, start_time, end_time, hours_basis",
                           f"NEW.offer_id, j.key, {_obj('$.days')}, {_obj('$.days_basis')}, {_obj('$.start_time')}, "
                           f"{_obj('$.end_time')}, {_obj('$.hours_basis')}"),
    "chain_offer_item": ("items", "offer_id, ord, name, price, regular_price",
                         f"NEW.offer_id, j.key, {_obj('$.name')}, {_obj('$.price')}, {_obj('$.regular_price')}"),
    "chain_offer_dish": ("dishes", "offer_id, ord, dish_id",
                         "NEW.offer_id, j.key, CASE WHEN j.type = 'text' THEN j.value END"),
    "chain_offer_source": ("sources", "offer_id, ord, url, kind, quote, source_date, checked_at, page_confirmed",
                           f"NEW.offer_id, j.key, {_obj('$.url')}, {_obj('$.kind')}, {_obj('$.quote')}, "
                           f"{_obj('$.source_date')}, {_obj('$.checked_at')}, {_obj('$.page_confirmed')}"),
}
CHAIN_TYPED_DDL = """
-- (plan PR 22) a chain offer's windows (days: JSON list, Monday = 0; bases as on time_window)
CREATE TABLE IF NOT EXISTS chain_offer_window (
  offer_id TEXT NOT NULL, ord INTEGER NOT NULL, days TEXT, days_basis TEXT, start_time TEXT, end_time TEXT,
  hours_basis TEXT, PRIMARY KEY (offer_id, ord));
-- (plan PR 22) a chain offer's priced lines
CREATE TABLE IF NOT EXISTS chain_offer_item (
  offer_id TEXT NOT NULL, ord INTEGER NOT NULL, name TEXT, price REAL, regular_price REAL, PRIMARY KEY (offer_id, ord));
-- (plan PR 22) the Dish ids a chain offer is for
CREATE TABLE IF NOT EXISTS chain_offer_dish (
  offer_id TEXT NOT NULL, ord INTEGER NOT NULL, dish_id TEXT, PRIMARY KEY (offer_id, ord));
CREATE INDEX IF NOT EXISTS chain_offer_dish_dish ON chain_offer_dish(dish_id);
-- (plan PR 22) the pages that state a chain offer, with the quote and our own check
CREATE TABLE IF NOT EXISTS chain_offer_source (
  offer_id TEXT NOT NULL, ord INTEGER NOT NULL, url TEXT, kind TEXT, quote TEXT, source_date TEXT, checked_at TEXT,
  page_confirmed INTEGER, PRIMARY KEY (offer_id, ord));
"""


def _chain_triggers() -> str:
    out = []
    for table, (col, cols, vals) in CHAIN_TYPED.items():
        fill = f"INSERT INTO {table} ({cols}) SELECT {vals} FROM json_each({_arr(col)}) j;"
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_ins AFTER INSERT ON chain_offer BEGIN "
                   f"DELETE FROM {table} WHERE offer_id = NEW.offer_id; {fill} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_upd AFTER UPDATE OF offer_id, {col} ON chain_offer BEGIN "
                   f"DELETE FROM {table} WHERE offer_id IN (OLD.offer_id, NEW.offer_id); {fill} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_del AFTER DELETE ON chain_offer BEGIN "
                   f"DELETE FROM {table} WHERE offer_id = OLD.offer_id; END;")
    return "\n".join(out) + "\n"


# (plan PR 22) the brand-scope row of `deals` an offer was made from, as the offer's own typed columns
# (chain_offer.brand_row_status / brand_row_checked: the row's status and last_checked), so the read path for chain
# offers (chain_offers.served) reads chain_offer only. Kept equal by triggers on deals for every writer; a
# chain_offer stored or re-pointed later reads its row once on insert. ALTER and the first copy: connect().
BRAND_ROW_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS brand_row_ins AFTER INSERT ON deals WHEN NEW.scope = 'brand' BEGIN
  UPDATE chain_offer SET brand_row_status = NEW.status, brand_row_checked = NEW.last_checked WHERE from_deal = NEW.deal_id;
END;
CREATE TRIGGER IF NOT EXISTS brand_row_upd AFTER UPDATE OF status, last_checked, scope, deal_id ON deals
WHEN NEW.scope = 'brand' OR OLD.scope = 'brand' BEGIN
  UPDATE chain_offer SET brand_row_status = NULL, brand_row_checked = NULL WHERE from_deal = OLD.deal_id;
  UPDATE chain_offer SET brand_row_status = NEW.status, brand_row_checked = NEW.last_checked
    WHERE from_deal = NEW.deal_id AND NEW.scope = 'brand';
END;
CREATE TRIGGER IF NOT EXISTS brand_row_del AFTER DELETE ON deals WHEN OLD.scope = 'brand' BEGIN
  UPDATE chain_offer SET brand_row_status = NULL, brand_row_checked = NULL WHERE from_deal = OLD.deal_id;
END;
CREATE TRIGGER IF NOT EXISTS chain_offer_brand_row AFTER INSERT ON chain_offer BEGIN
  UPDATE chain_offer SET brand_row_status = (SELECT d.status FROM deals d WHERE d.deal_id = NEW.from_deal AND d.scope = 'brand'),
    brand_row_checked = (SELECT d.last_checked FROM deals d WHERE d.deal_id = NEW.from_deal AND d.scope = 'brand')
    WHERE offer_id = NEW.offer_id;
END;
CREATE TRIGGER IF NOT EXISTS chain_offer_brand_row_upd AFTER UPDATE OF from_deal ON chain_offer BEGIN
  UPDATE chain_offer SET brand_row_status = (SELECT d.status FROM deals d WHERE d.deal_id = NEW.from_deal AND d.scope = 'brand'),
    brand_row_checked = (SELECT d.last_checked FROM deals d WHERE d.deal_id = NEW.from_deal AND d.scope = 'brand')
    WHERE offer_id = NEW.offer_id;
END;
"""


def ensure_brand_row_cols(con: sqlite3.Connection) -> bool:
    """(plan PR 22) chain_offer.brand_row_status / brand_row_checked, their triggers, and the first copy from `deals`
    (once: when the columns are added). True when it added them. Caller commits."""
    have = {r[1] for r in con.execute("PRAGMA table_info(chain_offer)")}
    added = False
    for col in ("brand_row_status", "brand_row_checked"):
        if col not in have:
            con.execute(f"ALTER TABLE chain_offer ADD COLUMN {col} TEXT")
            added = True
    for stmt in [x.strip() for x in BRAND_ROW_TRIGGERS.split("END;") if x.strip()]:
        con.execute(stmt + " END;")
    if added:
        con.execute("UPDATE chain_offer SET brand_row_status = (SELECT d.status FROM deals d WHERE d.deal_id = "
                    "chain_offer.from_deal AND d.scope = 'brand'), brand_row_checked = (SELECT d.last_checked FROM "
                    "deals d WHERE d.deal_id = chain_offer.from_deal AND d.scope = 'brand')")
    return added


SCHEMA += CHAIN_TYPED_DDL + _chain_triggers()
CHAIN_TYPED_MARK = "chain_typed"      # meta key: the typed chain rows were built from every offer once (fill_chain_typed)


def fill_chain_typed(con: sqlite3.Connection) -> dict:
    """Rebuild every typed chain row from chain_offer's JSON (what the triggers do per write), in the caller's
    transaction. Idempotent; derived data only. Returns {table: rows}."""
    out = {}
    for table, (col, cols, vals) in CHAIN_TYPED.items():
        con.execute(f"DELETE FROM {table}")
        sel = vals.replace("NEW.", "c.")
        arr = _arr(col).replace("NEW.", "c.")
        out[table] = con.execute(f"INSERT INTO {table} ({cols}) SELECT {sel} FROM chain_offer c, json_each({arr}) j"
                                 ).rowcount
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (CHAIN_TYPED_MARK, json.dumps({"at": now_iso(), **out})))
    return out


# (2026-11-29, Geofabrik A/B) why 'remapped': the map dropped this id but has the same business under a new id within
# venues.REMAP_M (a node redrawn as its building's way, or the reverse); new_id is that id. Listed for the owner, NOT
# held from serving (doubt.map_holds): the business is still on the map.
MAP_GONE_COLS = ("why TEXT DEFAULT 'gone'", "old_name TEXT", "refs TEXT", "new_id TEXT")


def ensure_map_gone(con) -> None:
    """venue_map_gone with every column (a copy made by #83's first commit lacks why / old_name / refs)."""
    con.execute(MAP_GONE_DDL)
    have = {r[1] for r in con.execute("PRAGMA table_info(venue_map_gone)")}
    for col in MAP_GONE_COLS:
        if col.split()[0] not in have:
            con.execute(f"ALTER TABLE venue_map_gone ADD COLUMN {col}")

_local = threading.local()
_init_lock = threading.Lock()
_inited: set[str] = set()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def drop_empty_triggers(con: sqlite3.Connection) -> bool:
    """(schema 13, 2026-11-24) The team-triggered promotions are removed (docs/DECISIONS.md "Team promos and upkeep
    removed"): their table `deal_triggers` is dropped when it holds no row (live had 0) and left as it is otherwise,
    so no row is ever lost. Nothing reads or writes it. Returns True when it was dropped."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deal_triggers'").fetchone() is None:
        return False
    if con.execute("SELECT 1 FROM deal_triggers LIMIT 1").fetchone() is not None:
        return False
    con.execute("DROP INDEX IF EXISTS deal_triggers_subject")
    con.execute("DROP TABLE deal_triggers")
    return True


BUSY_S = 15.0        # how long a statement waits for another writer
# ... in a job that writes beside others (patient: the refresh, a parallel onboarding). With many areas writing, a 15 s wait
# ran out: the run of 2026-12-21 lost four areas and some read batches to "database is locked". Waiting costs one thread
# some time; giving up costs the read
PATIENT_S = 90.0
# How a write transaction opens. "" (Python's default): at the first write, without the lock; a write that then fails
# leaves the transaction open, the thread's next read pins a snapshot, and every later write there fails at once with
# SQLITE_BUSY_SNAPSHOT, which no wait helps. "IMMEDIATE" takes the lock first, or fails with nothing open; set by
# onboard.run_parallel for its own threads (docs/DECISIONS.md "The crawl and the database lock")
ISOLATION = ""


def absent(ex: BaseException) -> bool:
    """The error says that this store has no such table or column: an older store, or a test's. Any other error means
    that the data could not be read, never that there is none."""
    return isinstance(ex, sqlite3.OperationalError) and str(ex).startswith(("no such table", "no such column"))


def lock_error(ex) -> bool:
    """The store was busy with another writer: nothing about the area, the site or the row being written."""
    return "database is locked" in str(ex)


def err(ex: BaseException) -> str:
    """An error for a log line, with SQLite's own name for it (SQLITE_BUSY: the wait ran out; SQLITE_BUSY_SNAPSHOT:
    the transaction read before another writer committed, and must start again)."""
    name = getattr(ex, "sqlite_errorname", None)
    return f"{type(ex).__name__}: {str(ex)[:160]}" + (f" [{name}]" if name else "")


@contextmanager
def patient(con):
    """A job that writes beside other writers waits PATIENT_S for the lock; so do the threads it starts."""
    global BUSY_S
    was, BUSY_S = BUSY_S, max(BUSY_S, PATIENT_S)
    con.execute(f"PRAGMA busy_timeout={int(BUSY_S * 1000)}")
    try:
        yield
    finally:
        BUSY_S = was
        con.execute(f"PRAGMA busy_timeout={int(was * 1000)}")


def connect() -> sqlite3.Connection:
    """One connection per thread (WAL, BUSY_S busy timeout). Never hold a write transaction across a network call."""
    path = str(DB)
    con = getattr(_local, "con", None)
    if con is not None and getattr(_local, "path", None) == path:
        return con
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=BUSY_S, check_same_thread=False, isolation_level=ISOLATION)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    with _init_lock:
        if path not in _inited:
            con.executescript(SCHEMA)
            # columns added to a table an older copy already has (CREATE TABLE IF NOT EXISTS leaves it as it was)
            have = {r[1] for r in con.execute("PRAGMA table_info(page_watch)")}
            for col in ("offers_stated INTEGER", "offers_found INTEGER", "mblocks TEXT"):
                if col.split()[0] not in have:
                    con.execute(f"ALTER TABLE page_watch ADD COLUMN {col}")
            # (2026-12-06, rescreen look-past) the deal-likely pages a no-offer home page links that a rescreen read
            if "looked_links" not in {r[1] for r in con.execute("PRAGMA table_info(rescreen_site)")}:
                con.execute("ALTER TABLE rescreen_site ADD COLUMN looked_links TEXT")
            # (2026-12-14) the rescreen's sitemap probe: when, and the deal-shaped pages the sitemap listed then
            have = {r[1] for r in con.execute("PRAGMA table_info(rescreen_site)")}
            for col in ("sitemap_at TEXT", "sitemap_links TEXT"):
                if col.split()[0] not in have:
                    con.execute(f"ALTER TABLE rescreen_site ADD COLUMN {col}")
            # (2026-11-23, op55) when the refresh's re-read verdict last judged the deal (refresh.py: a deal kept on
            # "less detail" / "unclear" is asked again once this is HELD_REREAD_H old, even on an unchanged page)
            if "verdict_at" not in {r[1] for r in con.execute("PRAGMA table_info(deal_refresh)")}:
                con.execute("ALTER TABLE deal_refresh ADD COLUMN verdict_at TEXT")
            # (review of #57) the page text a change was decided on (the verdict's replacement path, removed 2026-11-27)
            have = {r[1] for r in con.execute("PRAGMA table_info(deal_change)")}
            if "excerpt" not in have:
                con.execute("ALTER TABLE deal_change ADD COLUMN excerpt BLOB")
            # (schema 12, evidence v2) the snapshot a change was decided on, and the extractor that wrote it
            for col in ("page_hash TEXT", "extractor TEXT"):
                if col.split()[0] not in have:
                    con.execute(f"ALTER TABLE deal_change ADD COLUMN {col}")
            # (2026-12-07, review of #164) the snapshot prune asks "does a change name this hash?" per hash
            # (lineage.drop_orphan): without an index each check scanned the table (15 ms on 51,774 rows)
            con.execute("CREATE INDEX IF NOT EXISTS deal_change_page ON deal_change(page_hash)")
            for col in ("tags TEXT", "savings_abs REAL", "savings_pct REAL", "serves TEXT", "min_qty INTEGER"):
                # (a chain_offer made before these)
                try:
                    con.execute(f"ALTER TABLE chain_offer ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            # (review of #71) a page_reread made by #71's first commit (copies only; live never had one)
            have = {r[1] for r in con.execute("PRAGMA table_info(page_reread)")}
            for col in ("fails INTEGER DEFAULT 0", "held TEXT"):
                if col.split()[0] not in have:
                    con.execute(f"ALTER TABLE page_reread ADD COLUMN {col}")
            if "missing" not in {r[1] for r in con.execute("PRAGMA table_info(chain_list)")}:
                con.execute("ALTER TABLE chain_list ADD COLUMN missing TEXT")
            ensure_map_gone(con)            # (review of #83) a copy with #83's first venue_map_gone
            # (2026-12-06) a deal_condition made by this change's first commits (scratch copies only; live never had
            # one) lacks `applies_to` and the kind 'discount': the table is derived (`jobs conditions`), so it is remade
            if "applies_to" not in {r[1] for r in con.execute("PRAGMA table_info(deal_condition)")}:
                con.execute("DROP TABLE deal_condition")
                con.execute(CONDITION_DDL)
            # (2026-12-09, graph plan PR 19) the venue's H3 cell beside the old `cell`; older rows stay NULL until
            # `jobs h3-backfill` (fill_h3) or their next write fills them
            if "h3" not in {r[1] for r in con.execute("PRAGMA table_info(venues)")}:
                con.execute("ALTER TABLE venues ADD COLUMN h3 TEXT")
            con.execute("CREATE INDEX IF NOT EXISTS venues_h3 ON venues(h3)")
            ensure_brand_row_cols(con)      # (plan PR 22) the brand row's status on the offer itself
            if not con.execute("SELECT 1 FROM meta WHERE k=?", (CHAIN_TYPED_MARK,)).fetchone():
                fill_chain_typed(con)       # (plan PR 22) once: typed rows of the offers stored before the triggers
            migrate_holds(con)              # (plan PR 21) holds move to `hold` once; PR 20 hold triggers dropped always
            drop_empty_triggers(con)
            ensure_row_mark(con)                 # (schema 21) last: a table remade above has lost its triggers
            con.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            # (schema 12) the version a migrated copy is at (before, the first version a DB was made with stayed)
            con.execute("UPDATE meta SET v=? WHERE k='schema_version' AND CAST(v AS INTEGER) < ?",
                        (str(SCHEMA_VERSION), SCHEMA_VERSION))
            con.commit()
            _inited.add(path)
    _local.con, _local.path = con, path
    return con


def meta_prefix(con: sqlite3.Connection, prefix: str, cols: str = "k, v"):
    """meta rows whose key starts with `prefix`, as a range on the key's index (`LIKE 'p%'` scans the whole table)."""
    return con.execute(f"SELECT {cols} FROM meta WHERE k >= ? AND k < ?", (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)))


# ---- cells: fixed map squares, about 1.7 km on a side, valid anywhere on Earth ----
CELL_LAT = 0.015                      # degrees of latitude per cell (1.67 km)


def _lon_step(lat_idx: int) -> float:
    """Longitude step for a latitude band, so cells stay roughly square; constant within a band."""
    lat_mid = (lat_idx + 0.5) * CELL_LAT
    return CELL_LAT / max(0.2, math.cos(math.radians(lat_mid)))


def cell_of(lat: float, lon: float) -> str:
    i = math.floor(lat / CELL_LAT)
    j = math.floor(lon / _lon_step(i))
    return f"{i}_{j}"


def cell_bounds(cell: str) -> tuple[float, float, float, float]:
    """(south, west, north, east)."""
    i, j = (int(x) for x in cell.split("_"))
    step = _lon_step(i)
    return i * CELL_LAT, j * step, (i + 1) * CELL_LAT, (j + 1) * step


def cell_center(cell: str) -> tuple[float, float]:
    s, w, n, e = cell_bounds(cell)
    return (s + n) / 2, (w + e) / 2


# ---- H3 cells (2026-12-09, docs/GRAPH-ARCHITECTURE.md section 3.1, plan PR 19): the location key of the graph ----
# Resolution 8 is the link level (0.74 km2 on average); 6 and 4 are the parents for cities and regions. h3-py
# (Apache-2.0) is pinned in pyproject.toml; the value is h3's own string form, e.g. '882a100d65fffff'. This replaces
# cell_of and the 0.03-degree tiles of venues.py over the graph plan's later PRs (30); both old keys stay until then.
H3_RES = 8
H3_PARENTS = (6, 4)


def h3_cell(lat, lon, res: int = H3_RES) -> str | None:
    """The H3 cell of a point at `res` (default the link level), or None for a missing or impossible point."""
    import h3
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or lat != lat or lon != lon:
        return None
    return h3.latlng_to_cell(lat, lon, res)


def set_h3(con: sqlite3.Connection, venue_ids) -> int:
    """Set venues.h3 of these venues from their stored point (the venue writers call it after an insert, so an
    INSERT OR IGNORE that kept an older row still gets that row's own cell). Caller commits. Returns rows changed."""
    ids = list(dict.fromkeys(v for v in venue_ids if v))
    upd = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for vid, lat, lon, have in con.execute(f"SELECT venue_id, lat, lon, h3 FROM venues WHERE venue_id IN "
                                               f"({','.join('?' * len(chunk))})", chunk):
            want = h3_cell(lat, lon)
            if want != have:
                upd.append((want, vid))
    for u in upd:
        con.execute("UPDATE venues SET h3=? WHERE venue_id=?", u)
    return len(upd)


def fill_h3(con: sqlite3.Connection, batch: int = 5000, limit: int | None = None) -> dict:
    """Set venues.h3 where it is NULL (or no longer the cell of the venue's point), in batches, each committed.
    Returns {"filled", "fixed", "left", "unlocatable"}. Idempotent: a second run fills nothing."""
    out = {"filled": 0, "fixed": 0, "unlocatable": 0}
    last = ""
    while True:
        rows = con.execute("SELECT venue_id, lat, lon, h3 FROM venues WHERE venue_id > ? ORDER BY venue_id LIMIT ?",
                           (last, batch)).fetchall()
        if not rows:
            break
        last = rows[-1][0]
        upd = []
        for vid, lat, lon, have in rows:
            want = h3_cell(lat, lon)
            if want is None:
                out["unlocatable"] += 1
            elif want != have:
                upd.append((want, vid))
                out["fixed" if have else "filled"] += 1
        if upd:
            con.executemany("UPDATE venues SET h3=? WHERE venue_id=?", upd)
            con.commit()
        if limit and out["filled"] + out["fixed"] >= limit:
            break
    out["left"] = con.execute("SELECT COUNT(*) FROM venues WHERE h3 IS NULL").fetchone()[0]
    return out


def cells_within(lat: float, lon: float, radius_m: float) -> list[str]:
    """Cells that intersect the circle, the one containing the point first, then by distance of centre."""
    dlat = radius_m / 111_000
    home = cell_of(lat, lon)
    out = {home}
    i0, i1 = math.floor((lat - dlat) / CELL_LAT), math.floor((lat + dlat) / CELL_LAT)
    for i in range(i0, i1 + 1):
        step = _lon_step(i)
        dlon = radius_m / (111_000 * max(0.2, math.cos(math.radians(lat))))
        for j in range(math.floor((lon - dlon) / step), math.floor((lon + dlon) / step) + 1):
            out.add(f"{i}_{j}")
    rest = sorted(out - {home}, key=lambda c: haversine_m(lat, lon, *cell_center(c)))
    return [home] + rest


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6_371_000 * 2 * math.asin(math.sqrt(a))


# ---- identity ----
_STOP = {"the", "a", "an", "and", "of", "at", "on", "for", "with", "all", "our", "your", "to", "in", "off", "every",
         "daily", "special", "specials", "deal", "deals", "select", "happy", "hour"}


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9$% ]", " ", (s or "").lower().replace("&", " and "))).strip()


def deal_key(scope: str, owner: str, deal_type: str | None, dayparts: list[str] | None, days: list[int] | None,
             start_time: str | None, code: str | None = None, title: str | None = None) -> str:
    """Stable id. A venue's standing deal is identified by WHAT SLOT it fills (owner + type + daypart + days + start),
    not by its wording, so a re-discovery that rewords "Happy hour 4-7" updates the same node instead of adding a
    near-duplicate. Brand deals (many promos of one type at once) also include the code or the title's content words."""
    parts = [scope, owner, deal_type or "", ",".join(sorted(dayparts or [])),
             ",".join(str(d) for d in sorted(days or [])), (start_time or "")[:2]]
    if scope == "brand" or deal_type in ("special", "price_point", "bundle", "bogo", "free_item"):
        words = [w for w in norm(title).split() if w not in _STOP][:6]
        parts.append((code or "").upper() or " ".join(sorted(words)))
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def log_outcome(used: bool, deal_id: str | None, note: str | None, saved: float | None) -> dict:
    con = connect()
    cur = con.execute("INSERT INTO outcome_log (at, deal_id, used, saved, note) VALUES (?,?,?,?,?)",
                      (now_iso(), deal_id, int(used), saved, note))
    con.commit()
    return {"ok": True, "id": cur.lastrowid}


def outcomes_summary(days: int = 30) -> dict:
    """Totals of outcome_log over the last `days` days and the ten latest rows."""
    con = connect()
    since = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - days * 86400, timezone.utc).isoformat()
    r = con.execute("SELECT COUNT(*) n, COALESCE(SUM(used),0) yes, COALESCE(SUM(saved),0) saved FROM outcome_log "
                    "WHERE at >= ?", (since,)).fetchone()
    latest = [dict(x) for x in con.execute("SELECT at, deal_id, used, saved, note FROM outcome_log ORDER BY id DESC LIMIT 10")]
    return {"days": days, "logged": r["n"], "helped": r["yes"], "did_not_help": r["n"] - r["yes"],
            "saved_usd": round(r["saved"], 2), "latest": latest}


def client_key(client: str) -> str:
    """Opaque caller-chosen id -> stored hash (we never keep the raw value)."""
    return hashlib.sha256(("atlas-seen:" + client).encode()).hexdigest()[:24]


# ---- writes ----
def id_of(d: dict, tags: dict[str, list[str]] | None) -> str:
    """The deal id upsert_deal stores a row under: its own, else deal_key()."""
    owner = d.get("venue_id") if d["scope"] == "venue" else d.get("brand_key")
    return d.get("deal_id") or deal_key(d["scope"], owner, d.get("deal_type"), (tags or {}).get("daypart"), d.get("days"),
                                        d.get("start_time"), d.get("code"), d.get("title"))


def upsert_deal(con: sqlite3.Connection, d: dict, tags: dict[str, list[str]], evidence: list[dict]) -> str:
    """Insert or refresh one deal node with its tag and evidence edges. `d` holds deals columns (JSON-able python
    values for items/days/regions); deal_id is computed when absent. An existing deal keeps first_seen, and its trust
    only moves up unless d['_force_trust'] is set. A venue deal at a venue outside the 50 US states and DC
    (scope.venue_out) is written 'expired', never active. Caller commits."""
    d = dict(d)
    force = d.pop("_force_trust", False)
    did = d["deal_id"] = id_of(d, tags)
    for k in ("items", "days", "regions"):
        if d.get(k) is not None and not isinstance(d[k], str):
            d[k] = json.dumps(d[k])
    now = now_iso()
    old = con.execute("SELECT first_seen, trust, last_confirmed FROM deals WHERE deal_id=?", (did,)).fetchone()
    d.setdefault("status", "active")
    if d["scope"] == "venue":
        # (2026-11-23) the owner's decision on this deal, or on the same page line under another id, holds
        # (atlas/overrides.py, `jobs deal-override`): a re-extraction never silently re-creates a rejected deal
        from . import overrides
        held = overrides.on_upsert(con, did, d, evidence)
        if held:
            d["status"] = held
        # (2026-11-27, atlas/scope.py) a venue outside the 50 states and DC never gets an active deal
        from . import scope
        if d["status"] == "active" and scope.venue_out(con, d.get("venue_id")):
            d["status"] = "expired"
    from .. import safety
    if d["status"] == "active" and safety.unsafe(d.get("title"), d.get("summary"), d.get("items")):
        d["status"] = "rejected"        # (2026-12-23) words for an AI assistant, or a request for private data
    from . import rank, windows
    bad = windows.faults(rank._jlist(d.get("days")), d.get("start_time"), d.get("end_time"))
    if bad:
        raise ValueError(f"{did}: {'; '.join(bad)}")
    d["last_checked"] = now
    d["first_seen"] = old["first_seen"] if old else now
    if old and not force and TRUST.index(old["trust"]) < TRUST.index(d["trust"]):
        d["trust"] = old["trust"]
    if d["trust"] == "confirmed":
        d["last_confirmed"] = now
    elif old:
        d["last_confirmed"] = old["last_confirmed"]
    cols = [r[1] for r in con.execute("PRAGMA table_info(deals)")]
    row = {c: d.get(c) for c in cols}
    con.execute(f"INSERT OR REPLACE INTO deals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [row[c] for c in cols])
    # (the alcohol answer outlives a re-read: the job asks again only when the words changed)
    con.execute(f"DELETE FROM tags WHERE deal_id=? AND {SHOWN_DIMS}", (did,))
    for dim, values in (tags or {}).items():
        for v in dict.fromkeys(values or []):
            if v:
                con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (did, dim, str(v).lower()[:60]))
    for e in evidence or []:
        con.execute("INSERT OR REPLACE INTO evidence VALUES (?,?,?,?,?,?,?,?)",
                    (did, e["url"], e.get("host"), e.get("kind") or "other", (e.get("quote") or "")[:160],
                     e.get("source_date"), int(bool(e.get("page_confirmed"))), e.get("checked_at") or now))
    windows.write_windows(con, did)
    from . import dishes
    dishes.write_links(con, did)
    from . import conditions
    conditions.write_conditions(con, did)
    return did


# (2026-12-27) the dims of the stored alcohol answer (discover.llm_only_alcohol; read by directory.rows alone). Every read
# that puts a deal's tags on a row leaves them out with SHOWN_DIMS: they are in no answer, ontology page or export
ALCOHOL_DIM, ALCOHOL_OF_DIM = "only_alcohol", "only_alcohol_of"
SHOWN_DIMS = f"dim NOT IN ('{ALCOHOL_DIM}','{ALCOHOL_OF_DIM}')"


def deal_tags(con: sqlite3.Connection, deal_ids: list[str]) -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        for r in con.execute(f"SELECT deal_id, dim, value FROM tags WHERE deal_id IN ({','.join('?' * len(chunk))}) "
                             f"AND {SHOWN_DIMS}", chunk):
            out.setdefault(r["deal_id"], {}).setdefault(r["dim"], []).append(r["value"])
    return out


def deal_evidence(con: sqlite3.Connection, deal_ids: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for i in range(0, len(deal_ids), 500):
        chunk = deal_ids[i:i + 500]
        for r in con.execute(f"SELECT * FROM evidence WHERE deal_id IN ({','.join('?' * len(chunk))}) "
                             "ORDER BY page_confirmed DESC", chunk):
            out.setdefault(r["deal_id"], []).append(dict(r))
    return out


def job(con: sqlite3.Connection, key: str) -> dict | None:
    r = con.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
    return dict(r) if r else None
