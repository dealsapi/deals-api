"""The one date the legal pages and the data code share (an internal legal note (not published)), and the source link.

POLICY_EFFECTIVE is the day the current /terms and /privacy first went live on dealsapi.dev, "YYYY-MM-DD". Set it
once, in the deploy commit, and do not move it for the same version. The pages print it (dealfinder/devsite.py), and
only data received on or after it may ever be sold (owner, 2026-12-15): anything that banks or exports demand data
must take its cutoff from here (the market-data bank's POLICY_EFFECTIVE should be this value, not a second literal).
Empty until deployed: the pages then say "the day this version was first published", and nothing may be banked.
"""
POLICY_EFFECTIVE = "2026-12-16"
POLICY_VERSION = "2026-12-15"    # the version date shown on the pages; change it with any change of substance

# (2026-12-15, docs/OPEN-SOURCE.md) AGPL-3.0 section 13: a network service run from this code offers its users its
# source. SOURCE_URL is that link: shown in the /app footer, the site footer, llms.txt and the MCP server info. Empty
# (the default) shows nothing: set it, or DEALSAPI_SOURCE_URL, only once the public repository is published, so we
# never link to an empty repo. Anyone running a modified version sets it to their own source.
import os as _os

SOURCE_URL_DEFAULT = ""          # set to "https://github.com/dealsapi/deals-api" in the commit that publishes it
SOURCE_URL = (_os.environ.get("DEALSAPI_SOURCE_URL") or SOURCE_URL_DEFAULT).strip()


def source_line(prefix: str = "Source code: ") -> str:
    """'Source code: <url>' when SOURCE_URL is set, else ''."""
    return f"{prefix}{SOURCE_URL}" if SOURCE_URL else ""
