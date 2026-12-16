"""(review of #81) The test-mode guard for tests/test_*.py: the same module as tests/atlas/_nomodel.py (see there)."""
import runpy as _runpy
from pathlib import Path as _Path

globals().update({k: v for k, v in _runpy.run_path(str(_Path(__file__).resolve().parent / "atlas" / "_nomodel.py")).items()
                  if not k.startswith("__")})
