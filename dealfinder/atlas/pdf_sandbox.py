"""The text of a PDF from a stranger's website, by poppler's `pdftotext` in a macOS sandbox of its own (sandbox-exec, as the
public server's): no network, no other program, no word of one, no file but its own libraries. The PDF goes in and the text comes out
through files this process has already opened, so it can open neither. Time, memory and output are limited.

No sandbox, no PDF: when it cannot start (another system, or inside another sandbox) or poppler is missing, pdf_tool()
and pdf_text() are None, that is printed once, and the PDF waits (verify._get: own_wait). Never read outside it."""
from __future__ import annotations

import ctypes
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import time

TIME_S = 8.0                     # of processor time: a PDF that needs more is not read
WAIT_S = 30.0                    # by the clock: past it this Mac was too busy, which says nothing about the PDF
MEMORY = 256 * 1024 * 1024
OUTPUT = 8 * 1024 * 1024         # six pages of text are some 50 KB
PROFILE = """(version 1)
(deny default)
(allow process-exec* (literal (param "TOOL")))
(allow file-read* (literal "/") (subpath "/usr/lib") (subpath "/System/Library") (subpath "/System/Volumes/Preboot/Cryptexes")
       (subpath "/private/var/db/dyld") (literal "/dev/null") (literal "/dev/urandom") (subpath (param "LIBS")))
(allow file-read-metadata (subpath (param "PREFIX")))
(deny process-info*)
"""
_said = set()


def _say(tool: str, why: str) -> None:
    if tool not in _said:
        _said.add(tool)
        print(f"  !! PDF: not read, {why}", file=sys.stderr, flush=True)


def _command(tool: str) -> list[str]:
    real = os.path.realpath(tool)
    home = real.split("/Cellar/")[0] if "/Cellar/" in real else os.path.dirname(os.path.dirname(real))
    libs = home + "/Cellar" if "/Cellar/" in real else home
    # ulimit: processor seconds, and the size of what it writes. macOS has no memory limit that holds (ulimit -v and
    # taskpolicy -m let 600 MB pass a limit of 200, 2026-12-23), so _run watches it
    return ["/bin/sh", "-c", f'ulimit -t {int(TIME_S)}; ulimit -f {OUTPUT // 512}; exec "$@"', "sh", "/usr/bin/sandbox-exec",
            "-p", PROFILE, "-D", f"TOOL={real}", "-D", f"LIBS={libs}", "-D", f"PREFIX={home}", real]


def _memory(pid: int) -> int:
    """The process's memory now, as Activity Monitor counts it (rusage_info_v0: a uuid, then ri_phys_footprint the eighth)."""
    buf = (ctypes.c_uint64 * 32)()
    return buf[9] if ctypes.CDLL(None).proc_pid_rusage(pid, 0, buf) == 0 else 0


def _run(cmd: list[str], data: bytes) -> tuple[int | str, bytes, bytes]:
    """(exit code or the limit it was stopped at, its output, its messages)."""
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        src.write(data)
        src.seek(0)
        p = subprocess.Popen(cmd, stdin=src, stdout=out, stderr=err, env={}, cwd="/")
        try:
            end, rc = time.monotonic() + WAIT_S, None
            while rc is None and (rc := p.poll()) is None:
                if time.monotonic() > end:
                    rc = "time"
                elif _memory(p.pid) > MEMORY:
                    rc = "memory"
                else:
                    time.sleep(0.005)
        finally:
            p.kill()
            p.wait()
        out.seek(0)
        err.seek(0)
        return rc, out.read(OUTPUT), err.read(4000)


@functools.lru_cache(maxsize=4)
def _starts(tool: str) -> bool:
    rc, _, err = _run([*_command(tool), "-v"], b"")
    if rc != 0:
        raise OSError(f"its sandbox does not start ({rc}): {err.decode('utf-8', 'replace').strip()[:200]}")
    return True


def pdf_tool() -> str | None:
    """Path of `pdftotext`, or None when it is not installed or its sandbox does not start (asked again at the next PDF)."""
    tool = shutil.which("pdftotext")
    try:
        if tool and _starts(tool):
            return tool
        _say("pdftotext", "pdftotext (poppler) is not installed")
    except (OSError, AttributeError) as e:
        _say(tool, str(e))
    return None


def pdf_text(data: bytes) -> str | None:
    """Text of a PDF's first pages; '' when it fails, passes a limit, or holds only images; None when we could not try:
    no tool, no sandbox, or this Mac too busy. Never raises."""
    if not data.startswith(b"%PDF"):
        return ""
    if not (tool := pdf_tool()):
        return None
    try:
        rc, out, _ = _run([*_command(tool), "-l", "6", "-layout", "-enc", "UTF-8", "-", "-"], data)
    except Exception as e:  # noqa: BLE001
        _say(tool, f"{type(e).__name__}: {str(e)[:120]}")
        return None
    if rc == 0:
        return out.decode("utf-8", "replace")
    if rc == "time":
        _say(tool, f"no answer in {WAIT_S:g} s")
        return None
    _starts.cache_clear()               # the PDF's fault only if the tool still starts
    return "" if pdf_tool() else None
