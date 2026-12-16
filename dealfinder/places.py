"""OSM diet tags folded into a venue's cuisine string (used by the Atlas map layer, atlas/venues.py).

The October-era Overpass venue cache that used to live here was removed on 2026-11-17 (see git history); Atlas
loads its own map tiles (atlas/venues.py)."""


# OSM diet:* tags (https://wiki.openstreetmap.org/wiki/Key:diet:*, read 2026-10-26): "yes" = options on the menu,
# "only" = the whole menu. Both mean the venue serves that diet; "no"/"limited" do not. They are folded into the
# venue's cuisine list (after its own cuisines, so the primary cuisine is unchanged), where the diet rules read them.
DIET_KEYS = {"halal": "halal", "kosher": "kosher", "vegan": "vegan", "plant-based": "vegan", "plant_based": "vegan",
             "vegetarian": "vegetarian", "gluten_free": "gluten_free", "dairy_free": "dairy_free",
             "lactose_free": "dairy_free", "nut_free": "nut_free"}


def diet_tags(tags: dict) -> list[str]:
    """Our diet words for a venue's OSM tags: diet:halal=yes -> halal, diet:vegan=only -> vegan (and vegetarian)."""
    out = []
    for k, v in (tags or {}).items():
        if k.startswith("diet:") and str(v).strip().lower() in ("yes", "only"):
            d = DIET_KEYS.get(k[5:].strip().lower())
            if d:
                out.append(d)
                if d == "vegan":
                    out.append("vegetarian")
    return list(dict.fromkeys(out))


def with_diet(cuisine: str | None, tags: dict) -> str | None:
    """The cuisine string with the venue's diet tags appended ("middle_eastern" + diet:halal=yes ->
    "middle_eastern;halal")."""
    have = [c.strip() for c in (cuisine or "").split(";") if c.strip()]
    extra = [d for d in diet_tags(tags) if d not in have]
    return ";".join(have + extra) or None
