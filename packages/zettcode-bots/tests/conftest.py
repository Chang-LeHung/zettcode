"""The suite's shared isolation, one copy for every distribution: see `support/conftest.py`."""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT / "support"))
for _suite in sorted((ROOT / "packages").glob("*/tests")):
    sys.path.append(str(_suite))

_SHARED = ROOT / "support" / "conftest.py"
exec(compile(_SHARED.read_text(encoding="utf-8"), str(_SHARED), "exec"), globals())
