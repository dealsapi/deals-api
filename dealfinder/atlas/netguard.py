"""Store-only guard (2026-11-27; docs/DECISIONS.md "Store-only jobs cannot reach the network").

A job documented as store-only (`jobs rolling-rebuild`, `drop-non-us`, `tiers --no-fetch`, `housekeep`, `repair-*`,
`refresh-status`, `deal-override`, `repoint-dead` ...; jobs.STORE_ONLY) works from the graph alone. The live operator
saw `jobs rolling-rebuild` try about 100 Nominatim lookups per process (blocked that time): a code path inside ingest
asked for an area name. Fixing that path is not enough on its own; the next such path would go unseen until a run
with the network up. So these jobs run inside `store_only()`: for its duration every way this process opens a
connection or resolves a host (socket.socket.connect / connect_ex, socket.create_connection, socket.getaddrinfo, which
urllib, httpx and asyncio all go through), every model call (dealfinder.llm.run) and every subprocess of a networked
tool (claude, uvx, curl, wget) raises NetworkForbidden instead. Callers that already catch network errors (they all
fall back to the stored data) carry on; tests/atlas/test_store_only.py fails if any of these jobs tries.

allow_llm=True (`rolling-rebuild --apply --classify`, `page-set --ask` and `catch-up`, which ask the model by design) leaves dealfinder.llm.run
and the `claude` subprocess alone; this process still opens no socket.

(review of #79) Also refused: socket.gethostbyname / gethostbyname_ex / gethostbyaddr (host lookups that do not go
through getaddrinfo), sendto / sendmsg on an internet socket (UDP needs no connect), os.system and os.posix_spawn[p],
and a networked tool anywhere in a command line, not only as its first word (`sh -c "claude -p"`, `env claude`,
`cd x && curl ...`). Not covered, by design: a child Python process (it does not inherit the patches; no store-only
job starts one), the private `_socket` module, ctypes. The OS sandbox (`sandbox-exec ... (deny network*)`, see
docs/DECISIONS.md "Review of #79") is the outer guard for a hand run that must not touch the network.

No network, no writes. Nesting is fine (the outermost restores)."""
from __future__ import annotations

import contextlib
import os
import re
import socket
import subprocess
import threading

_LOCK = threading.Lock()
_DEPTH = {"n": 0, "saved": None, "job": None, "allow_llm": False}
TOOLS = ("claude", "uvx", "curl", "wget")


class NetworkForbidden(OSError):
    """A store-only job tried to reach the network (or a model)."""


def active() -> str | None:
    """The store-only job in force in this process, or None."""
    return _DEPTH["job"] if _DEPTH["n"] else None


def llm_allowed() -> bool:
    return not _DEPTH["n"] or bool(_DEPTH["allow_llm"])


def check_llm(what: str = "a model call") -> None:
    """Raise NetworkForbidden when a store-only job is in force and model calls are not allowed."""
    if not llm_allowed():
        raise NetworkForbidden(f"{what} inside the store-only job `{_DEPTH['job']}`")


def _deny(kind: str):
    def f(*a, **k):
        tgt = a[1] if kind == "connect" and len(a) > 1 else (a[0] if a else k)
        raise NetworkForbidden(f"{kind} {str(tgt)[:80]} inside the store-only job `{_DEPTH['job']}`")
    return f


_SPLIT = re.compile(r"[\s;&|()<>`'\"=]+")
_PATCHED = ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "sendto"),
            (socket.socket, "sendmsg"), (socket, "create_connection"), (socket, "getaddrinfo"),
            (socket, "gethostbyname"), (socket, "gethostbyname_ex"), (socket, "gethostbyaddr"),
            (subprocess.Popen, "__init__"), (os, "system"), (os, "posix_spawn"), (os, "posix_spawnp"))


def tool_in(args) -> str | None:
    """The networked tool (TOOLS) named anywhere in a command line (a string, bytes or an argv list; shell strings
    are split on blanks and shell punctuation), or None. Pure."""
    parts = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args or [])
    for p in parts:
        for tok in _SPLIT.split(os.fsdecode(p) if isinstance(p, (bytes, os.PathLike)) else str(p)):
            name = os.path.basename(tok)
            if name in TOOLS:
                return name
    return None


def _refuse_tool(args) -> None:
    name = tool_in(args)
    if name and not (name == "claude" and _DEPTH["allow_llm"]):
        raise NetworkForbidden(f"subprocess {name} inside the store-only job `{_DEPTH['job']}`")


@contextlib.contextmanager
def store_only(job: str, allow_llm: bool = False):
    """Run the block with no network for this process (see the module doc)."""
    with _LOCK:
        if _DEPTH["n"] == 0:
            _DEPTH["saved"] = tuple(getattr(o, a, None) for o, a in _PATCHED)
            orig_popen, orig_system = subprocess.Popen.__init__, os.system
            orig_spawn, orig_spawnp = getattr(os, "posix_spawn", None), getattr(os, "posix_spawnp", None)
            orig_sendto, orig_sendmsg = socket.socket.sendto, socket.socket.sendmsg

            def popen(self, args, *a, **k):
                _refuse_tool(args)
                return orig_popen(self, args, *a, **k)

            def system(cmd):
                _refuse_tool(cmd)
                return orig_system(cmd)

            def spawn(orig):
                def f(path, argv, *a, **k):
                    _refuse_tool([path] + list(argv or []))
                    return orig(path, argv, *a, **k)
                return f

            def inet_only(orig, kind):
                def f(self, *a, **k):
                    if self.family in (socket.AF_INET, socket.AF_INET6):
                        raise NetworkForbidden(f"{kind} inside the store-only job `{_DEPTH['job']}`")
                    return orig(self, *a, **k)
                return f
            socket.socket.connect = _deny("connect")
            socket.socket.connect_ex = _deny("connect")
            socket.socket.sendto = inet_only(orig_sendto, "sendto")
            socket.socket.sendmsg = inet_only(orig_sendmsg, "sendmsg")
            socket.create_connection = _deny("create_connection")
            for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
                setattr(socket, name, _deny(name))
            subprocess.Popen.__init__ = popen
            os.system = system
            if orig_spawn:
                os.posix_spawn = spawn(orig_spawn)
            if orig_spawnp:
                os.posix_spawnp = spawn(orig_spawnp)
            _DEPTH["job"], _DEPTH["allow_llm"] = job, allow_llm
        _DEPTH["n"] += 1
    try:
        yield
    finally:
        with _LOCK:
            _DEPTH["n"] -= 1
            if _DEPTH["n"] == 0:
                for (o, a), v in zip(_PATCHED, _DEPTH["saved"]):
                    if v is not None:
                        setattr(o, a, v)
                _DEPTH["saved"], _DEPTH["job"], _DEPTH["allow_llm"] = None, None, False
