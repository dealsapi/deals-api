"""PDFs are read in a sandbox (dealfinder/atlas/pdf_sandbox.py). The real profile, with Python in pdftotext's place to
try what a PDF that took it over would. Local only; macOS only.

    .venv/bin/python tests/atlas/test_pdf_sandbox.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import asyncio
import contextlib
import io
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, pdf_sandbox as P, screen, verify  # noqa: E402

PY = os.path.join(sys.base_prefix, "Resources/Python.app/Contents/MacOS/Python")      # (bin/python starts this one)
PY = os.path.realpath(PY if os.path.exists(PY) else sys.executable)


def inside(code):
    return P._run([*P._command(PY), "-I", "-S", "-c", code], b"the input")


def test_it_reads_its_input_and_nothing_else():
    secret = Path(tempfile.mkdtemp()) / "secret"
    secret.write_text("secret")
    tcp, udp = socket.create_server(("127.0.0.1", 0)), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    code = f"""
import os, socket, sys
print(sys.stdin.read())
def tcp(): socket.create_connection(("127.0.0.1", {tcp.getsockname()[1]}), 2)
def udp(): socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", {udp.getsockname()[1]}))
def listen(): socket.create_server(("127.0.0.1", 0))
tries = dict(tcp=tcp, udp=udp, listen=listen, read=lambda: open({str(secret)!r}).read(),
             home=lambda: os.listdir({str(Path.home())!r}), code=lambda: open({__file__!r}).read(), passwd=lambda: open("/etc/passwd").read(),
             stat=lambda: os.stat({str(secret)!r}), write=lambda: open({str(secret)!r} + "2", "w"), tmp=lambda: open("/tmp/pdf-sandbox-test", "w"),
             shell=lambda: os.execv("/bin/sh", ["sh", "-c", "echo out"]), ps=lambda: os.posix_spawn("/bin/ps", ["ps"], {{}}),
             fork=os.fork, signal=lambda: os.kill({os.getpid()}, 0))
for n, f in tries.items():
    try:
        f()
        print("DID", n)
    except OSError:
        pass
print("end")
"""
    rc, out, err = inside(code)
    assert (rc, out.decode()) == (0, "the input\nend\n"), (rc, out, err)
    # a name lookup ends the process itself (macOS stops it): no answer either way
    assert inside("import socket; print('up', flush=True); socket.getaddrinfo('example.com', 80); print('looked up')")[:2] == (-signal.SIGTRAP, b"up\n")


def test_it_learns_nothing_of_other_processes():
    other = subprocess.Popen([PY, "-c", "import time; time.sleep(60)", "other-argument"], env={"TOKEN": "other-secret"})
    code = f"""
import os
os.uname = lambda: type("U", (), {{"release": "25.0"}})        # ctypes asks for it at import, and the sandbox refuses it
import ctypes
c = ctypes.CDLL(None)
def sysctl(*mib):
    b, n = ctypes.create_string_buffer(1_000_000), ctypes.c_size_t(1_000_000)
    return b.raw[:n.value] if c.sysctl((ctypes.c_int * len(mib))(*mib), len(mib), b, ctypes.byref(n), None, 0) == 0 else b""
b = ctypes.create_string_buffer(4096)
for m in (49, 38):
    d = sysctl(1, m, {other.pid})
    print(b"other-argument" in d, b"other-secret" in d)
print(len(sysctl(1, 14, 0, 0)) > 0, c.proc_pidpath({other.pid}, b, 4096) > 0, c.proc_listpids(1, 0, b, 4096) > 0)
"""
    try:
        time.sleep(0.5)
        out = subprocess.run([PY, "-I", "-S", "-c", code], capture_output=True, text=True).stdout
        assert out == "True True\nTrue True\nTrue True True\n", out         # the same questions are answered outside it
        rc, out, err = inside(code)
        assert (rc, out.decode()) == (0, "False False\nFalse False\nFalse False False\n"), (rc, out, err)
    finally:
        other.kill()
        other.wait()


def test_time_memory_and_output_are_limited():
    real = P.TIME_S, P.WAIT_S, P.MEMORY
    try:
        P.TIME_S = 1.0
        assert inside("while True: pass")[0] == -signal.SIGXCPU      # the PDF's own doing, before our clock runs out
        P.WAIT_S = 1.0
        t = time.monotonic()
        assert inside("import time; time.sleep(30)")[0] == "time" and time.monotonic() - t < 5
        P.TIME_S, P.WAIT_S, P.MEMORY = 20.0, 30.0, 100 * 1024 * 1024
        assert inside("x = []\nwhile len(x) < 200: x.append(bytearray(b'a' * 5_000_000))")[0] == "memory"
        assert inside("print('small')")[:2] == (0, b"small\n")
        rc, out, _ = inside("import sys\nwhile True: sys.stdout.write('a' * 100_000)")
        assert rc != 0 and len(out) <= P.OUTPUT, (rc, len(out))
    finally:
        P.TIME_S, P.WAIT_S, P.MEMORY = real


def test_no_sandbox_means_no_pdf_and_it_is_said_once():
    ran, said, real, which = [], io.StringIO(), P._command, shutil.which
    P._said.clear()
    P._starts.cache_clear()
    P._command = lambda tool: ["/bin/sh", "-c", "echo sandbox_apply: refused by $$ >&2; exit 71", "sh"]
    shutil.which = lambda n: ran.append(n) or "/usr/bin/true"
    try:
        with contextlib.redirect_stderr(said):
            assert P.pdf_tool() is None and verify.pdf_text(b"%PDF-1.4 x") is None
            shutil.which = lambda n: None
            assert P.pdf_tool() is None and verify.pdf_text(b"%PDF-1.4 x") is None
        first, second = said.getvalue().splitlines()            # (each message names a process: once per tool all the same)
        assert "does not start (71): sandbox_apply: refused" in first and "not installed" in second and set(ran) == {"pdftotext"}, (said.getvalue(), ran)
    finally:
        P._command, shutil.which = real, which
        P._said.clear()
        P._starts.cache_clear()
    nested = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", sys.executable, "-c",
                             "import sys; sys.path.insert(0, sys.argv[1])\nfrom dealfinder.atlas import pdf_sandbox as P\n"
                             "print(P.pdf_tool(), repr(P.pdf_text(b'%PDF-1.4 x')))", str(Path(__file__).resolve().parents[2])],
                            capture_output=True, text=True)
    assert nested.stdout == "None None\n", nested
    assert nested.stderr.count("!! PDF: not read") == 1, nested.stderr


def test_a_site_whose_networks_day_ends_halfway_gets_no_verdict():
    """(2026-12-26) the home page came, its linked page or its sitemap was not sent (livefetch.net_waits): not 'read,
    nothing posted'."""
    home = "<html><body><h1>Vee Bar</h1><p>Welcome to the neighborhood, come and see us.</p>%s</body></html>"
    link = "<a href='/happy-hour'>Happy Hour</a>"

    async def get(u, deadline):
        p = verify._P(u, 200 if u.endswith("/") else 0, home % link if u.endswith("/") else "", error=None if u.endswith("/") else "timeout")
        p.own_wait = bool(p.error)
        return p
    real = lf.net_waits
    try:
        for full, verdict, link in ((True, None, link), (False, "no_offers", link), (True, None, ""), (False, "no_offers", "")):
            lf.net_waits = lambda url, net=None: full
            r = asyncio.run(discover._sweep_site(get, {"url": "https://vee.test/", "venues": [{"venue_id": "v", "name": "Vee Bar"}]}, {},
                                                 asyncio.Semaphore(1), time.monotonic() + 20, None, []))
            assert bool(r.get("own_wait")) is full and screen.reason_of(r, 0) == verdict, (full, link, r)
    finally:
        lf.net_waits = real


def test_a_reader_of_ours_that_does_not_run_is_our_own_wait():
    """The home page is a PDF, or only its linked menu is: no verdict on the site, unless the PDF itself gives no text."""
    pdf = b"%PDF-1.4 x"
    home = b"<html><body><h1>Vee Bar</h1><p>Welcome to the neighborhood, come and see us.</p><a href='/happy-hour.pdf'>Happy Hour Menu</a></body></html>"

    def answer(request):
        path = request.url.path
        if path == "/robots.txt":
            return lf.httpx.Response(404)
        return lf.httpx.Response(200, content=home, headers={"content-type": "text/html"}) if path == "/" and request.url.host == "page.test" else \
            lf.httpx.Response(200, content=slowly() if slow else pdf, headers={"content-type": "application/pdf"})

    async def slowly():
        yield pdf
        await asyncio.sleep(0.4)
        yield b"the rest"

    async def read(host, pdf_s=20.0):
        async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(answer)) as c:
            async def get(u, deadline):
                return await verify._get(c, lf, u, min(deadline, time.monotonic() + pdf_s), cache=False)
            return await discover._sweep_site(get, {"url": f"https://{host}/", "venues": [{"venue_id": "v", "name": "Vee Bar"}]}, {},
                                              asyncio.Semaphore(1), time.monotonic() + 20, None, [])
    gap, lf.GAP_S, slow = lf.GAP_S, 0.0, False
    try:
        for text, tool, waits in ((None, "/x", True), (None, None, True), ("", "/x", False)):
            verify.pdf_text, verify.pdf_tool = (lambda data, t=text: t), (lambda t=tool: t)
            for host in ("menu.test", "page.test"):
                r = asyncio.run(read(host))
                assert bool(r.get("own_wait")) is waits and screen.reason_of(r, 0) == (None if waits else "unreadable"), (text, tool, host, r)
        # our own deadline in the middle of the download: a failed read, counted and asked again (screen.AGAIN_D)
        slow, verify.pdf_text, verify.pdf_tool = True, lambda data: "", lambda: "/x"
        for host in ("menu.test", "page.test"):
            r = asyncio.run(read(host, 0.3))
            assert r["code"] == "f" and "cut off" in r["error"] and not r.get("own_wait") and screen.reason_of(r, 0) is None, (host, r)
            r = asyncio.run(read(host))
            assert screen.reason_of(r, 0) == "unreadable", (host, r)          # the whole PDF came, and holds no text
        verify.pdf_text = lambda data: "Happy hour, tacos $3. " * 20
        async def one():
            async with lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(answer)) as c:
                return await verify._get(c, lf, "https://menu.test/", time.monotonic() + 0.3, cache=False)
        p = asyncio.run(one())
        assert p.status == 200 and "tacos" in p.text and p.cut, "what came is read, and marked as not the whole page"
    finally:
        lf.GAP_S, verify.pdf_text, verify.pdf_tool = gap, P.pdf_text, P.pdf_tool
    assert screen.reason_of({"code": "d", "own_wait": True}, 0) is None and screen.reason_of({"code": "d", "own_wait": True}, 1) == "offers"


if __name__ == "__main__":
    if sys.platform != "darwin":
        print("skipped: sandbox-exec is macOS only")
        sys.exit(0)
    for n, f in [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]:
        f()
        print("PASS", n, flush=True)
