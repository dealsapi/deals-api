"""Integration guides on dealsapi.dev: /guides and one page per client or SDK. devsite.write_pages renders them.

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

SAMPLES = {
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


def _guide_fn(slug: str, title: str, desc: str):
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
