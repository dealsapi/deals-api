# Deals API: Restaurant Deals

Find food deals near a place in the United States: lunch specials, taco Tuesdays, family meals, chain offers, and drinks
and happy hours too. It is one of the tools an AI assistant like Claude can use when you ask where to eat.

Install in Claude Code:

```
/plugin install deals-api --marketplace dealsapi/deals-api
```

Then ask: "What lunch specials are near the East Village in New York around 12:30?"

What it contains:

- One remote MCP server at api.dealsapi.dev. Free, no account, no key.
- One skill, `find-food-deals`: when to search, how to ask and how to read the answer.

What it sends: the place, the words of the search and an optional time, to api.dealsapi.dev. It runs no commands and
reads no files. Privacy: https://dealsapi.dev/privacy. Questions or a wrong deal: support@dealsapi.dev.
