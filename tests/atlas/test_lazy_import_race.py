#!/usr/bin/env python3
"""search._mod, the read path's lazy import, under simultaneous first calls (2026-12-09).

On a fresh server, concurrent first deals_near calls failed with "partially initialized module
'dealfinder.atlas.venue_state' has no attribute 'enabled'": _mod's fast path returned the sys.modules entry while
another thread was still executing the module. These tests fire concurrent first calls in a fresh process.

  .venv/bin/python tests/atlas/test_lazy_import_race.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# a module that takes a while to execute and defines its attribute last: the window the bug needs, made wide
SLOW = r'''
import importlib.abc, importlib.util, sys, threading, time
sys.path.insert(0, ROOT)
from dealfinder.atlas import search

class Slow(importlib.abc.Loader):
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        time.sleep(0.5)
        module.enabled = lambda: True

class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name == "dealfinder.atlas._slow_probe":
            return importlib.util.spec_from_loader(name, Slow())
        return None

sys.meta_path.insert(0, Finder())
errors, start = [], threading.Event()

def first_call():
    start.wait()
    m = search._mod("_slow_probe")
    try:
        m.enabled()
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")

ts = [threading.Thread(target=first_call) for _ in range(8)]
for t in ts:
    t.start()
start.set()
for t in ts:
    t.join()
print("ERRORS", len(errors), errors[:1])
'''

# the real modules the read path imports lazily, all first used at once in a fresh process
REAL = r'''
import sys, threading
sys.path.insert(0, ROOT)
from dealfinder.atlas import search
NAMES = {"venue_state": "enabled", "venues": None, "lineage": None}
errors, start = [], threading.Event()

def first_call(name, attr):
    start.wait()
    m = search._mod(name)
    try:
        if m is None:
            raise ImportError(name)
        if attr:
            getattr(m, attr)
        m.__spec__ and getattr(m.__spec__, "_initializing", False) and errors.append(f"{name} still initializing")
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")

ts = [threading.Thread(target=first_call, args=(n, a)) for n, a in NAMES.items() for _ in range(6)]
for t in ts:
    t.start()
start.set()
for t in ts:
    t.join()
print("ERRORS", len(errors), errors[:1])
'''


def _fresh(code: str) -> str:
    env = {**os.environ, "DEALFINDER_ATLAS_DB": os.environ.get("DEALFINDER_ATLAS_DB") or "/dev/null"}
    r = subprocess.run([sys.executable, "-c", f"ROOT = {str(ROOT)!r}\n" + code], capture_output=True, text=True,
                       env=env, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout


def test_concurrent_first_calls_never_see_a_half_imported_module():
    out = _fresh(SLOW)
    assert "ERRORS 0 " in out, out


def test_real_lazy_modules_concurrent_first_use_in_a_fresh_process():
    out = _fresh(REAL)
    assert "ERRORS 0 " in out, out


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("FAIL", n, "->", type(e).__name__, str(e)[:600])
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
