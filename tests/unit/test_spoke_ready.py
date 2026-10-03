"""Unit tests for scripts/spoke-ready.sh (issue #45).

Marker emission is a workflow control signal. Today the spoke emits ``ready/N``
and ``gate/N`` by having the LLM hand-run a ``git tag … && git push …`` chain —
unreliable (narrated-not-run), re-prompting (the compound command never matches a
bare allow rule), and wasteful (pushing the tag fires the full pre-push suite for
a tag that carries no code). ``spoke-ready.sh`` collapses marker emission into ONE
allowlistable command so the model launches a single canonical process:

    spoke-ready.sh <N>          # emit ready/N at HEAD (annotated, force) and push it
    spoke-ready.sh --gate <N>   # emit gate/N (the PLAN-gate park marker)

The script must:

* create an ANNOTATED tag at HEAD and push it to ``origin`` in one invocation;
* be IDEMPOTENT — a re-run force-moves the tag and re-pushes without error;
* default the ``ready/N`` message and stamp ``gate/N`` with the park state ``plan``;
* refuse when no issue number is given.

Hermetic setup mirrors test_spoke_push.py: a local bare ``origin`` (no network)
and a feature-branch checkout one commit ahead. Git config is pinned to nothing so
a host's global/system config never reaches the fixture repo.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from _ci_gh_support import CI_URL as _CI_URL
from _ci_gh_support import FAILED_RUNS as _FAILED
from _ci_gh_support import GREEN_RUNS
from _ci_gh_support import PENDING_RUNS as _PENDING
from _ci_gh_support import make_ci_gh as _make_ci_gh

SPOKE_READY = Path(__file__).resolve().parents[2] / "scripts" / "spoke-ready.sh"

# CI is the gate (#378): ready/<N> waits for a green CI run on HEAD, so every test
# gets a `gh` that reports one — the suite must never reach the real GitHub.
_GREEN_GH = _make_ci_gh()

# Pin git config to nothing: a host's global/system config (core.hooksPath,
# init.templateDir) must not reach the fixture repo's commits or pushes.
_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "PATH": f"{_GREEN_GH}:{os.environ['PATH']}",
}

OWN = "fix/45-spoke-ready"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True, env=_GIT_ENV
    ).stdout


def _run(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SPOKE_READY), *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env or _GIT_ENV,
    )


def _stamp_review(
    repo: Path, *, age_offset: int = 0, verdict: str = "APPROVE", name: str = "review.json"
) -> Path:
    """Write a ``.review/*.json`` artifact and set its mtime relative to the tip.

    The ready gate's precondition 3 (issue #172) accepts a review only when a
    ``.review/*.json`` with an ``APPROVE`` verdict is at least as new as the tip
    commit. ``age_offset`` shifts the artifact's mtime off the HEAD commit time:
    ``0`` sits it exactly on the ``>=`` boundary, a negative value makes it stale.
    ``verdict`` and ``name`` let a test forge a non-approving or extra artifact.
    """
    review_dir = repo / ".review"
    review_dir.mkdir(exist_ok=True)
    artifact = review_dir / name
    artifact.write_text(f'{{"verdict": "{verdict}"}}\n')
    tip = int(_git(repo, "log", "-1", "--format=%ct", "HEAD").strip())
    stamp = tip + age_offset
    os.utime(artifact, (stamp, stamp))
    return artifact


@pytest.fixture()
def remote(tmp_path: Path) -> Path:
    """A bare ``origin`` to push into — no network needed."""
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True, env=_GIT_ENV
    )
    return remote


@pytest.fixture()
def main_checkout(tmp_path: Path, remote: Path) -> Path:
    """A checkout sitting on the default branch ``main``."""
    repo = tmp_path / "hub"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)],
        check=True,
        capture_output=True,
        env=_GIT_ENV,
    )
    for k, v in (("user.email", "t@t.t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(repo, "config", k, v)
    (repo / "README.md").write_text("seed\n")
    # Mirror the real repo: .review/ is gitignored, so a review artifact never
    # reads as a dirty working tree in the ready gate's clean-tree precondition.
    (repo / ".gitignore").write_text(".review/\n")
    _git(repo, "add", "README.md", ".gitignore")
    _git(repo, "commit", "-qm", "chore: seed", "-m", "Refs #0")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


@pytest.fixture()
def spoke(main_checkout: Path) -> Path:
    """A feature-branch checkout one commit ahead, branch pushed to origin."""
    _git(main_checkout, "checkout", "-q", "-b", OWN)
    (main_checkout / "work.txt").write_text("spoke work\n")
    _git(main_checkout, "add", "work.txt")
    _git(main_checkout, "commit", "-qm", "feat: work", "-m", "Refs #45")
    _git(main_checkout, "push", "-q", "-u", "origin", OWN)
    # A ready-eligible spoke is clean, pushed AND carries a review of the tip —
    # stamp one so the #172 gate's happy path is the fixture's default state.
    _stamp_review(main_checkout)
    return main_checkout


def _remote_has_ref(remote: Path, ref: str) -> bool:
    out = subprocess.run(
        ["git", "ls-remote", str(remote), ref],
        capture_output=True,
        text=True,
        env=_GIT_ENV,
    ).stdout
    return bool(out.strip())


def _remote_sha(remote: Path, ref: str) -> str:
    """First field of the ls-remote line for `ref` (``^{}`` peels annotated tags)."""
    out = subprocess.run(
        ["git", "ls-remote", str(remote), ref],
        capture_output=True,
        text=True,
        env=_GIT_ENV,
    ).stdout
    return out.split()[0] if out.strip() else ""


def _tag_type(repo: Path, tag: str) -> str:
    return _git(repo, "cat-file", "-t", tag).strip()


# ── ready/N: create + push the completion marker ─────────────────────────────


def test_ready_creates_tag(spoke: Path) -> None:
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(spoke, "tag", "-l", "ready/45").strip() == "ready/45", "local tag not created"


def test_ready_tag_is_annotated(spoke: Path) -> None:
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _tag_type(spoke, "ready/45") == "tag", "marker must be an annotated tag"


def test_ready_pushes_tag(spoke: Path, remote: Path) -> None:
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45"), "ready/45 not pushed to origin"


def test_ready_points_at_head(spoke: Path) -> None:
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    tagged = _git(spoke, "rev-list", "-n", "1", "ready/45").strip()
    head = _git(spoke, "rev-parse", "HEAD").strip()
    assert tagged == head, "marker must point at HEAD"


# ── Idempotency ──────────────────────────────────────────────────────────────


def test_ready_idempotent_rerun(spoke: Path, remote: Path) -> None:
    first = _run(spoke, "45")
    second = _run(spoke, "45")

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, "re-run must not error — emission is idempotent"
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_retags_at_new_head(spoke: Path) -> None:
    _run(spoke, "45")
    (spoke / "more.txt").write_text("more work\n")
    _git(spoke, "add", "more.txt")
    _git(spoke, "commit", "-qm", "feat: more", "-m", "Refs #45")
    # A terminal marker requires the tip to be on origin (durability, issue #40),
    # so push the new commit before re-emitting at the new tip.
    _git(spoke, "push", "-q", "origin", OWN)
    _stamp_review(spoke)  # the ready gate (#172) needs a review of the NEW tip

    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    tagged = _git(spoke, "rev-list", "-n", "1", "ready/45").strip()
    head = _git(spoke, "rev-parse", "HEAD").strip()
    assert tagged == head, "re-run must force-move the marker to the new tip"


def test_ready_force_moves_the_remote_tag(spoke: Path, remote: Path) -> None:
    # The push uses `-f`: when the marker moves to a new tip a re-run must
    # force-update the REMOTE tag, not be rejected as a non-fast-forward.
    _run(spoke, "45")
    first_remote = _remote_sha(remote, "refs/tags/ready/45")
    (spoke / "more.txt").write_text("more work\n")
    _git(spoke, "add", "more.txt")
    _git(spoke, "commit", "-qm", "feat: more", "-m", "Refs #45")
    # Push the new commit first — a terminal marker is refused over un-pushed
    # work (durability, issue #40), so the force-move re-emits at a pushed tip.
    _git(spoke, "push", "-q", "origin", OWN)
    _stamp_review(spoke)  # the ready gate (#172) needs a review of the NEW tip

    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_sha(remote, "refs/tags/ready/45") != first_remote, (
        "remote marker must force-update to the new tag object"
    )
    peeled = _remote_sha(remote, "refs/tags/ready/45^{}")
    assert peeled == _git(spoke, "rev-parse", "HEAD").strip(), (
        "remote marker must point at the new tip"
    )


# ── --gate N: the PLAN-gate park marker ──────────────────────────────────────


def test_gate_creates_and_pushes_tag(spoke: Path, remote: Path) -> None:
    result = _run(spoke, "--gate", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(spoke, "tag", "-l", "gate/45").strip() == "gate/45", "local gate tag not created"
    assert _remote_has_ref(remote, "refs/tags/gate/45"), "gate/45 not pushed to origin"


def test_gate_tag_message_is_plan(spoke: Path) -> None:
    result = _run(spoke, "--gate", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    message = _git(spoke, "tag", "-l", "--format=%(contents)", "gate/45")
    assert "plan" in message, "gate marker must carry the 'plan' park state"


def test_gate_does_not_emit_ready(spoke: Path, remote: Path) -> None:
    result = _run(spoke, "--gate", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not _git(spoke, "tag", "-l", "ready/45").strip(), "--gate must not emit ready/N"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


# ── --gate N: the structured plan artifact (issue #175) ──────────────────────
# The gate park hands its plan to the broker through a SCRIPTED channel instead of
# the transcript heuristic: `--gate N` accepts the plan (`-m <text>` or `--plan-file
# <path>`) and writes it to <wt>/.ai-toolkit/gate-<N>.md (and into the tag body)
# before pushing the tag, so a script reads what a script wrote.


def test_gate_plan_written_to_artifact(spoke: Path) -> None:
    result = _run(spoke, "--gate", "45", "-m", "Plan: add a helper, then wire it in.")

    assert result.returncode == 0, result.stdout + result.stderr
    artifact = spoke / ".ai-toolkit" / "gate-45.md"
    assert artifact.is_file(), "the plan artifact must be written for a --gate park"
    assert "add a helper, then wire it in" in artifact.read_text()


def test_gate_plan_also_lands_in_tag_body(spoke: Path) -> None:
    result = _run(spoke, "--gate", "45", "-m", "Plan: add a helper, then wire it in.")

    assert result.returncode == 0, result.stdout + result.stderr
    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "gate/45")
    assert "add a helper, then wire it in" in body, "the plan must also ride the tag annotation"


def test_gate_plan_file_read_into_artifact_and_tag(spoke: Path, tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("# Plan\n\nStep 1: RED\nStep 2: GREEN\n")

    result = _run(spoke, "--gate", "45", "--plan-file", str(plan_file))

    assert result.returncode == 0, result.stdout + result.stderr
    artifact = spoke / ".ai-toolkit" / "gate-45.md"
    assert artifact.is_file(), "the plan artifact must be written from --plan-file"
    assert "Step 1: RED" in artifact.read_text()
    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "gate/45")
    assert "Step 1: RED" in body, "the --plan-file content must ride the tag annotation"


def test_gate_without_plan_writes_no_artifact(spoke: Path) -> None:
    # A bare --gate (no plan given) stays back-compatible: it emits the marker but
    # writes no artifact, so the broker falls back to the transcript.
    result = _run(spoke, "--gate", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (spoke / ".ai-toolkit" / "gate-45.md").exists(), (
        "no plan given → no artifact (transcript fallback)"
    )


def test_gate_plan_file_missing_is_an_error(spoke: Path) -> None:
    result = _run(spoke, "--gate", "45", "--plan-file", str(spoke / "nope.md"))

    assert result.returncode != 0, "a missing --plan-file path must error, not emit a blank plan"


def test_message_and_plan_file_conflict_is_a_usage_error(spoke: Path, tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("plan\n")

    result = _run(spoke, "--gate", "45", "-m", "inline", "--plan-file", str(plan_file))

    assert result.returncode == 2, "passing both -m and --plan-file is a usage error (exit 2)"


def test_plan_artifact_only_for_gate(spoke: Path) -> None:
    # The plan artifact is a PLAN-gate concept: --blocked -m <reason> stamps the tag
    # body but must not spill a gate-<N>.md artifact.
    result = _run(spoke, "--blocked", "45", "-m", "stuck on ambiguity")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (spoke / ".ai-toolkit" / "gate-45.md").exists(), (
        "only --gate writes the plan artifact"
    )


def test_gate_bare_repark_clears_stale_artifact(spoke: Path) -> None:
    # #175 review: the write site owns the artifact's freshness. A plan-bearing park writes
    # gate-N.md; a later BARE --gate (a re-park that hands over no plan — after an escalation
    # or a human in-pane answer) must CLEAR it, so the broker never prefers a stale prior plan
    # over the current transcript.
    _run(spoke, "--gate", "45", "-m", "stale plan A")
    assert (spoke / ".ai-toolkit" / "gate-45.md").is_file(), "precondition: the artifact exists"

    result = _run(spoke, "--gate", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (spoke / ".ai-toolkit" / "gate-45.md").exists(), (
        "a bare re-park must clear the stale plan artifact so the broker falls back to the transcript"
    )


# ── accept/N and blocked/N: the terminal markers ─────────────────────────────
# An unattended drain (`/afk`) adds two more terminal markers beside ready/N, each
# frees a supervisor slot:
#   accept/N  — built + pushed + agent-reviewed, final sign-off inherently human
#               (surfaced on the dashboard for a human glance).
#   blocked/N — stuck (ambiguity, suspected cheating, budget) → answer + re-queue
#               (surfaced on the dashboard).
# They are annotated, force-moved, pushed tags exactly like ready/N, selected by a
# NAMED flag mirroring --gate (so they ride the existing `spoke-ready.sh:*`
# wildcard allowlist with no new spoke permission). Payload schema: the tag
# SUBJECT is the state word; the tag BODY is the optional -m reason — the trust
# summary / blocker text the morning report renders.


@pytest.mark.parametrize("flag,kind", [("--accept", "accept"), ("--blocked", "blocked")])
def test_terminal_marker_creates_annotated_pushed_tag(
    spoke: Path, remote: Path, flag: str, kind: str
) -> None:
    result = _run(spoke, flag, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(spoke, "tag", "-l", f"{kind}/45").strip() == f"{kind}/45", "local tag not created"
    assert _tag_type(spoke, f"{kind}/45") == "tag", "marker must be an annotated tag"
    assert _remote_has_ref(remote, f"refs/tags/{kind}/45"), f"{kind}/45 not pushed to origin"


@pytest.mark.parametrize("flag,kind", [("--accept", "accept"), ("--blocked", "blocked")])
def test_terminal_marker_subject_defaults_to_state_word(spoke: Path, flag: str, kind: str) -> None:
    result = _run(spoke, flag, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    subject = _git(spoke, "tag", "-l", "--format=%(contents:subject)", f"{kind}/45").strip()
    assert subject == kind, "the tag subject must default to the state word"


def test_terminal_marker_reason_lands_in_tag_body(spoke: Path) -> None:
    result = _run(spoke, "--blocked", "45", "-m", "ambiguous acceptance criteria")

    assert result.returncode == 0, result.stdout + result.stderr
    subject = _git(spoke, "tag", "-l", "--format=%(contents:subject)", "blocked/45").strip()
    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "blocked/45")
    assert subject == "blocked", "the subject stays the state word even with a reason"
    assert "ambiguous acceptance criteria" in body, "the -m reason must be the tag body"


@pytest.mark.parametrize("flag", ["--accept", "--blocked"])
def test_terminal_marker_does_not_emit_ready(spoke: Path, remote: Path, flag: str) -> None:
    result = _run(spoke, flag, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not _git(spoke, "tag", "-l", "ready/45").strip(), f"{flag} must not also emit ready/N"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


# ── Durability: a terminal marker must not be emitted over un-pushed work ─────
# A terminal marker claims the issue's work is finished and landable. If the
# branch commits never reached origin (the #43 narrated-push failure), the hub
# would free the slot and the morning report would show a LAND row for work that
# is not durable. So spoke-ready.sh refuses a terminal marker when HEAD is not
# contained in the branch's pushed upstream. The non-terminal gate/N park is
# EXEMPT — it legitimately precedes any branch push.


def _commit_without_pushing(repo: Path, name: str = "more.txt") -> None:
    (repo / name).write_text("unpushed work\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", "feat: unpushed", "-m", "Refs #45")


# ready/N and accept/N CLAIM landable/reviewable work, so they require the tip on
# origin. blocked/N and gate/N are STOP signals that make no such claim (the work
# is incomplete by definition), so they are durability-EXEMPT — the hub also emits
# blocked/N when it reaps a hung/idle spoke whose work never landed (issue #40 ST2).
@pytest.mark.parametrize("args,kind", [(("45",), "ready"), (("--accept", "45"), "accept")])
def test_terminal_marker_refused_over_unpushed_work(
    spoke: Path, remote: Path, args: tuple[str, ...], kind: str
) -> None:
    _commit_without_pushing(spoke)  # HEAD now ahead of @{upstream}

    result = _run(spoke, *args)

    assert result.returncode != 0, "ready/accept over un-pushed work must be refused"
    assert not _remote_has_ref(remote, f"refs/tags/{kind}/45"), (
        "no landable marker may reach origin"
    )


@pytest.mark.parametrize("flag,kind", [("--gate", "gate"), ("--blocked", "blocked")])
def test_stop_marker_allowed_over_unpushed_work(
    spoke: Path, remote: Path, flag: str, kind: str
) -> None:
    # gate/N (PLAN park) and blocked/N (stuck) are STOP signals — emitted over
    # incomplete, possibly un-pushed work — so durability never refuses them.
    _commit_without_pushing(spoke)

    result = _run(spoke, flag, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, f"refs/tags/{kind}/45")


# ── Misuse ───────────────────────────────────────────────────────────────────


def test_missing_issue_number_errors(spoke: Path) -> None:
    result = _run(spoke)

    assert result.returncode == 2, "a missing issue number is a usage error (exit 2)"
    assert "issue number is required" in result.stderr


def test_conflicting_state_flags_error(spoke: Path) -> None:
    result = _run(spoke, "--gate", "--accept", "45")

    assert result.returncode == 2, "two mutually-exclusive state flags is a usage error (exit 2)"


# ── ready/N precondition gate (issue #172) ───────────────────────────────────
# ready/<N> is auto_land's entire trust basis — it lands with --skip-tests — so
# emission must be MECHANICALLY verified, not asserted. spoke-ready refuses ready/N
# unless (1) the working tree is clean, (2) HEAD is exactly the pushed tip
# (@{upstream}), and (3) a review artifact is at least as new as the tip commit.
# On refusal it names the unmet condition and the fix command. The escape hatch
# AI_TOOLKIT_READY_FORCE=1 skips the gate, logged loudly. The other markers
# (--gate/--accept/--blocked) keep their prior behavior and stay ungated.


def test_ready_emitted_when_all_preconditions_met(spoke: Path, remote: Path) -> None:
    # The `spoke` fixture is clean, pushed (HEAD==@{upstream}) and carries a fresh
    # review artifact — the gate must let ready/45 through.
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_dirty_working_tree(spoke: Path, remote: Path) -> None:
    (spoke / "work.txt").write_text("uncommitted edit\n")  # tracked file now dirty

    result = _run(spoke, "45")

    assert result.returncode != 0, "a dirty tree must block ready/N"
    assert "working tree" in (result.stdout + result.stderr).lower(), (
        "refusal must name the failing precondition"
    )
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_untracked_file(spoke: Path, remote: Path) -> None:
    (spoke / "stray.txt").write_text("untracked\n")  # not ignored → tree not clean

    result = _run(spoke, "45")

    assert result.returncode != 0, "an untracked file leaves the tree unclean"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_review_artifact_does_not_dirty_the_tree(spoke: Path, remote: Path) -> None:
    # .review/ is gitignored, so the present review artifact must NOT read as a
    # dirty tree — the gate has to emit ready/N with the artifact in place.
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_head_ahead_of_upstream(spoke: Path, remote: Path) -> None:
    (spoke / "more.txt").write_text("unpushed\n")
    _git(spoke, "add", "more.txt")
    _git(spoke, "commit", "-qm", "feat: more", "-m", "Refs #45")  # HEAD now ahead
    _stamp_review(spoke)  # fresh review, so only precondition 2 is unmet

    result = _run(spoke, "45")

    assert result.returncode != 0, "un-pushed HEAD must block ready/N"
    assert "pushed tip" in (result.stdout + result.stderr).lower()
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_head_behind_upstream(spoke: Path) -> None:
    # Strict equality (#172): HEAD *behind* the pushed tip is refused too — the
    # old ancestor-based durability check let a behind-HEAD through.
    (spoke / "more.txt").write_text("pushed\n")
    _git(spoke, "add", "more.txt")
    _git(spoke, "commit", "-qm", "feat: more", "-m", "Refs #45")
    _git(spoke, "push", "-q", "origin", OWN)  # upstream now at C2
    _git(spoke, "reset", "--hard", "HEAD~1")  # HEAD back at C1, upstream ahead
    _stamp_review(spoke)

    result = _run(spoke, "45")

    assert result.returncode != 0, "HEAD behind the pushed tip must block ready/N"
    assert "pushed tip" in (result.stdout + result.stderr).lower()


def test_ready_refused_no_upstream(main_checkout: Path) -> None:
    # A branch that was never pushed has no @{upstream} — refuse and say so.
    _git(main_checkout, "checkout", "-q", "-b", "fix/45-unpushed")
    (main_checkout / "w.txt").write_text("w\n")
    _git(main_checkout, "add", "w.txt")
    _git(main_checkout, "commit", "-qm", "feat: w", "-m", "Refs #45")
    _stamp_review(main_checkout)

    result = _run(main_checkout, "45")

    assert result.returncode != 0, "no upstream must block ready/N"
    assert "upstream" in (result.stdout + result.stderr).lower()


def test_ready_refused_without_review_artifact(spoke: Path, remote: Path) -> None:
    shutil.rmtree(spoke / ".review")  # no review evidence at all

    result = _run(spoke, "45")

    assert result.returncode != 0, "a missing review artifact must block ready/N"
    assert "review" in (result.stdout + result.stderr).lower()
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_stale_review_artifact(spoke: Path, remote: Path) -> None:
    # A review recorded BEFORE the tip commit does not cover it.
    (spoke / "more.txt").write_text("later work\n")
    _git(spoke, "add", "more.txt")
    _git(spoke, "commit", "-qm", "feat: more", "-m", "Refs #45")
    _git(spoke, "push", "-q", "origin", OWN)
    _stamp_review(spoke, age_offset=-100)  # artifact predates the new tip

    result = _run(spoke, "45")

    assert result.returncode != 0, "a stale review artifact must block ready/N"
    assert "review" in (result.stdout + result.stderr).lower()


def test_ready_refused_on_request_changes_review(spoke: Path, remote: Path) -> None:
    # A review artifact is trusted only when it APPROVES. ready/<N> is auto_land's
    # basis (--skip-tests), so a fresh REQUEST_CHANGES must not satisfy the gate.
    shutil.rmtree(spoke / ".review")
    _stamp_review(spoke, verdict="REQUEST_CHANGES")

    result = _run(spoke, "45")

    assert result.returncode != 0, "a REQUEST_CHANGES review must block ready/N"
    assert "review" in (result.stdout + result.stderr).lower()
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_emitted_when_a_fresh_approve_exists_beside_request_changes(
    spoke: Path, remote: Path
) -> None:
    # A stale/other REQUEST_CHANGES must not veto a fresh APPROVE of the tip.
    _stamp_review(spoke, verdict="REQUEST_CHANGES", name="old.json", age_offset=-100)
    _stamp_review(spoke, verdict="APPROVE", name="new.json")

    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refusal_reports_the_first_unmet_precondition(spoke: Path) -> None:
    # Dirty tree AND no review: the clean-tree precondition is checked first, so
    # its message is the one surfaced.
    shutil.rmtree(spoke / ".review")
    (spoke / "work.txt").write_text("dirty\n")

    result = _run(spoke, "45")

    assert result.returncode != 0
    combined = (result.stdout + result.stderr).lower()
    assert "working tree" in combined and "review" not in combined


def test_ready_accepts_review_artifact_on_tip_boundary(spoke: Path, remote: Path) -> None:
    # mtime exactly equal to the tip commit time counts — the check is `>=`.
    _stamp_review(spoke, age_offset=0)

    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_not_refused_by_excluded_testmondata(spoke: Path, remote: Path) -> None:
    # Issue #206 — the pre-push test gate writes .testmondata* (its DB plus the
    # -shm/-wal WAL sidecars) at the worktree root. With those paths in the git-dir
    # info/exclude (managed by worktree-new / install-git-hooks), `git status
    # --porcelain` ignores them by construction, so the #172 clean-tree precondition
    # must NOT read them as a dirty tree and refuse ready/N.
    info_exclude = Path(_git(spoke, "rev-parse", "--git-path", "info/exclude").strip())
    if not info_exclude.is_absolute():
        info_exclude = spoke / info_exclude
    info_exclude.parent.mkdir(parents=True, exist_ok=True)
    with info_exclude.open("a") as f:
        f.write(".testmondata*\n")
    (spoke / ".testmondata").write_text("db\n")
    (spoke / ".testmondata-shm").write_text("shm\n")
    (spoke / ".testmondata-wal").write_text("wal\n")

    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45"), (
        "an excluded artifact must not block ready/N"
    )


def test_ready_force_bypasses_preconditions(spoke: Path, remote: Path) -> None:
    shutil.rmtree(spoke / ".review")  # precondition 3 would refuse
    (spoke / "work.txt").write_text("dirty\n")  # precondition 1 would refuse too

    result = _run(spoke, "45", env={**_GIT_ENV, "AI_TOOLKIT_READY_FORCE": "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45"), "force must still emit the marker"


def test_ready_force_is_logged_loudly(spoke: Path) -> None:
    shutil.rmtree(spoke / ".review")

    result = _run(spoke, "45", env={**_GIT_ENV, "AI_TOOLKIT_READY_FORCE": "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert "FORCE" in (result.stdout + result.stderr), "the force bypass must be logged loudly"


def test_ready_force_stamped_into_tag_annotation(spoke: Path) -> None:
    # Issue #206 — the force bypass must be auditable at LAND time, not only a line
    # in the emitting shell's stderr the hub never sees. Stamp it LOUDLY into the tag
    # annotation body, which the hub reads back via %(contents:body).
    shutil.rmtree(spoke / ".review")

    result = _run(spoke, "45", env={**_GIT_ENV, "AI_TOOLKIT_READY_FORCE": "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "ready/45")
    assert "AI_TOOLKIT_READY_FORCE" in body, (
        f"the force bypass must be recorded in the tag annotation\n{body!r}"
    )


def test_ready_tag_body_clean_when_not_forced(spoke: Path) -> None:
    # The audit note rides ONLY on a forced emission — a normal (gated) ready/N tag
    # must not carry a spurious force stamp.
    result = _run(spoke, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "ready/45")
    assert "AI_TOOLKIT_READY_FORCE" not in body, (
        f"unforced ready/N must not stamp a force note\n{body!r}"
    )


def test_conftest_strips_ready_force() -> None:
    # Issue #206 — AI_TOOLKIT_READY_FORCE bypasses auto_land's ENTIRE trust gate.
    # A leaked env (the GIT_* / AI_TOOLKIT_PARENT_SPAN leak class) would silently
    # disarm the #172 gate for every test inheriting os.environ (turning the refusal
    # tests green-by-bypass), so the conftest must strip it session-wide.
    assert not os.environ.get("AI_TOOLKIT_READY_FORCE"), (
        "conftest must strip AI_TOOLKIT_READY_FORCE so no test inherits a gate bypass; "
        f"it is still set to {os.environ.get('AI_TOOLKIT_READY_FORCE')!r}"
    )


def test_accept_is_not_subject_to_the_ready_gate(spoke: Path, remote: Path) -> None:
    # --accept is unchanged by #172: it keeps only its durability check, so a
    # missing review artifact / dirty tree must NOT block it.
    shutil.rmtree(spoke / ".review")
    (spoke / "work.txt").write_text("dirty\n")

    result = _run(spoke, "--accept", "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/accept/45")


# ── event-driven wake: announce the marker to a live /afk supervisor (issue #176) ──
# After the marker reaches origin, spoke-ready drops a <epoch>-<issue>-<kind> file in the
# event spool and SIGUSR1s the heartbeat pid, so a parked answer/land fires without waiting
# the backstop tick. Gated on a LIVE supervisor: attended runs leave no spool artifact.


def _live_pid(tmp_path: Path) -> subprocess.Popen:
    """A real background process to stand in for a running supervisor's heartbeat pid."""
    return subprocess.Popen(["sleep", "30"])


def _wake_env(heartbeat: Path, state_dir: Path) -> dict[str, str]:
    return {**_GIT_ENV, "AFK_HEARTBEAT": str(heartbeat), "AFK_STATE_DIR": str(state_dir)}


def test_gate_emits_spool_file_when_supervisor_live(spoke: Path, tmp_path: Path) -> None:
    proc = _live_pid(tmp_path)
    hb = tmp_path / "hb"
    hb.write_text(f"{proc.pid} 1000000\n")
    state = tmp_path / "afk-state"
    try:
        result = _run(spoke, "--gate", "45", env=_wake_env(hb, state))
    finally:
        proc.terminate()

    assert result.returncode == 0, result.stdout + result.stderr
    events = list((state / "events").glob("*-45-gate"))
    assert len(events) == 1, f"a live supervisor must get one gate spool file, saw {events}"


@pytest.mark.parametrize("flag,kind", [("--gate", "gate"), ("--blocked", "blocked")])
def test_marker_kinds_spool_their_own_type(
    spoke: Path, tmp_path: Path, flag: str, kind: str
) -> None:
    proc = _live_pid(tmp_path)
    hb = tmp_path / "hb"
    hb.write_text(f"{proc.pid} 1000000\n")
    state = tmp_path / "afk-state"
    try:
        result = _run(spoke, flag, "45", env=_wake_env(hb, state))
    finally:
        proc.terminate()

    assert result.returncode == 0, result.stdout + result.stderr
    assert list((state / "events").glob(f"*-45-{kind}")), f"{flag} must spool a {kind} event"


def test_wake_signals_the_heartbeat_pid(spoke: Path, tmp_path: Path) -> None:
    # The signal itself, not just the spool file: a process trapping USR1 must be woken.
    flag_file = tmp_path / "signalled"
    # `sleep & wait` (not a bare `sleep`) so USR1 interrupts the wait and the trap fires at
    # once — the same reason the real supervisor's afk_interruptible_sleep backgrounds it.
    proc = subprocess.Popen(
        ["bash", "-c", f'trap "touch {flag_file}; exit 0" USR1; sleep 30 & wait']
    )
    hb = tmp_path / "hb"
    hb.write_text(f"{proc.pid} 1000000\n")
    state = tmp_path / "afk-state"
    try:
        _run(spoke, "--gate", "45", env=_wake_env(hb, state))
        proc.wait(timeout=5)  # the trap calls exit on USR1
    finally:
        if proc.poll() is None:
            proc.terminate()

    assert flag_file.exists(), "the heartbeat pid must receive SIGUSR1"


def test_no_spool_without_a_heartbeat_file(spoke: Path, tmp_path: Path) -> None:
    # Attended run (no supervisor): no heartbeat -> no spool artifact, emission still succeeds.
    hb = tmp_path / "hb"  # never created
    state = tmp_path / "afk-state"

    result = _run(spoke, "--gate", "45", env=_wake_env(hb, state))

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (state / "events").exists(), "no live supervisor => no spool dir/file"


def test_no_spool_when_heartbeat_pid_is_dead(spoke: Path, tmp_path: Path) -> None:
    proc = subprocess.Popen(["sleep", "30"])
    dead_pid = proc.pid
    proc.terminate()
    proc.wait()
    hb = tmp_path / "hb"
    hb.write_text(f"{dead_pid} 1000000\n")
    state = tmp_path / "afk-state"

    result = _run(spoke, "--gate", "45", env=_wake_env(hb, state))

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (state / "events").exists(), "a dead heartbeat pid => nothing to wake, no spool"


# ── The marker push: SSH keepalive + retry-once on transport death (issue #184) ──
# On the --ready path the tag push runs seconds after the branch push's ~6-minute
# in-push gate staled the SSH connection (issue #119): a bare `git push -f` died in
# the transfer phase (exit 141 / SIGPIPE), so the branch landed but the spoke never
# announced itself and the drain stalled. The ONE push line all four marker kinds
# share must (a) route through wt_git_push so GIT_SSH_COMMAND carries ServerAlive*
# keepalive options, and (b) mirror worktree-land's second line of defense: retry
# EXACTLY once when a failed attempt is demonstrably a TRANSPORT death — a
# non-transport failure (hook/policy rejection) must NOT be retried.

KEEPALIVE_OPTS = "-o ServerAliveInterval=15 -o ServerAliveCountMax=40"


def _install_git_shim(tmp_path: Path, *, fail_pushes: str | None = None) -> tuple[Path, Path]:
    """A PATH-front ``git`` logging GIT_SSH_COMMAND + argv per push, then delegating.

    ``fail_pushes`` selects a failure mode for ``git push`` invocations:
    ``"transport"`` fails the FIRST push as a stale-SSH transport death (exit 141,
    the post-gate SIGPIPE shape of issue #119); ``"transport_all"`` fails EVERY
    push that way (a connection that stays dead through the retry);
    ``"rejected"`` fails the first push as a hook/policy rejection (exit 1, no
    transport signature); ``"red_gate"`` fails the first push as a red pre-push
    suite whose output happens to QUOTE a transport phrase (a stale installed
    hook running pytest inside the push). Pushes not covered by the mode delegate
    to the real git, so a retried push still lands on the hermetic bare origin.
    """
    real_git = shutil.which("git")
    assert real_git is not None
    bindir = tmp_path / "shim-bin"
    bindir.mkdir()
    log = tmp_path / "push-invocations.log"
    marker = tmp_path / "first-push-done"
    first_only = f'[ ! -f "{marker}" ] && touch "{marker}"'
    fail_snippet = ""
    if fail_pushes == "transport":
        fail_snippet = (
            f"  if {first_only}; then\n"
            '    echo "client_loop: send disconnect: Broken pipe" >&2\n'
            "    exit 141\n"
            "  fi\n"
        )
    elif fail_pushes == "transport_all":
        fail_snippet = '  echo "client_loop: send disconnect: Broken pipe" >&2\n  exit 141\n'
    elif fail_pushes == "rejected":
        fail_snippet = (
            f"  if {first_only}; then\n"
            '    echo "remote: rejected by policy" >&2\n'
            "    exit 1\n"
            "  fi\n"
        )
    elif fail_pushes == "red_gate":
        fail_snippet = (
            f"  if {first_only}; then\n"
            '    echo "FAILED tests/unit/test_pipes.py - BrokenPipeError" >&2\n'
            '    echo "client_loop: send disconnect: Broken pipe" >&2\n'
            '    echo "2 failed, 1 passed in 3.21s" >&2\n'
            "    exit 1\n"
            "  fi\n"
        )
    shim = bindir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = push ]; then\n'
        f'  echo "GIT_SSH_COMMAND=[$GIT_SSH_COMMAND] $*" >> "{log}"\n'
        f"{fail_snippet}"
        "fi\n"
        f'exec "{real_git}" "$@"\n'
    )
    shim.chmod(0o755)
    return log, bindir


def _run_with_shim(repo: Path, bindir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**_GIT_ENV, "PATH": f"{bindir}:{_GIT_ENV['PATH']}"}
    env.pop("GIT_SSH_COMMAND", None)
    return _run(repo, *args, env=env)


@pytest.mark.parametrize(
    "args,tag",
    [
        pytest.param(("45",), "ready/45", id="ready"),
        pytest.param(("--blocked", "45"), "blocked/45", id="blocked"),
    ],
)
def test_marker_push_carries_keepalive_ssh_command(
    spoke: Path, remote: Path, tmp_path: Path, args: tuple[str, ...], tag: str
) -> None:
    log, bindir = _install_git_shim(tmp_path)

    result = _run_with_shim(spoke, bindir, *args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, f"refs/tags/{tag}")
    recorded = log.read_text()
    assert f"GIT_SSH_COMMAND=[ssh {KEEPALIVE_OPTS}] push -f origin {tag}" in recorded


def test_marker_push_retries_once_on_transport_death(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    log, bindir = _install_git_shim(tmp_path, fail_pushes="transport")

    result = _run_with_shim(spoke, bindir, "45")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45"), "the retried push must land the marker"
    pushes = log.read_text().splitlines()  # the shim logs one line per `git push`
    assert len(pushes) == 2, f"a transport death must be retried exactly once, saw {pushes}"


def test_marker_push_not_retried_on_rejection(spoke: Path, remote: Path, tmp_path: Path) -> None:
    # Only a demonstrable transport death earns the retry: a hook/policy rejection
    # must fail the emission on the first attempt, not be blindly re-pushed.
    log, bindir = _install_git_shim(tmp_path, fail_pushes="rejected")

    result = _run_with_shim(spoke, bindir, "45")

    assert result.returncode != 0, "a rejected push must fail the emission"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")
    pushes = log.read_text().splitlines()
    assert len(pushes) == 1, f"a non-transport failure must NOT be retried, saw {pushes}"


def test_marker_push_failed_retry_names_the_marker_gap(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # A retry that ALSO dies must not abort with only git's raw stderr: the /afk
    # drain log needs an explicit spoke-ready-level line naming the marker gap.
    log, bindir = _install_git_shim(tmp_path, fail_pushes="transport_all")

    result = _run_with_shim(spoke, bindir, "45")

    assert result.returncode != 0, "a dead-through-the-retry transport must fail the emission"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")
    assert "did not reach origin" in result.stderr, "the failed retry must name the marker gap"
    pushes = log.read_text().splitlines()
    assert len(pushes) == 2, f"the retry happens exactly once, never a loop, saw {pushes}"


def test_marker_push_not_retried_when_red_gate_quotes_transport(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # A spoke with a STALE installed pre-push hook (predating the tag-only
    # short-circuit) runs the suite inside this push. A red suite whose output
    # quotes a broken-pipe/disconnect phrase must read as a failed gate — the
    # pytest-shape filter worktree-land keeps applies here too, never a retry.
    log, bindir = _install_git_shim(tmp_path, fail_pushes="red_gate")

    result = _run_with_shim(spoke, bindir, "45")

    assert result.returncode != 0, "a red gate must fail the emission"
    assert not _remote_has_ref(remote, "refs/tags/ready/45")
    pushes = log.read_text().splitlines()
    assert len(pushes) == 1, f"a red gate quoting a transport phrase must NOT retry, saw {pushes}"


def test_marker_push_survives_unwritable_tmpdir(spoke: Path, remote: Path, tmp_path: Path) -> None:
    # The capture file only serves failure classification: a host where mktemp
    # cannot create it (full/unwritable/nonexistent TMPDIR) must still push the
    # marker (uncaptured) rather than die under set -e before any push attempt.
    env = {**_GIT_ENV, "TMPDIR": str(tmp_path / "does-not-exist")}

    result = _run(spoke, "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45"), "the uncaptured push must still land"
    assert "uncaptured" in result.stderr, "the degraded mode must be announced"


# --- single-writer boundary: spoke-ready writes NO GitHub labels (issue #236) --
# The lifecycle-label mirror is the HUB's job (worktree-new at dispatch, hub-notify
# on marker transitions, hub-afk on escalation, worktree-land at close). spoke-ready
# sources worktree-lib.sh — so the wt_gh_* helpers are IN SCOPE in its process — but it
# must NEVER invoke them: a spoke is a non-writer. This locks that boundary so a future
# edit can't silently make the spoke start writing to GitHub.


def _gh_logging_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    log = tmp_path / "gh-calls.log"
    env = {**_GIT_ENV, "PATH": f"{_make_ci_gh()}:{os.environ['PATH']}", "GH_LOG": str(log)}
    return env, log


@pytest.mark.parametrize(
    "args",
    [("--gate", "45"), ("--accept", "45"), ("--blocked", "45")],
    ids=["gate", "accept", "blocked"],
)
def test_spoke_ready_emits_no_gh_calls(
    spoke: Path, remote: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    env, log = _gh_logging_env(tmp_path)

    proc = _run(spoke, *args, env=env)

    assert proc.returncode == 0, proc.stderr
    calls = log.read_text() if log.exists() else ""
    assert calls == "", f"spoke-ready must not touch gh — the hub mirrors, not the spoke: {calls!r}"


def test_ready_only_reads_ci_through_gh(spoke: Path, remote: Path, tmp_path: Path) -> None:
    # ready/<N> reads CI (#378) but stays a non-writer: only `gh run list`, never a mutation.
    env, log = _gh_logging_env(tmp_path)

    proc = _run(spoke, "45", env=env)

    assert proc.returncode == 0, proc.stderr
    calls = log.read_text().splitlines()
    assert calls and all(c.startswith("run list ") for c in calls), calls


# ── #278: the queued-subtask channel, consumed at the ready boundary ──────────
#
# A packed spoke carries several same-scope issues on ONE branch. Its terminal marker is
# ready/<primary> — the issue in the branch slug — because worktree-land requires exactly
# that tag AT THE TIP (worktree-land.sh:317-327). So the primary's marker is DEFERRED until
# every queued subtask has shipped, even though the primary's own work comes first.
#
# This refusal is the mechanical fail-safe, not a nicety: auto_land fires on
# _ready_at_tip <path> <primary>, so an early ready/<primary> would land the spoke and tear
# down its worktree with subtasks still outstanding. The kickoff text and the drain's nudge
# are advisory; THIS is what makes the chain safe.
#
# The channel is the hub's (gate-broker-markers.sh owns it), but a spoke cannot source a
# hub-skill module, so the path is inlined here exactly as the OUTBOUND event spool already
# is — the two sides share only the contract: <state-dir>/queued-<primary>/<issue>.

QUEUE_PRIMARY = "45"  # OWN = fix/45-spoke-ready, so the branch slug's primary is 45


def _queue(state: Path, issue: str, primary: str = QUEUE_PRIMARY) -> Path:
    """Create a queued-subtask entry for <primary>, mirroring the broker's layout."""
    d = state / f"queued-{primary}"
    d.mkdir(parents=True, exist_ok=True)
    (d / issue).touch()
    return d


def test_queued_flag_prints_the_queue(spoke: Path, tmp_path: Path) -> None:
    # The read-only query the spoke uses to see what it still owes.
    state = tmp_path / "afk-state"
    _queue(state, "265")
    _queue(state, "270")

    proc = _run(spoke, "--queued", QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["265", "270"]


def test_queued_flag_is_empty_and_silent_with_no_queue(spoke: Path, tmp_path: Path) -> None:
    proc = _run(
        spoke,
        "--queued",
        QUEUE_PRIMARY,
        env={**_GIT_ENV, "AFK_STATE_DIR": str(tmp_path / "afk-state")},
    )

    assert proc.returncode == 0
    assert proc.stdout.strip() == ""


def test_queued_flag_emits_no_marker(spoke: Path, remote: Path, tmp_path: Path) -> None:
    # A pure query: it must never tag anything, or merely LOOKING at the queue would land
    # the spoke.
    state = tmp_path / "afk-state"
    _queue(state, "265")

    _run(spoke, "--queued", QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert not _remote_has_ref(remote, f"refs/tags/ready/{QUEUE_PRIMARY}")


def test_terminal_ready_is_refused_while_the_queue_is_non_empty(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # THE fail-safe. auto_land fires on ready/<primary> at the tip, so letting this through
    # would land the branch and tear the worktree down with #265 never done.
    state = tmp_path / "afk-state"
    _queue(state, "265")

    proc = _run(spoke, QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 5, "a queue-blocked ready exits a DISTINCT code, not the generic 1"
    assert "265" in proc.stderr, "the refusal must name what is still owed"
    assert not _remote_has_ref(remote, f"refs/tags/ready/{QUEUE_PRIMARY}"), "no marker emitted"


def test_terminal_ready_succeeds_once_the_queue_drains(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    state = tmp_path / "afk-state"
    (state / f"queued-{QUEUE_PRIMARY}").mkdir(parents=True)  # present but EMPTY

    proc = _run(spoke, QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 0, proc.stderr
    assert _remote_has_ref(remote, f"refs/tags/ready/{QUEUE_PRIMARY}")


def test_a_subtask_ready_is_not_gated_by_the_queue(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # Only the PRIMARY's marker is terminal. ready/265 is a per-subtask completion record —
    # gating it on the queue would deadlock the chain, since shipping #265 is exactly how the
    # queue drains.
    state = tmp_path / "afk-state"
    _queue(state, "265")
    _queue(state, "270")

    proc = _run(spoke, "265", env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 0, proc.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/265")


def test_a_subtask_ready_clears_its_own_queue_entry(spoke: Path, tmp_path: Path) -> None:
    # Shipping a subtask is what drains the queue; the peers stay owed.
    state = tmp_path / "afk-state"
    _queue(state, "265")
    _queue(state, "270")

    proc = _run(spoke, "265", env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 0, proc.stderr
    assert not (state / f"queued-{QUEUE_PRIMARY}" / "265").exists()
    assert (state / f"queued-{QUEUE_PRIMARY}" / "270").is_file(), "#270 is still owed"


def test_an_unpacked_spoke_is_never_queue_gated(spoke: Path, remote: Path, tmp_path: Path) -> None:
    # The overwhelmingly common path: no queue dir at all ⇒ the gate is invisible.
    proc = _run(
        spoke, QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(tmp_path / "afk-state")}
    )

    assert proc.returncode == 0, proc.stderr
    assert _remote_has_ref(remote, f"refs/tags/ready/{QUEUE_PRIMARY}")


def test_gate_and_blocked_markers_are_never_queue_gated(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # gate/ and blocked/ are STOP signals over incomplete work — they make no landable claim,
    # and the hub itself emits blocked/. A queue must never suppress a park or an escalation:
    # that would strand a chained spoke with no way to signal for help.
    state = tmp_path / "afk-state"
    _queue(state, "265")
    env = {**_GIT_ENV, "AFK_STATE_DIR": str(state)}

    assert _run(spoke, "--gate", QUEUE_PRIMARY, env=env).returncode == 0
    assert _run(spoke, "--blocked", QUEUE_PRIMARY, env=env).returncode == 0
    # rc 0 alone would also hold if the marker were quietly skipped — assert both REACHED
    # origin, which is what actually gets the spoke un-stuck.
    assert _remote_has_ref(remote, f"refs/tags/gate/{QUEUE_PRIMARY}")
    assert _remote_has_ref(remote, f"refs/tags/blocked/{QUEUE_PRIMARY}")


def test_queue_gate_outranks_an_unmet_precondition(spoke: Path, tmp_path: Path) -> None:
    # When BOTH are unmet, the queue wins. A queue is a structural fact (whole issues left to
    # ship); the preconditions judge whether the CURRENT tip is shippable. "Your tree is dirty"
    # would send the spoke to tidy up and retry the same wrong marker, whereas "you still owe
    # #265" is the real next step — and after shipping #265 the tree is pushed and clean, so
    # the precondition complaint was usually moot anyway.
    state = tmp_path / "afk-state"
    _queue(state, "265")
    (spoke / "work.txt").write_text("uncommitted\n")  # also fails precondition 1 (clean tree)

    proc = _run(spoke, QUEUE_PRIMARY, env={**_GIT_ENV, "AFK_STATE_DIR": str(state)})

    assert proc.returncode == 5, "the queue's distinct code, not the precondition's generic 1"
    assert "265" in proc.stderr
    assert "not clean" not in proc.stderr, "the queue is reported, not the incidental dirt"


# ── CI is the gate (#378): ready/<N> waits for a green run on HEAD's exact SHA ────────
# The full suite runs in CI on every branch push, so the local gate is gone: ready refuses
# on pending / failed / missing CI and succeeds on green. `gh` is stubbed with realistic
# `gh run list --json` output (see _make_ci_gh). --local-gate is the offline escape hatch.


def _ci_env(tmp_path: Path, runs_json: str, **extra: str) -> tuple[dict[str, str], Path]:
    """An env whose `gh run list` answers `runs_json`; polls fast, waits briefly."""
    log = tmp_path / "gh-calls.log"
    env = {
        **_GIT_ENV,
        "PATH": f"{_make_ci_gh(runs_json)}:{os.environ['PATH']}",
        "GH_LOG": str(log),
        "WT_CI_POLL": "1",
        "WT_CI_NONE_GRACE": "0",
        "WT_READY_CI_WAIT": "2",
        **extra,
    }
    return env, log


def test_ready_succeeds_on_green_ci_and_says_so(spoke: Path, remote: Path, tmp_path: Path) -> None:
    env, _ = _ci_env(tmp_path, GREEN_RUNS)

    result = _run(spoke, "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "CI is green" in result.stdout
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_queries_ci_for_the_exact_head_sha(spoke: Path, tmp_path: Path) -> None:
    env, log = _ci_env(tmp_path, GREEN_RUNS)
    head = _git(spoke, "rev-parse", "HEAD").strip()

    _run(spoke, "45", env=env)

    first = log.read_text().splitlines()[0]
    assert f"--commit {head}" in first
    assert "--workflow CI" in first


def test_ready_refused_while_ci_is_pending(spoke: Path, remote: Path, tmp_path: Path) -> None:
    env, _ = _ci_env(tmp_path, _PENDING)

    result = _run(spoke, "45", env=env)

    assert result.returncode != 0
    assert f"CI pending ({_CI_URL})" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")
    assert _git(spoke, "tag", "-l", "ready/45").strip() == ""  # no half-emitted local tag


def test_ready_refused_when_ci_failed_and_names_the_failing_jobs(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    env, _ = _ci_env(tmp_path, _FAILED, GH_JOBS="Pytest suite, ShellCheck")

    result = _run(spoke, "45", env=env)

    assert result.returncode != 0
    assert f"CI failed ({_CI_URL}, failing jobs: Pytest suite, ShellCheck)" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_when_no_ci_run_exists_for_the_sha(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    env, _ = _ci_env(tmp_path, "[]")

    result = _run(spoke, "45", env=env)

    assert result.returncode != 0
    assert "no CI run for this SHA (was it pushed?)" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_no_wait_checks_ci_exactly_once(spoke: Path, tmp_path: Path) -> None:
    env, log = _ci_env(tmp_path, _PENDING, WT_READY_CI_WAIT="600")  # a long wait the flag must skip

    result = _run(spoke, "--no-wait", "45", env=env)

    assert result.returncode != 0
    assert "CI pending" in result.stderr
    assert len(log.read_text().splitlines()) == 1  # one `gh run list`, no polling


def test_ready_polls_until_a_pending_run_turns_green(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # The stub reports in_progress on its first call and success afterwards.
    ghdir = tmp_path / "flip"
    ghdir.mkdir()
    n = tmp_path / "n"
    (ghdir / "gh").write_text(
        "#!/bin/sh\n"
        f'c=$(cat "{n}" 2>/dev/null || echo 0); c=$((c+1)); echo $c > "{n}"\n'
        'if [ "$c" -ge 2 ]; then s=completed; k=success; else s=in_progress; k=""; fi\n'
        f'printf \'[{{"status":"%s","conclusion":"%s","url":"{_CI_URL}","databaseId":1}}]\' "$s" "$k"\n'
    )
    (ghdir / "gh").chmod(0o755)
    env = {
        **_GIT_ENV,
        "PATH": f"{ghdir}:{os.environ['PATH']}",
        "WT_CI_POLL": "1",
        "WT_READY_CI_WAIT": "30",
    }

    result = _run(spoke, "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert int(n.read_text()) >= 2
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_refused_when_gh_is_unavailable_and_points_at_local_gate(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    sandbox = tmp_path / "nogh"
    sandbox.mkdir()
    for tool in (
        "git",
        "bash",
        "python3",
        "mktemp",
        "tee",
        "rm",
        "dirname",
        "sort",
        "tr",
        "awk",
        "sed",
        "head",
        "date",
        "stat",
        "cat",
        "grep",
        "uname",
    ):
        found = shutil.which(tool)
        if found:
            os.symlink(found, sandbox / tool)
    env = {**_GIT_ENV, "PATH": str(sandbox)}

    result = _run(spoke, "45", env=env)

    assert result.returncode != 0
    assert "--local-gate" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_ready_force_skips_the_ci_gate(spoke: Path, remote: Path, tmp_path: Path) -> None:
    env, log = _ci_env(tmp_path, _PENDING, AI_TOOLKIT_READY_FORCE="1")

    result = _run(spoke, "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not log.exists()  # a forced ready never consults CI
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_ci_gate_does_not_apply_to_the_other_markers(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    env, _ = _ci_env(tmp_path, _FAILED)

    for flag, ref in (
        ("--gate", "gate/45"),
        ("--accept", "accept/45"),
        ("--blocked", "blocked/45"),
    ):
        result = _run(spoke, flag, "45", env=env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _remote_has_ref(remote, f"refs/tags/{ref}")


# --- --local-gate: the offline escape hatch --------------------------------------------


def _install_prepush_hook(
    repo: Path, tmp_path: Path, *, exit_code: int = 0, announce: bool = True
) -> Path:
    """A pre-push hook recording the TEST_SELECT_CMD it was handed, then exiting `exit_code`."""
    seen = tmp_path / "hook-saw-cmd"
    hooks = Path(_git(repo, "rev-parse", "--git-path", "hooks").strip())
    hooks = hooks if hooks.is_absolute() else repo / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-push"
    announce_line = (
        'echo "test-select: running custom suite (TEST_SELECT_CMD)" >&2' if announce else ":"
    )
    hook.write_text(
        f"#!/bin/sh\ncat >/dev/null\n{announce_line}\n"
        f'printf "%s" "${{TEST_SELECT_CMD-UNSET}}" >> "{seen}"\nexit {exit_code}\n'
    )
    hook.chmod(0o755)
    return seen


def _offline_env(tmp_path: Path) -> dict[str, str]:
    """A PATH where `gh` fails the way an offline machine's does."""
    ghdir = tmp_path / "offline"
    ghdir.mkdir(exist_ok=True)
    (ghdir / "gh").write_text("#!/bin/sh\nexit 1\n")
    (ghdir / "gh").chmod(0o755)
    return {**_GIT_ENV, "PATH": f"{ghdir}:{os.environ['PATH']}"}


def test_local_gate_runs_the_full_suite_through_the_hook_and_never_calls_gh(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    seen = _install_prepush_hook(spoke, tmp_path)
    env, log = _ci_env(tmp_path, _FAILED)  # CI red: the escape hatch must not consult it

    result = _run(spoke, "--local-gate", "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert '-n auto -m "not serial"' in seen.read_text()  # the former full suite, with xdist
    assert "-m serial" in seen.read_text()
    assert not log.exists()
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_local_gate_works_offline(spoke: Path, remote: Path, tmp_path: Path) -> None:
    _install_prepush_hook(spoke, tmp_path)

    result = _run(spoke, "--local-gate", "45", env=_offline_env(tmp_path))

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_local_gate_is_recorded_in_the_ready_tag_message(spoke: Path, tmp_path: Path) -> None:
    _install_prepush_hook(spoke, tmp_path)

    _run(spoke, "--local-gate", "45")

    body = _git(spoke, "tag", "-l", "--format=%(contents:body)", "ready/45")
    assert "LOCAL_GATE" in body and "--local-gate" in body


def test_a_ci_gated_ready_carries_no_local_gate_note(spoke: Path) -> None:
    _run(spoke, "45")

    assert "LOCAL_GATE" not in _git(spoke, "tag", "-l", "--format=%(contents:body)", "ready/45")


def test_local_gate_failure_blocks_the_marker(spoke: Path, remote: Path, tmp_path: Path) -> None:
    _install_prepush_hook(spoke, tmp_path, exit_code=1)

    result = _run(spoke, "--local-gate", "45")

    assert result.returncode != 0
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_local_gate_refused_without_a_prepush_hook(spoke: Path, remote: Path) -> None:
    result = _run(spoke, "--local-gate", "45")

    assert result.returncode != 0
    assert "pre-push hook" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")


def test_local_gate_still_runs_the_other_preconditions(spoke: Path, tmp_path: Path) -> None:
    _install_prepush_hook(spoke, tmp_path)
    (spoke / "work.txt").write_text("dirty\n")

    result = _run(spoke, "--local-gate", "45")

    assert result.returncode != 0
    assert "working tree" in result.stderr.lower()


@pytest.mark.parametrize(
    "args",
    [
        ("--local-gate", "--no-wait", "45"),
        ("--gate", "--local-gate", "45"),
        ("--accept", "--no-wait", "45"),
    ],
    ids=["gate-vs-wait", "gate-marker", "accept-marker"],
)
def test_ci_flags_are_usage_errors_when_misapplied(spoke: Path, args: tuple[str, ...]) -> None:
    result = _run(spoke, *args)

    assert result.returncode == 2


def test_local_gate_refused_when_the_hook_never_ran_the_suite(
    spoke: Path, remote: Path, tmp_path: Path
) -> None:
    # A hook that exits 0 without announcing the custom suite (disabled / persistent skip) is
    # not proof the suite ran: refuse, and leave no marker local or remote.
    _install_prepush_hook(spoke, tmp_path, announce=False)

    result = _run(spoke, "--local-gate", "45")

    assert result.returncode != 0
    assert "did not report running the suite" in result.stderr
    assert not _remote_has_ref(remote, "refs/tags/ready/45")
    assert _git(spoke, "tag", "-l", "ready/45").strip() == ""


def test_local_gate_ignores_an_inherited_test_select_skip(spoke: Path, tmp_path: Path) -> None:
    seen = _install_prepush_hook(spoke, tmp_path)

    result = _run(spoke, "--local-gate", "45", env={**_GIT_ENV, "TEST_SELECT_SKIP": "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert '-n auto -m "not serial"' in seen.read_text()


def test_a_ready_whose_gate_failed_leaves_no_local_tag(spoke: Path, tmp_path: Path) -> None:
    _install_prepush_hook(spoke, tmp_path, exit_code=1)

    result = _run(spoke, "--local-gate", "45")

    assert result.returncode != 0
    assert _git(spoke, "tag", "-l", "ready/45").strip() == ""  # the hub reads local tags


# ── Orca: the PLAN gate blocks in `ask`; ready / blocked send worker_done (#365) ─────────────


def _orca_env(**extra: str) -> dict[str, str]:
    """A spoke session: the role tag plus a coordinator-bound terminal, so Orca paths engage."""
    return {**_GIT_ENV, "WT_SPOKE": "45", "ORCA_TERMINAL_HANDLE": "term_w", **extra}


def _ask_calls(orca_bin: Path) -> list[list[str]]:
    from _orca_stub import orca_calls

    return [c for c in orca_calls(orca_bin) if c[:2] == ["orchestration", "ask"]]


def _answer(orca_bin: Path, **result: object) -> None:
    from _orca_stub import orca_scenario

    orca_scenario(orca_bin, {"orchestration ask": [{"out": {"ok": True, "result": result}}]})


def test_gate_blocks_in_ask_with_options_and_a_timeout_under_the_bash_limit(
    spoke: Path, orca_bin: Path
) -> None:
    _answer(orca_bin, messageId="m1", answer="Approved -- proceed.")

    result = _run(spoke, "--gate", "45", "-m", "the plan", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = _ask_calls(orca_bin)
    assert call[call.index("--options") + 1] == "approve,revise"
    assert int(call[call.index("--timeout-ms") + 1]) < 120_000
    assert "the plan" in call[call.index("--question") + 1]


def test_gate_approve_consumes_its_own_tag_and_artifact(
    spoke: Path, remote: Path, orca_bin: Path
) -> None:
    _answer(orca_bin, messageId="m1", answer="Approved -- proceed.")

    result = _run(spoke, "--gate", "45", "-m", "the plan", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(spoke, "tag", "-l", "gate/45").strip() == ""
    assert not _remote_has_ref(remote, "refs/tags/gate/45")
    assert not (spoke / ".ai-toolkit" / "gate-45.md").exists()


def test_gate_revise_prints_the_reply_exits_3_and_keeps_the_park(
    spoke: Path, orca_bin: Path
) -> None:
    _answer(orca_bin, messageId="m1", answer="Revise: split step 2.")

    result = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())

    assert result.returncode == 3
    assert "Revise: split step 2." in result.stdout
    assert _git(spoke, "tag", "-l", "gate/45").strip() == "gate/45"


def test_gate_timeout_keeps_the_question_pending_and_a_rerun_resumes_it(
    spoke: Path, orca_bin: Path
) -> None:
    _answer(orca_bin, messageId="m_pending", answer=None, timedOut=True)

    first = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())
    _answer(orca_bin, messageId="m_pending", answer="Approved.")
    second = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())

    assert first.returncode == 6
    assert "PENDING" in first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    resume = _ask_calls(orca_bin)[-1]
    assert resume[resume.index("--resume") + 1] == "m_pending"
    assert "--question" not in resume
    assert not (spoke / ".ai-toolkit" / "gate-45.ask").exists()


def test_gate_failure_exits_1_and_never_reads_as_approval(spoke: Path, orca_bin: Path) -> None:
    from _orca_stub import orca_scenario

    orca_scenario(
        orca_bin,
        {
            "orchestration ask": [
                {"rc": 1, "out": {"ok": False, "error": {"code": "dispatch_capability_invalid"}}}
            ]
        },
    )

    result = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())

    assert result.returncode == 1
    assert _git(spoke, "tag", "-l", "gate/45").strip() == "gate/45"


def test_gate_outside_an_orca_worker_parks_tag_only_without_asking(
    spoke: Path, orca_bin: Path
) -> None:
    result = _run(spoke, "--gate", "45", "-m", "plan")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "tag-only" in result.stderr
    assert _ask_calls(orca_bin) == []


def test_the_capability_flag_is_remembered_and_passed_to_ask(spoke: Path, orca_bin: Path) -> None:
    _answer(orca_bin, messageId="m1", answer="Approved.")

    _run(spoke, "--gate", "45", "-m", "plan", "--dispatch-capability", "dcap_x", env=_orca_env())

    (call,) = _ask_calls(orca_bin)
    assert call[call.index("--dispatch-capability") + 1] == "dcap_x"
    assert (spoke / ".ai-toolkit" / "dispatch-capability").read_text().strip() == "dcap_x"


def _sends(orca_bin: Path) -> list[list[str]]:
    from _orca_stub import orca_calls

    return [c for c in orca_calls(orca_bin) if c[:2] == ["orchestration", "send"]]


def _record_dispatch(repo: Path) -> None:
    (repo / ".git" / "info" / "exclude").write_text(".ai-toolkit/\n")
    (repo / ".ai-toolkit").mkdir(exist_ok=True)
    (repo / ".ai-toolkit" / "identity").write_text("issue=45\norca_dispatch_id=ctx_9\n")


def test_ready_sends_worker_done_succeeded_after_the_tag_push(
    spoke: Path, remote: Path, orca_bin: Path
) -> None:
    _record_dispatch(spoke)

    result = _run(spoke, "45", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")
    (send,) = _sends(orca_bin)
    assert send[send.index("--type") + 1] == "worker_done"
    assert send[send.index("--outcome") + 1] == "succeeded"


def test_blocked_sends_worker_done_failed(spoke: Path, orca_bin: Path) -> None:
    _record_dispatch(spoke)

    result = _run(spoke, "--blocked", "45", "-m", "stuck", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    (send,) = _sends(orca_bin)
    assert send[send.index("--outcome") + 1] == "failed"


def test_a_failing_worker_done_never_fails_the_emission(
    spoke: Path, remote: Path, orca_bin: Path
) -> None:
    from _orca_stub import orca_scenario

    _record_dispatch(spoke)
    orca_scenario(orca_bin, {"orchestration send": [{"rc": 1, "out": {"ok": False}}]})

    result = _run(spoke, "45", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_has_ref(remote, "refs/tags/ready/45")


def test_no_worker_done_outside_a_spoke_session_or_for_a_packed_subtask(
    spoke: Path, orca_bin: Path
) -> None:
    _record_dispatch(spoke)

    _run(spoke, "--blocked", "45", "-m", "hub escalation")
    _run(spoke, "46", env=_orca_env())

    assert _sends(orca_bin) == []


def test_a_pending_ask_from_a_previous_dispatch_is_discarded_and_asked_afresh(
    spoke: Path, orca_bin: Path
) -> None:
    _record_dispatch(spoke)  # identity: orca_dispatch_id=ctx_9
    (spoke / ".ai-toolkit" / "gate-45.ask").write_text("m_old ctx_old\n")
    _answer(orca_bin, messageId="m_new", answer="Approved.")

    result = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())

    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = _ask_calls(orca_bin)
    assert "--resume" not in call, (
        "a restarted worker owns a new terminal: the old question is dead"
    )


def test_a_timed_out_ask_is_kept_bound_to_its_dispatch_and_a_failed_one_is_dropped(
    spoke: Path, orca_bin: Path
) -> None:
    from _orca_stub import orca_scenario

    _record_dispatch(spoke)
    _answer(orca_bin, messageId="m_pending", answer=None, timedOut=True)
    _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())
    kept = (spoke / ".ai-toolkit" / "gate-45.ask").read_text().split()
    orca_scenario(orca_bin, {"orchestration ask": [{"rc": 1, "out": {"ok": False}}]})

    failed = _run(spoke, "--gate", "45", "-m", "plan", env=_orca_env())

    assert kept == ["m_pending", "ctx_9"]
    assert failed.returncode == 1
    assert not (spoke / ".ai-toolkit" / "gate-45.ask").exists()


def test_a_ci_refusal_sends_no_worker_done(spoke: Path, tmp_path: Path, orca_bin: Path) -> None:
    # worker_done tells the coordinator the work is READY: a ready refused by the CI gate (#378) exits
    # before the tag, so nothing may be announced.
    _record_dispatch(spoke)
    env, _ = _ci_env(tmp_path, _PENDING, WT_SPOKE="45", ORCA_TERMINAL_HANDLE="term_w")

    result = _run(spoke, "45", env=env)

    assert result.returncode != 0
    assert _sends(orca_bin) == []


# ── per-step Orca worktree status (#388) ──────────────────────────────────────────────
# Each marker publishes its step as the Orca worktree comment so the sidebar shows where the
# spoke is. Spoke-only (WT_SPOKE): the hub also runs this script over a spoke (--blocked) and
# must not relabel its own worktree.


def _status_env(tmp_path: Path, base: dict[str, str], *, spoke_role: bool = True):
    from _orca_stub import install_orca_stub, stub_env

    bindir = tmp_path / "orca-bin"
    bindir.mkdir()
    env = {**base, **install_orca_stub(bindir)}
    env.pop("WT_SPOKE", None)
    if spoke_role:
        env["WT_SPOKE"] = OWN
    return stub_env(bindir, env), bindir


def _step_calls(bindir: Path) -> list[list[str]]:
    from _orca_stub import orca_calls

    return [c for c in orca_calls(bindir) if c[:2] == ["worktree", "set"]]


def test_gate_publishes_the_plan_gate_step(spoke: Path, tmp_path: Path) -> None:
    env, bindir = _status_env(tmp_path, _GIT_ENV)

    result = _run(spoke, "--gate", "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _step_calls(bindir) == [
        [
            "worktree",
            "set",
            "--worktree",
            f"path:{spoke.resolve()}",
            "--comment",
            "cycle: plan gate",
            "--workspace-status",
            "in-progress",
            "--json",
        ]
    ]


def test_ready_publishes_the_ready_step(spoke: Path, tmp_path: Path) -> None:
    env, bindir = _status_env(tmp_path, _GIT_ENV)

    result = _run(spoke, "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [c[c.index("--comment") + 1] for c in _step_calls(bindir)] == ["cycle: ready"]


@pytest.mark.parametrize(("runs", "step"), [(_PENDING, "CI pending"), (_FAILED, "CI failed")])
def test_a_ci_refused_ready_publishes_the_ci_step(
    spoke: Path, tmp_path: Path, runs: str, step: str
) -> None:
    env, _ = _ci_env(tmp_path, runs)
    env, bindir = _status_env(tmp_path, env)

    result = _run(spoke, "45", env=env)

    assert result.returncode == 1
    assert [c[c.index("--comment") + 1] for c in _step_calls(bindir)] == [f"cycle: {step}"]


def test_a_marker_outside_a_spoke_never_touches_the_worktree_comment(
    spoke: Path, tmp_path: Path
) -> None:
    env, bindir = _status_env(tmp_path, _GIT_ENV, spoke_role=False)

    result = _run(spoke, "--blocked", "45", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _step_calls(bindir) == []
