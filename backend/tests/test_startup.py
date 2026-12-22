"""Whether each program starts on its own.

The other tests load modules in whatever order pytest finds them, which can hide two
modules that need each other. A fresh process loads them the way production does.
"""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module", ["vitals.api.main", "vitals.cli", "vitals.ingest.coverage", "vitals.sources.garmin"]
)
def test_loads_in_a_fresh_process(module: str) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
