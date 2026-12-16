"""On/off switches read from the environment: one reading for every switch (docs/DECISIONS.md "Switch values").

Since #187 most adopted switches are on by default and were read as `value != "0"`, so `ATLAS_NOT_DEAL=false`,
`off`, `no` or an empty value turned the rule ON. Here `0`, `false`, `off`, `no` and the empty string (any case,
surrounding spaces ignored) mean off; any other value means on; unset means the default.
"""
from __future__ import annotations

import os

OFF = frozenset({"0", "false", "off", "no", ""})


def is_on(value: str | None, default: bool = True) -> bool:
    """A switch's raw value read as on/off; None (unset) gives the default."""
    if value is None:
        return default
    return str(value).strip().lower() not in OFF


def switch(name: str, default: bool = True) -> bool:
    """The environment switch `name`: on unless set to 0/false/off/no/'' (or unset with default False)."""
    return is_on(os.environ.get(name), default)
