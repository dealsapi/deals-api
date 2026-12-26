"""Integration guides on dealsapi.dev: /guides, one page per client or SDK, and one for app developers. devsite.write_pages renders them.

Each client's set-up steps were checked against that product's own documentation on 2026-12-21; the source comment
above each guide names the page. Re-read it before changing steps. Each guide's URLs carry its own channel tag
(dealfinder/channels.json) in the `?ref=` form: the live MCP server and `POST /v2/tools/{name}` accept it, while
`GET /v2/deals` refuses unknown parameters, so no guide puts `ref` on the GET form.

The samples are module constants (SAMPLES) so tests and a by-hand run use exactly the text on the page.
"""
from __future__ import annotations

import json

CHECKED = "2026-12-21"
API = "https://api.dealsapi.dev"
ASK_WORDS = "Any taco deals near North Park, San Diego on Tuesday at 6?"
ASK_ARGS = {"near": {"place": "North Park, San Diego"}, "q": "tacos", "at": "tue 6pm"}   # devsite.EXAMPLE_ASK


def mcp_url(tag: str) -> str:
    return f"{API}/mcp?ref={tag}"


def call_url(tag: str, name: str = "deals_near") -> str:
    return f"{API}/v2/tools/{name}?ref={tag}"


def _json(x) -> str:
    return json.dumps(x, indent=2)


# ---- samples ---------------------------------------------------------------------------------------------------------

_ASK = json.dumps(ASK_ARGS)

# the app guide: one restaurant, asked by name at its own coordinates. A sent radius is kept, so 0.2 miles leaves out a
# branch or a namesake elsewhere; `match` says whether the name was read as a restaurant's or a chain's.
APP_ASK = {"near": {"lat": 37.7829, "lon": -122.4628}, "q": "Taqueria Los Mayas", "at": "tue 6pm", "radius_mi": 0.2}

SAMPLES = {
    "apps-curl": f"""curl -s '{call_url('guide-apps')}' \\
  -H 'content-type: application/json' \\
  -d '{json.dumps(APP_ASK)}'""",

    "apps-python": f'''import json
import time
import urllib.request

URL = "{call_url('guide-apps')}"
cache = {{}}  # use Redis or a database table if you run more than one process


def deals_for(name, lat, lon, at):
    """One restaurant's deals at a local time. An empty list: no known deal. None: the call failed."""
    key = (name, lat, lon, at)
    if key in cache and time.time() - cache[key][0] < 24 * 3600:
        return cache[key][1]
    ask = {{"near": {{"lat": lat, "lon": lon}}, "q": name, "at": at, "radius_mi": 0.2}}
    req = urllib.request.Request(URL, data=json.dumps(ask).encode(),
                                 headers={{"content-type": "application/json", "user-agent": "my-app/1.0"}})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            answer = json.load(r)
    except (OSError, ValueError):  # no connection, a timeout, or a status such as 429 or 503
        return None
    match = answer.get("match") or {{}}
    rows = answer.get("deals", []) if match.get("venue") or match.get("brand") else []
    deals = [{{
        "title": d["title"],
        "when": d["when"]["text"],
        "conditions": d.get("conditions", []),
        "checked": d["trust_label"],
        "source": d["sources"][0],
        "map_credit": answer["attribution"],
    }} for d in rows]
    cache[key] = (time.time(), deals)
    return deals


print(json.dumps(deals_for("Taqueria Los Mayas", 37.7829, -122.4628, "tue 6pm"), indent=2))''',

    "apps-js": f'''const ENDPOINT = "{call_url('guide-apps')}";
const cache = new Map(); // use Redis or a database table if you run more than one process

// One restaurant's deals at a local time. An empty list: no known deal. null: the call failed.
async function dealsFor(name, lat, lon, at) {{
  const key = JSON.stringify([name, lat, lon, at]);
  const hit = cache.get(key);
  if (hit && Date.now() - hit.time < 24 * 3600 * 1000) return hit.deals;
  let answer;
  try {{
    const res = await fetch(ENDPOINT, {{
      method: "POST",
      headers: {{ "content-type": "application/json", "user-agent": "my-app/1.0" }},
      body: JSON.stringify({{ near: {{ lat, lon }}, q: name, at, radius_mi: 0.2 }}),
      signal: AbortSignal.timeout(15000),
    }});
    if (!res.ok) return null; // such as 429 or 503
    answer = await res.json();
  }} catch {{
    return null; // no connection or a timeout
  }}
  const match = answer.match ?? {{}};
  const rows = match.venue || match.brand ? answer.deals ?? [] : [];
  const deals = rows.map((d) => ({{
    title: d.title,
    when: d.when.text,
    conditions: d.conditions ?? [],
    checked: d.trust_label,
    source: d.sources[0],
    map_credit: answer.attribution,
  }}));
  cache.set(key, {{ time: Date.now(), deals }});
  return deals;
}}

console.log(JSON.stringify(await dealsFor("Taqueria Los Mayas", 37.7829, -122.4628, "tue 6pm"), null, 2));''',

    "places-curl": f"""curl -s '{call_url('guide-places')}' \\
  -H 'content-type: application/json' \\
  -d '{json.dumps(APP_ASK)}'""",

    "claude-code": f"claude mcp add --transport http deals '{mcp_url('guide-claude')}'\nclaude mcp list",
    "cursor": _json({"mcpServers": {"deals": {"url": mcp_url("guide-cursor")}}}),
    "vscode": _json({"mcpServers": {"deals": {"type": "http", "url": mcp_url("guide-vscode"), "tools": ["*"]}}}),

    "agents-call": f'''import asyncio

from agents.mcp import MCPServerStreamableHttp


async def main():
    async with MCPServerStreamableHttp(
        name="Deals API",
        params={{"url": "{mcp_url('guide-openai-agents')}", "timeout": 30}},
        client_session_timeout_seconds=30,
    ) as server:
        print([tool.name for tool in await server.list_tools()])
        result = await server.call_tool("deals_near", {_ASK})
        print(result.content[0].text)


asyncio.run(main())''',

    "agents-run": f'''import asyncio

from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp


async def main():
    async with MCPServerStreamableHttp(
        name="Deals API",
        params={{"url": "{mcp_url('guide-openai-agents')}", "timeout": 30}},
        client_session_timeout_seconds=30,
        cache_tools_list=True,
    ) as server:
        agent = Agent(name="Assistant", mcp_servers=[server])
        result = await Runner.run(agent, "{ASK_WORDS}")
        print(result.final_output)


asyncio.run(main())''',

    "agents-hosted": f'''from agents import Agent, HostedMCPTool

agent = Agent(
    name="Assistant",
    tools=[HostedMCPTool(tool_config={{
        "type": "mcp",
        "server_label": "deals",
        "server_url": "{mcp_url('guide-openai-agents')}",
        "require_approval": "never",
    }})],
)''',

    "langchain-call": f'''import asyncio
import json

from langchain.mcp import MCPAdapter


async def main():
    async with MCPAdapter("{mcp_url('guide-langchain')}") as adapter:
        tools = await adapter.list_tools()
        print([tool.name for tool in tools])
        deals_near = next(t for t in tools if t.name.endswith("deals_near"))
        blocks = await deals_near.ainvoke({_ASK})
        print(json.loads(blocks[0]["text"])["say"])


asyncio.run(main())''',

    "langchain-run": f'''import asyncio

from langchain.agents import create_agent
from langchain.mcp import MCPAdapter


async def main():
    async with MCPAdapter("{mcp_url('guide-langchain')}") as adapter:
        tools = await adapter.list_tools()
        agent = create_agent("claude-sonnet-5-6", tools)
        result = await agent.ainvoke({{"messages": [{{"role": "user", "content": "{ASK_WORDS}"}}]}})
        print(result["messages"][-1].content)


asyncio.run(main())''',

    "http-curl": f"""curl -s '{call_url('guide-http')}' \\
  -H 'content-type: application/json' \\
  -d '{_ASK}'""",

    "http-loop": f'''import json
import urllib.request

from openai import OpenAI

API = "{API}"


def get_json(url, body=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={{"content-type": "application/json", "user-agent": "my-agent/1.0"}})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


# tools.json uses the nested {{"type": "function", "function": {{...}}}} form; the Responses API wants it flat.
tools = [{{"type": "function", "strict": False, **t["function"]}} for t in get_json(API + "/tools.json")["tools"]]
names = {{t["name"] for t in tools}}

client = OpenAI()
input_list = [{{"role": "user", "content": "{ASK_WORDS}"}}]
while True:
    response = client.responses.create(model="gpt-6.3-astra", tools=tools, input=input_list)
    input_list += response.output
    calls = [item for item in response.output if item.type == "function_call"]
    if not calls:
        break
    for call in calls:
        if call.name not in names:
            raise ValueError(call.name)
        answer = get_json(f"{{API}}/v2/tools/{{call.name}}?ref=guide-http", json.loads(call.arguments))
        input_list.append({{"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(answer)}})
print(response.output_text)''',

    "http-claude": f'''import json, urllib.request

req = urllib.request.Request("{API}/tools.json", headers={{"user-agent": "my-agent/1.0"}})
functions = [t["function"] for t in json.load(urllib.request.urlopen(req))["tools"]]
claude_tools = [{{"name": f["name"], "description": f["description"], "input_schema": f["parameters"]}}
                for f in functions]''',
}


# ---- the pages -------------------------------------------------------------------------------------------------------
# slug -> (channel tag, short name, title, meta description, what the reader gets)

GUIDES = [
    ("apps", "guide-apps", "App developers", "Show deals beside a restaurant in your app",
     "A free restaurant deals API for apps. Send a restaurant's name and location, get its food deals and happy hours. "
     "curl, Python and JavaScript. No key."),
    ("google-places", "guide-places", "Google Places", "Deals API and Google Places: what each is for",
     "Google Places has the place: hours, photos, reviews. Deals API has the food deals and happy hours. What each is for, "
     "what they cost, and how to use both."),
    ("claude", "guide-claude", "Claude", "Add Deals API to Claude Code, Claude Desktop and claude.ai",
     "Set up the free Deals API MCP server in Claude Code, Claude Desktop or claude.ai to ask about restaurant and "
     "bar deals by location. No key."),
    ("chatgpt", "guide-chatgpt", "ChatGPT", "Add Deals API to ChatGPT as a custom MCP server",
     "Add the free Deals API MCP server to ChatGPT as a custom plugin and ask about restaurant and bar deals near a "
     "place."),
    ("cursor", "guide-cursor", "Cursor", "Add Deals API to Cursor (now called Grok Build in its docs)",
     "Add the free Deals API MCP server to Cursor with one mcp.json entry. Restaurant and bar deals by location."),
    ("vscode", "guide-vscode", "VS Code", "Add Deals API to VS Code with GitHub Copilot",
     "Add the free Deals API MCP server to VS Code and GitHub Copilot. Restaurant and bar deals by location, no key."),
    ("openai-agents", "guide-openai-agents", "OpenAI Agents SDK", "Use Deals API from the OpenAI Agents SDK",
     "Connect an OpenAI Agents SDK agent to the free Deals API MCP server, with Python code for restaurant and bar "
     "deals by location."),
    ("langchain", "guide-langchain", "LangChain", "Use Deals API from LangChain",
     "Load the free Deals API MCP tools into a LangChain agent with MCPAdapter. Python code, no Deals API key."),
    ("function-calling", "guide-http", "HTTP function calling", "Use Deals API with plain HTTP function calling",
     "Give your model the Deals API function definitions and call the HTTP API yourself. curl and Python, no key."),
]

GETS = ("Your assistant or agent can look up lunch deals, daily specials, chain offers and happy hours near a place "
        "in the United States. Each deal comes with when it is on, its conditions, a trust label and a link to the "
        "page it was read from; a price is there when that page states one. It is free and needs no Deals API key or "
        "account. It is one of the tools an AI assistant like Claude can use.")


def _src(*links) -> str:
    items = ", ".join(f'<a href="{u}">{t}</a>' for t, u in links)
    return f"<p>Set-up steps checked against {items} on <time>{CHECKED}</time>. Screens change; if yours differs, " \
           "follow the product's own page.</p>"


def _setup(slug: str, D) -> str:
    code, e = D.code, D.e
    url = lambda tag: f"<code>{e(mcp_url(tag))}</code>"   # noqa: E731
    if slug == "claude":
        # https://code.claude.com/docs/en/mcp and
        # https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp
        # (read 2026-12-21)
        return f"""<h2>Claude Code</h2>
{code(SAMPLES["claude-code"], "sh")}
<p><code>claude mcp list</code> shows whether it connected; <code>/mcp</code> shows it inside a session. The default
scope is the current project. Add <code>--scope user</code> to have it in all your projects.</p>
<h2>Claude Desktop and claude.ai</h2>
<p>On Free, Pro and Max plans:</p>
<ol><li>Go to <a href="https://claude.ai/customize/connectors">Customize, Connectors</a>.</li>
<li>Click <strong>+ Add</strong>, then <strong>Add custom connector</strong>.</li>
<li>Enter {url("guide-claude")} and click <strong>Continue</strong>.</li>
<li>Choose <strong>No sign-in</strong> if it is not already selected, then click <strong>Add</strong>.</li>
<li>In a chat, use the <strong>+</strong> button, then <strong>Connectors</strong>, to switch it on or off.</li></ol>
<p>On Team and Enterprise, an owner adds it first under Organization settings, Connectors (Add, Custom, Web); members
then click <strong>Connect</strong>. Free plans are limited to one custom connector.</p>
""" + _src(("Claude Code MCP docs", "https://code.claude.com/docs/en/mcp"),
           ("Claude help: custom connectors",
            "https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp"))
    if slug == "chatgpt":
        # https://developers.openai.com/api/docs/guides/custom-mcp-server and
        # https://help.openai.com/en/articles/12584461-developer-mode-apps-and-full-mcp-connectors-in-chatgpt-beta
        # (read 2026-12-21)
        return f"""<h2>Set up</h2>
<p>Use ChatGPT on the web.</p>
<ol><li>Go to <a href="https://chatgpt.com/plugins">chatgpt.com/plugins</a>.</li>
<li>Select the plus button, then <strong>Add custom MCP server</strong>.</li>
<li>Enter a name. Under <strong>Connection</strong>, enter the server URL {url("guide-chatgpt")}.</li>
<li>For authentication choose <strong>No authentication</strong>.</li>
<li>Read the risk warning, select <strong>I understand and want to continue</strong>, then
<strong>Create as a plugin</strong>.</li>
<li>Install the plugin, then type <code>@</code> in the prompt box and pick it.</li></ol>
<p>Plans: OpenAI's help article names ChatGPT Business, Enterprise and Edu for custom MCP servers, and workspace
settings can restrict it. We could not confirm from OpenAI's pages whether other plans can add one. We have not run
these steps in ChatGPT ourselves.</p>
""" + _src(("OpenAI: add a custom MCP server", "https://developers.openai.com/api/docs/guides/custom-mcp-server"),
           ("OpenAI help: custom MCP servers",
            "https://help.openai.com/en/articles/12584461-developer-mode-apps-and-full-mcp-connectors-in-chatgpt-beta"))
    if slug == "cursor":
        # https://cursor.com/docs/context/mcp redirects to https://docs.grok.com/build/agents-window/mcp (read
        # 2026-12-21), which calls the product Grok Build and keeps the .cursor/mcp.json paths.
        return f"""<h2>Set up</h2>
<p>Cursor's documentation address now leads to pages that call the product Grok Build; the config files keep their
<code>.cursor</code> names. Put this in <code>~/.cursor/mcp.json</code> (all projects) or <code>.cursor/mcp.json</code>
(one project):</p>
{code(SAMPLES["cursor"], "json")}
<p>Open <strong>Customize</strong> in the sidebar to see the server and switch it on or off. We have not run this in
the app ourselves.</p>
""" + _src(("the MCP docs", "https://docs.grok.com/build/agents-window/mcp"))
    if slug == "vscode":
        # https://code.visualstudio.com/docs/copilot/customization/mcp-servers and
        # https://code.visualstudio.com/docs/agents/reference/mcp-configuration (read 2026-12-21)
        return f"""<h2>Set up from the screen</h2>
<p>Turn on AI features, open a project folder and select <strong>Copilot</strong> as the session target.</p>
<ol><li>From the Command Palette run <strong>Chat: Open Customizations</strong>, pick <strong>MCP Servers</strong>,
then <strong>Add Server (+)</strong> in the User group.</li>
<li>Choose <strong>HTTP</strong> and enter {url("guide-vscode")}.</li>
<li>Give it an ID such as <code>deals</code>, then choose <strong>Global</strong>, <strong>Copilot Global</strong>.</li>
<li>Read the trust request before accepting it.</li></ol>
<h2>Or edit the file</h2>
<p>In <code>.mcp.json</code> at the workspace root, or <code>~/.copilot/mcp-config.json</code> for yourself:</p>
{code(SAMPLES["vscode"], "json")}
<p>To check it, ask Copilot something that needs the server and expand the tool call. We have not run this in VS Code
ourselves.</p>
""" + _src(("VS Code: MCP servers", "https://code.visualstudio.com/docs/copilot/customization/mcp-servers"),
           ("VS Code: MCP configuration reference",
            "https://code.visualstudio.com/docs/agents/reference/mcp-configuration"))
    if slug == "openai-agents":
        # https://openai.github.io/openai-agents-python/mcp/ (read 2026-12-21; run with openai-agents 0.29.0)
        return f"""<h2>Set up</h2>
{code("pip install openai-agents", "sh")}
<p>Call the server directly first. This needs no OpenAI key (run with openai-agents 0.29.0):</p>
{code(SAMPLES["agents-call"], "python")}
<p>Then give it to an agent. This needs <code>OPENAI_API_KEY</code>, and OpenAI bills the model use:</p>
{code(SAMPLES["agents-run"], "python")}
<p>Or let OpenAI's Responses API make the MCP calls, with a hosted tool:</p>
{code(SAMPLES["agents-hosted"], "python")}
""" + _src(("OpenAI Agents SDK: MCP", "https://openai.github.io/openai-agents-python/mcp/"))
    if slug == "langchain":
        # https://docs.langchain.com/oss/python/langchain/mcp (read 2026-12-21; run with langchain 1.7.1)
        return f"""<h2>Set up</h2>
{code('pip install "langchain[mcp]>=1.4.0"', "sh")}
<p><code>langchain.mcp</code> is in beta, and importing it prints a warning. Call a tool directly first; this needs no
model key (run with langchain 1.7.1):</p>
{code(SAMPLES["langchain-call"], "python")}
<p>Then give the tools to an agent. For this model, also <code>pip install langchain-anthropic</code> and set
<code>ANTHROPIC_API_KEY</code>; Anthropic bills the model use:</p>
{code(SAMPLES["langchain-run"], "python")}
""" + _src(("LangChain: Model Context Protocol", "https://docs.langchain.com/oss/python/langchain/mcp"))
    # https://developers.openai.com/api/docs/guides/function-calling and
    # https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools (read 2026-12-21)
    return f"""<h2>One request</h2>
<p>Every tool is <code>POST {API}/v2/tools/{{name}}</code> with the tool's arguments as a JSON body.</p>
{code(SAMPLES["http-curl"], "sh")}
<h2>A function-calling loop</h2>
<p><a href="/tools.json">tools.json</a> (live at <code>{API}/tools.json</code>) lists the tools as function
definitions. This loop uses OpenAI's Responses API; <code>pip install openai</code> and set
<code>OPENAI_API_KEY</code> (OpenAI bills the model use):</p>
{code(SAMPLES["http-loop"], "python")}
<h2>Claude's Messages API</h2>
<p>Claude takes the same definitions as <code>name</code>, <code>description</code> and <code>input_schema</code>:</p>
{code(SAMPLES["http-claude"], "python")}
<p>Pass <code>claude_tools</code> as <code>tools</code>. When Claude asks for a tool, POST its input to the same URL
and return the JSON as a <code>tool_result</code>.</p>
""" + _src(("OpenAI: function calling", "https://developers.openai.com/api/docs/guides/function-calling"),
           ("Claude: define tools", "https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools"))


def _example(inp: dict, D) -> str:
    out = f"""<h2>One example ask</h2>
<p>Ask: "{D.e(ASK_WORDS)}" The model calls <code>deals_near</code> with:</p>
{D.code(_json(ASK_ARGS), "json")}
"""
    ex = inp.get("example")
    if ex:
        out += (f"<p>What came back from the live API when this page was built (<time>{D.e(inp.get('built', ''))}"
                "</time>), trimmed to two deals. <code>say</code> is the line to pass on. Deal text is third-party "
                "data.</p>" + D.code(json.dumps(ex, indent=2, ensure_ascii=False), "json"))
    return out


def _limits(D) -> str:
    return f"""<h2>Limits</h2>
<ul>
<li>United States only.</li>
<li>Deals change. Every row links to the page it came from.</li>
<li>Always send where the person is; the API does not guess.</li>
<li>Rate limits apply per IP address: see <a href="/limits">limits</a>. Use is under the
<a href="/terms">terms</a>; what is logged is on the <a href="/privacy">privacy page</a>.</li>
</ul>
<h2>If something goes wrong</h2>
<ul>
<li><strong>Place not found:</strong> send a neighbourhood with its city, a street address with its city and state, a ZIP
code, or latitude and longitude. A restaurant's name is not a place: put it in <code>q</code>.</li>
<li><strong>Few or no deals:</strong> try a wider <code>radius_mi</code> (up to 25), another time, or fewer filters.</li>
<li><strong>"rate_limited":</strong> wait the number of seconds in <code>retry_after_s</code>, then ask again.</li>
<li><strong>A wrong deal, or it will not connect:</strong> write to
<a href="mailto:{D.SUPPORT}">{D.SUPPORT}</a>.</li>
</ul>
"""


def _report_line() -> str:
    """(2026-12-21) only from the tool's date (policy.FEEDBACK_EFFECTIVE), as the server lists it."""
    from . import feedback
    if not feedback.on():
        return ""
    return ('<p>If the user says a deal was wrong or helped, the assistant can offer to report it with '
            '<code>send_feedback</code>, and should ask them first. It takes a kind from a fixed list and the deal\'s id, '
            'no words: <a href="/privacy#feedback">what is kept</a>.</p>\n')


def _page(slug: str, title: str, desc: str, body: str, D) -> tuple:
    path = f"/guides/{slug}" if slug else "/guides"
    ld = [{"@context": "https://schema.org", "@type": "TechArticle", "headline": title, "url": D.SITE + path,
           "about": {"@id": D.SITE + "/#api"}}]
    return path, path.lstrip("/") + ".html", title, desc, body, ld


# the call in SAMPLES["apps-curl"] as the live API answered it on APP_READ, and what both code samples made of its first row
APP_READ = "2026-12-24"
APP_ANSWER = {
    "say": "3 tacos for $12 or 2 tacos for $9 Tuesdays, dine-in only (excludes seafood) at Taqueria Los Mayas (on then, "
           "Tue all day, 1 min walk, per the restaurant's site, checked Dec 24).",
    "match": {"venue": "Taqueria Los Mayas", "deals": 5},
    "deals": [{
        "title": "3 tacos for $12 or 2 tacos for $9 Tuesdays, dine-in only (excludes seafood)",
        "venue": {"name": "Taqueria Los Mayas", "addr": "331 Clement Street"},
        "when": {"text": "on then, Tue all day", "status": "on_then"},
        "conditions": [{"kind": "dine_in_only"}],
        "trust_label": "Per the restaurant's site, checked Dec 24",
        "sources": ["https://www.taquerialosmayassf.com/"],
        "last_checked": "2026-12-24"}],
    "attribution": "Venue data © OpenStreetMap contributors (ODbL), Overture Maps Foundation (notices: /llms.txt)."}


def _app_row(answer: dict) -> dict:
    d = answer["deals"][0]
    return {"title": d["title"], "when": d["when"]["text"], "conditions": d["conditions"], "checked": d["trust_label"],
            "source": d["sources"][0], "map_credit": answer["attribution"]}


def page_apps(inp: dict) -> tuple:
    """/guides/apps: for an app with its own screens, where the other guides are for an assistant or an agent."""
    from . import devsite as D, policy
    slug, _tag, _name, title, desc = GUIDES[0]
    show = lambda x: D.code(json.dumps(x, indent=2, ensure_ascii=False), "json")   # noqa: E731
    body = f"""<p class=crumbs><a href="/guides">Guides</a></p>
<h1>{D.e(title)}</h1>
<p class=lead>Deals API takes a US restaurant's name and location and returns the food deals, daily specials and happy
hours it knows there, each with when it is on and a link to the page it came from. It is free today, needs no key, and paid
apps can use it: the <a href="/terms#licence">terms</a> ask you to keep each deal's source link and the map data credit.</p>

<h2 id=flow>How it works</h2>
<p>This is for a date-night, travel or local app that already shows restaurants.</p>
<ol><li>Your app has a restaurant's name and coordinates.</li>
<li>Your server makes one call with both, and the time the person plans to go.</li>
<li>You get that restaurant's deals, with when each one is on and its source.</li>
<li>You show them beside the restaurant. If there is no known deal, you show nothing.</li></ol>
<p>Make the call from your server. One cached answer then serves all your users, and their IP addresses stay with you. Send
the restaurant's coordinates, not the person's.</p>

<h2 id=call>The call</h2>
{D.code(SAMPLES["apps-curl"], "sh")}
<ul>
<li><code>q</code> is the restaurant's name, written the way it writes it. Send only the name.</li>
<li><code>near</code> is the restaurant's own latitude and longitude.</li>
<li><code>at</code> is local time at the restaurant. In your app send an exact one, like <code>2026-12-29T18:00</code>. It can
be up to 14 days ahead.</li>
<li><code>radius_mi</code> keeps the answer to that spot, so you don't get another branch across town.</li>
</ul>
<p>The live API's answer on <time>{APP_READ}</time>, shortened to the first of five deals:</p>
{show(APP_ANSWER)}

<h2 id=python>Python</h2>
<p>No packages to install.</p>
{D.code(SAMPLES["apps-python"], "python")}

<h2 id=javascript>JavaScript on a server</h2>
<p>Node 18 or newer, no packages. Save it as <code>deals.mjs</code> and run <code>node deals.mjs</code>.</p>
{D.code(SAMPLES["apps-js"], "js")}
<p>Both print the same list. The first row:</p>
{show([_app_row(APP_ANSWER)])}

<h2 id=show>What to show</h2>
<p>Show each deal's title, its <code>when</code> text, its conditions and its source link. Keep the <code>when</code> text as
written. It tells people what the page leaves out, like "Mon, hours not listed". The list can hold deals for other days too, and
the same text names the day. Deal text comes from other people's pages, so escape it like any outside text.</p>
<p>The <code>match</code> field says what the name was read as:</p>
<table><thead><tr><th><code>match</code></th><th>Meaning</th><th>Show</th></tr></thead><tbody>
<tr><td><code>venue</code> or <code>brand</code>, with <code>deals</code></td><td>The restaurant or its chain, and its deals</td><td>The
deals</td></tr>
<tr><td><code>venue</code> or <code>brand</code>, no <code>deals</code></td><td>The name is known, no deal is</td><td>Nothing, or "No known
deal"</td></tr>
<tr><td><code>unknown</code>, or no <code>match</code></td><td>The name was not found there</td><td>Nothing</td></tr>
</tbody></table>
<p>Say "no known deal", not "no deals here". An answer
can carry a second list, <code>also</code>, with deals at other places nearby. Never show those as this restaurant's. The code
above leaves them out.</p>

<h2 id=limits>Caching and limits</h2>
<ul>
<li><strong>Cache:</strong> up to 24 hours, to serve the same question again. The code above does that, with the time as part
of the question.</li>
<li><strong>Names and positions from Google?</strong> Make the cache key Google's place ID and the time, not the name and coordinates
the code above uses. <a href="{G_RULES}">Google's policies</a>, read on <time>{PLACES_READ}</time>, let you store a place ID for as
long as you like. They limit cached coordinates to 30 days, and name saving business names as something not to do.</li>
<li><strong>Rate:</strong> 60 requests in a burst per IP address, refilled at one per second. All your users share your
server's address, so the cache matters.</li>
<li><strong>Over it:</strong> HTTP 429, with the seconds to wait in <code>Retry-After</code>. If the whole service is busy, HTTP 503.</li>
<li><strong>No uptime promise.</strong> Load the deal after the rest of your page, and leave it out if the call fails.</li>
</ul>
<p>Need more? Write to <a href="mailto:{D.SUPPORT}">{D.SUPPORT}</a>. All the numbers are on the <a href="/limits">limits page</a>.</p>

<h2 id=terms>What the terms ask</h2>
<p>The short version. The <a href="/terms">terms</a> themselves are what counts.</p>
<ul>
<li>Keep the source link with each deal you show.</li>
<li>Don't present a deal as confirmed when the answer says it is not. From {policy.TERMS_NEXT_EFFECTIVE} the terms also ask you
to keep the conditions and doubts the answer states.</li>
<li>Keep the map data credit with venue data. It is in the answer's <code>attribution</code> field.</li>
<li>Look a restaurant up when someone needs it. Don't sweep the map to copy the data, build your own deals database from it, or
sell it as data.</li>
<li>Don't put a name, an email address or anything else that identifies a person in the question.</li>
</ul>
<p>Credit to us isn't required, but a small "Deals from Deals API" credit with a link to <a href="/">dealsapi.dev</a> is
appreciated.</p>
<p>What is logged is on the <a href="/privacy">privacy page</a>.</p>

<h2 id=questions>Questions developers ask</h2>
<h3>Is there a free restaurant deals API?</h3>
<p>Yes, this one. Deals API is free today, with no key and no account, for restaurants and bars in the United States. The terms
say paid plans may come later.</p>
<h3>Can I use it in a paid app?</h3>
<p>Yes. The terms let you show its answers in your own app, and they don't exclude paid ones. You can't sell the data itself or
offer a service whose main value is a copy of it.</p>
<h3>How do I show happy hours for a restaurant?</h3>
<p>Make the same call. Happy hours come back in <code>deals</code> next to the food deals, with their days and hours in
<code>when.text</code>.</p>
<h3>Which restaurants does it know?</h3>
<p>US restaurants and bars, and the current offers of many chains. The <a href="/coverage">coverage page</a> gives, city by city,
the share of independent restaurant sites read and how many places have a deal.</p>
<h3>Can I store the deals in my database?</h3>
<p>You can cache an answer for up to 24 hours to serve the same question again. After that, ask again.</p>
<h3>Can my AI assistant use it too?</h3>
<p>Yes. It is also an MCP server, and one of the tools an AI assistant like Claude can use. The <a href="/guides">other
guides</a> show how to connect it.</p>

<h2 id=other>When another source fits better</h2>
<ul>
<li><strong>Reviews, ratings or photos:</strong> use a places or reviews API. There are none here. See
<a href="/guides/google-places">Deals API and Google Places</a>.</li>
<li><strong>Booking a table:</strong> use a reservation service. Deals API can't book anything.</li>
<li><strong>Coupons for shops, or online promo codes:</strong> use a coupon or affiliate feed. This is food and drink only.</li>
<li><strong>Restaurants outside the United States:</strong> not covered.</li>
<li><strong>Vouchers you sell or redeem:</strong> go to the restaurant or a voucher company. Deals API reports what a restaurant's
page says. It doesn't sell or guarantee the offer.</li>
</ul>
{D.invite_html()}"""
    path, name, _t, desc, body, ld = _page(slug, title, desc, body, D)
    return path, name, "Free restaurant deals API: show deals beside a restaurant", desc, body, ld


# Google's own pages, read on PLACES_READ: change a price or a rule below only after reading them again
PLACES_READ = "2026-12-25"
_G = "https://developers.google.com/maps/"
G_PRICES, G_FIELDS = _G + "billing-and-pricing/pricing", _G + "documentation/places/web-service/data-fields"
G_RULES, G_REFERENCE = _G + "documentation/places/web-service/policies", _G + "documentation/places/web-service/reference/rest/v1/places"


def page_places(inp: dict) -> tuple:
    """/guides/google-places: the two side by side, for a developer choosing. Google's facts come from Google's pages only."""
    from . import devsite as D
    slug, _tag, _name, title, desc = GUIDES[1]
    body = f"""<p class=crumbs><a href="/guides">Guides</a></p>
<h1>{D.e(title)}</h1>
<p class=lead>Google Places tells you about the place: where it is, when it opens, what it looks like and what people think of it.
Deals API tells you what's on offer there: the food deal, the daily special or the happy hour, when it is on, and a link to the
page it came from. An app that shows restaurants may well want both.</p>

<h2 id=which>Which one for what</h2>
<table><thead><tr><th>You need</th><th>Use</th></tr></thead><tbody>
<tr><td>To find a place, its address and its position</td><td>Google Places</td></tr>
<tr><td>Opening hours, photos, ratings, reviews</td><td>Google Places</td></tr>
<tr><td>Places outside the United States</td><td>Google Places</td></tr>
<tr><td>The food deals and daily specials at a US restaurant</td><td>Deals API</td></tr>
<tr><td>Which deals are on near here, Tuesday at 6</td><td>Deals API</td></tr>
</tbody></table>
<p>Google Places knows far more places than Deals API has deals for. If we have none for a restaurant, the answer says no deal
is known.</p>
<p><strong>Happy hours are in both, differently.</strong> Google has a <a href="{G_REFERENCE}">happy hour type</a> among its
secondary opening hours, so it can tell you the times. Its reference lists no field for the offer itself. Deals API gives you the
offer, with the price when the restaurant's page states one.</p>

<h2 id=cost>What they cost</h2>
<p>Deals API is free today, with no key. The <a href="/limits">limits</a> are 60 requests in a burst per IP address, refilled at
one per second.</p>
<p>Google charges by request, and the fields you ask for set the price. These are its US dollar list prices for the first paid
tier, from <a href="{G_PRICES}">Google's price list</a>, read on <time>{PLACES_READ}</time>:</p>
<table><thead><tr><th>Request</th><th>Free each month</th><th>Then, per 1,000</th></tr></thead><tbody>
<tr><td>Place Details Essentials (address and position)</td><td>10,000</td><td>$5.00</td></tr>
<tr><td>Place Details Pro (with the name)</td><td>5,000</td><td>$17.00</td></tr>
<tr><td>Place Details Enterprise (with opening hours or rating)</td><td>1,000</td><td>$20.00</td></tr>
<tr><td>Place Details Enterprise + Atmosphere (with reviews)</td><td>1,000</td><td>$25.00</td></tr>
<tr><td>Text Search Pro</td><td>5,000</td><td>$32.00</td></tr>
<tr><td>Place Details Photos</td><td>1,000</td><td>$7.00</td></tr>
</tbody></table>
<p>Higher volumes cost less, and India has its own list. Which field falls in which row is on <a href="{G_FIELDS}">Google's field list</a>.</p>

<h2 id=both>Using both</h2>
<ol><li>Your app knows the restaurant's name and position.</li>
<li>Google Places fills in hours, photos and reviews.</li>
<li>Deals API fills in the deals, with one call from your server:</li></ol>
{D.code(SAMPLES["places-curl"], "sh")}
<p>The full code, and what to show when no deal is known, is in
<a href="/guides/apps">Show deals beside a restaurant in your app</a>.</p>
<p>Show the two apart, each with its own credit. <a href="{G_RULES}">Google's policies</a> ask you to keep its content visually
distinct from other content and credited to Google Maps. Photos and reviews also need their author's credit, and if you show
the results on a map, it has to be a Google Map.</p>
<p>Google also limits what you may store. You can keep a place ID for as long as you like. You can cache a latitude and longitude
for up to 30 days, then you must delete them. Its policies name saving business names, addresses or reviews as something not to do. If your names and positions come from Google, read its terms before you store them
or send them to another service, ours included.</p>
<p>Google Places is Google's product. We have no connection with Google.</p>
{D.invite_html()}"""
    return _page(slug, title, desc, body, D)


OWN = {"apps": page_apps, "google-places": page_places}      # guides with a page of their own; the rest are clients and SDKs


def _guide_fn(slug: str, title: str, desc: str):
    if slug in OWN:
        return OWN[slug]

    def fn(inp: dict) -> tuple:
        from . import devsite as D   # devsite imports this module
        body = (f'<p class=crumbs><a href="/guides">Guides</a></p>\n<h1>{D.e(title)}</h1>\n<p class=lead>{GETS}</p>\n'
                + _setup(slug, D) + _example(inp, D) + _limits(D) + _report_line() + D.invite_html())
        return _page(slug, title, desc, body, D)
    return fn


def page_index(inp: dict) -> tuple:
    from . import devsite as D
    items = "".join(f'<li><a href="/guides/{slug}">{D.e(title)}</a></li>' for slug, _t, _n, title, _d in GUIDES)
    body = (f"<h1>Integration guides</h1>\n<p class=lead>{GETS}</p>\n<ul>{items}</ul>\n"
            '<p>Another client? The <a href="/quickstart">quickstart</a> covers any MCP client and plain HTTP.</p>\n' + D.invite_html())
    return _page("", "Deals API integration guides", "How to add the free Deals API (restaurant and bar deals by "
                 "location) to Claude, ChatGPT, Cursor, VS Code, the OpenAI Agents SDK, LangChain or your own code.",
                 body, D)


PAGES = [page_index] + [_guide_fn(slug, title, desc) for slug, _tag, _name, title, desc in GUIDES]


def llms_md(site: str) -> str:
    """The Guides section of llms.txt."""
    return "## Integration guides\n\n" + "".join(f"- [{name}]({site}/guides/{slug}): {title}\n"
                                                 for slug, _tag, name, title, _d in GUIDES)
