"""Project-wide pytest configuration.

Git exports a set of environment variables to the hooks it runs (``GIT_DIR``,
``GIT_INDEX_FILE``, …). When this suite is executed FROM a git hook — the
pre-push test gate (``test-select.sh``) is the live case — those variables are
inherited by pytest and, in turn, by any test that shells out to ``git``. A test
that builds a throwaway repo in ``tmp_path`` and runs ``git init`` / ``git
worktree add`` there would then have its commands silently retargeted at the
REAL repository (``GIT_DIR`` overrides the subprocess cwd), erroring the test and
corrupting the working repo.

Strip those variables from ``os.environ`` at import time — this conftest is
imported before any test module, so the cleanup lands before a test module's
top-level ``_GIT_ENV = {**os.environ, …}`` capture runs. Every test is then
hermetic regardless of whether the suite was launched from a shell or a git hook.
``GIT_EXEC_PATH`` is deliberately preserved (it locates git's own helpers, not a
target repo).

The list also covers ``GIT_NAMESPACE`` and the ``GIT_CONFIG`` / ``GIT_CONFIG_*``
family (issue #30): ``GIT_CONFIG_*`` redirects git's config resolution, so a
leaked value could still steer a child git process. ``GIT_CONFIG_*`` is a family
(``COUNT``, ``KEY``/``VALUE`` pairs, ``GLOBAL``, ``SYSTEM``) handled by the prefix
sweep below. The regression guard is ``tests/unit/test_git_env_isolation.py`` —
do not drop this strip without removing that test's reason to exist.

Telemetry isolation works the same way and for the same reason (issue #49). The
span recorder in ``shared/hooks/lib/telemetry.sh`` writes to
``${AI_TOOLKIT_TELEMETRY_DIR:-$HOME/.ai-toolkit/telemetry}`` whenever
``AI_TOOLKIT_TELEMETRY=1``. A dev shell (or the pre-push gate) commonly exports
``=1``, so a test that shells out to a hook — or snapshots ``os.environ`` at
import, as ``test_worktree_new`` does — leaked fixture spans into the REAL log,
where they surfaced as fake spokes in the observability dashboard. Neutralize for
the whole session: drop the opt-in (the recorder no-ops without ``=1``), and
redirect the dir to a sandbox so even a test that re-enables telemetry without its
own dir can never hit the real default. The regression guard is
``tests/unit/test_telemetry_env_isolation.py``.

That recorder has a SECOND, INDEPENDENT sink — the OTLP/Langfuse fan-out (issue #83) —
gated solely on ``AI_TOOLKIT_OTEL_SPAN_ENDPOINT`` (NOT on ``AI_TOOLKIT_TELEMETRY``), which
``curl``-POSTs the span to a live collector. The ``=1`` strip never covered it, so a test
inheriting a spoke's exported endpoint leaked fixture spans straight to Langfuse. A network
endpoint has no sandbox to redirect to, so the cure is to strip the whole export family —
done below, same import-time mechanism, same regression guard.

The cwd is the OTHER half of git isolation (issue #179). Stripping ``GIT_DIR`` &co keeps a
leaked env var from RETARGETING a subprocess git, but git ALSO discovers a repo from the
process working directory — and pytest is launched from the real repo root. A test that
shells a git-touching script WITHOUT passing an explicit ``cwd=`` (hub-afk's
``inflight_worktrees`` -> ``_escalate_blocked`` is the live case) inherits that cwd, so
``git worktree list`` / ``git tag`` silently run against the REAL repository — the #124
post-land sweep tripped the repo-integrity tripwire when one such test stamped
``refs/tags/blocked/168`` there.

The cure relocates the session's working directory to a throwaway git repo whose worktree
MIRRORS the real checkout's top-level entries via symlinks (see ``_build_git_cwd_sandbox``).
It is a mirror, not a bare temp dir, because git-cwd isolation cuts both ways: some tests
legitimately READ the toolkit through the inherited cwd — hub-afk's self-copy resolves
``worktree-lib.sh`` from ``git rev-parse --show-toplevel`` — and a plain non-repo cwd would
break those reads. Against the mirror, ``show-toplevel`` resolves to the sandbox and the
symlinked ``scripts/`` / ``shared/`` still read the real files, while ``git worktree list``
reports NO task worktrees (so the escalation escape finds nothing to stamp) and any stray
REF write (a ``git tag`` / ``git update-ref``) lands in the sandbox's own ``.git`` — never
the real repo. (A relative-path FILE write through a symlinked entry, e.g.
``$(git rev-parse --show-toplevel)/scripts/x``, would still reach the real file — but that
is not the #179 escape, no test does it, and the real-repo cwd it replaced was no safer.)
Tests that pass their own ``cwd=`` (isolated tmp repos) are untouched.
``GIT_CEILING_DIRECTORIES`` pins the walk to the sandbox as belt-and-suspenders against an
oddly-placed ``TMPDIR``. The regression guard is ``tests/unit/test_post_land_sweep.py``.
"""

from __future__ import annotations

import atexit
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_LEAKED_GIT_HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CONFIG",
    "GIT_REFLOG_ACTION",
)

for _var in _LEAKED_GIT_HOOK_VARS:
    os.environ.pop(_var, None)

# GIT_CONFIG_* is an open-ended family (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_n /
# GIT_CONFIG_VALUE_n, GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM) — sweep by prefix.
for _var in [_k for _k in os.environ if _k.startswith("GIT_CONFIG_")]:
    os.environ.pop(_var, None)

# The spoke and gate knob families (issue #385). A spoke session and the pre-push gate export
# TEST_SELECT_* (the #377 TEST_SELECT_SKIP leak), AI_TOOLKIT_*, AFK_* and WT_* settings that the
# scripts under test read, so a test inheriting them runs against the operator's tuning instead
# of the defaults CI sees: green on a dev machine, red on the runner, or the reverse. Drop the
# whole families once, before the pins below re-set the few the suite needs; a test that wants a
# knob passes it in its own child env. The per-variable strips further down stay as the
# documented record of each incident. Regression guard: tests/unit/test_conftest_env_sweep.py.
_SWEPT_ENV_PREFIXES = ("TEST_SELECT_", "AI_TOOLKIT_", "AFK_", "WT_")
for _var in [_k for _k in os.environ if _k.startswith(_SWEPT_ENV_PREFIXES)]:
    os.environ.pop(_var, None)

# A spoke session exports its own role and Orca identity (WT_SPOKE, ORCA_TERMINAL_HANDLE,
# ORCA_DISPATCH_CAPABILITY), and the pre-push gate runs the suite inside that session. The scripts
# under test branch on them (spoke-ready.sh blocks in `ask` for a WT_SPOKE session with a terminal
# handle), so inheriting them would run every test as the real spoke. A test that wants them sets
# them in its own child env.
for _var in ("WT_SPOKE", "ORCA_TERMINAL_HANDLE", "ORCA_DISPATCH_CAPABILITY"):
    os.environ.pop(_var, None)

# approve_permission polls Orca for the agent leaving `waiting`; tests script that transition
# (orca_park resumes), so a silent approve must fail on the first check, not after the 10 s budget.
os.environ["AFK_APPROVE_SETTLE_SECONDS"] = "0"

# Hermetic commit identity (issue #295, the third CI-red-on-main incident). Many tests
# `git commit` inside a throwaway repo. Once the isolation above scrubs GIT_CONFIG_*, git
# falls back to ~/.gitconfig for the committer identity — PRESENT on the dev machine, ABSENT
# on CI's clean ubuntu runner, where `git commit` then dies with exit 128 ("committer
# identity unknown"). That is a pure environment divergence: green locally, red on main
# (#295 broke test_gate_broker_markers.py's #283 park-episode tests exactly this way). Pin a
# deterministic identity via GIT_AUTHOR_*/GIT_COMMITTER_* env, which git honors OVER any
# config, so a committing test is hermetic on both platforms. Set AFTER the scrubs so nothing
# above removes it. Regression guard: tests/unit/test_conftest_git_identity.py.
os.environ.setdefault("GIT_AUTHOR_NAME", "ai-toolkit-tests")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "tests@ai-toolkit.invalid")
os.environ.setdefault("GIT_COMMITTER_NAME", "ai-toolkit-tests")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "tests@ai-toolkit.invalid")

# The `orca` CLI PATH stub (issue #364). Worktree lookup and teardown go through Orca, and the
# host really has an Orca runtime, so a script run by ANY test -- unit or integration, with a
# snapshot of os.environ taken at import or not -- must reach this stub and never the real CLI.
# It is installed here, at import time, before any test module snapshots os.environ; the
# autouse `orca_bin` fixture below wipes its recorded calls / scenario / worktree metadata
# between tests. The stub itself lives in tests/unit/_orca_stub.py (see its docstring).
_STUB_FILE = Path(__file__).parent / "unit" / "_orca_stub.py"
_ORCA_BIN: Path | None = None
if _STUB_FILE.is_file():  # a child pytest that copies only this conftest has no stub to install
    _spec = importlib.util.spec_from_file_location("_orca_stub", _STUB_FILE)
    assert _spec is not None and _spec.loader is not None
    _orca_stub = importlib.util.module_from_spec(_spec)
    sys.modules["_orca_stub"] = _orca_stub
    _spec.loader.exec_module(_orca_stub)
    _ORCA_BIN = Path(tempfile.mkdtemp(prefix="orca-stub-"))
    _orca_stub.install_orca_stub(_ORCA_BIN)
    os.environ["PATH"] = f"{_ORCA_BIN}:{os.environ['PATH']}"
    atexit.register(shutil.rmtree, _ORCA_BIN, ignore_errors=True)


@pytest.fixture(autouse=True)
def orca_bin() -> Path | None:
    """The shared `orca` stub's bin dir, with its calls, scenario and worktree metadata reset."""
    if _ORCA_BIN is None:
        return None
    home = _ORCA_BIN / ".orca-stub"
    for name in ("state.json", "meta.json", "snapshots.jsonl"):
        (home / name).unlink(missing_ok=True)
    (home / "calls.jsonl").write_text("")
    (home / "scenario.json").write_text("{}")
    return _ORCA_BIN


# Ready-gate bypass isolation (issue #206). AI_TOOLKIT_READY_FORCE=1 makes spoke-ready.sh
# skip the whole #172 ready-gate precondition check (clean tree / pushed tip / review
# artifact) — auto_land's ENTIRE trust basis. A dev shell that exported it as a convenience,
# or a leaked fixture env (the GIT_* / AI_TOOLKIT_PARENT_SPAN leak class), would silently
# disarm that gate for every test that inherits os.environ, turning the ready-refusal tests
# green-by-bypass instead of by-behavior. Strip it session-wide; a test that wants the force
# path opts in explicitly by passing it in the child env. Regression guard:
# tests/unit/test_spoke_ready.py::test_conftest_strips_ready_force.
os.environ.pop("AI_TOOLKIT_READY_FORCE", None)

# Stub warm-guard isolation (#376). tests/_stubs.WARM_ENV makes every stub it wrote exit 0 as a
# no-op; an inherited value would silence every stub in the suite. Only warm_stubs sets it, on
# the child it execs.
os.environ.pop("AI_TOOLKIT_STUB_WARM", None)

# Telemetry isolation (issue #49) — see the module docstring. Drop the opt-in so the
# recorder no-ops, and redirect the dir to a throwaway sandbox as belt-and-suspenders
# against any test that re-enables telemetry without supplying its own dir.
for _var in ("AI_TOOLKIT_TELEMETRY", "AI_TOOLKIT_SPAN_LOG"):
    os.environ.pop(_var, None)
os.environ["AI_TOOLKIT_TELEMETRY_DIR"] = tempfile.mkdtemp(prefix="ai-toolkit-test-telemetry-")

# The OTLP/Langfuse fan-out sink (issue #83) is a SECOND, INDEPENDENT sink:
# telemetry.sh curl-POSTs a span whenever AI_TOOLKIT_OTEL_SPAN_ENDPOINT is set — gated on
# that var ALONE, NOT on AI_TOOLKIT_TELEMETRY. The strip above never covered it, so a test
# that inherits a spoke/dev shell's exported endpoint and shells out to telemetry.sh POSTed
# fixture spans straight to the live collector -> Langfuse (recurring fake spokes). There is
# no sandbox to redirect a network endpoint to, so stripping the whole export family IS the
# cure: drop AI_TOOLKIT_OTEL_SPAN_ENDPOINT (the shell sink's gate), the AI_TOOLKIT_OTEL
# native-OTel opt-in family, BRIDGE_OTLP_ENDPOINT, and the OTEL_EXPORTER_OTLP_* family (swept
# by prefix). The regression guard is tests/unit/test_telemetry_env_isolation.py.
for _var in (
    "AI_TOOLKIT_OTEL_SPAN_ENDPOINT",
    "AI_TOOLKIT_OTEL",
    "AI_TOOLKIT_OTEL_BODY_DIR",
    "BRIDGE_OTLP_ENDPOINT",
):
    os.environ.pop(_var, None)
for _var in [_k for _k in os.environ if _k.startswith("OTEL_EXPORTER_OTLP_")]:
    os.environ.pop(_var, None)

# Hub-side Langfuse auth resolution (issue #127): wt_resolve_langfuse_auth
# (worktree-lib.sh, called by worktree-land.sh / worktree-quick.sh) resolves auth from
# the env OR ${AFK_TELEMETRY_CONF:-~/.afk-telemetry} and then RE-DEFAULTS the OTLP span
# endpoint — so the endpoint strip above is not enough: a test shelling out to a land
# would read the operator's REAL conf and re-open the export channel to a live
# collector. Strip the auth pair and pin the conf var at a nonexistent sandbox path so
# the resolver can never resolve inside the suite; a test that wants auth opts in with
# its own tmp conf. Same regression guard file as the strips above.
for _var in ("LANGFUSE_BASIC_AUTH", "LANGFUSE_HOST"):
    os.environ.pop(_var, None)
os.environ["AFK_TELEMETRY_CONF"] = os.path.join(
    tempfile.mkdtemp(prefix="ai-toolkit-test-afk-"), "no-such-conf"
)


# Git cwd isolation (issue #179) — see the module docstring. Relocate the session's
# working directory to a throwaway git-repo sandbox that mirrors the real checkout, so a
# subprocess that shells `git` without an explicit cwd= resolves the SANDBOX (never the
# real repo root pytest was launched from): toolkit reads still resolve via the symlinks,
# while `git worktree list` sees no task worktrees and stray ref writes land in the
# sandbox's own .git. Reads of the real repo layout keep working; ref writes can't escape.
def _build_git_cwd_sandbox() -> str:
    """Create a throwaway git repo whose worktree mirrors the real checkout's top-level
    entries via symlinks, and return its path. Raises on any failure — the caller turns
    that into a LOUD warning, because a silent failure leaves the session cwd at the real
    repo and re-opens the #179 escape (the env strips above do NOT cover cwd discovery)."""
    repo_root = Path(__file__).resolve().parents[1]
    sandbox = Path(tempfile.mkdtemp(prefix="ai-toolkit-test-cwd-"))
    # Mirror every top-level entry except the real .git (the sandbox gets its own).
    for entry in repo_root.iterdir():
        if entry.name == ".git":
            continue
        os.symlink(entry, sandbox / entry.name)
    subprocess.run(
        ["git", "init", "-q", str(sandbox)],
        check=True,
        capture_output=True,
    )
    return str(sandbox)


try:
    _GIT_CWD_SANDBOX = _build_git_cwd_sandbox()
    os.environ["GIT_CEILING_DIRECTORIES"] = _GIT_CWD_SANDBOX
    os.chdir(_GIT_CWD_SANDBOX)
except (OSError, subprocess.SubprocessError) as _cwd_err:
    # Fail OPEN (don't abort the whole suite over a transient git hiccup) but LOUDLY:
    # the session cwd is still the real repo, so a bare-git test can escape isolation —
    # test_post_land_sweep.py will fail, and this banner makes a re-tripped tripwire
    # traceable to the cause instead of looking like a fresh mystery escape (#179).
    print(
        f"conftest: WARNING — could not build the git-cwd sandbox ({_cwd_err!r}); "
        "the session cwd is still the real repo and bare-git tests may mutate it (#179)",
        file=sys.stderr,
    )


# The serial-tail xdist guard (issue #328). Tests that escape isolation and rewrite real
# shared refs (the tripwire family) carry `serial` and must run in a single-process phase,
# NEVER under xdist workers where they corrupt shared state. The full suite runs two-phase
# — `-n auto -m "not serial"` for the parallel-safe bulk, then `-m serial` single-process
# (test-select.sh / gate-sweep.sh). This guard is the fail-loud belt-and-suspenders (afk
# principle #2): if a serial-marked test is ever collected while xdist is active — the bare
# `-n auto` over the whole suite this quarantine exists to prevent — refuse the run rather
# than let a ref-mutating test silently corrupt a worker. Regression guard:
# tests/unit/test_serial_marker.py.
def _xdist_active(config) -> bool:
    """True when this run distributes tests to xdist workers.

    A truthy ``numprocesses`` (the ``-n``/``--numprocesses`` option) on the controller, or
    a ``workerinput`` attribute inside a worker. Falsy when xdist is not installed (the
    option is unregistered, so the attribute is absent) or ``-n`` was not passed."""
    return bool(getattr(config.option, "numprocesses", None)) or hasattr(config, "workerinput")


def _serial_items(items: list) -> list:
    """The collected items carrying the ``serial`` marker."""
    return [it for it in items if it.get_closest_marker("serial") is not None]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items: list) -> None:
    """Refuse to run serial-marked tests under xdist workers (issue #328).

    Runs ``trylast`` so pytest's own ``-m`` deselection has already removed serial tests in
    the parallel phase (``-m "not serial"``); the serial phase runs without ``-n``. So this
    only fires on a bare ``-n auto`` over the whole suite — the dangerous invocation the
    two-phase runner replaces."""
    if not _xdist_active(config):
        return
    # An explicit test-file/node selection (`file_or_dir` non-empty) is the caller's
    # deliberate choice, never the bare path-less whole-suite `-n auto` this guard exists
    # to catch. The SELECTED gate leg names its mapped files explicitly and legitimately
    # runs them under `-n auto` (issue #276); guarding that path would hard-block a push
    # the moment a change maps to a serial-marked file (e.g. utils.sh -> test_tripwire.py).
    if getattr(config.option, "file_or_dir", None):
        return
    offenders = _serial_items(items)
    if not offenders:
        return
    sample = ", ".join(it.nodeid for it in offenders[:5])
    raise pytest.UsageError(
        f"#328: {len(offenders)} serial-marked test(s) collected under xdist "
        f"(e.g. {sample}). Run the full suite two-phase — `-n auto -m 'not serial'` then "
        "`-m serial` single-process (see docs/test-gate.md)."
    )


# Shared git-repo template (issue #330). The subprocess-heavy suites build a throwaway repo
# per test with `git init` + an initial commit — a repeated bootstrap the #328 profile
# flagged as broad wall-clock cost. Build that base ONCE per session; a test copies it
# (`shutil.copytree`) into its OWN tmp dir for a fresh, independent repo, so per-test /
# per-worker isolation is fully preserved — this amortises the fork+commit, it does NOT
# share a live repo across tests. Session-scoped so the deferred broad migration (the ~45
# other git-init call sites, out of #330's scope) can adopt the same fixture.
@pytest.fixture(scope="session")
def git_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A minimal git repo (init + empty base commit on `main`), built once per session."""
    template = tmp_path_factory.mktemp("git-template")
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(template)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "base"],
        cwd=template,
        check=True,
        capture_output=True,
    )
    return template
