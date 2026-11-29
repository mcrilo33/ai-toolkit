import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import V2


@pytest.fixture
def tool(tmp_path, stubs):
    root = tmp_path / "tool"
    for d in ("scripts", "bin", "settings"):   # all install.sh reads: never the whole checkout (.git, .venv), which costs seconds per test
        shutil.copytree(V2 / d, root / d)
    stubs.reply("orca", "1.4.246")
    return root


def synced(repo):
    """The repo as sync.sh leaves it: native git hooks under .ai-toolkit/hooks/git."""
    hook = repo.root / ".ai-toolkit" / "hooks" / "git" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n")
    return hook


def local_hooks_path(repo):
    return subprocess.run(["git", "-C", str(repo), "config", "--local", "--get", "core.hooksPath"],
                          capture_output=True, text=True).stdout.strip()


def test_install_sets_core_hooks_path_on_the_target_repo_only(run, tool, repo, tmp_path):
    hook = synced(repo)
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    r = run(["bash", str(tool / "scripts" / "install.sh")], cwd=repo.root)
    assert r.returncode == 0, r.stderr
    assert local_hooks_path(repo.root) == str(repo.root / ".ai-toolkit" / "hooks" / "git")
    assert os.access(hook, os.X_OK)
    assert local_hooks_path(other) == ""  # no other repo is bound
    assert "hooksPath" not in (tmp_path / "gitconfig").read_text()  # and never the global config


def test_install_takes_the_target_repo_as_an_argument(run, tool, repo, tmp_path):
    synced(repo)
    (tool / "bin" / "agent-spoke").chmod(0o644)
    (repo.root / ".ai-toolkit" / "ai-toolkit.local.env").write_text("PROVIDER_ACME_CLI=acme\n")
    r = run(["bash", str(tool / "scripts" / "install.sh"), str(repo.root)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert local_hooks_path(repo.root) == str(repo.root / ".ai-toolkit" / "hooks" / "git")
    assert f"{tool}/bin/agent-spoke mistral-vibe" in r.stdout and "agent-spoke claude" not in r.stdout   # an agent with a launcher of its own keeps it
    assert "--account" in r.stdout and os.access(tool / "bin" / "agent-spoke", os.X_OK)
    assert f"{tool}/bin/agent-spoke acme" in r.stdout   # an agent the target repo alone describes, whatever directory install.sh runs from


def test_install_in_a_repo_that_was_not_synced_wires_nothing(run, tool, repo):
    r = run(["bash", str(tool / "scripts" / "install.sh")], cwd=repo.root)
    assert r.returncode == 0 and "sync.sh" in r.stderr and local_hooks_path(repo.root) == ""


def test_install_outside_a_git_repo_warns_and_still_succeeds(run, tool, tmp_path):
    r = run(["bash", str(tool / "scripts" / "install.sh")], cwd=tmp_path)
    assert r.returncode == 0 and "native git hooks" in r.stderr


LABELS = ["ai-toolkit", "hold", "blocked", "priority", "status:in-progress", "status:awaiting-main"]


@pytest.mark.parametrize("out, rc, want", [("", 0, 0), ("label already exists", 1, 0), ("HTTP 403", 1, 1)])   # a new project needs no manual label step (#547)
def test_install_creates_the_labels_the_loop_uses_and_fails_naming_those_it_could_not(run, tool, repo, stubs, out, rc, want):
    synced(repo)
    stubs.reply("gh.label_create", out, rc=rc)
    r = run(["bash", str(tool / "scripts" / "install.sh"), str(repo.root)], cwd=repo.root, DISPATCH_LABEL="ai-toolkit")
    assert [c[2] for c in stubs.calls("gh")] == LABELS and r.returncode == want
    assert (all(label in r.stderr for label in LABELS) and "HTTP 403" not in r.stderr) == bool(want)


def test_install_explains_why_jq_is_mandatory(run, tool, tmp_path, link_script):
    bin_ = tmp_path / "nojq"
    bin_.mkdir()
    for name in ("git", "dirname"):
        (bin_ / name).symlink_to(shutil.which(name))
    for name in ("orca", "gh", "python3"):
        link_script(bin_ / name, "#!/bin/sh\n")
    r = run(["/bin/bash", str(tool / "scripts" / "install.sh")], PATH=str(bin_))
    assert r.returncode != 0 and "jq" in r.stderr and "fail closed" in r.stderr


@pytest.mark.parametrize("ci,errors", [("true", 1), ("", 0)])
def test_a_test_over_the_time_limit_warns_and_one_over_the_fail_limit_fails_under_ci_only(pytester, monkeypatch, ci, errors):
    monkeypatch.setenv("CI", ci)
    pytester.makeconftest((Path(__file__).parent / "conftest.py").read_text())
    pytester.makepyfile(
        "import time\nimport pytest\n\n\ndef test_slow():\n    time.sleep(0.3)\n\n\n"
        "def test_slow_skipped():\n    time.sleep(1.2)\n    pytest.skip('x')\n")

    r = pytester.runpytest_inprocess("-o", "test_time_limit=0.1", "-o", "test_time_fail=1.0")

    r.assert_outcomes(passed=1, skipped=1, errors=errors)   # between the limits a test only warns; over the fail limit it fails at its teardown under CI, a skipped one included
    r.stdout.re_match_lines_random([r"WARNING: .*test_slow took (0\.[3-9]\d*|[1-9]\d*\.\d+) s \(.*\), limit 0\.1 s", r".*test_slow_skipped took [1-9]\d*\.\d+ s \(.*\), " + ("fail limit 1 s" if ci else "limit 0\\.1 s")])
