#!/usr/bin/env python3
"""(review of #81) No test file can reach a model.

PR #81 made the morning refresh's default path call the model (atlas/page_set.py), and one full test run let six older
test files reach the real `claude -p`. This fails if any test file under tests/ does not import the test-mode guard
(tests/atlas/_nomodel.py, via `import _nomodel`) as its FIRST import, and checks that with the guard in force every
way to the model refuses before anything is spawned: dealfinder.llm.run / extract / agent / _cli / _api, the page-set
read, and a `claude` subprocess (direct or through a shell). DEALFINDER_ATLAS_DB=/dev/null refuses on its own too.
Offline, no DB, no date dependence.

    .venv/bin/python tests/atlas/test_no_model.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import ast
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")
sys.path.insert(0, str(ROOT))


def test_every_test_file_imports_the_guard_first():
    files = sorted(ROOT.glob("tests/**/test_*.py"))
    assert len(files) >= 30, files
    bad = []
    for f in files:
        tree = ast.parse(f.read_text())
        first = next((n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                      and not (isinstance(n, ast.ImportFrom) and n.module == "__future__")), None)
        if not (isinstance(first, ast.Import) and [a.name for a in first.names] == ["_nomodel"]):
            bad.append(str(f.relative_to(ROOT)))
    assert not bad, f"test files that can reach the model (no `import _nomodel` first): {bad}"
    for d in sorted({f.parent for f in files}):
        assert (d / "_nomodel.py").exists(), f"{d} has test files but no _nomodel.py next to them"


def test_every_way_to_the_model_refuses():
    from dealfinder import llm
    spawned = []
    real_run = subprocess.run

    def record(*a, **k):
        spawned.append(a[0] if a else k.get("args"))
        raise AssertionError("a subprocess was started")
    llm.subprocess.run = record
    try:
        assert os.environ.get("ATLAS_NO_MODEL") == "1"
        for call in (lambda: llm.run("x", {"type": "object"}), lambda: llm.extract("x", {"type": "object"}),
                     lambda: llm._cli("x", {"type": "object"}, "haiku", False, 5),
                     lambda: llm._api("x", {"type": "object"}, "haiku", False, 5, None)):
            try:
                call()
                raise AssertionError("the model call went through")
            except llm.LLMError as ex:
                assert "test mode" in str(ex), ex
        assert llm.agent("x", {"type": "object"}) is None
        for backend in ("cli", "api"):
            os.environ["DEALFINDER_LLM"] = backend
            try:
                llm.run("x", {"type": "object"})
                raise AssertionError("the model call went through")
            except llm.LLMError:
                pass
        os.environ.pop("DEALFINDER_LLM", None)
        # DEALFINDER_ATLAS_DB=/dev/null on its own refuses too
        os.environ.pop("ATLAS_NO_MODEL")
        os.environ["DEALFINDER_ATLAS_DB"] = "/dev/null"
        try:
            llm.extract("x", {"type": "object"})
            raise AssertionError("the model call went through")
        except llm.LLMError as ex:
            assert "/dev/null" in str(ex), ex
        finally:
            os.environ["ATLAS_NO_MODEL"] = "1"
        # the page-set read: no answer, nothing decided
        from dealfinder.atlas import page_set as P
        got, meta = P.ask({"name": "x"}, "https://x.test/", "$5 drafts", datetime(2026, 3, 10))
        assert got is None and "test mode" in meta["error"], meta
    finally:
        llm.subprocess.run = real_run
        os.environ.pop("DEALFINDER_LLM", None)
    assert spawned == [], spawned
    # a `claude` subprocess, direct or through a shell, never starts
    for cmd in (["claude", "-p", "hi"], ["/usr/local/bin/claude", "--version"], ["sh", "-c", "claude -p hi"],
                ["env", "claude"]):
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
            raise AssertionError(f"started: {cmd}")
        except RuntimeError as ex:
            assert "test mode" in str(ex), ex
    try:
        os.system("cd /tmp && claude -p hi")
        raise AssertionError("os.system started claude")
    except RuntimeError:
        pass
    # anything else still runs
    assert subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True).stdout.strip() == "1"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} no-model tests passed")
