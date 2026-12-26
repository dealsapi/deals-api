"""Diet and allergy words of an ask (docs/DECISIONS.md, 2026-12-24). The wording is read first (WORDING: "allergic to",
"X free", "no X"), then the food in it. Both are taken out of the words, so no reader takes the food for a wish, a free
deal or a venue's name; deals that name the food are left out; and the answer says in `say` and on every row that the deal is
not said to be free of it, or that we could not check it. A diet the engine filters by (ontology.DIETS) is labelled the
same way. Judged on the deal's own words only, never on its dish."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from . import ontology

_NUT = r"almond|pecan|cashew|pistachio|walnut|hazelnut|macadamia|praline|pine[ -]?nut|chestnut"
_FISH = (r"(?:cat|sword|rock|white)?fish|salmon|tuna|cod|tilapia|halibut|trout|mahi(?:[ -]mahi)?|anchov(?:y|ie)|sardine|snapper|haddock|"
         r"branzino|sea ?bass|sashimi|sushi|nigiri|poke|ceviche|lox")
_SHELL = (r"shell[ -]?fish|shrimp|prawn|scampi|crab|lobster|oyster|clam|mussel|scallop|cr[ae][wy]fish|langoustine|calamari|squid|"
          r"octopus|crustacean|mollus[ck]")
_CHEESE = r"\w*chees\w*|queso|quesadilla|mozzarella|parm(?:esan|igiana)?|alfredo|cheddar|feta|brie|paneer|ricotta"
_MILK = rf"{_CHEESE}|milk\w*|butter(?:milk)?|\w*cream\w*|yogh?urt|latte|gelato|sundae|custard|whey|casein"
# food -> (its words in an ask, words of a deal that names it, foods whose "free" covers it)
ALLERGENS = {
    "tree nut": (r"tree[ -]?nut", _NUT, ("nut",)),
    "peanut": (r"pea?[ -]?nut(?: butter)?", r"peanut", ()),
    "nut": (r"nut", rf"(?:pea)?nut|{_NUT}", ()),
    "dairy": (r"dairy|diary|milk", _MILK, ()),
    "lactose": (r"lactose", _MILK, ("dairy",)),
    "egg": (r"egg", r"egg|omelet(?:te)?|frittata|quiche|mayo\w*", ()),
    "soy": (r"soya?(?: ?beans?)?", r"soy\w*|tofu|edamame|miso|tempeh|teriyaki", ()),
    "seafood": (r"sea[ -]?food", rf"seafood|{_FISH}|{_SHELL}", ()),
    "shellfish": (r"shell?[ -]?fish", rf"seafood|{_SHELL}", ("seafood",)),
    "fish": (r"fish", rf"seafood|{_FISH}", ("seafood",)),
    "sesame": (r"ses[ae]m[ei]|tahini", r"sesame|tahini|hummus", ()),
    "wheat": (r"wheat|flour(?! tort)", r"wheat", ()),
    "gluten": (r"glut[eio]n|glueten|c(?:o)?eliac", None, ()),        # a diet the engine knows: asked as "gluten free"
}
# the family a named member belongs to ("allergic to almonds"): its "free" covers the member
_MEMBERS = {"shellfish": _SHELL, "fish": _FISH, "nut": _NUT,
            "dairy": r"cheese|butter|cream|yogh?urt|mozzarella|parmesan|cheddar|feta|whey|casein"}
_NAMED = {"cheese": _CHEESE, "shrimp": r"shrimp|prawn|scampi|seafood", "prawn": r"shrimp|prawn|scampi|seafood",
          "corn": r"corn|popcorn|elote|polenta|grits", "nightshade": r"nightshade|tomato|potato|pepper|eggplant|paprika|salsa|fries",
          "allium": r"allium|garlic|onion|shallot|leek|scallion|chive", "berry": r"\w*berr(?:y|ie)",
          "legume": r"legume|bean|lentil|pea|peanut|chickpea|soy|tofu|edamame|hummus|falafel", "chickpea": r"chickpea|garbanzo|hummus|falafel",
          "citrus": r"citrus|lemon\w*|lime\w*|orange|grapefruit", "chocolate": r"chocolate|mocha|brownie",
          "beef": r"beef|\w*steak\w*|\w*burger|brisket|sirloin|ribeye|prime rib|meat(?:ball|loaf)|philly|patty melt|bolognese|gyro|pho|"
                  r"carne asada|barbacoa|birria|short rib|pastrami|filet mignon", "chicken": r"chicken|wing",
          "pork": r"pork|bacon|ham|carnitas|al pastor|chorizo|prosciutto|pepperoni|sausage|ribs|hot ?dog|"
                  r"salami|pancetta|carbonara|blt|cubano?|brat(?:wurst)?|ramen"}
_PORK = r"bacon|ham|sausage|pepperoni"
_NAMED |= {"whey": _MILK, "casein": _MILK, **{p: _NAMED["pork"] for p in _PORK.split("|")}}
_NAMED["red meat"] = rf"red meat|lamb|{_NAMED['beef']}|{_NAMED['pork']}"
_NAMED["meat"] = rf"\w*meat\w*|turkey|duck|{_NAMED['chicken']}|{_NAMED['red meat']}"
ALLERGENS |= {a: (rx, _NAMED[a], ()) for a, rx in (("pork", "pork"), ("beef", "beef"), ("red meat", "red meat"))}
_BAKED = r"cake|\w*cakes|cookie|brownie|do(?:ugh)?nut|muffin|waffle|french toast|croissant|tiramisu"
# dishes usually made with a food their name does not say: a deal on one is left out too (it never makes a deal fit)
_MADE_WITH = {
    "dairy": rf"pizza|calzone|stromboli|shake|nacho|lasagna|ravioli|burrata|cannoli|pesto|caesar|carbonara|ranch|gordita|chalupa|\w*mcmuffin|"
             rf"crunchwrap|{_BAKED}",
    "beef": r"luxe box|crunchwrap|gordita|chalupa|taco supreme|cravings box", "egg": rf"{_BAKED}|\w*mcmuffin|aioli|caesar|carbonara|benedict|meringue|pad thai|fried rice|ramen|grand slam",
    "nut": r"pesto|baklava|nutella|marzipan|macaron|carrot cake|romesco|pad thai|satay|mole",
    "tree nut": r"pesto|baklava|nutella|marzipan|macaron|carrot cake|romesco",
    "peanut": r"pad thai|satay|reese'?s|mole", "soy": r"ramen|sushi|hibachi|lo mein|pad thai|fried rice|stir[ -]?fry|kung pao|general tso'?s",
    "shellfish": r"paella|gumbo|jambalaya|cioppino|ceviche|california roll|pad thai", "fish": r"caesar|pad thai|cioppino|paella",
    "wheat": rf"\w*bread\w*|pizza|calzone|pasta|spaghetti|lasagna|ravioli|bagel|pretzel|pita|sandwich|\w*burger|ramen|udon|{_BAKED}"}
_MADE_WITH |= {"red meat": _MADE_WITH["beef"], "meat": _MADE_WITH["beef"], "lactose": _MADE_WITH["dairy"], "seafood": f"{_MADE_WITH['shellfish']}|{_MADE_WITH['fish']}"}
_NOT_DAIRY = re.compile(r"\b(?:(?:peanut|almond|cashew|nut|apple|cocoa|cookie) butter|(?:coconut|almond|cashew|oat|soy|rice) (?:milk|cream)|"
                        r"cream ale|milkfish|butter(?:fish| lettuce| beans?))s?\b", re.I)
# ways of eating no filter knows: said back as not checked, unless the deal says the word
_WAYS = re.compile(r"\b(?:pescatarian|pescetarian|keto|paleo|low[ -]carb|whole ?30|low[ -]fodmap|diabetic)\b", re.I)
# other foods people rule out: read where the wording is about eating, never in a bare "no onions"
_OTHER = (r"corn|garlic|onion|mustard|strawberr(?:y|ie)|berr(?:y|ie)|kiwi|banana|avocado|tomato(?:e)?|potato(?:e)?|mushroom|bell pepper|"
          r"pepper|coconut|celery|lupin|cilantro|citrus|pineapple|mango|peach(?:e)?|apple|chocolate|cinnamon|garbanzo|chickpea|lentil|"
          r"legume|bean|yeast|oat|rye|barley|msg|sulfite|pork|beef|red meat|meat|chicken|turkey|lamb|rice|honey|alliums?|nightshade|" + _PORK)
_CORE = "(?:" + "|".join([a[0] for a in ALLERGENS.values()] + list(_MEMBERS.values())) + ")"
_FOOD = rf"(?:{_CORE}|{_OTHER})"
_WISH = r"(?!sushi|sashimi|nigiri|poke|ceviche|lox|(?<=ice )cream)"          # a dish is a wish
_ANYWHERE = re.compile(rf"{_WISH}\b{_CORE}(?:e?s)?\b", re.I)
_OTHERS = re.compile(rf"\b(?:{_OTHER})(?:e?s)?\b", re.I)
_DISH = "(?:" + "|".join(re.escape(d) for d in sorted(ontology.DISH, key=len, reverse=True)
                         if d not in ("food", "drinks", "dessert", "alcohol", "appetizer", "breakfast item", "family meal", "kids meal")) + ")"
_ALLERGY = r"\b(?:al+[eiu]r+[gj](?!i?olog|ists?\b)\w*|al+eg(?:i[ceks]|y)\w*|al+er?ger[gi]\w*|algergi\w*|al{1,2}eric|intol+[ea]r\w*|ana?phyla\w*|epi[ -]?pens?)"
_PERSON = (r"(?:son|daughter|kids?|child(?:ren)?|wife|husband|partner|friends?|mom|dad|baby|toddler|boyfriend|girlfriend|brother|sister|roommate|"
           r"group|family|guests?|date|boss)")
_ONE = rf"(?:me|us|him|her|them|someone|(?:my|our|his|her|the) (?:\w+ )?{_PERSON})"
# Sure: an ask that carries one of these rules out every allergen it names, wherever it stands and however the foods are joined
SIGNAL = re.compile(rf"{_ALLERGY}|\bceliacs?\b", re.I)
# Harm: what a food did to a person's body. It counts with a person in its clause, and a food there or before it
_SOMEONE = re.compile(rf"\b(?:i|i'\w+|im|me|my|we|us|our|he|him|his|she|her|them|they|someone|ended up|landed|{_PERSON})\b", re.I)
_WARD = r"(?:er|e\.r\.|emergency room|hospital)\b"
HARM = re.compile(rf"\bhives\b(?! of)|\brash(?:es)?\b(?! (?:guard|decision|of))|\bswell(?:s|ed|ing|(?= (?:up|when|from|if|with)))\b|\bswoll\w+|\b(?:itch|tingl|vomit|puk(?:e|ing)|barf|wheez|chok|bloat|diarrh|asthma|inhaler|anaph|faint|collaps|poison)\w*|"
                  rf"\b(?:my|his|her|our|their|{_PERSON}(?:'?s)?) (?:\w+ )?(?:throat|airways?|mouth|lips?|tongue|face|skin|hands?|stomach|tummy|gut|belly|body|bowels?|chest|eczema)\b(?![^,.;]*\b(?:water|growl|rumbl|happ|full|empty|crav|want|need|hungr))|"
                  rf"\bthr(?:ow|ows|ew|owing) (?:\w+ )?up\b|\bkeep (?:\w+ )?down\b|\bright through {_ONE}|\bdoubled over\b|\bbr(?:eak|eaks|oke|eaking) (?:{_ONE} )?out\b(?! (?:of|the|laugh))|\brun\w* to the (?:bathroom|toilet)\b|"
                  rf"\b(?<!close )(?<!next )(?:to|in|at) (?:the )?{_WARD}|\b(?:can'?t|cannot|could ?n'?t|stop\w*|trouble|hard to|struggl\w+ to) breath\w*|\b(?:die[sd]?|dying)\b(?! (?:for|to|of hunger))|\bkill(?:s|ed)?\b(?! (?:for|an?|some|time|it|my \w*(?:crav|hung))\w*\b)|"
                  rf"\b(?:ma[dk]es?|making|g[ei]ves?|gave|gets?|got|causes?|triggers?|from|after|when|if)\b[^,.;]*\b(?:sick|ill|nause\w+|queasy|migraines?|headaches?|heartburn|reflux|cramp\w*|gas|gassy|pains?|pass out)\b(?! of)|\b(?:sick|ill) (?:from|off|after|when|if)\b|"
                  rf"\b(?:upset|hurt|bother|wreck|destroy|mess|ruin|trigger|poison)(?:s|es|ed)?\b(?: up)? {_ONE}\b|n[o']?t (?:agree|sit (?:well|right)) with\b", re.I)
# Leave out: these count when they share their clause with a food ("can't eat after 9, oysters" is no such ask)
_WANTS = r"(?! (?:enough|just|too m|any(?:thing|where) (?:but|except|other)))"      # "can't have enough", "won't eat anything but"
MILD = re.compile(rf"\b(?:(?<!\byou )can'?t|(?<!\byou )cannot|can not|could ?n'?t|not able to|unable to|wo ?n'?t|will not) (?:eat|tolerate|digest|stomach|consume|have|do|handle|process|be (?=made|cooked))\b{_WANTS.replace("|too m", "")}|"
                  rf"\b(?:(?:do|does|is|are|was|should|must) ?n'?t|never|not|cannot|can'?t) (?:be )?(?:(?:eat|do|have|contain|include|use)(?:s|ing)?\b{_WANTS}|(?:made|cooked|fried|comes?) (?:with|of|from|in)\b|want(?= (?:any |the )?{_FOOD}))|"
                  rf"\bsensitiv\w+|\breact(?:s|ed|ing|ions?)?(?: (?:badly|poorly))? (?:to|from)\b|\ba (?:bad )?reaction\b|\bavoid(?:s|ing)?\b(?! (?:dry|soggy|stale|greasy|bland|bad|burnt|overcooked|overpriced)\b)|\b(?:stay|keep|steer)(?:s|ing)? (?:away from|clear of|off)\b|\b(?:gave up|giving up|quit|stopped|(?:'m|'re|been) off|neither|none of (?:that|the))(?= (?:eating |all |any )?{_FOOD})|(?<!n't )(?<!not )\b(?:leave|keep)\b(?= (?:\w+ ){{1,3}}(?:off|out)\b)", re.I)
# A food the ask cannot do without: no reader sees these words, and the answer is the usual one
WISHED = re.compile(rf"\b(?:not|complete|what(?:'s| is) \w+) without (?:my |the |some )?{_FOOD}|"
                    rf"\b(?:can'?t|cannot|never|could ?n'?t) (?:live|have|do|go|eat|imagine|survive|start|enjoy|be)\b(?:(?!\b{_FOOD})[^,.;])*?\bwithout (?:(?:the|some|my|a|good|extra) )*{_FOOD}(?:e?s)?\b(?![\s-]*free)", re.I)
# In an ask that names an allergy, a clause of nothing but foods and these words is no wish but one more allergy: "me to mushrooms"
_LINK = re.compile(rf"\b(?:{_ONE}|{_PERSON}(?:'s)?|mine|(?:i|he|she|we|they|it|that)(?:'\w+)?|one|ones|another|other|a|an|the|my|his|her|our|is|are|am|was|do|does|has|have|"
                   rf"got|to|of|for|now|just|only|still|actually|instead|but|except|and|or|also|too|all|both)\b|[^\w\s]", re.I)
# "allergic to both", "to the two of them": the foods named before it
_THOSE = re.compile(rf"({_ALLERGY}) (?:to|of) (?:(?:the|all|both|each|either|two|three|pair|lot|one|of|them|those|these|it)\b ?)+(?=[,.;]|$)", re.I)
# The one table of the other wording: (the words, where the food stands, what is read there). "any": every food, and one we do
# not know is said back as not checked. "food": foods we know. "core": allergens and their families only.
WORDING = [(re.compile(rx, re.I), where, reads) for rx, where, reads in (
    (rf"{_ALLERGY}\b(?:\s*(?:is|are))?\s*(?:too?|2|of|from|against|:)(?!\w)(?:\s*:)?", "after", "any"),
    (rf"{_ALLERGY}", "before", "any"),
    (r"\bfree (?:of|from)\b", "after", "food"),
    (r"less\b", "before", "core"),
    (r"free\b", "before", "food"),
    (r"\bsafe\b", "before", "core"),
    (r"(?:'s|\b(?:is|are)) (?:both |all )?(?:a (?:hard |big )?no(?:[ -]?go)?\b(?![ -]?brainer)|off[ -]limits|off the table)", "before", "core"),
    (r"\b(?:no|non|without|with ?out|w/o|sans|minus|zero|nothing (?:with|containing|made with|that (?:has|contains))|(?<!n't )(?<!not )(?<!dont )(?:skip(?: the)?|hold the|leave (?:out|off)(?: the)?|cut(?:s|ting)? out))\b|\bnon(?=dairy|milk|gluten)", "after", "core"),
)]
# what goes with the allergy in its clause, not with the wish
_NOISE = re.compile(rf"\b(?:(?:my|our|his|her|their|the|one|two|a|an|another|other)\s+)*(?:other\s+)?(?:{_PERSON}|people|person|one of us)(?:'s)?\b(?! (?:meal|menu|night|eat|deal|style))|"
                    r"\b(?:i'm|i've|im|ive|i|we're|we|he's|he|she's|she|they|who's|who|lots|multiple|many|several|a (?:bunch|lot|list) of|carr(?:y|ies)|syndrome|that|someone|somebody|anyone|(?<!near )me|us|him|her|them|it|my|is|are|am|was|has|have|"
                    r"had|having|got|gets?|due|must|be|been|can|can't|cannot|could|would|will|might|do|don't|does|doesn't|not|never|because|since|as|well|also|both|"
                    r"neither|nor|either|another|other|one|too|but|and|or|if|when|whenever|after|eat|eats|eating|ate|touch\w*|to|of|from|by|severe\w*|serious\w*|mild\w*|contain\w*|"
                    r"bad(?:ly)?|deathly|deadly|very|really|super|highly|extremely|life[- ]threatening|known|suitable|safe|friendly|aware|makes?|gives?|causes?|throat|lips?|"
                    r"tongue|face|a|an|the|breaks? out in|literally|products?|stomach|tummy|(?<!fast )(?<!thai )foods?(?=\s*\0))\b", re.I)
_SKIP = re.compile(r"[\s:-]*(?:(?:any|all|the|some|most|certain|eating|raw|cooked|fresh|traces? of|both|it|my|(?:any|every)thing with)\s+)*", re.I)
_SEP = re.compile(r"\s*(?:(?P<and>(?:,\s*)?(?:\band\b|\bor\b|&|\bplus\b|\bnor\b))|[,/+])\s*(?:(?:any|to|no|the)\s+)*", re.I)
# not a food we failed to read: the rest of the ask, or a joke ("allergic to crowds")
_NOT_FOOD = re.compile(
    r"(?:lunch\w*|dinner|breakfast|brunch|supper|snacks?|dessert|drinks?|to(?:day|night|morrow)|now|deals?|specials?|happy|hours?|near\w*|in|at|for|"
    r"under|below|on|by|with|please|and|or|but|so|then|want\w*|need\w*|look\w*|find|get|give|show|foods?|something|anything|everything|stuff|"
    r"things?|options?|menus?|restaurants?|places?|spots?|bars?|cafes?|eat\w*|can|could|who|what|which|where|when|is|are|am|i|i'm|we|my|our|a|"
    r"an|the|this|that|it|here|there|cheap\w*|best|good|after|before|out|late|early|much|more|too|until|inside|outside|alone|big|hot|"
    r"severe\w*|mild\w*|bad\w*|serious\w*|food|seasonal|kids?|son|daughter|child|has|have|had|having|free|friendly|safe|very|really|"
    r"crowd\w*|nois\w*|loud\w*|price\w*|pay\w*|wait\w*|lines?|cats?|dogs?|pets?|pollen|dust\w*|smok\w*|perfume|latex|people|cook\w*|work\w*|"
    r"mondays?|expensive\w*|high|tourist\w*|boring|fun|full|long|both|lots?|multiple|many|several|bunch|carry|syndrome|bees?|grass|mold|morning\w*|adult\w*|spending|overpriced|chains?|"
    r"parking|traffic|walking|driving|small|fancy|life|money|budget\w*|deathly|and/or|if|im|ive|me|us|him|her|them|have|not|no|to|of|from|also|he|she|h[ei]'?s|she'?s|his|into|because|tick|bites?|nothing|drama|stress|nonsense|\w+(?:dom|ness|tion|ism|(?<!condi)ment)s?|(?!color|season|dress|short|stuff|pudd)\w+ing|exercise)(?:'s)?$", re.I)
_BOUGHT = r"(?<!\bone )(?<!\bget )(?<!\bget a )(?<!\bsecond )(?<!\b2nd )(?<!\d )"      # "buy one, get one fish free", "2 eggs free"
# "fish free fries", "mac and cheese free with a burger": a free thing beside a food, unless written "egg-free"
_GIVEN = re.compile(r"\s*(?:delivery|refills?|shipping|parking|wi-?fi|fries|with|when|soda|sides?|samples?|birthday|on|if|coffee|drinks?)\b", re.I)
_ADJECTIVE = re.compile(r"(?:dairy|diary|glu\w+|nut|peanut|tree[ -]?nut|lactose|soy\w*|sesame|wheat|shell[ -]?fish)s?$", re.I)
_THING = r"[\s-]*(?:rolls?|tacos?|sandwich(?:es)?|butter|sauce|shakes?|tea|benedict|beer|chicken|salads?|soup|soda|cakes?|curds?|and chips|house|market)\b"
_DIET = "(" + "|".join(w.replace(" ", "[ -]") for d in ontology.DIETS.values() for w in d["words"]) + ")"
# "I am vegan" and "vegan-friendly" are the diet; the filler is no venue ("Spice I Am", "The Friendly")
_FILLER = re.compile(rf"\b(?:i(?:'m| am)|we(?:'re| are))\s+(?:an?\s+)?{_DIET}\b|\b{_DIET}[\s-]+friendly\b", re.I)

# one ask's words, set by public's entries: {"free": [foods], "unread": [words we could not check], "diet": [diets said]}
ASK: ContextVar = ContextVar("free_from_ask", default=None)


def _food_id(said: str) -> str:
    """The food as the answer names it: "nuts" -> "nut", "milk" -> "dairy", "strawberries" -> "strawberry"."""
    w = " ".join(said.lower().split())
    for a, (rx, _, _) in ALLERGENS.items():
        if re.fullmatch(rf"(?:{rx})s?", w):
            return a
    return re.sub(r"ies$", "y", w) if w.endswith("ies") else re.sub(r"(?<=[tch]o)es$|(?<=ch)es$|(?<![su])s$", "", w)


@lru_cache(maxsize=512)
def _rule(food: str) -> tuple:
    """(its words, words of a deal that names it, foods whose "free" covers it) of any food."""
    if food in ALLERGENS:
        own, names, by = ALLERGENS[food]
        return own, "|".join(filter(None, (names, _MADE_WITH.get(food)))), by
    family = next((f for f, rx in _MEMBERS.items() if re.fullmatch(rx, food)), None)
    own = re.escape(food[:-1]) + "(?:y|ie)" if food.endswith("y") else re.escape(food)
    # a member rules out its whole family: a clam allergy, oysters too
    names = "|".join(filter(None, [_NAMED.get(food, own), _MADE_WITH.get(food), *((ALLERGENS[family][1], _MADE_WITH.get(family)) if family else ())]))
    return own, names, (family, *ALLERGENS[family][2]) if family else ()


def _read_after(text: str, i: int, reads: str) -> tuple[list, list, int]:
    """(foods, words not known as food, where they end) from i on."""
    foods, odd, end = [], [], i
    i = _SKIP.match(text, i).end()
    pat = rf"(?:{_CORE}|{_PORK})" if reads == "core" else _FOOD if reads == "food" else rf"(?:{_FOOD}|{_DISH})"
    while True:
        m = re.compile(rf"{pat}(?:e?s)?\b", re.I).match(text, i)
        if m:
            foods.append(m[0])
        elif reads == "any":
            m = re.compile(r"[a-z][\w'-]*", re.I).match(text, i)
            if not m or _NOT_FOOD.match(m[0]) or _LINK.fullmatch(m[0]):
                break
            two = re.compile(r"[a-z][\w'-]*\s+([a-z][\w'-]*)", re.I).match(text, i)
            if two and not _NOT_FOOD.match(two[1]) and not re.fullmatch(rf"(?:{_FOOD}|{_DISH})(?:e?s)?", two[1], re.I):
                m = two
            odd.append(m[0])
        else:
            break
        end = m.end()
        sep = _SEP.match(text, end)
        if not sep:
            break
        i = sep.end()
        if not sep["and"]:                       # "allergic to nuts, pizza": what follows a comma is a wish, unless an allergen
            pat = _WISH + (_CORE if reads == "core" else _FOOD)
            if not re.compile(rf"{pat}(?:e?s)?\b", re.I).match(text, i):
                break
    return foods, odd, end


def _read_before(text: str, j: int, reads: str) -> tuple[list, list, int]:
    """(foods, words not known as food, where they start) up to j."""
    left = _CORE if reads == "core" else _FOOD
    last = rf"(?:{_FOOD}|{_DISH})" if reads == "any" else left
    m = re.search(rf"{_BOUGHT}\b(?:{left}s?(?:\s*(?:,|/|&|\band\b|\bor\b)\s*)+)*{last}(?:e?s)?[\s-]*$", text[:j], re.I)
    if m:
        return [f for f in re.split(r"\s*(?:,|/|&|\band\b|\bor\b)\s*", m[0].strip(" -")) if f], [], m.start()
    m = re.search(r"\b([a-z][\w']*)[\s-]*$", text[:j], re.I) if reads == "any" else None
    return ([], [m[1]], m.start()) if m and not _NOT_FOOD.match(m[1]) and not _LINK.fullmatch(m[1]) else ([], [], j)


_CLAUSE = re.compile(r"([,.;:!?]+(?=\s|$))")


@lru_cache(maxsize=1)
def _names_with_food() -> re.Pattern:
    from . import chain_offers
    names = {n for k in chain_offers.seed_chains() for n in chain_offers.chain_names(k) if " " in n and _ANYWHERE.search(n)}
    return re.compile(r"\b(?:" + "|".join(re.escape(n).replace("'", "'?") for n in sorted(names, key=len, reverse=True)) + r")\b", re.I)


def words(q: str | None) -> tuple[list[str], list[str], str | None]:
    """(foods an ask rules out, words of an allergy we could not read, the ask without either)."""
    given = " ".join(str(q or "").replace("\u2019", "'").split())
    text = _FILLER.sub(lambda m: m[1] or m[2], re.sub(r"(?i)\bco?eliacs?(?: disease)?\b", "celiac", given))
    text = re.sub(r"(?i)\balpha[ -]?gal\b(?: syndrome| allergy)?", "allergic to red meat", text)
    held: list = []                                  # words no reader sees: a food wished for, "Dairy Queen"
    hold = lambda m: held.append(m[0]) or f"\1{len(held) - 1}\1"  # noqa: E731
    text = _THOSE.sub(r"\1", text if SIGNAL.search(text) else WISHED.sub(hold, text))       # beside an allergy no food is a wish
    food = re.compile(rf"\b{_FOOD}(?:e?s)?\b", re.I)
    clauses = _CLAUSE.split(text)
    sure = [i for i, c in enumerate(clauses) if any(not _joke(c, m) for m in SIGNAL.finditer(c))]
    back = max((i for i in sure if not food.search(clauses[i])), default=0)
    for i, c in enumerate(clauses if sure else ()):
        if i > 1 and clauses[i - 1] == ":" and i - 2 in sure:
            continue                                 # "allergies: dairy only" is read below
        rest = food.sub("", c)
        if rest != c and not _LINK.sub("", rest).strip() and (i < back or _LINK.search(rest)):
            clauses[i] = f" allergic to {' and '.join(food.findall(c))}"
    text = "".join(clauses)
    hurt = [i for i, c in enumerate(clauses) if (m := HARM.search(c)) and _SOMEONE.search(c) and not re.search(r"(?:n't|\bnot|\bnever) (?:\w+ )?$", c[:m.start()])]
    signal = any(not _joke(text, m) for m in SIGNAL.finditer(text)) or any(food.search("".join(clauses[:i + 1])) for i in hurt) or \
        any(MILD.search(c) and food.search(c) for c in clauses)
    if signal:                                       # "cow's milk protein"
        text = re.sub(rf"(?i)\b(?:cow|goat|sheep|hen)'?s?'?\s+(?=milk|chees|egg)|(?<=\w)\s+(?:protein|white|yolk|oil|dust)s?\b", "", re.sub(r"(?i)\bmammal(?:ian)?\b", "red", text))
        text = _names_with_food().sub(hold, text)
    free: list = []
    ate = [] if signal else [i for i in hurt if re.search(r"\b(?:eat|eats|eating|ate)\b", clauses[i])]      # "my throat closes when I eat okra"
    unread: list = ["allergies"] if ate else []
    text = "".join(c for i, c in enumerate(clauses) if i not in ate) if ate else text
    for cue, where, reads in WORDING:
        pos = 0
        while m := cue.search(text, pos):
            start, end = m.span()
            if where == "after":
                foods, odd, end = _read_after(text, end, reads)
                if odd and not foods and _joke(text, SIGNAL.search(text, start) or m):
                    odd = []                         # "allergic to my ex"
                if reads == "core" and (foods and re.match(_THING, text[end:], re.I)):
                    foods = []                       # "no egg rolls", "without fish tacos": a dish, not the allergen
            else:
                foods, odd, start = _read_before(text, start, reads)
                if m[0].lower() == "free" and foods and not _ADJECTIVE.match(foods[-1]) and text[m.start() - 1] != "-" and \
                        _GIVEN.match(text, end):
                    foods = []
                if odd and _joke(text, m):
                    odd, start = [], m.start()       # "spring allergies"
                if reads == "any" and not re.search(_FOOD, " ".join(foods), re.I) and re.match(r"[\s-]*(?:friendly|safe|aware|menu)", text[m.end():], re.I):
                    foods, start = [], m.start()     # "burger, allergy friendly"
                if reads == "any" and not foods and not odd and not _joke(text, m):
                    odd, start = ["allergies"], m.start()
            if not foods and not odd:
                pos = m.end()
                continue
            free += map(_food_id, foods)
            unread += [w.lower() for w in odd]
            before = f"{text[:start]}\0" if signal else re.sub(r"\b(?:must|has to|have to|needs? to) be\s*$", "", text[:start], flags=re.I)
            after = re.sub(r"^[\s-]*(?:friendly|safe|aware|free(?= )|free$)\b", "", text[end:], flags=re.I)
            text, pos = f"{before} {after}", len(before)
    if signal:
        parts = _CLAUSE.split(text)
        for i, c in enumerate(parts):
            own = SIGNAL.search(c) or HARM.search(c) or MILD.search(c) or re.search(r"\0\s*(?:is|are|to|and|or|also|plus|along|together|combined|in addition|as well)\b", c, re.I) or re.match(r"\s*(?:and|or|also|plus|nor|another|(?:the|my) other)\b", c, re.I)
            for rx in (_ANYWHERE, _OTHERS) if own else (_ANYWHERE,):
                free += map(_food_id, rx.findall(c))
                c = rx.sub("\0", c)
            c = SIGNAL.sub("\0", HARM.sub("\0", MILD.sub("\0", c)))
            parts[i] = _NOISE.sub(" ", c).replace("\0", " ") if "\0" in c else c
        text = re.sub(r"(?:\s*[,.;:+/&]+)+(?=\s|$)", ",", " ".join("".join(parts).split()))
    text = re.sub("\1(\\d+)\1", lambda m: held[int(m[1])], text)
    free, unread = list(dict.fromkeys(free)), list(dict.fromkeys(unread))
    if len(unread) > 1 and "allergies" in unread or free and unread == ["allergies"]:
        unread.remove("allergies")
    if "gluten" in free:
        text = f"gluten free {text}"
        free.remove("gluten")
    text = " ".join(text.split())
    if text == given:
        return [], unread, q
    text = re.sub(r"\s+(?=[,.;])|\(\s*\)", "", text)
    return free, unread, re.sub(r"^(?:(?:(?:and|or|but|so|to)\b|[,.;:])\s*)+|\s*(?:[,;:]|\b(?:and|or|but|with|for|to))$", "", text.strip(" ,.;")).strip() or None


def _joke(text: str, m: re.Match) -> bool:
    """"allergic to crowds", "allergy season": not about food."""
    if re.match(r"\s*(?:(?:is|are)\s+)?(?:season|medicine|meds|clinic|shots?|doctor|killing|acting|terrible|awful)\b", text[m.end():], re.I) or \
            re.search(r"\b(?:bees?|pollen|cat|dog|pet|dust|mite|grass|tree|ragweed|mold|latex|perfume|seasonal|spring|summer|fall|winter)\s+(?:has\s+)?$", text[:m.start()], re.I):
        return True
    if re.search(r"\bno (?:food |known )?$", text[:m.start()], re.I) and not re.match(rf"[^,.;]*\b{_FOOD}", text[m.end():], re.I) or re.match(r"\s+to anything\b", text[m.end():], re.I) or re.match(r"[^,.;]*\b(?:lol|haha\w*|lmao|jk|kidding)\b", text[m.end():], re.I) and not _ANYWHERE.search(text):
        return True
    to = re.match(r"\s*(?:to|of)\s+([\w'/]+)", text[m.end():], re.I)
    return bool(to and _NOT_FOOD.match(to[1]) and not re.match(r"foods?|certain|some|a$|lots?|many|multiple|several|(?:both|them|it|these|those)$", to[1], re.I))


@contextmanager
def asking():
    """One outer ask: the dict its words go to; None inside another (deals_near_v2 calls deals_near)."""
    if ASK.get() is not None:
        yield None
        return
    tok = ASK.set({"free": [], "unread": [], "diet": []})
    try:
        yield ASK.get()
    finally:
        ASK.reset(tok)


def take(q: str | None, lat=None, lon=None) -> str | None:
    """The ask without its allergy words, which are kept for this ask's answer. A venue's whole name is left alone."""
    ask = ASK.get()
    free, unread, rest = words(q)
    if ask is None:
        return q
    ask["diet"] = [*ask["diet"], *(d for d, e in ontology.DIETS.items() if re.search(
        rf"(?<!\bno )(?<!\bnot )(?<!\bwithout )\b(?:{'|'.join(w.replace(' ', '[ -]') for w in e['words'])})\b", rest or "", re.I))]
    ways = [w.lower() for w in _WAYS.findall(q or "")]
    if rest == q and not ways or _is_name(q, lat, lon):
        return q
    unread += ways
    ask["free"] += [a for a in free if a not in ask["free"]]
    ask["unread"] += [a for a in unread if a not in ask["unread"]]
    return rest


def leave_out(said: list) -> list[str]:
    """Foods sent as ids (filter.avoid) instead of in words: kept for this ask's answer, read by the same rules, so the
    family, the labels and the note are the same. A food we do not know is said back as not checked. -> diets,
    to be asked in words ("gluten free")."""
    ask, diets = ASK.get(), []
    for x in said:
        x = re.sub(r"(?i)[\s-]*(?:\bfree|\ballerg(?:y|ies|ic))$|^(?:no|allergic to)\s+", "", str(x).replace("_", " ").strip())
        free, unread, rest = words(f"allergic to {x}")
        if "gluten free" in (rest or ""):
            diets.append("gluten free")
        elif not free and not unread:
            unread = [x.lower() or "allergies"]
        if ask is not None:
            ask["free"] += [a for a in free if a not in ask["free"]]
            ask["unread"] += [a[:40] for a in unread if a[:40] not in ask["unread"]]
    return diets


def split_diets(words: str) -> tuple[str, str]:
    """The names of diets in the words, and the other words: "gluten free happy hour" -> ("gluten free", "happy hour")."""
    names = re.compile(r"(?i)\b(?:" + "|".join(w.replace(" ", "[ -]") for e in ontology.DIETS.values() for w in e["words"]) + r")\b")
    return " ".join(names.findall(words or "")).lower(), " ".join(names.sub(" ", words or "").split())


def _is_name(q: str, lat, lon) -> bool:
    from . import store
    from .. import brands
    name, near, at = brands.norm_name(re.sub(r"(?i)^\s*(?:deals?|specials?|happy hour|menu)\s+(?:at|for|from)\s+", "", q)), "", []
    if lat is not None:
        near, at = " AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?", [lat - .4, lat + .4, lon - .5, lon + .5]
    return bool(store.connect().execute(f"SELECT 1 FROM venues WHERE norm_name=?{near} LIMIT 1", (name, *at)).fetchone())


# words before or after that take a claim back, or make it an extra: "not gluten free", "vegan options available"
_TAKEN_BACK = re.compile(r"\b(?:never|can't|(?:is|are|was|wo)n't|almost|nearly|ask (?:about|for)|upgrade|swap|made|make it|with|"
                         r"includ\w+|plus|comes)\b[^.;,|]{0,40}$"
                         r"|\bnon\s*$|\b(?:no|not|cannot|exclud\w+|except|add(?:ing)?|sub(?:stitut\w+)?|(?:sur|up)?charge)\b[^.;|]{0,80}$", re.I)
_EXTRA = re.compile(r"^[^.;,(|]{0,20}(?:\b(?:options?|available|on request|upon request|extra|friendly|add|if (?:asked|requested))\b|\+)"
                    r"|^[^.;|]{0,60}\b(?:not (?:included|valid)|excluded|cannot|costs?|(?:sur|up)-?charge|charge|more|extra)\b", re.I)
_NO_DIET = r"(?!\s*(?:dill|salt|pickles?|style)\b|s\b)"                          # "kosher dill pickle", "grilled veggies"


def _says(what: str, own: str, page: str = "") -> bool:
    """A deal's own title and summary state it of the deal; of its page's quotes, which hold menu legends and other
    dishes, only a "100% halal" counts."""
    if what in ontology.DIETS:                     # the diet's own words, not the dishes the engine takes for it ("falafel")
        ds = [ontology.DIETS[x] for x in (what, *(("vegan",) if what == "vegetarian" else ()))]
        said = "|".join(d.get("pattern") or "|".join(w.replace(" ", "[ -]?") for w in d["words"]) for d in ds)
        claim = rf"\b(?:{said}){_NO_DIET}"
    else:
        ws = "|".join(_rule(a)[0] for a in (what, *_rule(what)[2]))
        gap = "-" if what not in ALLERGENS or what in ("egg", "fish", "shellfish", "seafood") else r"[\s-]*"            # "with an extra egg free"
        claim = rf"{_BOUGHT}\b(?:{ws})s?{gap}free\b"
    if re.search(rf"(?<!\bnot )\b100 ?% {claim}", page, re.I):
        return True
    for m in re.finditer(claim, own, re.I):
        before, after = own[:m.start()].replace("-", " ").replace("\u2019", "'"), own[m.end():]
        small = re.match(r"[^.;|(]{0,20}?(?:\$([0-4](?:\.\d\d)?)(?![\d.]*\d)|\d\d ?(?:c|\u00a2|cents)\b)", after)
        if small and any(float(x) > float(small[1] or 0) for x in re.findall(r"\$(\d+(?:\.\d+)?)", before)):
            continue                                 # "$10 pizza. Gluten free crust $3": an extra's price
        if not _TAKEN_BACK.search(before) and not _EXTRA.search(after):
            return True
    return False


def _own_words(d: dict) -> str:
    return f"{d.get('title') or ''} . {d.get('summary') or ''}"


def _names(d: dict) -> set:
    return {str(x).lower() for x in ((d.get("venue") or {}).get("name"), d.get("brand"), d.get("brand_key")) if x}


def _own_food(d: dict) -> str:
    """A deal's own words and items without web addresses or the place's name: neither is an ingredient ("Whataburger")."""
    text = re.sub(r"\S*\w\.(?:com|net|org|co|us|menu)\b\S*", " ", f"{_own_words(d)} . {d.get('items') or ''}", flags=re.I)
    for name in _names(d):
        parts = re.findall(r"\w+", name)
        if not all(re.fullmatch(rf"the|(?:{_FOOD}|{_DISH})(?:e?s)?", w) and not ontology.DISH.get(w, {}).get("needs_brand")
                   for w in parts):                  # not a place called "Crab"
            text = re.sub(r"\b" + r"[\W_]*".join(map(re.escape, parts)) + r"\b", " ", text, flags=re.I)
    return text


def names_it(d: dict) -> bool:
    """A served row to leave out: its deal, or an offer it is joined with (search.same_sentence), each judged alone."""
    return _names_it(d) or any(_names_it({**s["deal"], "venue": d.get("venue")}) for s in d.get("_sibs") or ())


def _names_it(d: dict) -> bool:
    """A deal whose own words, or the dishes they link to (a Whopper is a burger), name a food this ask rules out, and
    which never says it is free of it."""
    ask = ASK.get() or {}
    foods = [*ask.get("free", ()), *(_food_id(w) for w in ask.get("unread", ()) if w != "allergies" and not _WAYS.match(w))]
    if not foods:
        return False
    from . import rank
    dishes = rank.dish_links(d) - ontology.DIET_DISHES - _names(d)
    dishes |= {x for b in dishes for x in ontology.DISH[b].get("contains", ())}             # a Biggie Bag holds a cheeseburger
    chain_burger = any("burger" in ontology.ancestors(x) and (ontology.DISH[x].get("brand") or ontology.DISH[x].get("needs_brand")) for x in dishes)
    text = " . ".join([_own_food(d), *dishes, *(p for x in dishes for p in ontology.ancestors(x)), "cheeseburger" * chain_burger])
    for a in foods:
        t = _NOT_DAIRY.sub(" ", text) if {a, *_rule(a)[2]} & {"dairy", "lactose"} else text
        if re.search(rf"\b(?:{_rule(a)[1]})(?:e?s)?\b", t, re.I) and not _says(a, _own_words(d)):
            return True
    return False


def _unclaimed(text: str, claims: list, own: str) -> str:
    """The one gate: an engine-made text without the asked "gluten free" as a claim ("gluten free on another day, $19
    burger"). A "no gluten free deal", and words a deal or a venue's name itself holds, stay."""
    def drop(m):
        if re.search(r"\b(?:no|not|without|never)\b[^.;:,]{0,30}$", text[:m.start()], re.I) or \
                (m[2] and f"{m[1]} {m[2]}".lower() in own):
            return m[0]
        rest = m[0][len(m[1]):].lstrip(" ,;:")
        return rest[:1].upper() + rest[1:] if m[1][0].isupper() else rest
    return re.sub(rf"(?i)\b({'|'.join(map(re.escape, claims))})\b[ ,;:]*(\w+)?", drop, text).rstrip(" ,;:") if claims else text


def told(out: dict, ask: dict | None) -> dict:
    """The answer with what its deals do not say: on each row (`not_said`, and in its label), and as the first sentence
    of `say` (`diet_note`)."""
    if ask is None or not isinstance(out, dict):
        return out
    q = (out.get("trace") or {}).get("query") or (out.get("understood") or {}).get("query") or out.get("query") or {}
    # a diet the words said and no filter took ("Applebee's vegan"), unless it is part of the venue's own name
    named = str((out.get("match") or {}).get("venue") or "").lower()
    read = [d for d in ask["diet"] if not any(w in named for w in ontology.DIETS[d]["words"])]
    asked = list(dict.fromkeys([*((q.get("diet") if isinstance(q, dict) else None) or ()), *read, *ask["free"]]))
    ask["unread"] = [w for w in ask["unread"] if not (_WAYS.match(w) and w in named)]
    unread = " or ".join(ask["unread"])
    if not asked and not unread:
        return out
    from . import search as S, store
    said = lambda a: a if a in ontology.DIETS else f"{a} free"  # noqa: E731
    if out.get("menu_prices"):
        out["menu_prices"] = [d for d in out["menu_prices"] if not names_it(d)]
    lists = [out.get(k) or [] for k in ("deals", "chains", "also", "alternatives", "menu_prices")]
    rows = [d for ls in lists for d in ls if isinstance(d, dict)]
    ids = [d["id"] for d in rows if d.get("id")]
    quotes: dict = {}
    for i, quote in store.connect().execute(
            f"SELECT deal_id, quote FROM evidence WHERE deal_id IN ({','.join('?' * len(ids))})", ids) if ids else ():
        quotes[i] = f"{quotes.get(i, '')} . {quote or ''}"
    fit, claims = [], [said(a) for a in asked]
    own = " . ".join(f"{_own_words(d)} . {(d.get('venue') or {}).get('name') or ''}" for d in rows).lower()
    for g in out.get("groups") or []:                # "Vegan deals"
        g["label"] = _unclaimed(str(g.get("label") or ""), claims, own)
    for d in rows:
        for k in ("label", "say_tag", "note"):
            if isinstance(d.get(k), str):
                d[k] = _unclaimed(d[k], claims, own)
        missing = [said(a) for a in asked if not _says(a, _own_words(d), quotes.get(d.get("id"), ""))]
        unread = " or ".join(w for w in ask["unread"] if not (_WAYS.match(w) and w in _own_words(d).lower()))
        if missing or unread:
            note = d["not_said"] = "; ".join(x for x in (missing and f"the deal is not said to be {' or '.join(missing)}",
                                                         unread and f"we could not check it for {unread}") if x)
            d["label"] = f"{d['label']}; {note}" if d.get("label") else note
        if not missing:
            fit.append(d)
    for k in ("deals", "chains"):
        if out.get(k):
            out[k] = sorted(out[k], key=lambda d: not any(d is f for f in fit))
    unread = " or ".join(ask["unread"])
    n, what = sum(len(out.get(k) or []) for k in ("deals", "chains")), " and ".join(map(said, asked))
    fit = [d for d in fit if any(d is x for k in ("deals", "chains") for x in out.get(k) or [])]
    name = lambda d: (d.get("venue") or {}).get("name") or d.get("brand") or "a branch"  # noqa: E731
    given = str(out.get("say") or "")
    say = _unclaimed(given, claims, own)
    if not n and say == given and not ask["free"] and not unread and any(a in say.split(". ")[0] for a in claims):
        return out                                   # "No vegan deals known near ...": said already
    named = [f"{a}s" if a.endswith(("nut", "egg")) else a for a in ask["free"]]
    left = f"; deals that name {' or '.join(named)}, or a dish usually made with {'it' if len(named) == 1 else 'them'}, are left out" if named else ""
    note = "" if not asked else (
        f"No deal we know here is said to be {what}." if not n else f"None of these deals is said to be {what}{left}." if not fit else
        f"All of these deals mention {what}." if len(fit) == n and n > 1 else f"This deal mentions {what}." if n == 1 else
        f"{len(fit)} of these {n} deals mention{'s' if len(fit) == 1 else ''} {what}: "
        + ", ".join(dict.fromkeys(name(d) for d in fit[:3])) + ".")
    if unread:
        note = ("We could not tell which food to leave out, so none of these deals is checked for it." if unread == "allergies" else
                f"We could not check these deals for {unread}. {note}").strip()
    out["diet_note"] = note
    room = S.SAY_MAX - len(note) - 2
    out["say"] = f"{note} {say if len(say) <= room else S._cut(say, room).rstrip(' ,;:(.') + '.'}".strip()
    return out
