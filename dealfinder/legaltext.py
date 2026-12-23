"""Passages of the legal pages that stand on their own (2026-12-22; an internal legal note (not published)): how we make
money, the section for restaurants (/terms#restaurants, which our emails to venues link to), and what /privacy says about
this website once the home page has a map and a search. dealfinder/devsite.py prints them."""
from __future__ import annotations

from .crawl_rules import OUR_TOKENS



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
<li><strong>Nobody can pay for a better place in our answers.</strong> There is no paid placement and we do not plan
any.</li>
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
and the date we read it. We also keep a copy of the page's text to check our work. We do not publish or sell that copy. An AI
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

