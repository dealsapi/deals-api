"""The graph's tables, declared once (docs/GRAPH-ARCHITECTURE.md sections 3.2-3.3; engine: DuckDB, decision 2026-12-08).

Every column of a node table names the declared property it serves (`objects.py`: "Type.property") or says it is a
graph column (location, provenance, a derived key). tests/atlas/test_graph.py fails when a named property is not
declared, or is one a public server hides (objects._PUBLIC_HIDE): the declaration in objects.py drives what may
appear here, and describe_ontology (plan PR 28) is generated from this list.

Two files, one wall (section 3.5):
- graph.db (DuckDB): what an agent may query. Servable offers only, public fields only, plus venues, locations,
  vocabulary and the evidence quote already shown with a served offer. No page text, no held row.
- evidence.db (SQLite): page index, evidence units and the extraction ledger when the store has them, and every
  offer that is not servable with the reason. Opened by the build and offline jobs only; the query connection
  cannot open it (conn.py, and a test).
"""
from __future__ import annotations

# (column, DuckDB type, what it serves: "Type.property" from objects.py, or "graph: <why>")
G = "graph: "
PROV = [("as_of", "VARCHAR", G + "provenance: when the fact was last checked"),
        ("source", "VARCHAR", G + "provenance: URL or dataset it came from"),
        ("confidence", "VARCHAR", G + "provenance: tier or basis")]

GRAPH_TABLES: dict[str, dict] = {
    "location": {"of": "Location", "doc": "one H3 cell: res 8 is the link level, res 6 and 4 are parents",
                 "key": ["cell"], "cols": [
        ("cell", "VARCHAR", G + "H3 cell id (h3-py string)"), ("res", "INTEGER", G + "H3 resolution: 8, 6 or 4"),
        ("lat", "DOUBLE", G + "cell centre"), ("lon", "DOUBLE", G + "cell centre"),
        ("parent", "VARCHAR", G + "the cell one level up (8 -> 6 -> 4)"), ("tz", "VARCHAR", G + "IANA time zone"),
        ("n_venues", "INTEGER", G + "venues in the cell"), ("n_offers", "INTEGER", G + "offer_at rows in the cell")]},
    "location_adj": {"of": "link:location_adj", "doc": "the six neighbours of a res-8 cell (ring k = k hops)",
                     "key": ["cell", "nbr"], "cols": [
        ("cell", "VARCHAR", G + "H3 cell"), ("nbr", "VARCHAR", G + "an adjacent H3 cell")]},
    "venue": {"of": "Venue", "doc": "a place that sells food or drink, on the map and in scope, not closed for good",
              "key": ["venue_id"], "cols": [
        ("venue_id", "VARCHAR", "Venue.venue_id"), ("name", "VARCHAR", "Venue.name"),
        ("amenity", "VARCHAR", "Venue.amenity"), ("cuisine", "VARCHAR", "Venue.cuisine"),
        ("lat", "DOUBLE", "Venue.lat"), ("lon", "DOUBLE", "Venue.lon"),
        ("cell", "VARCHAR", G + "H3 res-8 cell (venues.h3)"),
        ("addr", "VARCHAR", "Venue.addr"), ("state", "VARCHAR", G + "US state from the address (rank.state_of)"),
        ("website", "VARCHAR", "Venue.website"), ("opening_hours", "VARCHAR", "Venue.opening_hours"),
        ("brand_key", "VARCHAR", G + "the chain it is a branch of (chain_offers.is_branch, ghosts removed)"),
        ("source", "VARCHAR", "Venue.source"), ("as_of", "VARCHAR", "Venue.fetched_at"),
        ("confidence", "VARCHAR", "Venue.hours_basis")]},
    "brand": {"of": "Brand", "doc": "a chain with at least one branch on the map", "key": ["brand_key"], "cols": [
        ("brand_key", "VARCHAR", "Brand.brand_key"), ("name", "VARCHAR", "Brand.name"),
        ("n_branches", "INTEGER", G + "branches on the map in this build")]},
    "brand_cell": {"of": "link:brand_cell", "doc": "where a chain has branches", "key": ["brand_key", "cell"], "cols": [
        ("brand_key", "VARCHAR", "Brand.brand_key"), ("cell", "VARCHAR", G + "H3 res-8 cell"),
        ("n_branches", "INTEGER", G + "branches in the cell")]},
    "offer": {"of": "Offer", "doc": "one servable offer: a venue deal (Deal) or a chain offer (ChainOffer)",
              "key": ["offer_id"], "cols": [
        ("offer_id", "VARCHAR", "Deal.deal_id"), ("kind", "VARCHAR", G + "venue_deal | chain_offer"),
        ("venue_id", "VARCHAR", "Deal.venue_id"), ("brand_key", "VARCHAR", "ChainOffer.brand_key"),
        ("title", "VARCHAR", "Deal.title"), ("summary", "VARCHAR", "Deal.summary"),
        ("deal_type", "VARCHAR", "Deal.deal_type"), ("price", "DOUBLE", "Deal.price"),
        ("regular_price", "DOUBLE", "Deal.regular_price"), ("savings_abs", "DOUBLE", "Deal.savings_abs"),
        ("savings_pct", "DOUBLE", "Deal.savings_pct"), ("valid_from", "VARCHAR", "Deal.valid_from"),
        ("valid_to", "VARCHAR", "Deal.valid_to"), ("channel", "VARCHAR", "Deal.channel"),
        ("code", "VARCHAR", "Deal.code"), ("regions", "VARCHAR", "ChainOffer.regions"),
        ("tier", "VARCHAR", G + "confirmed | stated: the page check behind serving (unserved rows are never here)"), ("trust", "VARCHAR", "Deal.trust"),
        ("served_as", "VARCHAR", G + "deal | menu_price (plain menu prices are answered apart, menu_prices.kind)"),
        ("as_of", "VARCHAR", "Deal.last_checked"), ("source", "VARCHAR", "Deal.source_url"),
        ("confidence", "VARCHAR", G + "provenance: the serving tier, else the trust")]},
    "offer_at": {"of": "link:offer_at", "doc": "where an offer holds: a venue deal at its venue, a chain offer at "
                                                 "every branch where its rules hold", "key": ["offer_id", "venue_id"],
                 "cols": [
        ("offer_id", "VARCHAR", "Deal.deal_id"), ("venue_id", "VARCHAR", "Venue.venue_id"),
        ("kind", "VARCHAR", G + "venue_deal | chain_offer"), ("cell", "VARCHAR", G + "H3 res-8 cell of the venue"),
        ("lat", "DOUBLE", "Venue.lat"), ("lon", "DOUBLE", "Venue.lon")]},
    "time_window": {"of": "TimeWindow", "doc": "when an offer runs, as stated", "key": ["offer_id", "ord"], "cols": [
        ("offer_id", "VARCHAR", "TimeWindow.deal_id"), ("ord", "INTEGER", "TimeWindow.ord"),
        ("days", "VARCHAR", "TimeWindow.days"), ("days_basis", "VARCHAR", "TimeWindow.days_basis"),
        ("start_time", "VARCHAR", "TimeWindow.start_time"), ("end_time", "VARCHAR", "TimeWindow.end_time"),
        ("hours_basis", "VARCHAR", "TimeWindow.hours_basis"),
        ("crosses_midnight", "INTEGER", "TimeWindow.crosses_midnight")]},
    "window_slot": {"of": "link:runs_in", "doc": "a window split into (weekday, minutes) slots, midnight split; "
                                                  "hours_stated 0 = the venue's opening hours decide (function on_at)",
                    "key": [], "cols": [
        ("offer_id", "VARCHAR", "TimeWindow.deal_id"), ("dow", "INTEGER", G + "0 = Monday"),
        ("start_min", "INTEGER", G + "minutes after midnight"), ("end_min", "INTEGER", G + "minutes after midnight"),
        ("hours_stated", "INTEGER", G + "1 = the page states the hours"),
        ("days_stated", "INTEGER", G + "1 = the page states the days")]},
    "dish": {"of": "Dish", "doc": "the dish vocabulary (ontology.json); a word, not a place", "key": ["dish_id"],
             "cols": [
        ("dish_id", "VARCHAR", "Dish.dish_id"), ("label", "VARCHAR", "Dish.label"), ("kind", "VARCHAR", "Dish.kind"),
        ("brand_key", "VARCHAR", "Dish.brand_key"), ("askable", "INTEGER", "Dish.askable"),
        ("cuisine", "VARCHAR", "Dish.cuisine"), ("family", "VARCHAR", "Dish.family")]},
    "dish_broader": {"of": "link:broader", "doc": "dish is-a links (loose = 1: a loose link, labelled)",
                     "key": ["child", "parent"], "cols": [
        ("child", "VARCHAR", "Dish.dish_id"), ("parent", "VARCHAR", "Dish.dish_id"),
        ("loose", "INTEGER", G + "1 = a loose link")]},
    "dish_reach": {"of": "function:dish_reach", "doc": "code-owned dish reach (ontology.reach): every dish an ask for "
                                                     "`ask` is answered by: itself, narrower at any depth, and for an "
                                                     "ask_parent dish (cheeseburger) its parent and chain items",
                   "key": ["ask", "dish_id"], "cols": [
        ("ask", "VARCHAR", "Dish.dish_id"), ("dish_id", "VARCHAR", "Dish.dish_id"),
        ("distance", "INTEGER", G + "steps down from the ask (0 = itself); NULL = reached as an ask_parent's parent "
                                    "or chain item")]},
    "dish_contains": {"of": "link:contains", "doc": "a bundle and its parts", "key": ["bundle", "part"], "cols": [
        ("bundle", "VARCHAR", "Dish.dish_id"), ("part", "VARCHAR", "Dish.dish_id")]},
    "offers_dish": {"of": "link:offers", "doc": "an offer names or includes a dish", "key": ["offer_id", "dish_id"],
                    "cols": [
        ("offer_id", "VARCHAR", "Deal.deal_id"), ("dish_id", "VARCHAR", "Dish.dish_id"),
        ("named", "INTEGER", G + "1 = named in the title or items"), ("via", "VARCHAR", G + "how it was linked")]},
    "offer_item": {"of": "OfferItem", "doc": "an item line of an offer", "key": ["offer_id", "ord"], "cols": [
        ("offer_id", "VARCHAR", "OfferItem.deal_id"), ("ord", "INTEGER", "OfferItem.ord"),
        ("name", "VARCHAR", "OfferItem.name"), ("price", "DOUBLE", "OfferItem.price"),
        ("regular_price", "DOUBLE", "OfferItem.regular_price")]},
    "offer_tag": {"of": "link:tag", "doc": "typed tags: daypart, category, cuisine, deal_type, diet, audience, gate, "
                                           "channel, item, family, caveat, basis", "key": ["offer_id", "dim", "value"],
                  "cols": [
        ("offer_id", "VARCHAR", "Deal.deal_id"), ("dim", "VARCHAR", G + "tag dimension"),
        ("value", "VARCHAR", G + "tag value")]},
    "offer_condition": {"of": "link:condition", "doc": "stated conditions (Deal.conditions as rows)",
                        "key": ["offer_id", "ord"], "cols": [
        ("offer_id", "VARCHAR", "Deal.deal_id"), ("ord", "INTEGER", G + "order on the page"),
        ("kind", "VARCHAR", "Deal.conditions"), ("value", "VARCHAR", "Deal.conditions"),
        ("amount", "DOUBLE", "Deal.conditions"), ("applies_to", "VARCHAR", "Deal.conditions"),
        ("cond_text", "VARCHAR", "Deal.conditions")]},
    "evidence": {"of": "Evidence", "doc": "the source and quote served with an offer (servable offers only)",
                 "key": ["offer_id", "url"], "cols": [
        ("offer_id", "VARCHAR", "Evidence.deal_id"), ("url", "VARCHAR", "Evidence.url"),
        ("host", "VARCHAR", "Evidence.host"), ("kind", "VARCHAR", "Evidence.kind"),
        ("quote", "VARCHAR", "Evidence.quote"), ("page_confirmed", "INTEGER", "Evidence.page_confirmed"),
        ("checked_at", "VARCHAR", "Evidence.checked_at"),
        ("cell", "VARCHAR", G + "H3 cell of the offer's venue (NULL for a chain offer)")]},
    "area": {"of": "Area", "doc": "an onboarded city", "key": ["area_key"], "cols": [
        ("area_key", "VARCHAR", "Area.area_key"), ("name", "VARCHAR", "Area.name"),
        ("status", "VARCHAR", "Area.status"), ("venues", "INTEGER", "Area.venues"), ("deals", "INTEGER", "Area.deals"),
        ("last_run_at", "VARCHAR", "Area.last_run_at")]},
    "area_cell": {"of": "link:in_area", "doc": "the res-8 cells an area covers", "key": ["area_key", "cell"], "cols": [
        ("area_key", "VARCHAR", "Area.area_key"), ("cell", "VARCHAR", G + "H3 res-8 cell")]},
    "build_meta": {"of": "graph", "doc": "build id, ontology hash, counts, when built", "key": ["k"], "cols": [
        ("k", "VARCHAR", G + "key"), ("v", "VARCHAR", G + "value (JSON)")]},
}

# graph.db never has a column by these names (page text, held state): the check before the swap fails on one
FORBIDDEN_COLS = ("text", "html", "blocks", "page_text", "found_by", "site_check", "hold", "held")

# DuckDB has no secondary index that helps a cell join much on data this size; rows are sorted by cell on write
# (zone maps prune), and these ART indexes serve the id lookups
INDEXES = ["CREATE INDEX venue_cell_ix ON venue(cell)", "CREATE INDEX offer_at_cell_ix ON offer_at(cell)",
           "CREATE INDEX offer_at_venue_ix ON offer_at(venue_id)", "CREATE INDEX offer_id_ix ON offer(offer_id)",
           "CREATE INDEX offer_venue_ix ON offer(venue_id)", "CREATE INDEX window_slot_offer_ix ON window_slot(offer_id)",
           "CREATE INDEX offers_dish_dish_ix ON offers_dish(dish_id)", "CREATE INDEX dish_reach_ask_ix ON dish_reach(ask)", "CREATE INDEX offer_tag_dim_ix ON offer_tag(dim, value)"]
SORT_BY = {"venue": "cell, venue_id", "offer_at": "cell, offer_id", "location": "cell", "evidence": "offer_id"}

EVIDENCE_DDL = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE held_offer (offer_id TEXT NOT NULL, kind TEXT NOT NULL, venue_id TEXT, brand_key TEXT, cell TEXT,
  reason TEXT NOT NULL, title TEXT, status TEXT, PRIMARY KEY (offer_id, kind));
CREATE TABLE page (url TEXT PRIMARY KEY, venue_id TEXT, cell TEXT, read_at TEXT, chars INTEGER, src TEXT, hash TEXT);
CREATE INDEX page_cell ON page(cell);
CREATE INDEX held_cell ON held_offer(cell);
"""
# copied whole from the store when present (plan PRs 31-33 add them; they are absent before those merge)
EVIDENCE_COPY = ("evidence_unit", "extraction_ledger")


def columns(table: str) -> list[str]:
    return [c[0] for c in GRAPH_TABLES[table]["cols"]]


def ddl(table: str) -> str:
    t = GRAPH_TABLES[table]
    return f"CREATE TABLE {table} (" + ", ".join(f"{c} {ty}" for c, ty, _ in t["cols"]) + ")"
