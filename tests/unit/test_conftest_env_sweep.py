"""Guard: the root conftest scrubs the spoke/gate env prefixes the scripts under test read (#385).

A spoke session and the pre-push gate export `TEST_SELECT_*`, `AI_TOOLKIT_*`, `AFK_*` and `WT_*`
knobs (the #377 `TEST_SELECT_SKIP` leak is the live case). A test that shells out to a script
inherits them through `os.environ` and silently changes behaviour, so a suite run is only
reproducible if the conftest drops the whole prefix families at import time. The check imports
the conftest in a child process with the leaks injected, so it bites on a clean CI runner too
(an in-process assert would pass vacuously wherever nothing leaked).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
CONFTEST = TESTS_DIR / "conftest.py"

_PREFIXES = ("TEST_SELECT_", "AI_TOOLKIT_", "AFK_", "WT_")

_LEAKS = {
    "TEST_SELECT_SKIP": "1",
    "TEST_SELECT_CMD": "false",
    "TEST_SELECT_TESTMON_MAX": "1",
    "AI_TOOLKIT_SOME_FUTURE_KNOB": "x",
    "AFK_SOME_FUTURE_KNOB": "x",
    "WT_READY_CI_WAIT": "1",
}

_CHILD = """
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("root_conftest", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(json.dumps(dict(os.environ)))
"""


@pytest.fixture(scope="module")
def child_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """The environment the root conftest leaves behind when imported with `_LEAKS` present."""
    scratch = tmp_path_factory.mktemp("env-sweep")
    clean = {k: v for k, v in os.environ.items() if not k.startswith(_PREFIXES)}
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(CONFTEST)],
        capture_output=True,
        text=True,
        cwd=scratch,
        env={
            **clean,
            **_LEAKS,
            "TMPDIR": str(scratch),
            # The conftest imports the stub helpers the way pytest's rootdir insertion does.
            "PYTHONPATH": os.pathsep.join([str(TESTS_DIR), str(TESTS_DIR / "unit")]),
        },
        check=True,
    )
    return json.loads(proc.stdout.splitlines()[-1])


@pytest.mark.parametrize("name", sorted(_LEAKS))
def test_conftest_drops_leaked_spoke_and_gate_knobs(child_env: dict[str, str], name: str) -> None:
    assert name not in child_env


def test_conftest_keeps_the_pins_it_sets_itself(child_env: dict[str, str]) -> None:
    # The sweep runs before the conftest's own pins, so those survive it.
    assert child_env["AFK_APPROVE_SETTLE_SECONDS"] == "0"
    assert child_env["AI_TOOLKIT_TELEMETRY_DIR"]
    assert child_env["AFK_TELEMETRY_CONF"]
