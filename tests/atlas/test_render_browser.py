"""The crawler's real browser (dealfinder/atlas/render.py): its own sandbox is on, and it reaches public addresses only,
whatever a page or its name server tries. Local servers and a local name server only; nothing leaves this Mac.
"Public" here is ::1, where the test site is; 127.0.0.1 on the same port stands for everything it must not reach.

    .venv/bin/python tests/atlas/test_render_browser.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import http.server
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import render  # noqa: E402

SEEN, PRIVATE, LOOKUPS = [], [], []


class Site(http.server.ThreadingHTTPServer):
    address_family, daemon_threads = socket.AF_INET6, True


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        SEEN.append((self.headers.get("host", "").split(":")[0], self.path))
        to = {"/hop": f"http://turn.example:{PORT}/x", "/hop-ip": f"http://127.0.0.1:{PORT}/x"}.get(self.path)
        self.send_response(302 if to else 200)
        if to:
            self.send_header("location", to)
        body = HTML.replace("PORT", str(PORT)).encode() if self.path == "/hh" else b"happy hour 4-7pm"
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *a):
        pass


# every way out a page has: its own name again, other names, redirects, addresses, sockets, WebRTC, WebTransport, hints
HTML = """<html><head><link rel=preconnect href="http://127.0.0.1:PORT"><link rel=preconnect href="http://turn.example:PORT">
<link rel=dns-prefetch href="//turn.example"></head><body><div id=out></div><script>
const say = t => document.getElementById("out").append(t + " ");
const get = (u, o) => fetch(u, o).then(r => r.text()).then(t => say("got " + u + " " + t)).catch(() => say("failed " + u));
(async () => {
  await get("/deals");
  for (const u of ["http://turn.example:PORT/1", "http://turn.example:PORT/2", "/hop", "/hop-ip", "http://mapped.example:PORT/",
                   "http://lan6.example:PORT/", "http://127.0.0.1:PORT/", "http://[::ffff:127.0.0.1]:PORT/"]) await get(u, {mode: "no-cors"});
  await get("http://turn.example:PORT/post", {method: "POST", mode: "no-cors", body: "x"});
  say("all asked");
})();
for (const h of ["127.0.0.1", "turn.example", "lan.example"]) {
  try { new WebSocket("ws://" + h + ":PORT/"); } catch (e) {}
  try { new WebTransport("https://" + h + ":PORT/"); } catch (e) {}
}
const pc = new RTCPeerConnection({iceServers: [{urls: ["stun:127.0.0.1:PORT", "stun:lan.example:PORT"]},
  {urls: ["turn:127.0.0.1:PORT?transport=tcp", "turn:127.0.0.1:PORT"], username: "u", credential: "p"}]});
pc.createDataChannel("x"); pc.createOffer().then(o => pc.setLocalDescription(o));
</script></body></html>"""


def names(real):
    """The name server: turn.example says public and private by turns, as one that rebinds."""
    fixed = {"venue.example": "::1", "lan.example": "127.0.0.1", "lan6.example": "fd00::1", "mapped.example": "::ffff:127.0.0.1"}

    def getaddrinfo(host, port, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else host
        if not str(h).endswith(".example"):
            return real(host, port, *a, **kw)
        LOOKUPS.append(h)
        ip = fixed.get(h) or ("::1", "127.0.0.1")[LOOKUPS.count(h) % 2]
        v6 = ":" in ip
        return [(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0) if v6 else (ip, port))]
    return getaddrinfo


def watch_private(kind):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", PORT))
    if kind == socket.SOCK_STREAM:
        s.listen(16)

    def loop():
        while True:
            got = s.accept() if kind == socket.SOCK_STREAM else s.recvfrom(2048)
            PRIVATE.append((kind.name, got[1]))
            if kind == socket.SOCK_STREAM:
                got[0].close()
    threading.Thread(target=loop, daemon=True).start()


def family_args():
    """The command lines of every process under this one."""
    rows = [ln.split(None, 2) for ln in subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,args="], capture_output=True,
                                                       text=True).stdout.splitlines()]
    mine, out = {str(os.getpid())}, []
    while new := [r for r in rows if len(r) == 3 and r[1] in mine and r[0] not in mine]:
        mine |= {r[0] for r in new}
        out += [r[2] for r in new]
    return out


def test_the_browser_is_sandboxed_and_reaches_public_addresses_only():
    robots = lf.Robots()
    robots.parse(["User-agent: *", "Allow: /"])
    for h in ("venue", "turn", "lan", "lan6", "mapped"):
        lf.CACHE.robots[f"{h}.example"] = (time.time(), robots)
    real_names, real_ip, real_ports = socket.getaddrinfo, lf.reachable_ip, lf.PORTS
    socket.getaddrinfo, lf.reachable_ip = names(real_names), lambda ip: ip == "::1" or real_ip(ip)
    lf.PORTS = {PORT}
    try:
        with render.Renderer() as r:
            page = r._browser.new_page()
            args = [a for a in family_args() if "headless" in a]
            assert args and not [a for a in args if "--no-sandbox" in a], args
            assert [a for a in args if "--type=renderer" in a and "--seatbelt-client" in a], args
            page.close()
            out = r.render(f"http://venue.example:{PORT}/hh", 60)
    finally:
        socket.getaddrinfo, lf.reachable_ip, lf.PORTS = real_names, real_ip, real_ports
    html = out["html"]
    assert html and "got /deals happy hour" in html and "all asked" in html, (out, SEEN)
    assert not PRIVATE, ("a private address was reached", PRIVATE)
    assert ("turn.example", "/1") in SEEN or ("turn.example", "/2") in SEEN or ("turn.example", "/x") in SEEN, \
        ("the public answer of the same name works, or this proves nothing", SEEN)
    assert LOOKUPS.count("turn.example") > 4 and "mapped.example" in LOOKUPS and "lan6.example" in LOOKUPS, LOOKUPS


def test_a_browser_that_cannot_start_is_said_and_never_started_without_its_sandbox():
    from playwright.sync_api import BrowserType
    asked, real = [], BrowserType.launch

    def launch(self, **kw):
        asked.append(kw)
        raise RuntimeError("no sandbox here")
    BrowserType.launch = launch
    got, res = {"u": {"status": 200, "text": "<html><body><script>x</script></body></html>"}}, {}
    try:
        assert render.upgrade(got, {"u"}, res) == 0
    finally:
        BrowserType.launch = real
    assert [k["chromium_sandbox"] for k in asked] == [True] and "no sandbox here" in res["render"]["error"], (asked, res)


if __name__ == "__main__":
    try:
        import playwright  # noqa: F401
    except ImportError:
        print("skipped: no playwright here")
        sys.exit(0)
    site = Site(("::1", 0), Page)
    PORT = site.server_address[1]
    threading.Thread(target=site.serve_forever, daemon=True).start()
    watch_private(socket.SOCK_STREAM)
    watch_private(socket.SOCK_DGRAM)
    for n, f in [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]:
        f()
        print("PASS", n, flush=True)
