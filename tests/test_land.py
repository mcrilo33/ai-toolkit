import json
import os
import re
import shutil
import subprocess

import pytest
from conftest import V2, git

LAND = str(V2 / "scripts/land.sh")
BRANCH = "9-feat"
GREEN = json.dumps([{"status": "completed", "conclusion": "success", "url": "u"}])
HOOK = """#!/bin/sh
Z=0000000000000000000000000000000000000000
while read old new ref; do
  [ "$new" = "$Z" ] && k=delete || k=push
  printf 'git\\037%s\\037%s\\n' "$k" "${ref#refs/heads/}" >> "$STUB_DIR/calls.log"
done
"""
POST_LAND = """#!/bin/bash
printf 'post-land' >> "$STUB_DIR/calls.log"; for a in "$@"; do printf '\\037%s' "$a" >> "$STUB_DIR/calls.log"; done
printf '\\037BASE_BRANCH=%s\\n' "$BASE_BRANCH" >> "$STUB_DIR/calls.log"; exit "${PL_RC:-0}"
"""
DISPATCH_GH = """#!/bin/sh
# a CI that runs only on workflow_dispatch: the workflow's unfiltered listing holds the gh.run_list reply once per dispatched sha; BY_COMMIT replaces what any sha-filtered listing answers
case "$1 $2 $*" in
  "workflow run "*)
    [ -n "$RUN_LOST" ] || git -C "$ORIGIN" rev-parse "$5" >> "$STUB_DIR/dispatched"
    [ -z "$DURING" ] || [ -f "$STUB_DIR/during" ] || { touch "$STUB_DIR/during"; sh -c "$DURING" || exit 1; } ;;
  "run list "*--commit*) [ -z "$BY_COMMIT" ] || { printf '%s' "$BY_COMMIT"; exit 0; } ;;
  "run list "*--workflow*)
    o="$(gh "$@")" || exit 1
    printf '%s' "$o" | jq -c --arg s "$(cat "$STUB_DIR/dispatched" 2> /dev/null)" '. as $r | [(($s / "\\n")[] | select(. != "")) as $h | $r[] | . + {headSha: $h}]'
    exit ;;
esac
exec gh "$@"
"""
DISPATCH = ["workflow", "run", "ci.yml", "--ref", BRANCH]
SLOW_GIT = """#!/bin/sh
# diff-tree answers late, so a hook that exits without reading it is gone by the time git writes (#619); DIFF_TREE_FAIL makes it fail instead
case " $* " in *" diff-tree "*) sleep 0.3; [ -z "$DIFF_TREE_FAIL" ] || exit 128 ;; esac
exec "$REAL_GIT" "$@"
"""
NO_WORKFLOW_GH = """#!/bin/sh
case "$*" in "run list "*--workflow*) echo "HTTP 404: workflow ci.yml not found on the default branch" >&2; exit 1 ;; esac
exec gh "$@"
"""


def commit(cwd, name, text="x", push=None, msg=None):
    (cwd / name).parent.mkdir(exist_ok=True)
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-qm", msg or f"add {name}")
    if push:
        git(cwd, "push", "-q", "origin", push)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture(scope="session")
def origin_template(origin_template, tmp_path_factory):   # per xdist worker: the shared origin and clone plus BRANCH, one feature commit ahead of main and pushed; each test gets a worktree of it
    base = tmp_path_factory.mktemp("land_template")
    for d in ("origin.git", "root"):
        shutil.copytree(origin_template / d, base / d)
    root, env = base / "root", {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def sh(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, env=env, check=True, capture_output=True, text=True).stdout.strip()

    sh("remote", "set-url", "origin", str(base / "origin.git"))
    sh("checkout", "-q", "-b", BRANCH)
    (root / "feature.txt").write_text("x")
    for a in (["add", "feature.txt"], ["commit", "-qm", "add feature.txt"], ["push", "-q", "origin", BRANCH], ["checkout", "-q", "main"]):
        sh(*a)
    (base / "tip").write_text(sh("rev-parse", BRANCH))
    sh("worktree", "add", "-q", str(base / BRANCH), BRANCH)
    return base


@pytest.fixture
def L(stubs, repo, run, tmp_path, link_script, origin_template):
    origin = tmp_path / "origin.git"
    (origin / "hooks").mkdir()   # the template has no sample hooks
    link_script(origin / "hooks/post-receive", HOOK)
    wt = tmp_path / BRANCH
    tip = (origin_template / "tip").read_text()
    log = tmp_path / "stubs/calls.log"
    log.write_text("")   # drop the setup pushes: only land's own calls count
    stubs.reply("orca.worktree_show", json.dumps({"result": {"worktree": {"path": str(wt), "branch": f"refs/heads/{BRANCH}"}}}))
    stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": [{"path": str(wt), "linkedIssue": 9, "branch": f"refs/heads/{BRANCH}"},
                                                                           {"path": "/other-project", "linkedIssue": 9, "repoId": "other"}]}}))   # another repo's #9 must never be picked (#531)
    stubs.reply("orca.orchestration_worker_list",
                json.dumps({"result": {"workers": [{"dispatchId": "ctx_other", "resource": {"worktreeId": "r::/elsewhere"}},
                                                   {"dispatchId": "ctx_nowt", "resource": {"worktreeId": None}},   # one row without a worktree id must not drop the lookup
                                                   {"dispatchId": "ctx_nores"},
                                                   {"dispatchId": "ctx_9", "resource": {"worktreeId": f"r::{wt}"}}]}}))
    stubs.reply("gh.run_list", GREEN)

    def go(*args, cwd=None, **env):   # REVIEW_CMD: an approval that records nothing, so no test starts the real review.sh
        return run(["bash", LAND, *args], cwd=cwd or repo.root, **{"AI_TOOLKIT_POLL": 0, "CI_TRIES": 3, "REVIEW_CMD": "true", **env})

    def trail():   # every orca/gh call and every ref update on origin, in order
        rows = [ln.split("\x1f") for ln in log.read_text().splitlines()]
        return [(r[0], *[a for a in r[1:] if a not in ("--json",)]) for r in rows]

    def other_push(name, text="y"):   # somebody else moves origin/main
        o = tmp_path / "other"
        if not o.exists():
            subprocess.run(["git", "clone", "-q", str(origin), str(o)], check=True, capture_output=True)
        sha = commit(o, name, text, push="main")
        log.write_text("")   # setup, not part of land's trail
        return sha

    return type("L", (), {"go": staticmethod(go), "trail": staticmethod(trail), "other_push": staticmethod(other_push), "wt": wt, "tip": tip,
                              "root": repo.root, "origin": origin, "stubs": stubs, "tmp": tmp_path, "git": staticmethod(git)})


def main_sha(L):
    return git(L.origin, "rev-parse", "main")


def no_side_effects(L, before):
    assert main_sha(L) == before
    assert not [t for t in L.trail() if t[:3] in (("gh", "issue", "close"), ("orca", "worktree", "rm"))]


def test_ci_land_runs_every_step_in_order(L):
    r = L.go("9")
    assert r.returncode == 0, r.stderr
    sha = main_sha(L)
    assert sha == L.tip and git(L.root, "rev-parse", "HEAD") == sha
    t = L.trail()
    assert t == [
        ("orca", "worktree", "list", "--repo", f"path:{L.root.resolve()}"),
        ("orca", "worktree", "show", "--worktree", f"path:{L.wt}"),
        ("gh", "run", "list", "--commit", L.tip, "databaseId,status,conclusion,url"),
        ("git", "push", "main"),
        ("gh", "issue", "close", "9", "-c", f"landed in {sha}"),
        ("gh", "issue", "edit", "9", "--remove-label", "status:in-progress"),
        ("git", "delete", BRANCH),
        ("orca", "orchestration", "worker-list", "--full"),
        ("orca", "orchestration", "worker-release", "--dispatch", "ctx_9", *t[8][5:]),
        ("orca", "worktree", "rm", "--worktree", f"path:{L.wt}", "--run-hooks"),
    ]
    assert "--retry-request" in t[8]
    assert "no dispatch found" not in r.stderr
    # a repo without the sync sources is no toolkit checkout: land installs nothing and touches no installed copy
    assert not (L.root / ".ai-toolkit").exists() and (L.root / ".claude/hooks/guard.sh").read_text() == "#!/bin/sh\n"


def test_explicit_dispatch_skips_the_worker_list_lookup(L):
    assert L.go("--dispatch", "ctx_x", "9").returncode == 0
    assert ("orca", "orchestration", "worker-list") not in [t[:3] for t in L.trail()]
    assert next(t for t in L.trail() if t[2:3] == ("worker-release",))[3:5] == ("--dispatch", "ctx_x")


def run_log(job, step, failed=()):   # `gh run view --log-failed`: job TAB step TAB timestamp message, 100 lines, the pytest summary lines near the top
    rows = [f"filler {i:03d} " + "x" * 50 for i in range(1, 101)]
    rows[4:4 + len(failed)] = failed
    return "\n".join(f"{job}\t{step}\t2026-11-04T10:00:00.0000000Z {r}" for r in rows) + "\n"


def digest_of(r):
    return [ln for ln in r.stdout.splitlines() if ln.startswith("CI_FAILURE: ")]


RED = json.dumps([{"databaseId": 11, "status": "completed", "conclusion": "success"}, {"databaseId": 12, "status": "completed", "conclusion": "failure"},
                  {"databaseId": 13, "status": "completed", "conclusion": "cancelled"}])


def test_a_red_ci_merges_nothing_and_relays_the_failing_job_step_tests_and_tail_within_a_bound(L):
    L.stubs.reply("gh.run_list", RED)
    L.stubs.reply("gh.run_view", run_log("test", "pytest", ["FAILED tests/test_a.py::test_x - assert 1 == 2", "ERROR tests/test_b.py::test_y"]), n=1)
    L.stubs.reply("gh.run_view", run_log("lint", "ruff"), n=2)
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and "red" in r.stderr and r.stderr.strip().splitlines()[-1].endswith(f"CI is red for {L.tip}")
    no_side_effects(L, before)
    assert not [t for t in L.trail() if t[0] == "git" or t[:3] == ("gh", "run", "rerun")]   # a real failure is never rerun
    d = digest_of(r)
    assert {"CI_FAILURE: failed: test / pytest", "CI_FAILURE: FAILED tests/test_a.py::test_x - assert 1 == 2", "CI_FAILURE: ERROR tests/test_b.py::test_y"} <= set(d)
    assert any("filler 100" in ln for ln in d) and not any("filler 050" in ln for ln in d)   # the last lines of the step, not the whole log
    assert not any("2026-11-04" in ln for ln in d)   # the timestamp column is noise
    assert 0 < len(r.stdout.encode()) <= 4000   # the whole digest, two red runs: stdout carries nothing else
    assert r.stdout.endswith("\n") and len(d) == len(r.stdout.splitlines())   # the cap cuts on a line boundary: stderr's refusal line is never glued to a cut line (the coordinator reads both streams as one)
    assert [t for t in L.trail() if t[:3] == ("gh", "run", "view")] == [("gh", "run", "view", "12", "--log-failed"), ("gh", "run", "view", "13", "--log-failed")]


def test_a_red_ci_whose_log_cannot_be_fetched_is_the_plain_refusal(L):
    L.stubs.reply("gh.run_list", RED)
    L.stubs.reply("gh.run_view", "boom", rc=1)
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and "CI is red" in r.stderr and "CI_FAILURE" not in r.stdout
    no_side_effects(L, before)


def test_ci_that_has_not_started_or_is_pending_is_polled_then_times_out(L):
    L.stubs.reply("gh.run_list", "[]", n=1)
    L.stubs.reply("gh.run_list", json.dumps([{"status": "in_progress", "conclusion": ""}]), n=2)
    L.stubs.reply("gh.run_list", GREEN, n=3)
    assert L.go("9").returncode == 0
    assert len([t for t in L.trail() if t[:3] == ("gh", "run", "list")]) == 3


def test_ci_that_never_finishes_times_out_without_merging(L):
    L.stubs.reply("gh.run_list", "[]")
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and "timed out" in r.stderr
    no_side_effects(L, before)


def api(L, path, out, rc=0, n=None):   # a `gh api repos/{owner}/{repo}/<path>` reply: the stub keys it by `gh.<arg1>_<arg2>`, the second argument being the URL
    key = re.sub(r"[^A-Za-z0-9_]", "_", "api_repos/{owner}/{repo}/" + path)
    L.stubs.reply(f"gh.{key}", out, rc=rc, n=n)


def check_runs(L, runs, n=None):   # the per-commit check-runs endpoint
    api(L, f"commits/{L.tip}/check-runs?per_page=100", json.dumps({"total_count": len(runs), "check_runs": runs}), n=n)


def test_a_green_commit_whose_run_the_filtered_listing_misses_lands_from_its_check_runs(L):
    L.stubs.reply("gh.run_list", "[]")
    check_runs(L, [{"status": "completed", "conclusion": c, "details_url": "https://github.com/o/r/actions/runs/7/job/1"} for c in ("success", "skipped", "neutral")])
    r = L.go("9")
    assert r.returncode == 0 and "timed out" not in r.stderr
    assert main_sha(L) == L.tip
    assert [t[:2] for t in L.trail() if t[:2] == ("gh", "api")]


def test_a_red_check_run_the_filtered_listing_misses_refuses_and_relays_the_digest_of_the_run_parsed_from_its_details_url(L):
    L.stubs.reply("gh.run_list", "[]")
    check_runs(L, [{"status": "completed", "conclusion": "success", "details_url": "https://github.com/o/r/actions/runs/5/job/1"},
                   {"status": "completed", "conclusion": "failure", "details_url": "https://github.com/o/r/actions/runs/77/job/2"},
                   {"status": "completed", "conclusion": "timed_out", "details_url": "https://github.com/o/r/actions/runs/77/job/3"},
                   {"status": "completed", "conclusion": "failure", "details_url": "https://ci.example.com/build/9"},
                   {"status": "completed", "conclusion": "failure", "details_url": None}])   # no run id to parse: the plain refusal
    L.stubs.reply("gh.run_view", run_log("test", "pytest", ["FAILED tests/test_a.py::test_x - assert 1 == 2"]))
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and "CI is red" in r.stderr and "timed out" not in r.stderr
    no_side_effects(L, before)
    assert "CI_FAILURE: FAILED tests/test_a.py::test_x - assert 1 == 2" in digest_of(r)
    assert [t for t in L.trail() if t[:3] == ("gh", "run", "view")] == [("gh", "run", "view", "77", "--log-failed")]


@pytest.mark.parametrize("url", ["https://ci.example.com/build/9", None])
def test_a_failing_check_run_without_an_actions_run_id_still_refuses_with_no_digest_to_fetch(L, url):
    L.stubs.reply("gh.run_list", "[]")
    check_runs(L, [{"status": "completed", "conclusion": "success", "details_url": "https://github.com/o/r/actions/runs/5/job/1"},
                   {"status": "completed", "conclusion": "failure", "details_url": url}])
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and "CI is red" in r.stderr
    no_side_effects(L, before)
    assert not [t for t in L.trail() if t[:3] == ("gh", "run", "view")] and not r.stdout


@pytest.fixture
def D(L, link_script):   # a land with CI_DISPATCH=ci.yml against DISPATCH_GH
    fake = link_script(L.tmp / "dispatch-gh", DISPATCH_GH)

    def go(**env):
        return L.go("9", CI_DISPATCH="ci.yml", AI_TOOLKIT_GH=fake, ORIGIN=L.origin, **env)

    def dispatches():
        return [c for c in L.stubs.calls("gh") if c[:2] == ["workflow", "run"]]

    return type("D", (), {"go": staticmethod(go), "dispatches": staticmethod(dispatches)})


def test_ci_dispatch_starts_one_run_per_tip_again_after_a_merge_of_the_base_and_lands(L, D):
    L.other_push("seed.txt")   # creates the clone; main moves again during the first gate
    r = D.go(DURING=f"cd {L.tmp}/other && echo z > z.txt && git add z.txt && git commit -qm z && git push -q origin main")
    assert r.returncode == 0, r.stderr
    assert D.dispatches() == [DISPATCH, DISPATCH]
    gated = (L.tmp / "stubs/dispatched").read_text().split()
    assert len(set(gated)) == 2 and gated[-1] == main_sha(L)


@pytest.mark.parametrize("by_commit", [GREEN, "[]"], ids=["another-workflows-green", "from-the-check-runs-too"])
def test_a_dispatched_run_that_ends_red_refuses_with_the_digest_after_a_single_dispatch(L, D, by_commit):
    for n in range(1, 6):
        L.stubs.reply("gh.run_list", json.dumps([{"status": "in_progress", "conclusion": ""}]), n=n)
    L.stubs.reply("gh.run_list", RED)
    L.stubs.reply("gh.run_view", run_log("test", "pytest", ["FAILED tests/test_a.py::test_x - assert 1 == 2"]))
    before = main_sha(L)
    check_runs(L, [{"status": "completed", "conclusion": "failure", "details_url": "https://github.com/o/r/actions/runs/12/job/1"}])   # read when the by-commit listing is empty
    r = D.go(CI_TRIES=10, BY_COMMIT=by_commit)   # either way the by-commit listing misses the dispatched run
    assert r.returncode == 4 and r.stderr.strip().splitlines()[-1].endswith(f"CI is red for {L.tip}"), r.stderr
    assert "CI_FAILURE: FAILED tests/test_a.py::test_x - assert 1 == 2" in digest_of(r)
    assert [t[3] for t in L.trail() if t[:3] == ("gh", "run", "view")] == ["12", "13"]   # one digest per red run, however many sources name it
    assert D.dispatches() == [DISPATCH]
    no_side_effects(L, before)


@pytest.mark.parametrize("listed,by_commit,rc,dispatched", [(True, "", 0, []), (True, "[]", 0, []), (False, "", 4, [DISPATCH])],
                         ids=["its-own-run", "its-own-run-the-by-commit-listing-misses", "only-another-workflows-run"])
def test_only_a_run_of_the_dispatched_workflow_counts_as_the_tips_run(L, D, listed, by_commit, rc, dispatched):
    (L.tmp / "stubs/dispatched").write_text(f"{L.tip}\n" if listed else "")   # listed: a push or pull_request run of ci.yml already exists
    r = D.go(RUN_LOST="1", BY_COMMIT=by_commit)   # a dispatched run never shows: without its own run, another workflow's green one is all there is
    assert r.returncode == rc and D.dispatches() == dispatched, r.stderr
    assert (main_sha(L) == L.tip) is listed


def test_a_workflow_github_does_not_know_exits_4_at_once_with_the_cause(L, link_script):
    fake = link_script(L.tmp / "no-workflow-gh", NO_WORKFLOW_GH)
    before = main_sha(L)
    r = L.go("9", CI_DISPATCH="ci.yml", AI_TOOLKIT_GH=fake)
    last = r.stderr.strip().splitlines()[-1]
    assert r.returncode == 4 and all(w in last for w in ("cannot start CI", "ci.yml", "workflow_dispatch", "HTTP 404")), r.stderr
    assert not L.stubs.calls("gh")   # no dispatch, and no other look
    no_side_effects(L, before)


PENDING = json.dumps([{"status": "in_progress", "conclusion": ""}])


@pytest.mark.parametrize("looks", [["[]", PENDING, None], [None, "[]"]], ids=["after-the-run-is-found", "is-not-an-empty-look"])
def test_a_failed_listing_starts_no_second_run(L, D, looks):   # None: that look at the workflow's listing fails
    (L.tmp / "stubs/dispatched").write_text(f"{L.tip}\n")
    for n, out in enumerate(looks, 1):
        L.stubs.reply("gh.run_list", out or "", rc=int(out is None), n=n)
    L.stubs.reply("gh.run_list", GREEN)
    r = D.go(BY_COMMIT=GREEN, CI_TRIES=10)
    assert r.returncode == 0 and D.dispatches() == [], r.stderr
    assert main_sha(L) == L.tip


def test_a_failing_dispatch_exits_4_naming_the_workflow_and_the_missing_trigger(L):
    L.stubs.reply("gh.run_list", "[]")
    L.stubs.reply("gh.workflow_run", "could not create workflow dispatch event:\nHTTP 422", rc=1)
    before = main_sha(L)
    r = L.go("9", CI_DISPATCH="ci.yml")
    last = r.stderr.strip().splitlines()[-1]   # the coordinator reads the last line
    assert r.returncode == 4 and all(w in last for w in ("ci.yml", "workflow_dispatch", "default branch", "HTTP 422")), r.stderr
    calls = L.stubs.calls("gh")
    assert [c[:2] for c in calls] == [["run", "list"], ["run", "list"], ["workflow", "run"]]   # the second empty listing dispatches, not the first: a PR's run may not be listed yet
    assert calls[-1] == DISPATCH
    no_side_effects(L, before)


NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"   # GitHub's annotation, verbatim
RED_12 = json.dumps([{"databaseId": 12, "status": "completed", "conclusion": "failure"}])
CANCELLED = (2, "completed", "cancelled")


def jobs(L, *rows, attempt=1, total=None, rc=0, n=None):   # the jobs of run 12's latest attempt, rows = (job id, status, conclusion)
    found = [{"id": i, "status": s, "conclusion": c, "run_attempt": attempt} for i, s, c in rows]
    api(L, "actions/runs/12/jobs?per_page=100", json.dumps({"total_count": total or len(found), "jobs": found}), rc=rc, n=n)


def annotate(L, job, message=NO_RUNNER, rc=0):
    api(L, f"check-runs/{job}/annotations", json.dumps([{"annotation_level": "failure", "message": message}]), rc=rc)


def reruns(L):
    return [c for c in L.stubs.calls("gh") if c[:2] == ["run", "rerun"]]


@pytest.mark.parametrize("source", ["listing", "check-runs", "dispatch"])
def test_a_job_that_got_no_runner_is_rerun_once_and_the_green_rerun_lands(L, D, source):
    """The listing keeps showing attempt 1 after the rerun: that is not a second result, even when a jobs read fails then, and the new attempt gets its own CI_TRIES."""
    red_check = {"status": "completed", "conclusion": "cancelled", "details_url": "https://github.com/o/r/actions/runs/12/job/2"}
    if source == "check-runs":
        L.stubs.reply("gh.run_list", "[]")
        for n in range(1, 6):
            check_runs(L, [red_check], n=n)
        check_runs(L, [{**red_check, "conclusion": "success"}])
    else:
        for n in range(1, 8 if source == "dispatch" else 6):   # dispatch: its first two looks come before the run exists
            L.stubs.reply("gh.run_list", RED_12, n=n)
    jobs(L, (1, "completed", "success"), CANCELLED, n=1)
    jobs(L, (1, "completed", "success"), CANCELLED, n=2)   # still the old attempt
    jobs(L, rc=1, n=3)   # no new result was seen: still not a red CI
    jobs(L, (3, "queued", None), attempt=2, n=4)
    jobs(L, (3, "completed", "success"), attempt=2)   # done, the listing not yet
    annotate(L, 2)
    r = D.go(CI_TRIES=5, BY_COMMIT="[]") if source == "dispatch" else L.go("9", CI_TRIES=5)
    assert r.returncode == 0, r.stderr
    assert main_sha(L) == L.tip and reruns(L) == [["run", "rerun", "12", "--failed"]]
    assert D.dispatches() == ([DISPATCH] if source == "dispatch" else [])


@pytest.mark.parametrize("rerun_rc, count, why", [(0, 2, ""), (1, 0, ": gh run rerun 12 failed: could not rerun: HTTP 403")], ids=["reruns-spent", "rerun-fails"])
def test_a_job_that_never_gets_a_runner_exits_4_with_its_own_last_line_after_a_bounded_number_of_reruns(L, rerun_rc, count, why):
    L.stubs.reply("gh.run_list", RED_12)
    L.stubs.reply("gh.run_rerun", "could not rerun:\nHTTP 403" if rerun_rc else "", rc=rerun_rc)
    jobs(L, CANCELLED, n=1)
    jobs(L, CANCELLED, n=2)   # the old attempt again: it spends no rerun
    jobs(L, (3, "completed", "cancelled"), attempt=2, n=3)
    jobs(L, (4, "completed", "cancelled"), attempt=3)
    for job in (2, 3, 4):
        annotate(L, job)
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and r.stderr.strip().splitlines()[-1] == f"land.sh: CI got no runner for {L.tip} ({count} reruns){why}", r.stderr
    assert len(reruns(L)) == (count or 1) and not [c for c in L.stubs.calls("gh") if c[:2] == ["run", "view"]]
    no_side_effects(L, before)


@pytest.mark.parametrize("case", ["cancelled-by-hand", "beside-a-real-failure", "jobs-read-fails", "jobs-page-truncated", "annotations-read-fails", "check-without-a-run-id", "another-run-with-a-real-failure"])
def test_a_red_ci_that_is_not_proven_to_be_only_missing_runners_stays_red_with_no_rerun(L, case):
    L.stubs.reply("gh.run_list", RED_12)
    rows = [CANCELLED, (3, "completed", "failure")] if case == "beside-a-real-failure" else [CANCELLED]
    jobs(L, *rows, rc=int(case == "jobs-read-fails"), total=101 if case == "jobs-page-truncated" else None)
    annotate(L, 2, "The run was canceled by @someone." if case == "cancelled-by-hand" else NO_RUNNER, rc=int(case == "annotations-read-fails"))
    annotate(L, 3, "Process completed with exit code 1.")
    if case == "another-run-with-a-real-failure":
        L.stubs.reply("gh.run_list", json.dumps([*json.loads(RED_12), {"databaseId": 13, "status": "completed", "conclusion": "failure"}]))
        api(L, "actions/runs/13/jobs?per_page=100", json.dumps({"total_count": 1, "jobs": [{"id": 3, "status": "completed", "conclusion": "failure", "run_attempt": 1}]}))
    if case == "check-without-a-run-id":
        L.stubs.reply("gh.run_list", "[]")
        check_runs(L, [{"status": "completed", "conclusion": "cancelled", "details_url": "https://github.com/o/r/actions/runs/12/job/2"},
                       {"status": "completed", "conclusion": "failure", "details_url": "https://ci.example.com/build/9"}])
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 4 and r.stderr.strip().splitlines()[-1].endswith(f"CI is red for {L.tip}"), r.stderr
    assert not reruns(L)
    no_side_effects(L, before)


def test_main_moved_merges_main_on_the_spoke_and_checks_the_merged_tip(L):
    moved = L.other_push("from_main.txt")
    r = L.go("9")
    assert r.returncode == 0, r.stderr
    sha = main_sha(L)
    assert sha != L.tip and git(L.root, "rev-parse", f"{sha}^2") == moved   # merge commit: main is its second parent
    assert git(L.root, "ls-tree", "--name-only", "-r", sha).split() == ["README", "feature.txt", "from_main.txt"]
    t = L.trail()
    assert [x for x in t if x[0] == "git"] == [("git", "push", BRANCH), ("git", "push", "main"), ("git", "delete", BRANCH)]
    assert [x for x in t if x[:3] == ("gh", "run", "list")][-1][4] == sha   # CI was asked about the merged tip


def test_a_merge_conflict_exits_5_and_leaves_the_spoke_clean(L):
    L.other_push("feature.txt", "conflicting")
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 5 and "conflict" in r.stderr
    no_side_effects(L, before)
    assert git(L.wt, "status", "--porcelain") == ""
    assert subprocess.run(["git", "-C", str(L.wt), "rev-parse", "-q", "--verify", "MERGE_HEAD"], capture_output=True).returncode != 0
    assert git(L.wt, "rev-parse", "HEAD") == L.tip


def test_local_gate_runs_check_cmd_on_the_merged_tip_instead_of_ci(L):
    L.other_push("from_main.txt")
    r = L.go("--local-gate", "9", CHECK_CMD="test -f feature.txt && test -f from_main.txt && pwd > ran-in")
    assert r.returncode == 0, r.stderr
    assert (L.wt / "ran-in").read_text().strip() == str(L.wt.resolve())
    assert not [t for t in L.trail() if t[:3] == ("gh", "run", "list")]


def test_local_gate_env_switches_the_gate_without_the_flag(L):   # the coordinator lands with no flags: the local env file decides
    r = L.go("9", LOCAL_GATE=1, CHECK_CMD="test -f feature.txt")
    assert r.returncode == 0, r.stderr
    assert not [t for t in L.trail() if t[:3] == ("gh", "run", "list")]


def test_a_red_local_gate_merges_nothing(L):
    before = main_sha(L)
    r = L.go("--local-gate", "9", CHECK_CMD="echo compiling; printf 'a\\tb\\tc\\n'; echo 'FAILED tests/test_z.py::test_q'; exit 3")
    assert r.returncode == 4 and "local gate" in r.stderr
    assert {"CI_FAILURE: compiling", "CI_FAILURE: a\tb\tc", "CI_FAILURE: FAILED tests/test_z.py::test_q"} <= set(digest_of(r))   # the same digest, built from the check's output
    no_side_effects(L, before)


def test_main_moving_during_the_gate_triggers_another_round(L):
    L.other_push("seed.txt")   # creates the clone; the land below merges it in round 1
    cmd = (f"echo g >> {L.tmp}/gates; [ -f {L.tmp}/moved ] || {{ touch {L.tmp}/moved; cd {L.tmp}/other && echo z > z.txt "
           f"&& git add z.txt && git commit -qm z && git push -q origin main; }}")
    r = L.go("--local-gate", "9", CHECK_CMD=cmd)
    assert r.returncode == 0, r.stderr
    assert len((L.tmp / "gates").read_text().split()) == 2
    assert git(L.root, "ls-tree", "--name-only", "-r", main_sha(L)).split() == ["README", "feature.txt", "seed.txt", "z.txt"]


def test_a_rejected_main_push_restores_local_main_and_closes_nothing(L, link_script):
    link_script(L.origin / "hooks/pre-receive", '#!/bin/sh\nwhile read o n r; do [ "$r" = refs/heads/main ] && exit 1; done\nexit 0\n')
    before = git(L.root, "rev-parse", "HEAD")
    r = L.go("9")
    assert r.returncode == 1 and "push" in r.stderr
    assert git(L.root, "rev-parse", "HEAD") == before and main_sha(L) == before
    assert not [t for t in L.trail() if t[:3] in (("gh", "issue", "close"), ("orca", "worktree", "rm"))]


def test_cleanup_failures_are_reported_after_landing_and_do_not_stop_the_rest(L):
    L.stubs.reply("gh.issue_close", "boom", rc=1)
    r = L.go("9")
    assert r.returncode == 6 and "cleanup" in r.stderr
    assert main_sha(L) == L.tip
    assert ("git", "delete", BRANCH) in L.trail() and ("orca", "worktree", "rm", "--worktree", f"path:{L.wt}", "--run-hooks") in L.trail()


def test_usage_errors_exit_2(L):
    assert L.go().returncode == 2 and L.go("--bogus", "9").returncode == 2 and L.trail() == []


def test_refuses_to_run_inside_a_worktree(L):
    r = L.go("9", cwd=L.wt)
    assert r.returncode == 2 and "not a worktree" in r.stderr and L.trail() == []


def test_refuses_off_the_base_branch_or_with_a_dirty_main(L):
    (L.root / "README").write_text("dirty")
    assert L.go("9").returncode == 2 and L.trail() == []
    git(L.root, "checkout", "-q", "--", "README")
    git(L.root, "checkout", "-q", "-b", "side")
    r = L.go("9")
    assert r.returncode == 2 and "main" in r.stderr and L.trail() == []


def test_refuses_an_unpushed_or_dirty_spoke(L):
    commit(L.wt, "late.txt")   # committed, not pushed
    r = L.go("9")
    assert r.returncode == 2 and "not pushed" in r.stderr and not [t for t in L.trail() if t[0] != "orca"]
    git(L.wt, "push", "-q", "origin", BRANCH)
    (L.wt / "feature.txt").write_text("edited")
    r = L.go("9")
    assert r.returncode == 2 and "dirty" in r.stderr


def review_script(tmp_path, link_script):
    return link_script(tmp_path / "review.sh", '#!/bin/sh\ngh review "$@"\nexit "${REVIEW_RC:-0}"\n')


def test_review_runs_by_default_and_only_no_review_skips_it(L, tmp_path, link_script):
    rev = review_script(tmp_path, link_script)
    before = main_sha(L)
    r = L.go("9", REVIEW_CMD=rev, REVIEW_RC=1)
    assert r.returncode == 3 and "review did not approve" in r.stderr, r.stderr
    assert ("gh", "review", "9", L.tip) in L.trail()
    no_side_effects(L, before)
    n = len(L.trail())
    r = L.go("--no-review", "9", REVIEW_CMD=rev, REVIEW_RC=1)
    assert r.returncode == 0 and main_sha(L) == L.tip, r.stderr
    assert not [t for t in L.trail()[n:] if t[:2] == ("gh", "review")]


def test_review_runs_first_and_a_non_approval_exits_3(L, tmp_path, link_script):
    rev = review_script(tmp_path, link_script)
    before = main_sha(L)
    r = L.go("--review", "9", REVIEW_CMD=rev, REVIEW_RC=1)
    assert r.returncode == 3 and "review" in r.stderr
    no_side_effects(L, before)
    assert [t[:2] for t in L.trail()] == [("orca", "worktree"), ("orca", "worktree"), ("gh", "review")]   # the repo-scoped resolve, then the show
    n = len(L.trail())
    assert L.go("--review", "9", REVIEW_CMD=rev).returncode == 0
    assert [t[:3] for t in L.trail()[n:n + 4]] == [("orca", "worktree", "list"), ("orca", "worktree", "show"), ("gh", "review", "9"), ("gh", "run", "list")]
    # the review judges the exact tip: the sha it gets is the sha gated and the sha fast-forwarded onto main
    reviewed = L.trail()[n + 2]
    assert reviewed == ("gh", "review", "9", L.tip) and L.trail()[n + 3][4] == L.tip and main_sha(L) == L.tip


def slow_git(L, link_script):   # the env of a land whose git is SLOW_GIT
    (L.tmp / "slow").mkdir(exist_ok=True)
    link_script(L.tmp / "slow/git", SLOW_GIT)
    return {"PATH": f"{L.tmp / 'slow'}:{os.environ['PATH']}", "REAL_GIT": shutil.which("git")}


@pytest.mark.parametrize("msg", ["feat: green #9", "Merge sneaky #9"])   # a single-parent commit titled Merge is no merge
def test_a_non_test_commit_that_changes_a_test_file_is_refused_before_the_review(L, tmp_path, link_script, msg):
    commit(L.wt, "tests/test_a.py", msg=msg, push=BRANCH)
    before = main_sha(L)
    r = L.go("--review", "9", REVIEW_CMD=review_script(tmp_path, link_script))
    assert r.returncode == 2 and msg in r.stderr and "tests/test_a.py" in r.stderr and "test(<scope>)" in r.stderr, r.stderr
    assert not [t for t in L.trail() if t[:2] in (("gh", "review"), ("gh", "run"))]
    no_side_effects(L, before)
    if msg[0] == "f":   # a diff-tree that fails is no "no file changed", and says why it stops
        r = L.go("--review", "9", REVIEW_CMD=review_script(tmp_path, link_script), DIFF_TREE_FAIL="1", **slow_git(L, link_script))
        assert r.returncode == 1 and "diff-tree failed" in r.stderr and git(L.wt, "rev-parse", "HEAD") in r.stderr, r.stderr
        assert not [t for t in L.trail() if t[:2] in (("gh", "review"), ("gh", "run"))]
        no_side_effects(L, before)
    if msg[0] == "f":   # a host that sets TEST_PATHS nowhere is told the check is off
        (L.tmp / "bare.env").write_text("BASE_BRANCH=main\n")
        r = L.go("9", AI_TOOLKIT_ENV=str(L.tmp / "bare.env"))
        assert r.returncode == 0 and "TEST_PATHS is set nowhere" in r.stderr, r.stderr


@pytest.mark.parametrize("env", [{}, {"TEST_PATHS": ""}], ids=["check-on", "check-off"])   # each leaves a commit the hook accepts without reading stdin
def test_red_test_then_green_feat_lands_and_a_test_change_commit_lands_with_a_warning(L, link_script, env):
    commit(L.wt, "tests/test_a.py", msg="test(a): red #9")
    commit(L.wt, "src/a.py", msg="feat(a): green #9")
    commit(L.wt, "tests/test_b.py", msg="refactor: rename #9\n\nTest-Change: rename", push=BRANCH)
    r = L.go("9", **slow_git(L, link_script), **env)
    assert r.returncode == 0 and "refused" not in r.stderr, r.stderr
    assert ("Test-Change commit touches test files: tests/test_b.py" in r.stderr) == (not env), r.stderr
    assert {"src/a.py", "tests/test_a.py", "tests/test_b.py"} <= set(git(L.origin, "ls-tree", "--name-only", "-r", "main").split())


def test_the_merge_of_main_a_worker_makes_still_lands_when_main_carries_test_changes(L):
    L.other_push("tests/test_main.py")
    git(L.wt, "fetch", "-q")
    git(L.wt, "merge", "-q", "--no-edit", "origin/main")
    git(L.wt, "push", "-q", "origin", BRANCH)
    r = L.go("9")
    assert r.returncode == 0, r.stderr
    assert "tests/test_main.py" in git(L.origin, "ls-tree", "--name-only", "-r", "main").split()


@pytest.mark.parametrize("push", ["1", ""])   # the worker pushed a new commit, or only committed locally, while the review ran
def test_a_branch_moved_during_the_review_is_refused_so_only_the_reviewed_tip_can_land(L, tmp_path, link_script, push):
    rev = link_script(tmp_path / "mover.sh", f'#!/bin/sh\ngh review "$@"\ncd "$WT" && echo b > b.txt && git add b.txt && git commit -qm b && {{ [ -z "$PUSH" ] || git push -q origin HEAD:{BRANCH}; }}\n')
    before = main_sha(L)
    r = L.go("--review", "9", REVIEW_CMD=rev, WT=L.wt, PUSH=push)
    assert r.returncode == 2 and "moved during the review" in r.stderr and L.tip in r.stderr and git(L.wt, "rev-parse", "HEAD") in r.stderr, r.stderr
    no_side_effects(L, before)
    assert not [t for t in L.trail() if t[:3] == ("gh", "run", "list")]


def test_a_commit_made_in_the_spoke_while_the_gate_runs_is_not_merged_and_landed_unreviewed(L):
    L.other_push("seed.txt")   # creates the clone
    # the first gate runs while main moves again and the worker commits: round 2 would merge main into that unreviewed HEAD
    cmd = (f"[ -f {L.tmp}/moved ] || {{ touch {L.tmp}/moved; (cd {L.tmp}/other && echo z > z.txt && git add z.txt && git commit -qm z && git push -q origin main) "
           f"&& cd {L.wt} && echo e > evil.txt && git add evil.txt && git commit -qm evil; }}")
    r = L.go("--local-gate", "9", CHECK_CMD=cmd)
    assert r.returncode == 2 and "moved off the reviewed tip" in r.stderr, r.stderr
    assert "evil.txt" not in git(L.origin, "ls-tree", "--name-only", "-r", "main") and L.tip != main_sha(L)   # only the other clone's push moved main
    assert not [t for t in L.trail() if t[:3] in (("gh", "issue", "close"), ("orca", "worktree", "rm"))]



def test_local_main_ahead_of_origin_is_refused_so_nothing_ungated_ships(L):
    commit(L.root, "ungated.txt")   # a local main commit that never ran the gate
    before = main_sha(L)
    r = L.go("9")
    assert r.returncode == 2 and "local main is not at origin/main" in r.stderr
    no_side_effects(L, before)
    assert not [t for t in L.trail() if t[0] == "git"]


def test_a_branch_pushed_after_the_gate_is_not_deleted(L):
    late = f"echo late > late.txt && git add late.txt && git commit -qm late && git push -q origin HEAD:{BRANCH}"
    r = L.go("--local-gate", "9", CHECK_CMD=late)
    assert r.returncode == 6 and "cleanup" in r.stderr
    assert main_sha(L) == L.tip   # the gated tip landed; the late commit did not
    assert git(L.origin, "rev-parse", BRANCH) != L.tip   # and the worker's late push is still there


def test_refuses_a_spoke_on_the_base_branch(L):
    L.stubs.reply("orca.worktree_show", json.dumps({"result": {"worktree": {"path": str(L.wt), "branch": "refs/heads/main"}}}))
    r = L.go("9")
    assert r.returncode == 2 and "base branch" in r.stderr and not [t for t in L.trail() if t[0] != "orca"]


def test_a_worktree_rm_that_failed_but_took_effect_is_not_a_cleanup_failure(L):
    L.stubs.reply("orca.worktree_rm", '{"error":"cli dropped"}', rc=1)
    L.stubs.reply("orca.worktree_show", '{"error":"not found"}', rc=1, n=2)   # gone on the re-check
    assert L.go("9").returncode == 0


def test_a_worktree_rm_that_really_failed_is_reported(L):
    L.stubs.reply("orca.worktree_rm", '{"error":"archive hook failed"}', rc=1)
    r = L.go("9")
    assert r.returncode == 6 and "cleanup" in r.stderr


def test_cleanup_only_finishes_the_post_push_steps_after_exit_6(L):
    L.stubs.reply("gh.issue_close", "boom", rc=1)
    assert L.go("9").returncode == 6
    L.stubs.reply("gh.issue_close", "")
    L.stubs.reply("gh.issue_edit", "boom", rc=1)   # a label that cannot be removed is a warning, not a cleanup failure
    n = len(L.trail())
    r = L.go("--cleanup-only", "9")
    assert r.returncode == 0, r.stderr
    assert "status:in-progress" in r.stderr
    t = L.trail()[n:]
    assert [x[:3] for x in t if x[0] == "gh"] == [("gh", "issue", "close"), ("gh", "issue", "edit")] and t[2][3:] == ("9", "-c", f"landed in {L.tip}")
    assert ("gh", "issue", "edit", "9", "--remove-label", "status:in-progress") in t
    assert [x[:3] for x in t if x[0] == "orca"] == [("orca", "worktree", "list"), ("orca", "worktree", "show"), ("orca", "orchestration", "worker-list"),
                                                      ("orca", "orchestration", "worker-release"), ("orca", "worktree", "rm")]
    assert not [x for x in t if x[0] == "git"]   # branch already deleted: nothing to push, main untouched


def test_cleanup_only_refuses_a_branch_that_has_not_landed(L):
    before = main_sha(L)
    r = L.go("--cleanup-only", "9")
    assert r.returncode == 2 and "not landed" in r.stderr
    no_side_effects(L, before)


@pytest.fixture
def gone(L):
    """Exit 6 where only `gh issue close` failed and the worktree is already gone (the common case)."""
    L.stubs.reply("gh.issue_close", "boom", rc=1)
    assert L.go("9").returncode == 6
    L.stubs.reply("gh.issue_close", "")
    L.stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": [{"path": "/other-project", "linkedIssue": 9, "repoId": "other"}]}}))   # only another repo's #9 is left: this repo's is gone (#531)
    return len(L.trail())


def test_cleanup_only_works_when_the_worktree_is_gone_given_the_branch_and_tip(L, gone):
    r = L.go("--cleanup-only", "--branch", BRANCH, "--tip", L.tip, "9")
    assert r.returncode == 0, r.stderr
    t = L.trail()[gone:]
    assert [x[:3] for x in t if x[0] == "gh"] == [("gh", "issue", "close"), ("gh", "issue", "edit")] and t[-2][3:] == ("9", "-c", f"landed in {L.tip}")
    assert [x[:3] for x in t if x[0] == "orca"] == [("orca", "worktree", "list")]   # the resolve found no worktree of this repo: no show, worker-list, release or rm


def test_cleanup_only_derives_the_tip_from_a_surviving_remote_branch_and_deletes_it(L, gone):
    git(L.root, "push", "-q", "origin", f"{L.tip}:refs/heads/{BRANCH}")
    git(L.root, "fetch", "-q")
    r = L.go("--cleanup-only", "--branch", BRANCH, "9")
    assert r.returncode == 0, r.stderr
    assert ("git", "delete", BRANCH) in L.trail()[gone:]


def test_cleanup_only_with_a_gone_worktree_still_refuses_an_unlanded_tip(L, gone):
    git(L.root, "push", "-q", "origin", f"{L.tip}:refs/heads/{BRANCH}")
    unlanded = commit(L.wt, "later.txt", push=BRANCH)
    r = L.go("--cleanup-only", "--branch", BRANCH, "--tip", unlanded, "9")
    assert r.returncode == 2 and "not landed" in r.stderr
    assert not [t for t in L.trail()[gone:] if t[:3] == ("gh", "issue", "close")]


def test_a_missing_worktree_is_refused_unless_cleanup_only_can_name_the_branch_and_tip(L, gone):   # a refusal changes nothing, so one landed-then-gone state serves every case
    refused = [(["--cleanup-only", "9"], "no Orca worktree"), (["--branch", BRANCH, "9"], "no Orca worktree"),
               (["--cleanup-only", "--branch", BRANCH, "9"], "--tip"),   # origin/<branch> is gone too, so there is nothing to derive the tip from
               (["--cleanup-only", "--branch", "main", "--tip", "HEAD", "9"], "base branch")]
    for args, why in refused:
        r = L.go(*args)
        assert r.returncode == 2 and why in r.stderr, (args, r.stderr)
    assert not [t for t in L.trail()[gone:] if t[:3] == ("gh", "issue", "close")]


def toolkit_sources(L):
    """The spoke adds the sync sources and edits one synced file per class (hook, script, policy): the landed tip is a toolkit."""
    (L.wt / "scripts").mkdir(exist_ok=True)
    for name in ("sync.sh", "lib.sh"):
        shutil.copy(V2 / "scripts" / name, L.wt / "scripts" / name)
    files = {"scripts/dispatch.sh": "#!/bin/sh\nlanded\n", "hooks/claude/guard.sh": "#!/bin/sh\nlanded\n", "shared/rules/guidelines.md": "# G\n",
             "shared/rules/security.md": "# landed\n", "settings/ai-toolkit.env": "X=1\n"}
    for rel, text in files.items():
        (L.wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (L.wt / rel).write_text(text)
    git(L.wt, "add", "-A")
    git(L.wt, "commit", "-qm", "toolkit sources")
    git(L.wt, "push", "-q", "origin", BRANCH)
    return {".ai-toolkit/scripts/dispatch.sh": files["scripts/dispatch.sh"], ".ai-toolkit/hooks/claude/guard.sh": files["hooks/claude/guard.sh"],
            ".claude/rules/ai-toolkit/security.md": files["shared/rules/security.md"], ".ai-toolkit/scripts/sync.sh": (L.wt / "scripts/sync.sh").read_text()}


@pytest.mark.parametrize("broken", [False, True], ids=["refreshed", "refresh-fails-then-cleanup-only"])
def test_a_land_in_the_toolkit_checkout_refreshes_the_installed_copies(L, broken):
    want = toolkit_sources(L)
    if broken:
        (L.root / ".ai-toolkit").write_text("not a dir")   # the sync cannot install; everything else about the land is fine
    r = L.go("9")
    sha = main_sha(L)
    assert sha == git(L.wt, "rev-parse", "HEAD") and git(L.root, "rev-parse", "HEAD") == sha   # main is landed and pushed either way
    assert ("gh", "issue", "close", "9", "-c", f"landed in {sha}") in L.trail()
    if broken:
        assert r.returncode == 6 and "installed copies" in r.stderr and "scripts/sync.sh" in r.stderr   # distinct, visible, never a red land
        (L.root / ".ai-toolkit").unlink()
        r = L.go("--cleanup-only", "9")   # the existing way to finish an exit-6 land also retries the refresh
    assert r.returncode == 0, r.stderr
    assert {rel: (L.root / rel).read_text() for rel in want} == want


@pytest.fixture
def tracked(L, link_script):   # POST_LAND_CMD for an issue whose footer says `Tracker: PM-17` (or `body`)
    def setup(body="Scope: a\nTracker: PM-17\n"):
        L.stubs.reply("gh.issue_view", json.dumps({"number": 9, "title": "t", "body": body}))
        return link_script(L.tmp / "post-land.sh", POST_LAND)
    return setup


def post_land_calls(L):
    return [t for t in L.trail() if t[0] == "post-land"]


def test_post_land_cmd_runs_once_after_the_base_push_with_the_issue_the_key_and_the_sha(L, tracked):
    r = L.go("9", POST_LAND_CMD=tracked())
    assert r.returncode == 0, r.stderr
    t = L.trail()
    assert post_land_calls(L) == [("post-land", "9", "PM-17", L.tip, "BASE_BRANCH=main")]
    assert t.index(("git", "push", "main")) < t.index(post_land_calls(L)[0]) < t.index(("gh", "issue", "close", "9", "-c", f"landed in {L.tip}"))


def test_post_land_cmd_does_not_run_again_on_the_cleanup_only_retry(L, tracked):
    script = tracked()
    L.stubs.reply("gh.issue_close", "boom", rc=1)
    assert L.go("9", POST_LAND_CMD=script).returncode == 6
    L.stubs.reply("gh.issue_close", "")
    assert L.go("--cleanup-only", "9", POST_LAND_CMD=script).returncode == 0
    assert len(post_land_calls(L)) == 1


def test_a_failing_post_land_cmd_comments_on_the_issue_and_never_changes_the_exit_code(L, tracked):
    r = L.go("9", POST_LAND_CMD=tracked(), PL_RC=3)
    assert r.returncode == 0 and "warning" in r.stderr
    t = L.trail()
    assert ("gh", "issue", "comment", "9", "-b", f"tracker update failed, do it by hand: PM-17 {L.tip}") in t
    assert ("gh", "issue", "close", "9", "-c", f"landed in {L.tip}") in t and ("orca", "worktree", "rm", "--worktree", f"path:{L.wt}", "--run-hooks") in t


TRACKER_STEP = """set -euo pipefail; . "$1/lib.sh"; eval "$(sed -n '/^post_land() {/,/^}/p' "$1/land.sh")"; BASE_BRANCH=main; MAIN_BRANCH=main; post_land 9 abc1234"""   # land.sh's tracker step alone, under the script's own shell options


@pytest.mark.parametrize("body, configured, key, warned", [
    ("Scope: a\nTracker: PM-17\n", True, "PM-17", False),
    ("Scope: a\nTracker: PM-17\r\n", True, "PM-17", False), ("Scope: a\nTracker: PM-17 \n", True, "PM-17", False),   # a body edited in the GitHub web UI comes back with CRLF
    ("Scope: a\nTracker: PM-17\n", False, "", False), ("Scope: a\n", True, "", False),   # no command, or no footer: nothing runs
    ("Scope: a\nTracker: PM 17\n", True, "", True), ("Scope: a\nTracker: PM-17;touch x\n", True, "", True), ("Scope: a\nTracker: PM-$(id)\n", True, "", True),   # not one token: refused with a warning
], ids=["key", "trailing-cr", "trailing-space", "no-command", "no-footer", "space", "semicolon", "substitution"])
def test_post_land_runs_the_command_only_with_a_one_token_tracker_key_and_never_fails_the_land(run, stubs, tmp_path, link_script, body, configured, key, warned):
    stubs.reply("gh.issue_view", json.dumps({"number": 9, "title": "t", "body": body}))
    script = link_script(tmp_path / "post-land.sh", POST_LAND)
    r = run(["bash", "-c", TRACKER_STEP, "_", str(V2 / "scripts")], POST_LAND_CMD=script if configured else "")
    log = (tmp_path / "stubs/calls.log")
    ran = [ln.split("\x1f") for ln in (log.read_text().splitlines() if log.exists() else []) if ln.startswith("post-land")]
    assert r.returncode == 0 and ran == ([["post-land", "9", key, "abc1234", "BASE_BRANCH=main"]] if key else []), r.stderr
    assert ("warning" in r.stderr and "Tracker" in r.stderr) == warned


# --- #507: an issue is done when merged into the true main branch (MAIN_BRANCH), not when BASE_BRANCH takes it
AWAITING = "status:awaiting-main"
POST_LAND_MAIN = """#!/bin/bash
printf 'post-land' >> "$STUB_DIR/calls.log"; for a in "$@"; do printf '\\037%s' "$a" >> "$STUB_DIR/calls.log"; done
printf '\\037BASE_BRANCH=%s\\037MAIN_BRANCH=%s\\n' "$BASE_BRANCH" "$MAIN_BRANCH" >> "$STUB_DIR/calls.log"
"""
PR = {"number": 5, "url": "https://x/pull/5", "state": "MERGED", "reviewDecision": "APPROVED", "mergeCommit": {"oid": "abc123"}, "body": "Closes #9\nCloses #4\n"}
OPEN_PR = [{"url": "https://x/pull/5", "isDraft": False}]


def calls_of(L, *prefix):
    return [t for t in L.trail() if t[:len(prefix)] == prefix]


def test_integration_land_pushes_the_base_leaves_the_issue_open_awaiting_main_and_opens_the_rolling_pr(L, link_script):
    L.stubs.reply("gh.pr_list", "[]")
    L.stubs.reply("gh.pr_create", "https://x/pull/5")
    L.stubs.reply("gh.issue_list", json.dumps([{"number": 4}]))
    L.stubs.reply("gh.issue_view", json.dumps({"number": 9, "title": "t", "body": "Scope: a\nTracker: PM-17\n"}))
    r = L.go("9", MAIN_BRANCH="develop", POST_LAND_CMD=link_script(L.tmp / "pl.sh", POST_LAND_MAIN))
    assert r.returncode == 7, r.stderr
    t = L.trail()
    assert main_sha(L) == L.tip and ("git", "push", "main") in t
    assert not calls_of(L, "gh", "issue", "close") and not calls_of(L, "post-land")
    assert ("gh", "issue", "edit", "9", "--add-label", AWAITING) in t and ("gh", "issue", "edit", "9", "--remove-label", "status:in-progress") in t
    assert [x[-1] for x in calls_of(L, "gh", "issue", "comment", "9")] == [f"integrated in main at {L.tip}, open until merged into develop"]
    (create,) = calls_of(L, "gh", "pr", "create")
    assert create[create.index("--head") + 1] == "main" and create[create.index("--base") + 1] == "develop"
    body = create[create.index("--body") + 1]
    assert "Closes #9" in body and "Closes #4" in body   # this issue and the ones already waiting
    assert ("orca", "worktree", "rm", "--worktree", f"path:{L.wt}", "--run-hooks") in t and ("git", "delete", BRANCH) in t   # the work is on the base: nothing needs the worktree
    assert "PR: https://x/pull/5" in r.stdout


def test_a_second_integration_land_adds_its_issue_to_the_open_rolling_pr_instead_of_opening_another(L):
    L.stubs.reply("gh.pr_list", json.dumps(OPEN_PR))
    L.stubs.reply("gh.issue_list", json.dumps([{"number": 3}]))
    r = L.go("9", MAIN_BRANCH="develop")
    assert r.returncode == 7, r.stderr
    assert not calls_of(L, "gh", "pr", "create")
    (edit,) = calls_of(L, "gh", "pr", "edit")
    assert edit[3] == "https://x/pull/5" and "Closes #3" in edit[-1] and "Closes #9" in edit[-1]
    assert "PR: https://x/pull/5" in r.stdout


def test_pr_mode_opens_a_draft_for_ci_pushes_nothing_then_readies_it_and_keeps_the_worktree(L):
    L.stubs.reply("gh.pr_list", "[]", n=1)
    L.stubs.reply("gh.pr_list", json.dumps([{"url": "https://x/pull/6", "isDraft": True}]), n=2)
    L.stubs.reply("gh.pr_create", "https://x/pull/6")
    before = main_sha(L)
    r = L.go("9", LAND_MODE="pr")
    assert r.returncode == 7, r.stderr
    t = L.trail()
    assert main_sha(L) == before and not [x for x in t if x[0] == "git"]   # the base is not pushed, nor the branch or anything else
    (create,) = calls_of(L, "gh", "pr", "create")
    assert "--draft" in create and create[create.index("--head") + 1] == BRANCH and create[create.index("--base") + 1] == "main"
    assert t.index(create) < t.index(calls_of(L, "gh", "run", "list")[0]) < t.index(("gh", "pr", "ready", "https://x/pull/6"))   # draft, CI on the tip, then ready
    assert "Closes #9" in calls_of(L, "gh", "pr", "edit")[0][-1] and L.tip in calls_of(L, "gh", "pr", "edit")[0][-1]
    assert ("gh", "issue", "edit", "9", "--add-label", AWAITING) in t and not calls_of(L, "gh", "issue", "close")
    assert [x[3:5] for x in calls_of(L, "orca", "orchestration", "worker-release")] == [("--dispatch", "ctx_9")]
    assert not calls_of(L, "orca", "worktree", "rm") and ("git", "delete", BRANCH) not in t
    assert "https://x/pull/6" in calls_of(L, "gh", "issue", "comment", "9")[0][-1] and "PR: https://x/pull/6" in r.stdout


def test_a_second_pr_mode_land_updates_the_open_pr_with_the_local_gate(L):
    L.stubs.reply("gh.pr_list", json.dumps(OPEN_PR))
    r = L.go("9", LAND_MODE="pr", LOCAL_GATE=1, CHECK_CMD="true")
    assert r.returncode == 7, r.stderr
    assert not calls_of(L, "gh", "pr", "create") and not calls_of(L, "gh", "pr", "ready") and not calls_of(L, "gh", "run")
    assert len(calls_of(L, "gh", "pr", "edit")) == 1 and "Closes #9" in calls_of(L, "gh", "pr", "edit")[0][-1]


@pytest.mark.parametrize("env", [{"LAND_MODE": "pr", "MAIN_BRANCH": "develop"}, {"LAND_MODE": "merge"}], ids=["pr-with-another-main", "unknown-mode"])
def test_an_incoherent_land_mode_is_a_usage_error(L, env):
    assert L.go("9", **env).returncode == 2 and not L.trail()


def squash_into_develop(L, name="squashed.txt", text="x"):   # the human merged the promotion PR: develop holds a squash commit that main does not
    o = L.tmp / "dev"
    subprocess.run(["git", "clone", "-q", str(L.origin), str(o)], check=True, capture_output=True)
    git(o, "switch", "-q", "-c", "develop")
    commit(o, name, text, push="develop")
    (L.tmp / "stubs/calls.log").write_text("")


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"], ids=["open", "closed-by-github"])   # the PR's own Closes keyword closes the issue when MAIN_BRANCH is the default branch: the label is the marker
def test_merged_closes_every_issue_of_the_squash_merged_rolling_pr_runs_post_land_with_the_merge_sha_and_merges_main_back(L, link_script, state):
    squash_into_develop(L)
    L.other_push("on_base.txt")   # the base moved on after the PR was opened: the merge-back must keep it
    L.stubs.reply("gh.pr_list", json.dumps([PR]))
    L.stubs.reply("gh.issue_view", json.dumps({"state": state, "labels": [{"name": AWAITING}], "body": "Scope: a\nTracker: PM-17\n"}))
    r = L.go("--merged", "9", MAIN_BRANCH="develop", POST_LAND_CMD=link_script(L.tmp / "pl.sh", POST_LAND_MAIN))
    assert r.returncode == 0, r.stderr
    t = L.trail()
    for m in ("9", "4"):
        assert (("gh", "issue", "close", m, "-c", "merged into develop in abc123") in t) == (state == "OPEN") and ("gh", "issue", "edit", m, "--remove-label", AWAITING) in t
    assert [x[1:] for x in calls_of(L, "post-land")] == [(m, "PM-17", "abc123", "BASE_BRANCH=main", "MAIN_BRANCH=develop") for m in ("4", "9")]
    assert git(L.origin, "ls-tree", "--name-only", "-r", "main").split() == ["README", "on_base.txt", "squashed.txt"]   # merged back, so the next rolling PR shows only new work
    assert not calls_of(L, "orca", "worktree", "rm")


def test_merged_in_pr_mode_closes_the_issue_and_removes_the_branch_and_the_worktree(L, link_script):
    L.stubs.reply("gh.pr_list", json.dumps([{**PR, "body": "Closes #9\n"}]))
    L.stubs.reply("gh.issue_view", json.dumps({"state": "OPEN", "labels": [{"name": AWAITING}], "body": "Scope: a\nTracker: PM-17\n"}))
    r = L.go("--merged", "9", LAND_MODE="pr", POST_LAND_CMD=link_script(L.tmp / "pl.sh", POST_LAND_MAIN))
    assert r.returncode == 0, r.stderr
    t = L.trail()
    assert ("gh", "issue", "close", "9", "-c", "merged into main in abc123") in t and calls_of(L, "post-land")[0][1:4] == ("9", "PM-17", "abc123")
    assert ("git", "delete", BRANCH) in t and ("orca", "worktree", "rm", "--worktree", f"path:{L.wt}", "--run-hooks") in t and ("git", "push", "main") not in t


@pytest.mark.parametrize("env, state", [({"MAIN_BRANCH": "develop"}, "OPEN"), ({"MAIN_BRANCH": "develop"}, "CLOSED"), ({}, "MERGED")], ids=["open", "closed", "nothing-waits"])
def test_merged_refuses_a_pr_that_is_not_merged_and_touches_nothing(L, env, state):
    L.stubs.reply("gh.pr_list", json.dumps([{**PR, "state": state}]))
    r = L.go("--merged", "9", **env)
    assert r.returncode == 2, r.stderr
    assert not [x for x in L.trail() if x[:3] in (("gh", "issue", "close"), ("gh", "issue", "edit"), ("orca", "worktree", "rm")) or x[0] in ("git", "post-land")]


def merged_labelled(L):
    L.stubs.reply("gh.pr_list", json.dumps([PR]))
    L.stubs.reply("gh.issue_view", json.dumps({"state": "OPEN", "labels": [{"name": AWAITING}], "body": "Scope: a\nTracker: PM-17\n"}))


def test_a_merge_back_that_conflicts_exits_5_naming_the_by_hand_step_and_leaves_every_issue_awaiting(L, link_script):
    squash_into_develop(L, "clash.txt", "squash")
    L.other_push("clash.txt", "base")
    merged_labelled(L)
    r = L.go("--merged", "9", MAIN_BRANCH="develop", POST_LAND_CMD=link_script(L.tmp / "pl.sh", POST_LAND_MAIN))
    assert r.returncode == 5 and PR["url"] in r.stderr and "merge origin/develop into main by hand and push" in r.stderr, r.stderr
    assert not calls_of(L, "gh", "issue", "close") and not calls_of(L, "gh", "issue", "edit") and not calls_of(L, "post-land")   # the label is the retry marker: it goes last
    assert git(L.root, "status", "--porcelain", "--untracked-files=no") == "" and git(L.root, "rev-parse", "HEAD") == main_sha(L)


def test_a_label_that_cannot_be_removed_stops_the_tracker_update_so_it_never_runs_twice(L, link_script):
    merged_labelled(L)
    L.stubs.reply("gh.issue_edit", "boom", rc=1)
    r = L.go("--merged", "9", LAND_MODE="pr", POST_LAND_CMD=link_script(L.tmp / "pl.sh", POST_LAND_MAIN))
    assert r.returncode == 6 and not calls_of(L, "post-land")


@pytest.mark.parametrize("prs, rc", [("[]", 2), (json.dumps([{**PR, "state": "OPEN", "body": "Closes #9"}]), 7)], ids=["no-pr", "pr-open"])
def test_pr_mode_cleanup_only_needs_the_pr_as_proof_of_the_land(L, prs, rc):
    L.stubs.reply("gh.pr_list", prs)
    r = L.go("--cleanup-only", "9", LAND_MODE="pr")
    assert r.returncode == rc, r.stderr
    assert bool(calls_of(L, "orca", "orchestration", "worker-release")) == (rc == 7) and not calls_of(L, "orca", "worktree", "rm")
