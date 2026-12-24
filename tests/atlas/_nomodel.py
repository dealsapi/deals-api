"""(review of #81) Imported FIRST by every test file (tests/atlas/test_no_model.py checks): no test can reach a model.

PR #81 made the morning refresh's default path call the model (atlas/page_set.py), and one full test run let six older
test files reach the real `claude -p` (up to 74 calls on fixture text). This makes that impossible by construction:
  - ATLAS_NO_MODEL=1: dealfinder.llm.run / _cli / _api refuse every call (LLMError), whatever a test patches around them
  - a subprocess or os.system command line that names `claude` anywhere raises (a direct CLI call, `sh -c "claude ..."`)
Tests that need a model answer replace the caller (page_set.ask, discover._extract_rows, refresh.ask_verdicts ...) with
a fake. Imports nothing from dealfinder, so it can run before a test sets its environment."""
import sys as _sys
from pathlib import Path as _Repo

# the copy of the code under test, not the one the shared .venv points to (the production checkout): seven files that
# import dealfinder without a path line of their own were testing that one, in ops/ship.sh too (2026-12-23)
_sys.path.insert(0, str(_Repo(__file__).resolve().parents[2]))
import os
import re
import subprocess

os.environ["ATLAS_NO_MODEL"] = "1"
# (2026-12-10, atlas/render.py) no headless browser in tests either: render tests turn it on with a fake renderer
os.environ["ATLAS_RENDER"] = "0"
# (2026-12-14, atlas/fsq.py) no test reads the owner's Foursquare download: tile runs see no extract unless a test
# points fsq.FSQ_DIR at its own fixture
os.environ["ATLAS_FSQ_DIR"] = os.path.join(os.sep, "nonexistent", "deals-api-tests", "fsq")
_SPLIT = re.compile(r"[\s;&|()<>`'\"=]+")


def names_claude(args) -> bool:
    parts = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args or [])
    for p in parts:
        s = os.fsdecode(p) if isinstance(p, (bytes, os.PathLike)) else str(p)
        if any(os.path.basename(t) == "claude" for t in _SPLIT.split(s)):
            return True
    return False


if not getattr(subprocess.Popen.__init__, "_nomodel", False):
    _orig_popen, _orig_system = subprocess.Popen.__init__, os.system

    def _popen(self, args, *a, **k):
        if names_claude(args):
            raise RuntimeError(f"test mode (tests/atlas/_nomodel.py): a `claude` subprocess was attempted: {args!r:.120}")
        return _orig_popen(self, args, *a, **k)

    def _system(cmd):
        if names_claude(cmd):
            raise RuntimeError(f"test mode (tests/atlas/_nomodel.py): a `claude` command was attempted: {cmd!r:.120}")
        return _orig_system(cmd)

    _popen._nomodel = True
    _popen.__name__, _system.__name__ = _orig_popen.__name__, _orig_system.__name__   # (as other guards check them)
    subprocess.Popen.__init__ = _popen
    os.system = _system
