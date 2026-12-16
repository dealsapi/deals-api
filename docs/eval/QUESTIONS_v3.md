# Reader questions, version 3: the user's reading of a served row (2026-12-14)

Version 2.1 ([QUESTIONS_v2.md](QUESTIONS_v2.md)) asks whether every term of an offer sits in the row's **stored
fields**. That is the right question for the store's data quality, and it stays in use for change tests that need
it. Version 3 asks a different question: would a normal person who asked for deals near them, and got this row,
call it right and useful?

Version 3 is that reading. It applies to `served_row` packets (and to any read of what an answer shows). Both
numbers are reported side by side: **served precision, user's reading** (v3, the headline) and **served precision,
stored terms** (v2.1). A change to a label's meaning is a v4.

## What the reader sees

The row as the person sees it: title, summary, items and prices, days and hours, stated conditions, together (a term
in the title counts). The evidence: the venue's page text in the packet, or the row's own quotes when there is no
text. Where a packet allows it, the reader may open the row's own source page to see what the venue says today, only
through `tests/agent_eval/polite_fetch.py` and under [READER-RULES.md](READER-RULES.md) (robots.txt first, for our UA,
`*` and AI-agent groups; one honest UA; a disallowed or walled page is `cant_tell`, never fetched another way).

## The question

If the person went to this venue at a time the row says the deal is on and asked for what the row says, would they
get it, at that price or discount? Would they feel the app told them the truth and was useful?

## Labels

| label | when | counts as right |
|---|---|---|
| `ok` | the deal is real at this venue, on when the row says, at the price or discount shown. Wording, rounding, a price shown as a range, a subset of the items or days, or a term shown only in the title or summary are fine | yes |
| `ok_minor` | as `ok`, but a condition a few people would trip on is left out: dine-in only, at the bar, with an entree, not on holidays, participating locations, a minimum spend, a regular price the page does not state | yes |
| `wrong_time` | the row's days or hours would send the person when the deal is not on: days added, a one-day event shown as weekly, no hours shown (reads as all day) for a 3-6pm offer with nothing in the title or summary saying so | no |
| `wrong_price` | a price or discount shown is not what the page states, or a price that is the whole point of the offer is missing | no |
| `not_a_deal` | the owner's rules (PLAN.md, DECISIONS 2026-12-04): a plain menu price, a times-only happy hour, a sign-up or loyalty reward, an event with no price, a cash discount | no |
| `wrong_venue` | another branch's or another business's offer | no |
| `ended` | the page shows it is over, or the venue is closed | no |
| `cant_tell` | the evidence does not decide; left out of the share | - |

The owner's definitions of a deal (section 1 of v2, cases 1, 4, 5, 10, 14, 15, 17) are unchanged: what v3 drops is
the stored-field rule (v2.1 "a title or summary does not supply a missing term") and the rule that any omitted
restriction is `terms_wrong`; an omitted restriction is `ok_minor` unless it would send the person at the wrong time,
to the wrong price or to the wrong place.

## Answer format

One JSON line per packet: `{"pid": "P017", "label": "ok", "why": "<one sentence quoting the page>"}`. Optionally
`"strict": true|false` (would it pass v2.1) and, for reads of answers, `"on_at_ask": true|false|"unknown"`.
The rubric handed to readers on 2026-12-14 is this text, saved with each read in the audit folder
(`judging/fair-rejudge-2026-12-14/FAIR-RUBRIC.md`, `judging/precision-read-2026-12-14/FAIR-RUBRIC.md`).
