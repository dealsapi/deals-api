"""The one date the legal pages and the data code share (an internal legal note (not published)), and the source link.

POLICY_EFFECTIVE is the day the current /terms and /privacy first went live on dealsapi.dev, "YYYY-MM-DD". Set it
once, in the deploy commit, and do not move it for the same version. The pages print it (dealfinder/devsite.py), and
only data received on or after it may ever be sold (owner, 2026-12-15): anything that banks or exports demand data
must take its cutoff from here (the market-data bank's POLICY_EFFECTIVE should be this value, not a second literal).
Empty until deployed: the pages then say "the day this version was first published", and nothing may be banked.
"""
from datetime import date as _date, timedelta as _timedelta

# (2026-12-22, an internal legal note (not published)) moved from 2026-12-16 with this version: demand records
# made before it are never sold or licensed (market.export leaves them out). It must not be
# earlier than the day this version is live on dealsapi.dev: if the deploy slips, move it later in its commit.
# ONE edit: the version shown on the pages, the bot page's change note and the label of the Terms to come all follow this date
POLICY_EFFECTIVE = "2026-12-23"
POLICY_VERSION = POLICY_EFFECTIVE    # the version date shown on the pages; it moves with any change of substance
# the date of the bot page's change note on training: the day it goes live, with this version. When a later version moves
# the dates above, write the old date here as a literal: the change was made once
CORRECTION_DATE = POLICY_EFFECTIVE
# (owner, 2026-12-22) "" = no model of ours is trained on page text: the bot page says so, page_store.training_text gives nothing
# and the training scripts stop (lab/finetune/common.py may_train). A day here ("YYYY-MM-DD") would allow copies first read
# from that day on. Before that: say it on the bot page first, as the page promises, and edit the Cloudflare entry
# (docs/VERIFIED-BOT.md "Before we train on page text")
TRAINING_TEXT_FROM = ""

# (2026-12-21, docs/DECISIONS.md "Terms: certainty clause for plain wording") A change to the Terms under notice. Terms
# section 14 promises a notice on /terms and in /llms.txt at least TERMS_NOTICE_DAYS days before a change that adds to a
# user's duties applies. Until TERMS_NEXT_EFFECTIVE, /terms shows the current wording, the notice and the wording to come;
# the first site build on or after that day prints the new wording alone, as version TERMS_NEXT_VERSION. The notice must be
# live on dealsapi.dev at least TERMS_NOTICE_DAYS days before TERMS_NEXT_EFFECTIVE: if the deploy slips, move that date
# later in the deploy commit, never earlier. Keep both dates after the change applies: they are then the Terms' version
# line. The Terms only: /privacy and the data cutoff keep POLICY_VERSION and POLICY_EFFECTIVE, which this does not move.
TERMS_NOTICE_DAYS = 30
TERMS_NOTICE_SINCE = "2026-12-22"    # the day the notice was seen live on dealsapi.dev; its wording has not changed since

TERMS_NEXT_VERSION = (_date.fromisoformat(POLICY_VERSION) + _timedelta(days=1)).isoformat()   # under notice since
# 2026-12-21; the label is the day after POLICY_VERSION, so it always follows it
TERMS_NEXT_EFFECTIVE = "2027-01-25"

# (2026-12-21, dealfinder/growth.py) the usage log's two switches, "YYYY-MM-DD" (from 00:00 UTC that day); empty = off.
# The privacy page prints both. Set a date only in a commit whose privacy page is live on dealsapi.dev by that date.
# USAGE_LOG_EFFECTIVE: requests by surface, app name, user-agent family and channel tag; nothing derived from an IP.
# CLIENT_CODE_EFFECTIVE: also the daily client code (a keyed hash of IP + user agent). The privacy page promises a
# notice 30 days before "a change that matters" applies: whether this is one is the owner's call.
USAGE_LOG_EFFECTIVE = "2026-12-23"
CLIENT_CODE_EFFECTIVE = "2027-01-22"

# (2026-12-21, dealfinder/feedback.py) the send_feedback tool, "YYYY-MM-DD" (from 00:00 UTC that day, at the server's next
# start); empty = off and not listed. The privacy page prints it. Set a date only in a commit whose privacy page is live
# on dealsapi.dev by that date.
FEEDBACK_EFFECTIVE = "2026-12-23"      # owner, 2026-12-21: optional and nothing about a person is kept, so no 30-day wait

# (2026-12-23, growth.note_words) daily totals of what people look for. ASK_TOTALS_NOTICE is the day /privacy goes live
# saying so, "YYYY-MM-DD", set in that deploy commit; empty = off, and the page says nothing of it. The count starts
# PRIVACY_NOTICE_DAYS later, worked out here, so a late deploy cannot shorten the notice. If that deploy
# slips, move it later in the deploy commit, never earlier.
PRIVACY_NOTICE_DAYS = 30
ASK_TOTALS_NOTICE = "2026-12-24"


def ask_totals_start() -> str:
    return (_date.fromisoformat(ASK_TOTALS_NOTICE) + _timedelta(days=PRIVACY_NOTICE_DAYS)).isoformat() if ASK_TOTALS_NOTICE else ""


# where people write to us: the site, llms.txt and the tools all read it here
CONTACT_EMAIL = "hello@dealsapi.dev"

# (2026-12-15, docs/OPEN-SOURCE.md) AGPL-3.0 section 13: a network service run from this code offers its users its
# source. SOURCE_URL is that link: shown in the /app footer, the site footer, llms.txt and the MCP server info. Empty
# (the default) shows nothing: set it, or DEALSAPI_SOURCE_URL, only once the public repository is published, so we
# never link to an empty repo. Anyone running a modified version sets it to their own source.
import os as _os

SOURCE_URL_DEFAULT = "https://github.com/dealsapi/deals-api"   # public since 2026-12-16
SOURCE_URL = (_os.environ.get("DEALSAPI_SOURCE_URL") or SOURCE_URL_DEFAULT).strip()

# (2026-12-27) OpenAI's domain check for the ChatGPT directory: the token its portal shows, served as plain text at
# api.dealsapi.dev/.well-known/openai-apps-challenge. Not a secret. Empty until the portal gives one: the path is 404.
OPENAI_APPS_CHALLENGE = ""


def source_line(prefix: str = "Source code: ") -> str:
    """'Source code: <url>' when SOURCE_URL is set, else ''."""
    return f"{prefix}{SOURCE_URL}" if SOURCE_URL else ""
