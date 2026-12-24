"""Passages of the legal pages that stand on their own (2026-12-22; an internal legal note (not published)): how we make
money, the section for restaurants (/terms#restaurants, which our emails to venues link to), and what /privacy says about
this website once the home page has a map and a search. dealfinder/devsite.py prints them."""
from __future__ import annotations

from . import growth, policy
from .crawl_rules import OUR_TOKENS

FACTS = "menu prices, opening hours, closures and chains' branch lists"
OTHER_SOURCES = "Some opening hours and closures come from open map data and public records instead."


def added(where: str) -> str:
    """The notice of the totals of asks and of the facts beside deals, one passage for each public page it touches. "" until
    policy.ASK_TOTALS_NOTICE is set; every date in it follows from that day."""
    day, start = policy.ASK_TOTALS_NOTICE, policy.ask_totals_start()
    return day and {
        "short": f"""<li>From {start}, we also keep <a href="#ask-totals">totals of what people look for</a>, with no place and no time of
day.</li>
""",
        "keep": f"""<li id=ask-totals><strong>Totals of what people look for</strong> (from {start}). We add up, for each day, how many searches
on our website or direct HTTP API used each word on our fixed list of foods and deal kinds, how many of those found nothing, and how
many were for a group, for a family, or for 1, 2, 3-4 or 5+ people. Each is counted separately. A day with fewer than {growth.TOTALS_MIN}
counted searches is not kept on its own: it is added to the days after it until together they have {growth.TOTALS_MIN}. The totals hold the first and last day
they cover, and no place, time of day, typed words, IP address or client code. Diet words are left out. Searches through our MCP
server or <code>POST /v2/tools/{{name}}</code>, from an assistant on <a href="#assistants">our list</a> or by a link that carries one of
our assistant tags are not counted. We do not sell these totals today. If that changes, this page will say so at least
{policy.PRIVACY_NOTICE_DAYS} days before, and only totals counted after that are covered.</li>
""",
        "long": """<p>Totals of what people look for are kept without a time limit.</p>
""",
        "description": "Totals of what people look for hold no place and no time of day. ",
        "changes": f"""<p>{day}: two additions. <strong>Totals of what people look for</strong> start on {start};
<a href="#ask-totals">what they hold</a> is described above. This is the {policy.PRIVACY_NOTICE_DAYS}-day notice for them.
<strong>More facts about restaurants</strong>: besides deals, we keep {FACTS} as their own pages state them, with the date we read
them and earlier values. {OTHER_SOURCES} Copies of pages keep the limits stated on <a href="/bot">our crawler page</a>.</p>
""",
        "terms": f"""<li>Besides deals, we keep {FACTS} as their own pages state them, with the date we read them and
earlier values. {OTHER_SOURCES} What this section says of deals holds for them too.</li>
""",
        "restaurants": f"""We also store your menu prices, opening hours, closures and, for a chain, its list of branches, as your pages
state them, with the date we read them and earlier values. {OTHER_SOURCES} """,
        "bot": f"""<p>Besides deals, we keep {FACTS} as their own pages state them, with the date we read them and earlier
values. {OTHER_SOURCES} These facts have no time limit, unless the restaurant asks us to remove them. The limits below are for copies of pages.</p>
""",
        "llms": f"""- Privacy notice, {day}: totals of what people look for, with no place and no time of day, start {start}. Searches through
  MCP or POST /v2/tools are not counted. Details: https://dealsapi.dev/privacy#ask-totals
""",
    }[where]



MONEY = """<h3 id=money>How we make money</h3>
<ul>
<li><strong>Today we make none.</strong> The service is free and shows no ads.</li>
<li><strong>What we may charge for later:</strong> the deal data we collect, as a whole or in part; products and paid
plans built on it; tools for restaurants; the statistics about demand described in <a href="#data">section 6</a>; and records of single requests with the position
removed, as the <a href="/privacy#aggregate">privacy policy</a> describes.</li>
<li><strong>Data about people</strong> is sold only if we offer accounts and only for account holders who opt in, as the
<a href="/privacy#sell">privacy policy</a> says. We never sell precise location. We never sell a search that comes through our MCP server, from an assistant on
<a href="/privacy#assistants">our list</a> or by a link that carries one of our assistant tags (such as
<code>ref=llms-txt</code>).</li>
<li><strong>Nobody can pay for a better place in our answers.</strong> There is no paid placement.</li>
<li>If we start a new way of making money that changes what we do with data you send us, we say so here and on the privacy
page at least 30 days before. It applies only to data we receive after that, unless you agree.</li>
</ul>"""


def restaurants(contact: str) -> str:
    return f"""<h3 id=restaurants>For restaurants</h3>
<p>If you run a restaurant, cafe or bar, this is what we do with your public information. You agree to nothing by being
listed.</p>
<ul>
<li><strong>What we read.</strong> The public pages of your website: the home page, and pages with specials, menus, happy
hours and opening hours. <a href="/bot">Our crawler</a> says who it is and follows your robots.txt. It does not log in or
get around a block. We take your name, address and website from open map data
(<a href="/data">Data &amp; sources</a>).</li>
<li><strong>How often.</strong> We read a page that has a deal again on most days, and other pages less often.</li>
<li><strong>What we store.</strong> The facts of each deal (what, price, days, hours, conditions), a short quote, the link
and the date we read it. {added("restaurants")}We also keep a copy of the page's text to check our work. We do not publish or sell that copy. An AI
model run by another company reads the text for us to find the deals.</li>
<li><strong>What we show.</strong> Your name, address and food and drink deals, with a link to your own page, through our
API, on this website and in the AI assistants and apps that use us.</li>
<li><strong>What it costs.</strong> Nothing. The listing is free. Nobody can pay to be listed or to be
placed higher.</li>
<li><strong>How we may earn.</strong> We may later charge others for the deal data and for products built on it, and offer
restaurants paid tools. You never need one to be listed.</li>
<li><strong>Send us your specials.</strong> Email them. We may use them, but do not promise to list them.</li>
<li><strong>Correct or remove.</strong> Write to <a href="mailto:{contact}">{contact}</a> from an address at your business
or name a page we can check. Tell us what is wrong, or ask us to take down a deal or your whole listing.</li>
<li><strong>Stop our crawler.</strong> Name <code>{OUR_TOKENS[0]}</code> in <a href="/data#opt-out">your robots.txt</a> and
disallow the whole site, or write to us, and we stop for good. A general rule stops us too; <a href="/bot">our crawler page</a> says for how long. This does not by
itself take down what we already list, so ask for that too if you want it.</li>
<li><strong>Stop our emails.</strong> Reply "stop" and we do not email you again.</li>
</ul>"""

