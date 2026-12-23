"""One server process under ops/public_supervisor.py: it can warm up beside the running server, take over the public
port when told to, and leave without cutting off a request (docs/DECISIONS.md 2026-12-21 "The public API switches
servers without a gap").

The supervisor binds the public port once and hands every server the same listening socket, so the port is open whoever
answers. It starts this process with two inherited sockets and a pipe on stdin:

  ATLAS_PUBLIC_FD    the public listening socket. Not accepted from until "accept" arrives
  ATLAS_PRIVATE_FD   a loopback socket of this process alone, served from the start: the supervisor's checks go here
  stdin              line 1: JSON {"here_secret": ...} (the key of `here` handles, dealfinder/here.py, the same for
                     every server the supervisor starts, so a handle outlives a switch; on the pipe, not in the
                     environment or arguments, where `ps` shows it). Then one word a line:
                       accept   start taking connections from the public socket
                       drain    stop taking them, finish the open ones (each answer says `Connection: close`), exit
                     End of file means the supervisor is gone: drain briefly and exit, launchd starts both again

GET /healthz on the private socket only (on the public one it is an ordinary unknown path) returns the state: warm-up
(off / warming / ready / failed, cells done of total), accepting, draining, open connections, and waiting_s: how long
the longest-waiting ask has gone with nothing on its path answered 200 meanwhile (near 0 on a busy server, growing on a stuck
one). It comes from the event loop and is not held to the connection limit, so a full server still says how it is.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time

DRAIN_S = 45.0                  # open connections get this long; idle ones close themselves within 5-10 s
ORPHAN_DRAIN_S = 5.0            # ... when the supervisor is gone or stopping


def enabled(env=os.environ) -> bool:
    return bool(env.get("ATLAS_PUBLIC_FD") and env.get("ATLAS_PRIVATE_FD"))


def _warm_state() -> dict:
    try:
        from .atlas import search
        return dict(search.WARM_STATE)
    except Exception:  # noqa: BLE001 - serve.start_atlas already said why; the asks then fail the supervisor's checks
        return {"state": "failed", "cells": 0, "total": 0}


def run(app, opts: dict) -> None:
    import uvicorn

    public = socket.socket(fileno=int(os.environ["ATLAS_PUBLIC_FD"]))
    private = socket.socket(fileno=int(os.environ["ATLAS_PRIVATE_FD"]))
    private_port = private.getsockname()[1]
    for s in (public, private):
        os.set_inheritable(s.fileno(), False)       # not the graph workers'
    first = json.loads(sys.stdin.readline() or "{}")
    if first.get("here_secret"):
        from . import here
        here._KEY = str(first["here_secret"]).encode()
    state = {"accepting": False, "draining": False}
    limit = opts.pop("limit_concurrency", None)      # kept by outer() below: uvicorn's own would refuse /healthz too
    waiting: dict[object, list] = {}                 # asks read in full and not answered yet: [path, waiting since]

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            loop = asyncio.get_running_loop()
            threading.Thread(target=self._control, args=(loop,), name="handover", daemon=True).start()

        def _control(self, loop) -> None:
            def post(coro):
                try:
                    asyncio.run_coroutine_threadsafe(coro, loop).add_done_callback(
                        lambda f: f.cancelled() or f.exception() is None
                        or print(f"handover: {f.exception()!r}", file=sys.stderr))
                except RuntimeError:                 # the loop is closed: already on the way out
                    coro.close()
            for line in sys.stdin:
                word = line.split()
                if word[:1] == ["accept"]:
                    post(self.accept())
                elif word[:1] == ["drain"]:
                    post(self.drain(float(word[1]) if len(word) > 1 else DRAIN_S))
            post(self.drain(ORPHAN_DRAIN_S))

        async def accept(self):
            if state["accepting"] or state["draining"]:
                return
            cfg = self.config
            srv = await asyncio.get_running_loop().create_server(      # as uvicorn.Server.startup makes its own
                lambda: cfg.http_protocol_class(config=cfg, server_state=self.server_state,
                                                app_state=self.lifespan.state),
                sock=public, backlog=cfg.backlog)
            self.public_server = srv
            self.servers.append(srv)
            state["accepting"] = True

        async def drain(self, limit_s: float):
            if state["draining"]:
                return
            state["draining"] = True
            if state["accepting"]:
                self.public_server.close()          # this process's copy; the socket itself stays open in the others
                state["accepting"] = False
            else:
                public.close()
            # Idle keep-alive connections are left to their own 5 s timer rather than closed here: a request may already
            # be in the socket's buffer, and closing on it would lose it.
            end, quiet = time.monotonic() + limit_s, 0
            while time.monotonic() < end and quiet < 3:
                await asyncio.sleep(0.1)
                quiet = 0 if self.server_state.connections or self.server_state.tasks else quiet + 1
            self.should_exit = True

    async def outer(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        if scope.get("path") == "/healthz" and (scope.get("server") or ("", 0))[1] == private_port:
            now = time.monotonic()
            body = json.dumps({"pid": os.getpid(), "warm": _warm_state(), **state,
                               "waiting_s": round(now - min((w[1] for w in waiting.values()), default=now), 1),
                               "connections": len(server.server_state.connections)}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                (b"connection", b"close")]})
            return await send({"type": "http.response.body", "body": body})

        if limit and max(len(server.server_state.connections), len(server.server_state.tasks)) >= limit:
            await send({"type": "http.response.start", "status": 503, "headers": [
                (b"content-type", b"text/plain; charset=utf-8"), (b"content-length", b"19"), (b"connection", b"close")]})
            return await send({"type": "http.response.body", "body": b"Service Unavailable"})
        ask, path, answered = object(), scope.get("path"), False

        async def reading():
            msg = await receive()
            # a caller who never finishes sending is not an ask that waits
            if msg["type"] == "http.request" and not msg.get("more_body") and not answered:
                waiting.setdefault(ask, [path, time.monotonic()])
            return msg

        async def closing(msg):
            nonlocal answered
            if msg["type"] == "http.response.start":
                answered = True
                waiting.pop(ask, None)
                if msg["status"] == 200:
                    for w in waiting.values():
                        if w[0] == path:
                            w[1] = time.monotonic()
                if state["draining"]:
                    msg = {**msg, "headers": [*(msg.get("headers") or []), (b"connection", b"close")]}
            await send(msg)
        if scope.get("method") in ("GET", "HEAD"):
            waiting[ask] = [path, time.monotonic()]
        try:
            await app(scope, reading, closing)
        finally:
            waiting.pop(ask, None)

    server = Server(uvicorn.Config(outer, timeout_graceful_shutdown=15, **opts))
    server.run(sockets=[private])
