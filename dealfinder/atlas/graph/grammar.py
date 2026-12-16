"""The graph_query grammar, declared once (docs/GRAPH-ARCHITECTURE.md section 4; plan PRs 28-29).

describe.py tells agents this; the firewall (plan PR 29) enforces it. Change one, the other follows.

- One read-only SELECT (WITH allowed, not recursive), DuckDB SQL, over the tables in TABLES and the two bound tables.
- The location bound is code's: for the caller's `near` and radius the server fills BOUND tables with the venues and
  offers inside the circle, and every located table (venue, offer and what hangs off it, location, brand presence,
  areas) is cut to the circle for the query, so nothing outside it can be read, not even in a subquery. The dish
  vocabulary is whole. A query that reads no bound table is refused.
- The query selects ids. Its first column is `offer_id` or `venue_id`; the server re-serves those ids from the store
  (servable now, public fields, ranked, top 10 with sources). Whatever else a query selects is not returned.
- "On now" and "what kind of deal" stay code: send `at` and the server keeps the offers on at that moment; deal kind
  is a deals_near filter, not SQL.
"""
from __future__ import annotations

from .schema import GRAPH_TABLES

# graph tables an agent may read (build_meta and the raw cell adjacency are not query material)
TABLES = tuple(t for t in GRAPH_TABLES if t not in ("build_meta",))
BOUND = {
    "near_venue": {"doc": "venues inside the caller's circle", "cols": [
        ("venue_id", "VARCHAR", "join to venue.venue_id"), ("distance_m", "INTEGER", "metres from the caller")]},
    "near_offer": {"doc": "offers that hold at a venue inside the circle (a chain offer: the branch it is served at)",
                   "cols": [("offer_id", "VARCHAR", "join to offer.offer_id"), ("venue_id", "VARCHAR", "where"),
                            ("distance_m", "INTEGER", "metres from the caller")]},
}
ID_COLUMNS = ("offer_id", "venue_id")
MAX_CHARS = 2000
MAX_ROWS = 50
TIMEOUT_S = 3.0
MAX_CONCAT_OPERANDS = 8   # concat()/|| operands that are not literals, in all (firewall: no string blow-up)
# scalar and aggregate functions a query may call (lower-case DuckDB names); anything else is refused
FUNCTIONS = frozenset("""
lower upper length strlen substr substring trim ltrim rtrim replace concat starts_with ends_with contains
coalesce ifnull nullif greatest least abs round floor ceil ceiling
count sum min max avg any_value bool_or bool_and
json_extract json_extract_string
cast try_cast
""".split())
# where a value is a list of fixed words, the agent is told them (describe.py reads the store for the counts)
ENUMS = {
    "offer.kind": ("venue_deal", "chain_offer"),
    "offer.deal_type": ("price_point", "percent_off", "amount_off", "bogo", "free_item", "bundle", "happy_hour", "special"),
    "offer.served_as": ("deal", "menu_price"),
    "offer_tag.dim": ("daypart", "category", "cuisine", "deal_type", "diet", "audience", "gate", "channel", "item",
                      "family", "caveat", "basis"),
    "window_slot.dow": ("0=Mon", "6=Sun"),
}
EXAMPLES = [
    ("Taco offers in a happy-hour window on Tuesday (any kind of taco: dish_reach)",
     "SELECT n.offer_id FROM near_offer n JOIN offers_dish d ON d.offer_id = n.offer_id "
     "JOIN dish_reach r ON r.dish_id = d.dish_id AND r.ask = 'taco' "
     "JOIN offer_tag t ON t.offer_id = n.offer_id AND t.dim = 'daypart' AND t.value = 'happy_hour' "
     "JOIN window_slot w ON w.offer_id = n.offer_id AND w.dow = 1 GROUP BY n.offer_id"),
    ("Venues with both a happy hour and a lunch offer on a weekday (two needs at one place)",
     "SELECT v.venue_id FROM near_venue v "
     "WHERE EXISTS (SELECT 1 FROM near_offer n JOIN offer_tag t ON t.offer_id = n.offer_id "
     "WHERE n.venue_id = v.venue_id AND t.dim = 'daypart' AND t.value = 'happy_hour') "
     "AND EXISTS (SELECT 1 FROM near_offer n JOIN offer_tag t ON t.offer_id = n.offer_id "
     "JOIN window_slot w ON w.offer_id = n.offer_id AND w.dow BETWEEN 0 AND 4 "
     "WHERE n.venue_id = v.venue_id AND t.dim = 'daypart' AND t.value = 'lunch')"),
    ("Burgers of any kind under $10 at independent places (not a chain branch), nearest first",
     "SELECT n.offer_id FROM near_offer n JOIN offer o ON o.offer_id = n.offer_id "
     "JOIN venue v ON v.venue_id = n.venue_id JOIN offers_dish d ON d.offer_id = o.offer_id "
     "JOIN dish_reach r ON r.dish_id = d.dish_id AND r.ask = 'burger' "
     "WHERE o.price < 10 AND v.brand_key IS NULL GROUP BY n.offer_id, n.distance_m ORDER BY n.distance_m"),
]
