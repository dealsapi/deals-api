"""Every table and column we keep, and whether it may be sold (docs/DECISIONS.md "Facts we overwrote are kept").

layer: raw = source records as read, kept to re-derive from; clean = one row per real thing, normalised by ingest;
ontology = tables that back a typed object or link; log = what changed and who decided; ops = pipeline and serving state;
file = kept outside the store.
sale: may it leave in a file for sale? sell | lawyer (ask one first) | opt-in (only people who agreed) | never. `never`:
the columns that may not when the rest may: the page's own words, our corrections. A table or column not named here
may not, and tests/atlas/test_objects.py fails on it. Nothing is `sell` yet (2026-12-23).
"""
from __future__ import annotations

from collections import namedtuple

Keep = namedtuple("Keep", "layer what source kept sale columns never", defaults=("",))
KEEP = {
    "page_snapshot": Keep("raw", "page texts", "page copy", "with the rows naming it", "never", "hash text chars norm url at"),
    "page_raw": Keep("raw", "bodies waiting for a model", "page copy", "72 hours", "never",
         "url owner page_hash raw bytes read_at ps_hash"),
    "site_page": Keep("raw", "home and contact pages", "page copy", "while current", "never",
         "url site role venue_id text chars read_at due_at src status tries prio checked_at error"),
    "decision_page": Keep("raw", "pages a decision rested on", "page copy", "no limit", "never",
         "deal_id at kind url role hash chars"),
    "venue_facts": Keep("raw", "open-data layers, one row a fact", "map", "while current", "lawyer",
         "venue_id field value layer release ref at"),
    "rolling_cache": Keep("raw", "readings of dated lists", "page copy", "no limit", "never", "site key text cls src at"),
    "chain_page": Keep("raw", "chain page texts by read", "page copy", "5 versions", "never",
         "url hash brand_key read_at first_read job"),
    "chain_list": Keep("raw", "each chain's branches, newest read", "chain's sitemap", "while current", "lawyer",
         "brand_key n held entries read_at tried_at missing"),
    "page_read": Keep("raw", "venue page texts by read", "page copy", "3 versions, 30 days", "never",
         "url hash owner read_at first_read job watch_hash chars"),
    "venues": Keep("clean", "places", "map; hours: map or venue's page", "while current", "lawyer",
         "venue_id name norm_name brand_key amenity cuisine lat lon cell website opening_hours addr source fetched_at h3"),
    "brands": Keep("clean", "chains", "map, our registry", "while current", "lawyer",
         "brand_key name domains deals_url n_venues"),
    "deals": Keep("clean", "deals, ended ones too", "venue's page", "no limit", "lawyer",
         "deal_id scope venue_id brand_key regions title summary items deal_type days start_time end_time valid_from valid_to "
         "code channel price regular_price savings_abs savings_pct value trust status first_seen last_checked last_confirmed "
         "found_by"),
    "tags": Keep("clean", "facets of a deal", "our work", "with its deal", "lawyer", "deal_id dim value"),
    "evidence": Keep("clean", "page and quote of a deal", "venue's page", "with its deal", "lawyer",
         "deal_id url host kind quote source_date page_confirmed checked_at", never="quote"),
    "deal_field": Keep("clean", "where the page states each fact", "venue's page", "with its deal", "lawyer",
         "deal_id field ord value exact prefix suffix pos_start pos_end how agrees url page_hash fetched_at extractor locator_v "
         "at checked_at", never="exact prefix suffix"),
    "chain_offer": Keep("clean", "chain offers, ended ones too", "chain's page", "no limit", "lawyer",
         "offer_id brand_key title terms price items dishes windows dayparts offer_kind deal_type code regular_price categories "
         "tags savings_abs savings_pct serves min_qty valid_from valid_to gates audience channel participating regions sources "
         "checked_at confidence status first_seen updated_at from_deal brand_row_status brand_row_checked",
         never="terms sources"),
    "venue_site_identity": Keep("clean", "whose site it is", "our work", "while current", "never",
         "venue_id site identity why site_elsewhere detail at"),
    "venue_out_of_scope": Keep("clean", "places outside the US", "our work", "no limit", "never",
         "venue_id country marked_at deals pages"),
    "venue_map_gone": Keep("clean", "places the map dropped", "map", "while current", "lawyer",
         "venue_id name tile first_at checked_at data_at deals_active deals_total why old_name refs new_id"),
    "onboarded_area": Keep("clean", "cities read, last run", "our work", "while current", "never",
         "area_key name source geoid bbox tiles status venues sites screened offer_sites deals cost_usd first_at last_run_at "
         "last_report"),
    "rolling_entry": Keep("clean", "entries of dated lists", "venue's page", "no limit", "never",
         "url key site state deal_ids updated_at"),
    "rolling_page": Keep("clean", "dated lists, last read", "our work", "while current", "never",
         "url site owner kind read_on view_from view_to entries offers rows misfit at"),
    "meta": Keep("clean", "settings, marks and job state", "our work", "by key", "never", "k v"),
    "time_window": Keep("ontology", "when a deal runs", "venue's page", "with its deal", "lawyer",
         "deal_id ord days days_basis start_time end_time hours_basis crosses_midnight source source_text sig",
         never="source_text"),
    "deal_dish": Keep("ontology", "dishes of a deal", "our work", "with its deal", "lawyer",
         "deal_id ord name dish_id via words sig", never="words"),
    "deal_tier": Keep("ontology", "the page check behind serving", "our work", "with its deal", "lawyer",
         "deal_id tier reasons features url page_checked src rule_v at", never="features"),
    "deal_condition": Keep("ontology", "limits of a deal", "venue's page", "with its deal", "lawyer",
         "deal_id ord kind value amount applies_to text source sig", never="text"),
    "hold": Keep("ontology", "rows kept out of answers", "our work", "while current", "never",
         "subject subject_id kind why cause url at by detail"),
    "venue_hours": Keep("ontology", "who states the hours", "venue's page; osm: the map", "while current", "lawyer",
         "venue_id basis url osm at detail", never="detail"),
    "venue_closure": Keep("ontology", "dated closures", "venue's page", "while current", "lawyer",
         "venue_id from_date to_date quote url at detail", never="quote detail"),
    "venue_closed_days": Keep("ontology", "weekdays closed", "venue's page", "while current", "lawyer",
         "venue_id days url at detail", never="detail"),
    "venue_closed": Keep("ontology", "closed for good", "venue's page", "while current", "lawyer",
         "venue_id permanent quote src url at detail", never="quote detail"),
    "chain_offer_window": Keep("ontology", "when a chain offer runs", "chain's page", "with its offer", "lawyer",
         "offer_id ord days days_basis start_time end_time hours_basis"),
    "chain_offer_item": Keep("ontology", "its priced lines", "chain's page", "with its offer", "lawyer",
         "offer_id ord name price regular_price"),
    "chain_offer_dish": Keep("ontology", "its dishes", "our work", "with its offer", "lawyer", "offer_id ord dish_id"),
    "chain_offer_source": Keep("ontology", "its pages", "chain's page", "with its offer", "lawyer",
         "offer_id ord url kind quote source_date checked_at page_confirmed", never="quote"),
    "price_seen": Keep("ontology", "menu prices by period", "venue's page", "no limit", "lawyer",
         "price_id place_id kind name section daypart diet price url quote printed price_first page_hash source extractor "
         "first_seen last_seen created_at ended_at end_why", never="quote printed"),
    "place_change": Keep("log", "hours, closures and branches that changed", "venue's page; branch: chain's sitemap", "no limit", "lawyer",
         "change_id place_id field before after url before_at at"),
    "deal_change": Keep("log", "changes of deals, our corrections too", "our work", "no limit", "lawyer",
         "old_deal_id at new_deal_id url source status reason verdict_quote verdict_note old_terms new_terms excerpt page_hash "
         "extractor", never="reason verdict_quote verdict_note old_terms new_terms excerpt"),
    "deal_override": Keep("log", "the owner's decisions", "our work", "no limit", "never",
         "change_id at deal_id venue_id status reason by before url quote inherited_from"),
    "chain_offer_change": Keep("log", "changes of chain offers", "chain's page", "no limit", "lawyer",
         "change_id day at offer_id brand_key kind before after proposed_by evidence rule verdict reviewer note decided_at",
         never="before after evidence note"),
    "refresh_retirement": Keep("log", "deals a refresh ended", "our work", "no limit", "never",
         "deal_id retired_at url rule reason verdict verdict_quote verdict_note model page_hash text_kind page_chars excerpt "
         "prior restored_at restored_by"),
    "refresh_restoration": Keep("log", "deals brought back", "our work", "no limit", "never",
         "deal_id restored_at retired_at url action how verdict verdict_quote verdict_note model text_kind text_from page_chars "
         "excerpt cost_usd"),
    "outcome_log": Keep("log", "reported outcomes", "users", "no limit", "never", "id at deal_id used saved note"),
    "page_watch": Keep("ops", "pages re-read, last result", "our work", "while current", "never",
         "url scope owner etag last_modified page_hash blocks chars bytes status outcome checked_at changed_at checks changes "
         "new_blocks gone_blocks needs_extract extracted_hash extracted_at interval_h next_due error norm_v offers_stated "
         "offers_found mblocks"),
    "watch_subpage": Keep("ops", "pages the refresh added", "our work", "while current", "never",
         "url site parent owner enrolled_at"),
    "deal_refresh": Keep("ops", "a deal's page and last check", "our work", "while current", "never",
         "deal_id url linked_at blocked verdict how page_hash confirmed_at checked_at misses first_miss_at last_miss_at reason "
         "verdict_at"),
    "page_reread": Keep("ops", "re-reads asked for", "our work", "while current", "never",
         "url asked_at asked_by reason deal_id done_at result tries last_try_at last_try fails held"),
    "rescreen_site": Keep("ops", "sites without offers, last look", "our work", "while current", "never",
         "url owner cycles fails last_try_at last_result screened_at escalations home_changes deal_links looked_links sitemap_at "
         "sitemap_links"),
    "jobs": Keep("ops", "runs of jobs", "our work", "no limit", "never",
         "key kind status queued_at started_at finished_at n_found n_stored model cost_usd wall_s error priority"),
    "venue_tiles": Keep("ops", "map squares loaded", "our work", "while current", "never", "tile fetched_at n status error"),
    "fetch_cause": Keep("ops", "why a page refused, last try", "our work", "while current", "never",
         "url source owner verdict at basis stage status server edge challenge robots net_error content_type body error"),
    "seen": Keep("ops", "deals shown to a client", "users", "30 days", "never", "client deal_id first_shown last_shown n"),
    "requests": Keep("ops", "request log", "users", "30 days", "never", "id at lat2 lon2 cell intent n_deals coverage wall_ms"),
    "demand_cell": Keep("ops", "asks by square and day", "users", "90 days", "never", "cell day kind asks unread"),
    "adjudication": Keep("ops", "second reading of held deals", "our work", "while current", "never",
         "deal_id reason verdict why url page_hash a_verdict a_reason b_verdict b_reason b_quote by at"),
    "row_mark": Keep("ops", "rows changed since the graph build", "our work", "while current", "never", "deal_id seq"),
    "ask_read": Keep("ops", "sites read after an ask", "users", "while current", "never",
         "site_key venue_id name asked_at started_at finished_at result deals_new wall_s"),
    "site_reason": Keep("ops", "why a site gives no deal", "our work", "while current", "never", "key at detail"),
    "event_rule": Keep("ops", "sponsor rules", "chain or team", "no limit", "never",
         "rule_id team league brand_key condition reward min_purchase redemption channel code market season_start season_end "
         "source_url source_kind verified_at active updated_at"),
    "event_deal": Keep("ops", "deals those rules made", "our work", "no limit", "never",
         "deal_id rule_id brand_key team game_id game_day title reason channel code market valid_from valid_to until tz "
         "source_url source_kind verified_at status created_at updated_at"),
    "evidence_unit": Keep("ops", "pages cut into blocks", "page copy", "with the page text", "never",
         "unit_id page_hash url owner n layout page_type breadcrumb hours footnotes signals start end text chars pipeline_v "
         "built_at"),
    "extraction_ledger": Keep("ops", "blocks read", "our work", "no limit", "never",
         "unit_id page_hash url owner page_type pipeline_v reader verdict reason offers state tries read_at"),
    "extraction_offer": Keep("ops", "offers read in a block", "our work", "no limit", "never",
         "unit_id n page_hash url owner verdict reason quote_key offer action deal_id check_verdict check_reason check_by "
         "check_at repaired state at"),
    # ops/README.md says where the files are
    "market-bank": Keep("file", "one ask a row: square, hour, kind", "users", "24 months", "never",
         "hour area lat lon kind n_deals coverage policy_version"),
    "market-export": Keep("file", "those asks in groups of k or more", "users", "not kept", "lawyer",
         "area lat_sw lon_sw grid_deg hour_of_week_utc kind asks mean_deals zero_share"),
    "growth hits": Keep("file", "one line a request", "users", "35 days", "never", "d s p m tool mc mv ua ref int st cid fd ret"),
    "growth asks": Keep("file", "asks by square, day and surface", "users", "35 days", "never", "cell surface internal n"),
    "growth feedback": Keep("file", "reports by kind, deal and surface", "users", "35 days", "never", "kind deal_id surface n"),
    "growth totals": Keep("file", "asks by word, group and size (totals-*.json, the running and set-aside ones too)", "users", "no limit",
         "lawyer", "first last searches counts"),
    "usage ledger": Keep("file", "our model calls", "our work", "no limit", "never",
         "ts job step model backend web ok model_ids in_tok cache_write_tok cache_read_tok out_tok cost_usd wall_s err util_pct "
         "resets_at status"),
}
LAYERS = {x: [t for t, k in KEEP.items() if k.layer == x] for x in ("raw", "clean", "ontology", "log", "ops")}


def check_export(what: str, columns, brands) -> None:
    """Every export for sale calls this first. ValueError unless every column is `sell` and none of `brands` (the
    brand_key of every row, None for a place of no chain; () only for a table with no places) is held by its
    read policy."""
    from . import verify
    k, brands = KEEP.get(what), list(brands)
    bad = [c for c in columns if not k or k.sale != "sell" or c in k.never.split() or c not in k.columns.split()]
    bad += sorted({b for b in brands if b and verify.alias_key(b) in verify.policy_chains()})
    if k and not brands and {"brand_key", "place_id", "venue_id", "deal_id", "offer_id"} & set(k.columns.split()):
        bad.append("rows may be a chain's: name the brands")
    if bad or not columns:
        raise ValueError(f"{what}: not cleared for sale (keep.KEEP): {', '.join(bad) or 'no columns named'}")
