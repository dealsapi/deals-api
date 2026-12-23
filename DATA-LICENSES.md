# Data licences

The code licence (`AGPL-3.0-only`, see LICENSE) covers the code only. It does **not** cover data or deal content: deal text,
prices and quotes belong to the venues and brands that published them, and the hosted service's dataset is not in
this repository.

The reference files in `data/seed/` are included under their own terms:

| File | Source | Licence / terms |
|---|---|---|
| `city_bounds.json` | U.S. Census Bureau, 2024 Cartographic Boundary Files, places 1:500,000 (cb_2024_us_place_500k) | Public domain (U.S. Government work, 17 U.S.C. 105) |
| `state_bounds.json` | U.S. Census Bureau, TIGER/Line 2024 states | Public domain |
| `zcta_points.json` | U.S. Census Bureau, 2024 Gazetteer Files, ZCTAs | Public domain |
| `place_pop_100k.json` | U.S. Census Bureau, Vintage 2024 population estimates (sub-est2024) | Public domain |
| `metros.json` | U.S. Census Bureau, 2024 Cartographic Boundary Files, metropolitan areas 1:500,000 (cb_2024_us_cbsa_500k), and Vintage 2024 population estimates (cbsa-est2024) | Public domain |
| `us_places.json` | Census places (public domain); place centres computed from OpenStreetMap food and drink venues | Centres: © OpenStreetMap contributors, **ODbL 1.0** |
| `live_gazetteer.json` | OpenStreetMap place nodes (neighbourhood, suburb, quarter, locality) | © OpenStreetMap contributors, **ODbL 1.0** |
| `chain_seed.json` | Chain fields from OpenStreetMap venues: `name`, `aliases`, `venues`, `domain`, `kind`, `cuisine`, `wikidata`, `brand_key`, `rank` | Derived from OpenStreetMap: © OpenStreetMap contributors, **ODbL 1.0** |
| `chain_seed.json` (other fields) | Our own fetch results per chain site: `probe`, `promo`, `pages` (URL, kind, probe status and date, notes), `wayback`, `happy_hour` and similar status fields. No deal text: captured quotes are removed from this copy | Same as the code |
| `nyc_nta.json` | NYC Department of City Planning, 2020 Neighborhood Tabulation Areas (NYC Open Data 9nt8-h7nd), simplified | NYC Open Data Terms of Use, https://opendata.cityofnewyork.us/overview/#termsofuse |
| `san_diego_areas.json` | City of San Diego, Community Planning District Boundaries (https://data.sandiego.gov/datasets/community-planning-district-boundaries/), simplified; some areas carry their everyday name | Open Data Commons PDDL 1.0 (public domain) |
| `us.poly` | Geofabrik's United States boundary polygon (https://download.geofabrik.de/north-america/us.html), used to cut the US from the OpenStreetMap planet | © OpenStreetMap contributors, **ODbL 1.0** (Geofabrik) |
| `nyc_landmarks.json` | Wikidata item coordinates (P625); shapes, heights and bearings are our own stylised sketch | Coordinates: Wikidata, CC0 1.0; the rest same as the code |
| `known_chains.json`, `brand_pages.json`, `brand_sources.json`, `opt_out_hosts.txt` | Our own configuration: chain names, brands' own public page URLs and domains, our probe status per page, opt-outs. No deal text: captured quotes are removed from this copy | Same as the code |

**OpenStreetMap.** The files marked ODbL are derived databases of OpenStreetMap data and are made available under
the Open Database License 1.0 (https://opendatacommons.org/licenses/odbl/1-0/). Attribution: "© OpenStreetMap
contributors", https://www.openstreetmap.org/copyright. If you publicly use a derived database of them, ODbL
share-alike applies to it.

**Test fixtures are synthetic.** `tests/atlas/fixtures/venue_layers/` holds made-up venues (invented names,
fictional 555-01xx phone numbers, points near 40.0, -75.0) in the shape of NYC DOHMH, NY State Liquor Authority and
Overture Maps records; they contain no records from those datasets. `tests/atlas/fixtures/place_strings.json` is a
list of place names and ZIP codes as a person might type them, with centres from public maps. Some unit tests
quote a short phrase from a public venue page as a parser input; they are test inputs, not a dataset. Phone numbers
in tests are fictional (555-0100 to 555-0199).

Venue data served by the hosted API combines OpenStreetMap, Overture Maps (incl. Foursquare OS Places, Apache-2.0)
and city open data; their notices are in `NOTICE` and travel with any copy.

## Bundled third-party code and fonts

| Path | What | Licence |
|---|---|---|
| `site/assets/maplibre-gl-*.mjs`, `maplibre-gl-*.css` | MapLibre GL JS, unmodified | BSD-3-Clause, `site/assets/LICENSE-maplibre.txt` |
| `site/assets/fonts/iosevka-latin.woff2`, `iosevka-latin-700.woff2` | Iosevka, cut to Latin characters | SIL Open Font License 1.1, `site/assets/fonts/OFL-iosevka.txt` |

The /nyc map loads its base map at run time from OpenFreeMap (tiles from OpenStreetMap data, © OpenStreetMap
contributors, ODbL); no tiles are bundled.
