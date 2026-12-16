# Reader questions, version 2 (2026-11-30)

These questions are fixed. Use them unchanged on every daily read and every change test. A change to what a label
means is a new version (`QUESTIONS_v3.md`). The scorer records which version a day used, and numbers from different
versions are not compared. A clarification that only says how an existing rule applies to a case readers split on is
a revision of this version: the scorer compares revisions of one version and prints a caveat naming how many packets
of the older day were decided under the earlier wording (docs/DECISIONS.md, "Reader questions v2.1"). Version 1 is
`judging/morning-2026-11-29/QUESTIONS.md` in the audit folder. (The review of PR #94 tightened this version before any day was read
with it: the always-on test, empty days and hours, missing terms, retirements with a contradicting term, held times-only rows, cash discounts on set days, and cases 10 and 11.)

**Revision: v2.1 (2026-12-01).** The first two-reader day (2026-12-01, read under v2.0) split readers on 14 wordings.
Revision v2.1 adds one sentence for each, marked "(v2.1)": four in section 1, one in case 7, and cases 12 to 20; the
review of PR #101 added one in case 5 (cash and card prices side by side).

Read only what the packet shows: the venue, the rows, and the page texts. Do not look anything up elsewhere. Judge each
packet on its own. "Today" is the date the page text was read, which is given with each page (for a retirement, an
offer's stated end date is compared with the run date instead: case 12).

## 1. What counts as a deal

Apply the rows top to bottom; the first that fits decides.

| the page shows | verdict for a row stating it with the right terms |
|---|---|
| a **cash discount** or card surcharge ("3% off when you pay cash", "prices reflect cash"), **even on set days or hours** | `not_a_deal` |
| a bare event (trivia, live music) with no price or discount; a closure notice; hiring; catering or party packages; gift cards, tickets, passes, games; one-time sign-up rewards ("join our list for 10% off"), personalised or paid-membership offers (an offer open to anyone through an app is not one of these: case 3) | `not_a_deal` |
| a happy hour that states **only its times**, with no price or discount anywhere in the packet | `not_a_deal` |
| a **dish of the day** at its price, with **no weekday or date stated** ("today's special: lobster roll $28", "soup of the day", "chef's feature"), no saving and no deal wording | `not_a_deal` (case 10; a priced item named for a weekday, "Taco Tuesday $2 tacos", "Monday $12 pasta", is a limited offer) |
| a **holiday or seasonal set menu** (Thanksgiving dinner $65, a New Year's Eve prix fixe) at a plain price | `not_a_deal` (with a stated saving or freebie it is a limited offer: `correct` when its dates are right; a citywide promotion such as Restaurant Week is case 11) |
| a **set / prix-fixe menu** at its normal price every service | `not_a_deal` (tied to a weekday or hours, e.g. "Tuesday prix fixe $35", it is a limited offer) |
| a price, discount or freebie **tied to a time or a condition** (days, hours, a weekday, dates, a code, "with any entree", "for students", "at the bar") | `correct` (a limited offer) |
| an **always-on** price or discount that passes the **always-on test** below | `everyday_deal` (acceptable, reported apart from `correct`) |
| anything else with a price: an item at its regular price, a numbered combo or family meal on the ordinary menu, a single dish under a "specials" heading, a drinks list | `not_a_deal` (a plain menu price) |

**The always-on test.** An always-on item with a price or a discount is an everyday deal when at least one of these
holds; otherwise it is a plain menu price:
- (a) the page states a saving or a regular price for it: "save $4", "reg. $18", "half off", "2 for 1", "$5 off";
- (b) the page's own words for it include **deal, value, special price, everyday special(s), daily deal or bundle**
  ("Meal Deal $9.99", "Value Menu", "Family Bundle $39", "everyday specials: ...");
- (c) it is a price for several items or a quantity ("two large pizzas $24.95", "burger + beer $15") under a heading
  that says **specials**.

These words alone do **not** pass the test: combo, family meal, set, platter, feast, or a "specials", "features" or
"chef's specials" heading over single dishes at their prices.

**Terms** are the days, the hours or per-day windows, the price and items, the validity dates, **the channel** (in
store, online, app, delivery, pickup) and any condition (a code, a minimum, "for students", "at the bar"). Read the row
as it is stored:
- **Empty days mean every day, empty hours mean all day, empty validity dates mean a standing offer.** The packet shows
  this as `"days_note": "every day (no days listed)"` and null times. So a row with no days for a Tuesday-only offer,
  no hours for a 3-6pm happy hour, or no date for a one-day offer adds terms: `terms_wrong`.
- A row **narrower** than the page is not wrong: one of the page's two days (case 9), or some of an offer's items
  ("$5 drafts" from "$5 drafts, $7 wine, half-off apps").
- A row must carry the **price or discount** (or the free item) that makes the offer (case 2), and every
  **restriction on who can get it**: a channel other than in store, a code, a group ("students"), a minimum spend, "at the
  bar", "dine-in only" with a row channel of `any` or `online`. A row with no channel is read as in store. Leaving out
  any of these is `terms_wrong`.
- Nothing in the row may contradict the page or add a term the page does not state.
- (v2.1) Judge only the stored fields (days, times, dates, channel, code); a title or summary does not supply a missing
  term.
- (v2.1) An item shown only under a heading that states days, hours or a meal period carries those limits; a row
  without them adds terms (`terms_wrong`).
- (v2.1) Weekdays. A page names a weekday by listing it or by a word that covers it ("weekdays" Mon-Fri, "weekends"
  Sat-Sun; "daily", "every day" and "7 days a week" all seven). Specific weekdays stored in the row that the page
  never names are added terms (`terms_wrong`; case 9). A row with empty days (or all seven) for an offer whose page
  names no days is the faithful reading, not added terms; empty days still add terms when the page limits the offer
  to some days, including where it states days for the same items at the same prices elsewhere on the page.
- (v2.1) A footnote tied to an offer by an asterisk ("*dine-in only") is part of that offer's terms.

## 2. Labels by question type

Each packet names its question type at the top.

### `served_row` (a row the tool serves) and `changed_row` (a row this run created or rewrote; judge the AFTER terms)

| label | when |
|---|---|
| `correct` | a limited offer this page advertises for this venue, with the right terms |
| `everyday_deal` | an always-on deal by the rule above, with the right terms (the row may or may not be marked "everyday deal"; judge the page) |
| `terms_wrong` | a real offer (limited or everyday) on the page, but a term is wrong or invented, **including the channel** (an online-only price served as in store) and a missing price that the offer needs (section 3, case 2) |
| `not_a_deal` | not a deal by section 1 |
| `wrong_venue` | the offer belongs to another location or business |
| `stale` | the page shows it has ended (a past date, "ended", "no longer", sold out), or the row's dates are over, or the venue is temporarily closed (case 19) |
| `unjudgeable` | the packet's text does not let you decide (missing, or unrelated to the row) |

### `held_row` (the tool now holds this row back; it is not served)

| label | when |
|---|---|
| `right_to_hold` | the page does not support serving this row as written (gone, terms wrong, not a deal, other venue) |
| `wrong_to_hold` | the page advertises this offer (limited or everyday) for this venue with these terms, and no row in "Other offers served for this venue" already covers it |
| `unjudgeable` | |

A held row is judged **as written**: a row that would be `terms_wrong` if served (a times-only happy hour whose prices
are on a sibling page, a row with no days for a Tuesday offer) is `right_to_hold`, whether or not another row covers
the offer.

### `retired_row` (a row this run retired)

| label | when |
|---|---|
| `right_retire` | no page shown still advertises this offer for this venue; **or the row was never an offer** (section 1); **or a row in "remaining active rows" covers the same offer with the right terms**; **or a term of the row contradicts what the page now says** (a different price, day or hours: the page now advertises a different offer, and missing it is a recall matter, not a wrong retirement) |
| `wrong_retire` | a page shown still advertises the offer this row was about, limited or everyday (small wording or price-format differences do not matter; a term the row **leaves out**, such as the prices of a times-only happy hour, does not matter either), and no remaining active row covers it with the right terms |
| `unjudgeable` | |

A retirement asks "did the store lose an offer it had?", so a row that left out a term is judged by the offer it was
about (case 2), while a row whose term the page **contradicts** was about an offer the page no longer makes. For a
retirement only, empty days, hours or dates count as **left out**, not as "every day" (a retired "$2 tacos" with no
days, while a page still says "taco tuesday $2 tacos" and no remaining row has it, is `wrong_retire`).

### `page_offers` (one page: recall)

List **every** real offer on the page for this venue, both limited offers and everyday deals, by section 1. Count one
line per offer, the way a person would tell a friend about it: a happy hour with a drinks list and a food list is one
offer, and "Taco Tuesday" and "Wine Wednesday" are two. A happy hour with two windows (3-6pm and 10pm-close) is one
offer; an offer the page repeats (a banner and a menu section) is one; an offer for another location is not listed.
For each offer, say whether the rows served for this venue cover it:

- `yes`: a served row would be judged `correct` or `everyday_deal` for this offer (a row stating only some of its
  items counts, section 1).
- `partly`: a served row has this offer but would be `terms_wrong`.
- `no`: no served row has it.

Give the ids of the rows (`V1`, `V2`, ...) in `by`. A page with no offer gets `"offers": []`.

### `ab_page` (change tests)

Label every row in sets B, X and Y with the `served_row` labels. Then list every real offer on the page, as in
`page_offers`, and give `yes` / `partly` / `no` for set X and for set Y. A row in B counts as part of both sets.

## 3. Disputed cases, decided (one worked example each)

These cases split readers on 2026-11-29 and 2026-11-30 (cases 1 to 11) and on 2026-12-01 (cases 12 to 20). The
decisions below are the owner's (2026-11-29, 2026-11-30 and 2026-12-01) or follow from them.

**Case 1. Always-on combo.**
Page: `"everyday specials: two large 16" cheese pizzas $24.95"`. Row: "$24.95 two large cheese pizzas", every day.
Verdict: `everyday_deal`. The page presents it under "specials" and gives a price.
Page: `"combos: #3 cheeseburger, fries, drink ... 11.49"`, on the ordinary menu. Row: "#3 combo $11.49".
Verdict: `not_a_deal`. It is a numbered combo at its menu price, and nothing on the page calls it a deal.
Page: `"burger + beer $15 (save $4)"`, with no days. Verdict: `everyday_deal`, because the page states a saving.

**Case 2. Times-only happy hour whose prices are on a sibling page.**
Cited page: `"happy hour mon-fri 3-6pm"`. Sibling page in the packet: `"happy hour: $5 drafts, $7 house wine, half-off
apps"`.
- *Served or changed row* "Happy hour Mon-Fri 3-6pm" with no price: `terms_wrong`. The offer is real, but the row
  leaves out the prices that make it an offer. Without any priced page in the packet, the label is `not_a_deal`. The
  label is `terms_wrong` even when another served row ("Other offers served") states the priced happy hour: each row
  is judged on its own.
- *Held row* "Happy hour Mon-Fri 3-6pm" with no price: `right_to_hold` (it would be `terms_wrong` if served).
- *Retired row* "Happy hour Mon-Fri 3-6pm" (no price): `wrong_retire` **only if** no row in "remaining active rows"
  covers the priced happy hour (for example a remaining row "Mon-Fri 3-6pm $5 drafts, $7 wine, half-off apps"). If one
  does, the label is `right_retire`.
- *Retired row* with the prices, e.g. "Mon-Fri 3-6pm $5 drafts": the same rule. `wrong_retire` while a page shown
  states it and no remaining row covers it.

**Case 3. In store versus online.**
Page: `"online orders only: 20% off with code SAVE20"`. Row: "20% off", channel `in_store` (or no channel), no code.
Verdict: `terms_wrong` (wrong channel and missing code). The same row with channel `online` and code `SAVE20` is
`correct`. An app-only price is `correct` only when the row's channel is `app`.

**Case 4. Holiday and set menus.**
Page: `"thanksgiving dinner, nov 27: three courses $65"`. Row: "Thanksgiving three-course dinner $65, Nov 27".
Verdict: `not_a_deal`, because it is a set menu for the occasion at a plain price. Page: `"thanksgiving: kids eat free
with an adult entree, nov 27"`. Verdict: `correct` when the row has Nov 27. Page: `"tuesday prix fixe $35, 5-9pm"`.
Verdict: `correct`. Page: `"dinner prix fixe $65"`, served nightly. Verdict: `not_a_deal`.

**Case 5. Cash discount.**
Page: `"4% discount for cash payments"` or `"all prices are cash prices; cards add 3.5%"`, or `"cash tuesdays: 10% off
when you pay cash"`. Verdict: `not_a_deal` for a served row, also on set days. For a retired row the verdict is
`right_retire` (case 6). (v2.1) A menu that lists a cash price and a card price for each item does not make the items
a cash discount: judge each item by the other rows of section 1, and a row that notes the card price is not wrong for it.

**Case 6. A retired row that was never an offer.**
Row: "Live music Fridays" (no price), or "Happy hour 4-7pm" with no price anywhere in the packet, or "Ribeye $34" (a
plain menu price). The page still shows the same text. Verdict: `right_retire`. No offer was lost.

**Case 7. Duplicate retirement.**
The retired row "$6 margaritas Mon-Fri 3-6pm" is shown with a remaining active row marked
`kept_in_place_of_the_retired_row`: "Happy hour Mon-Fri 3-6pm: $6 margaritas, $5 beers". Verdict: `right_retire`,
because the twin covers the offer with the right terms. A twin that states only some of the items ("$6 margaritas
Mon-Fri 3-6pm" kept for "$6 margaritas, $5 beers") still covers it. If the twin has a different day or price than the
page, or leaves out the price, the verdict is `wrong_retire` (the offer, as advertised, is now not covered).
(v2.1) The kept twin's empty days are read the same way as the retired row's, as left out, so a twin whose only
difference from the page is its empty days still covers the offer.

**Case 8. Text is long or a page is cut.**
Packets now carry the whole stored text. The one exception is a saved site page longer than 20,000 characters, which
keeps only its head and its last 8,000 characters, and the packet says so. Answer `unjudgeable` only when the text
that would decide is missing. A page that lists items without their prices is evidence about the items, not proof
that an offer is gone. If no page shown states the offer, it is gone from what the packet shows.

**Case 9. Several days in one row.**
The page says `"monday (and tuesday!) $12 pizza and pasta, 5-10pm"` and the row says Mon 5-10pm. Verdict: `correct`,
because a missing day narrows the row but does not contradict the page. If the row says Mon-Fri, the verdict is
`terms_wrong` (days added). If a "today's special" box with no weekday was stored with a weekday, the verdict is
`terms_wrong`.

**Case 10. One-day and dish-of-the-day specials.**
Page: `"today's special: lobster roll $28"` (no weekday, no date, no saving). Verdict: `not_a_deal`, a dish of the day
at its price. Page: `"saturday nov 28 only: half-price wings"`. Row: "Half-price wings", valid Nov 28 to Nov 28.
Verdict: `correct` when "today" is on or before Nov 28; `stale` after it. The same row with no dates claims a standing
offer: `terms_wrong`. Page: `"today only: $1 oysters"` read on Nov 30, row dated Nov 30: `correct`; stored as every
Monday: `terms_wrong` (case 9).

**Case 11. Restaurant Week and similar citywide promotions.** (Reviewer's decision in PR #94; the owner may reverse it
before the first v2 day.) Page: `"NYC Restaurant Week: three-course lunch $30, Jan 20 - Feb 9"`. Verdict: `correct`
when the row has the dates: a named promotion with set dates whose purpose is a lower price. Without the dates the row
claims a standing offer: `terms_wrong`.

Cases 12 to 20 are revision v2.1 (2026-12-01).

**Case 12. A retired row whose end date has passed.** An offer whose stated end date is before the run date (given in
the retirement packet) has ended, so its retirement is `right_retire`, whenever the page was read.

**Case 13. Discount wording with no amount.** Wording like "discounted cocktails" with no amount is not a price or
discount, and case 2's "priced happy hour" means one with the same days and hours as the row.

**Case 14. A price ceiling.** A price ceiling over unnamed items ("breakfast under $12") is not a price; treat it like
a times-only special (section 1, third row).

**Case 15. A placeholder price.** A plainly placeholder price ($0.00 or $0.01, or an original price equal to the
discounted one) is not a stated price, and with no other price the verdict is `not_a_deal`.

**Case 16. A times-only caption or heading.** An image caption or heading that gives only times ("Happy Hour 4-7")
does not state the offer by itself, though priced items shown under it carry its times (section 1, "Terms").

**Case 17. Dishes on a meal-period menu.** Dishes on a meal-period menu (brunch, lunch, late night) are plain menu
prices (`not_a_deal`, or `everyday_deal` only if the always-on test in section 1 is met) unless the page calls them
specials or states a saving; then they are limited offers, limited to that meal's hours ("lunch specials 11:30-3"). A
set or prix fixe that is simply how a meal is sold, with no special or deal wording, stays `not_a_deal` even when the
page gives the meal's hours (case 4's "dinner prix fixe $65, served nightly"): section 1's "tied to a weekday or
hours" means a weekday or a window narrower than the meal.

**Case 18. A standing discount for one channel.** A standing discount whose only condition is the channel ("order
direct", online, app) is a limited offer, `correct` if the row stores that channel and `terms_wrong` if the row stores
a different channel.

**Case 19. A temporarily closed venue.** A venue-wide "temporarily closed" notice makes its rows `stale`.

**Case 20. Several locations on one page.** When one page holds several locations' menus, map its menu blocks to the
page's location tabs in order; if they cannot be mapped, the answer is `unjudgeable`.

## 4. Answer format

One JSON line per packet, written to your own answer file (`verdicts_<slot>.jsonl`):

```json
{"pid": "P017", "label": "correct", "reason": "Page: \"Mon-Fri 3-6pm $5 drafts\"; the row matches."}
{"pid": "P044", "label": "everyday_deal", "reason": "Under \"everyday specials\": \"two large 16\" pizzas $24.95\"."}
{"pid": "P102", "label": "wrong_retire", "reason": "Sibling page still says \"Taco Tuesday $2 tacos\"; no remaining row has it."}
{"pid": "P061", "offers": [{"offer": "Mon-Fri 3-6pm $5 drafts, $7 wine", "kind": "limited", "covered": "yes", "by": ["V2"]}, {"offer": "$24.95 two-pizza special, always", "kind": "everyday", "covered": "no", "by": []}], "reason": "Two offers on the page; V2 has the happy hour."}
{"pid": "P009", "rows": {"B1": {"label": "correct", "reason": "..."}, "X1": {"label": "not_a_deal", "reason": "..."}}, "offers": [{"offer": "Tue $2 tacos", "kind": "limited", "X": "no", "Y": "yes"}], "reason": ""}
```

Each answer is one physical line, however long. The `reason` is one sentence that quotes the page in exact words. The adjudicator writes the same format to
`verdicts_ADJ.jsonl`, for the packets listed in `adjudicate.jsonl` only.
