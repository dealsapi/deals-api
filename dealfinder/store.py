"""Chain-name keys shared by brands.py and the Atlas map layer (atlas/venues.py): brand_key() normalises a name,
ALIASES maps spellings and nicknames to one canonical key, canon_brand() applies it to a stored key.

(The October-era deals catalog that used to live here, data/deals.db, was removed on 2026-11-17; see git history.)"""


def brand_key(name: str | None) -> str | None:
    if not name:
        return None
    k = name.lower().replace("’", "'").replace("&", "and")
    for junk in ("'s", "'", ".", ",", "-", "restaurant", "restaurants", "the "):
        k = k.replace(junk, " " if junk in ("-", ".") else "")
    k = " ".join(k.split())
    return ALIASES.get(k, k)


ALIASES = {
    "mcdonald": "mcdonalds", "mcdonalds": "mcdonalds", "dunkin donuts": "dunkin", "dunkin": "dunkin",
    "kentucky fried chicken": "kfc", "chick fil a": "chick fil a", "chickfila": "chick fil a",
    "popeyes louisiana kitchen": "popeyes", "wendy": "wendys", "wendys": "wendys", "arby": "arbys",
    "carl jr": "carls jr", "carls jr": "carls jr", "domino": "dominos", "dominos pizza": "dominos",
    "dominos": "dominos", "papa john": "papa johns", "papa johns pizza": "papa johns",
    "jersey mike": "jersey mikes", "jersey mikes subs": "jersey mikes", "jersey mikes": "jersey mikes",
    "dave hot chicken": "daves hot chicken", "daves hot chicken": "daves hot chicken",
    "panera bread": "panera", "chipotle mexican grill": "chipotle", "denny": "dennys", "dennys": "dennys",
    "applebee": "applebees", "applebees grill and bar": "applebees", "applebees": "applebees",
    "chili": "chilis", "chilis grill and bar": "chilis", "chilis": "chilis",
    "ihop": "ihop", "krispy kreme doughnuts": "krispy kreme", "starbucks coffee": "starbucks",
    "jack in box": "jack in the box", "jack in the box": "jack in the box", "sonic drivein": "sonic",
    "sonic drive in": "sonic", "five guys burgers and fries": "five guys", "raising cane": "raising canes",
    "raising canes chicken fingers": "raising canes", "raising canes": "raising canes",
    "buffalo wild wings": "buffalo wild wings", "bww": "buffalo wild wings", "pizza hut": "pizza hut",
    "little caesars pizza": "little caesars", "little caesar": "little caesars",
    "shake shack": "shake shack", "sweetgreen": "sweetgreen", "taco bell": "taco bell",
    "burger king": "burger king", "subway": "subway", "wingstop": "wingstop", "potbelly sandwich shop": "potbelly",
    "potbelly": "potbelly", "dairy queen": "dairy queen", "dq": "dairy queen", "white castle": "white castle",
    "in n out burger": "in n out", "innout burger": "in n out", "el pollo loco": "el pollo loco",
    "del taco": "del taco", "whataburger": "whataburger", "panda express": "panda express",
    "qdoba mexican eats": "qdoba", "qdoba": "qdoba", "cava": "cava", "pret a manger": "pret a manger",
    # nicknames and spellings agents pass through from users (whole-name matches only; see brands.resolve)
    "mcd": "mcdonalds", "mcds": "mcdonalds", "mickey d": "mcdonalds", "mickey ds": "mcdonalds", "micky d": "mcdonalds",
    "mickey dees": "mcdonalds", "maccas": "mcdonalds", "mc donalds": "mcdonalds", "bk": "burger king",
    "kentucky fried": "kfc", "kfc": "kfc", "chik fil a": "chick fil a", "chic fil a": "chick fil a",
    "chick fila": "chick fil a", "chik fila": "chick fil a", "chickfil a": "chick fil a", "cfa": "chick fil a",
    "pj": "papa johns", "pjs": "papa johns", "papa john pizza": "papa johns", "jersey mike sub": "jersey mikes",
    "jersey mike subs": "jersey mikes", "dunkin donut": "dunkin", "dunkin doughnuts": "dunkin", "dunkins": "dunkin",
    "dairy queen grill and chill": "dairy queen", "starbuck": "starbucks", "sbux": "starbucks",
    "bdubs": "buffalo wild wings", "b dubs": "buffalo wild wings", "carls junior": "carls jr", "carl junior": "carls jr",
    "popeyes chicken": "popeyes", "in and out": "in n out", "in and out burger": "in n out", "chipotle grill": "chipotle",
}
# Canonical keys for chains that were seen under two spellings; the OSM brand tag decides which spelling is canonical.
ALIASES.update({
    "tgi friday": "tgi fridays", "tgif": "tgi fridays", "tgi fridays": "tgi fridays",
    "checkers and rally": "checkers", "checkers and rallys": "checkers", "checkers drive in": "checkers",
    "rallys": "checkers", "checkers": "checkers",
    "anthony coal fired pizza and wings": "anthony coal fired pizza", "beef obrady": "beef o brady",
    "kripsy kreme": "krispy kreme", "popeye": "popeyes",
    "sweet greens": "sweetgreen", "which wich?": "which wich", "wing stop": "wingstop",
    # plural, possessive, bbq/barbecue, pizza/pit/chicken spellings of one chain
    "cici": "cicis pizza", "cicis": "cicis pizza", "cici pizza": "cicis pizza", "cicis pizza": "cicis pizza",
    "dickey bbq": "dickey barbecue pit", "dickey barbecue": "dickey barbecue pit", "dickey": "dickey barbecue pit",
    "dickey barbecue pit": "dickey barbecue pit",
    "church chicken": "church texas chicken", "church texas chicken": "church texas chicken",
    "bj and brewhouse": "bj brewhouse", "bj brewhouse": "bj brewhouse",
    "dutch bros coffee": "dutch bros", "dutch bros": "dutch bros", "ihop express": "ihop",
    # nicknames (whole-name only)
    "dunks": "dunkin", "dunkies": "dunkin", "cane": "raising canes", "canes": "raising canes",
})


def canon_brand(k: str | None) -> str | None:
    """The canonical brand key for a stored key ('tgi friday' -> 'tgi fridays'); unknown keys are returned unchanged."""
    return ALIASES.get(k, k) if k else k
