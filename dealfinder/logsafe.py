"""What the server may write to its log about a failure (2026-12-22; docs/DECISIONS.md "Logs hold no request URLs or typed
words"). An exception's message can quote what the caller sent ("could not convert string to float: 'tacos near ...'"),
and the privacy page says positions and typed words are not kept, so the log gets the type and the place in the code."""
from __future__ import annotations

import logging
import os
import traceback


def brief(e: BaseException) -> str:
    """'ValueError at search.py:123', plus the fixed code of a database or system error; never the message."""
    tb = traceback.extract_tb(e.__traceback__)
    code = getattr(e, "sqlite_errorname", None) or (os.strerror(e.errno) if isinstance(e, OSError) and
                                                    isinstance(e.errno, int) else None)
    return (type(e).__name__ + (f" ({code})" if code else "")
            + (f" at {os.path.basename(tb[-1].filename)}:{tb[-1].lineno}" if tb else ""))


def trace(e: BaseException | None) -> str:
    """The traceback's frames, oldest cause first, without any exception's message."""
    chain: list[BaseException] = []
    while e is not None and e not in chain:
        chain.append(e)
        e = e.__cause__ or e.__context__
    return "\n".join("".join(traceback.format_tb(x.__traceback__)) + brief(x) for x in reversed(chain))


class NoMessages(logging.Filter):
    """Turns a record's traceback into trace()."""

    def filter(self, rec: logging.LogRecord) -> bool:
        if rec.exc_info and rec.exc_info[1] is not None:
            rec.exc_text, rec.exc_info = trace(rec.exc_info[1]), None
            if rec.name == "asyncio":          # its message quotes the failed task and the exception's own words
                rec.msg, rec.args = "asyncio: an error outside a request", ()
        return True


def install() -> None:
    """The public server, once at start: the MCP library's INFO lines name whatever tool or resource a caller asked for."""
    logging.getLogger("mcp").setLevel(logging.WARNING)
    keep = NoMessages()
    for h in logging.getLogger().handlers:
        h.addFilter(keep)
    logging.getLogger("uvicorn.error").addFilter(keep)      # uvicorn's records do not reach the root handlers
