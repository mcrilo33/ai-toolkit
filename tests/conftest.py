import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest_plugins = ["pytester"]  # the time-limit pin runs an inner session

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "v2" if (ROOT / "v2").is_dir() else ROOT  # a v2/ layout when there is one, else the repo root
# records argv (US-separated) + env (not for orca and gh, most of the calls: no test reads theirs); replays <name>.<arg1>_<arg2>.<call#> > <name>.<arg1>_<arg2> > <name>
STUB = """#!/bin/bash
n=${0##*/}; d=$STUB_DIR; [[ -n $STUB_NOENV || $n == orca || $n == gh ]] || env > "$d/$n.env"
{ printf '%s' "$n"; for a in "$@"; do printf '\\037%s' "$a"; done; echo; } >> "$d/calls.log"
k="$1_$2"; k="$n.${k//[^A-Za-z0-9_]/_}"; c=0; [ -f "$d/$k.count" ] && read -r c < "$d/$k.count"; c=$((c + 1)); echo $c > "$d/$k.count"
[[ "$n $1" != "orca orchestration" || " worker-list worker-show run-show run-current task-list check run-create " != *" $2 "* || " $* " == *" --full "* || " $* " == *" --ack "* ]] \\
  || { printf '{"error":{"code":"concise_view"}}\\n'; exit 1; }   # Orca >= 1.4.246 prints these reads, and run-create, in a concise view without the parsed fields unless --full (#515, #539)
for f in "$d/$k.$c" "$d/$k" "$d/$n"; do   # builtins only: a stub call costs one process and one open of calls.log (the record is one redirection), since the suite is bound by spawning and each open goes through the endpoint-security agent
  [ -f "$f" ] || continue; IFS= read -r -d '' out < "$f"; printf '%s' "$out"; rc=0; [ -f "$f.rc" ] && read -r rc < "$f.rc"; exit "$rc"
done; exit 0
"""


STUB_TEE = STUB.replace("n=${0##*/}", """IFS= read -r -d '' in; printf '%s' "$in" > "$STUB_DIR/${0##*/}.stdin"; n=${0##*/}""", 1)   # also records its stdin


@pytest.fixture(scope="session")
def link_script(tmp_path_factory):   # (path, text) -> path: a script is written once per worker and every call links to it
    d, made = tmp_path_factory.mktemp("scripts"), {}   # the first run of each new executable file costs ~0.1 s on macOS and queues behind every other worker's, so a test never writes one; a symlink to a file already run is free

    def link(path, text):
        if text not in made:
            made[text] = d / str(len(made))
            made[text].write_text(text)
            made[text].chmod(0o555)   # read-only: a write through any link raises in the test that does it, instead of corrupting the script for every later test
        path.unlink(missing_ok=True)
        path.symlink_to(made[text])
        return path
    return link


PHASES = pytest.StashKey[dict]()


def pytest_addoption(parser):
    parser.addini("test_time_limit", "seconds one test may take, setup + call + teardown; over it the test is listed as slow", default="5")
    parser.addini("test_time_fail", "seconds over which a test also fails under CI, set above what load alone reaches on a shared runner", default="10")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):   # no marker or option opts a test out: a slow test is made fast or deleted
    rep = (yield).get_result()
    phases = item.stash.setdefault(PHASES, {})
    phases[call.when] = (call.duration, rep.failed)
    spent = sum(d for d, _ in phases.values())
    limit, fail = float(item.config.getini("test_time_limit")), float(item.config.getini("test_time_fail"))
    if call.when == "teardown" and not any(failed for _, failed in phases.values()) and spent > limit:   # skipped and xfailed tests count; a failed phase is not reported twice
        parts = " + ".join(f"{k} {d:.2f}" for k, (d, _) in phases.items())
        failing = bool(os.environ.get("CI")) and spent > fail   # load alone swings a test 2x, so only one far over the limit fails; GitHub sets CI=true
        bound = f"fail limit {fail:g}" if failing else f"limit {limit:g}"
        msg = f"{item.nodeid} took {spent:.2f} s ({parts}), {bound} s"
        if failing:
            rep.outcome, rep.longrepr = "failed", msg
        else:
            rep.user_properties.append(("over_time_limit", msg))   # a property crosses the xdist boundary, a stash would not


def pytest_terminal_summary(terminalreporter):   # each CI leg shows its margin: the three slowest tests
    spent, over = {}, []
    for reports in terminalreporter.stats.values():
        for rep in reports:
            if hasattr(rep, "duration"):
                spent[rep.nodeid] = spent.get(rep.nodeid, 0) + rep.duration
            over += [v for k, v in getattr(rep, "user_properties", []) if k == "over_time_limit"]
    for msg in over:
        terminalreporter.write_line(f"WARNING: {msg}", yellow=True)
    for nodeid, secs in sorted(spent.items(), key=lambda kv: -kv[1])[:3]:
        terminalreporter.write_line(f"slowest: {secs:6.2f} s {nodeid[:150]}")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    inherited = ("GIT_", "OTEL_", "ORCA_", "CLAUDE_CODE_", "AI_TOOLKIT_", "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_", "CLAUDE_ACCOUNTS", "ANTHROPIC_")
    secret = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIALS", "_PWD", "_PAT", "_AUTH")  # a stub writes its env to a file that tests assert on: a failure would print it
    for k in [k for k in os.environ if k.startswith(inherited) or k.upper().endswith(secret)]:
        monkeypatch.delenv(k)
    monkeypatch.delenv("CLAUDE_REAL", raising=False)
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)  # a developer's own webhook must not turn a test loop into `away`
    monkeypatch.setenv("DISPATCH_LABEL", "")  # the shipped default is "ai-toolkit": an empty caller value keeps every test on the unlabelled path
    monkeypatch.chdir(tmp_path)  # no test may read the real checkout's local env
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@t\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture
def stubs(monkeypatch, tmp_path, link_script):
    d = tmp_path / "stubs"
    (d / "bin").mkdir(parents=True)
    for name in ("orca", "gh", "claude"):
        link_script(d / "bin" / name, STUB)
    monkeypatch.setenv("STUB_DIR", str(d))
    monkeypatch.setenv("PATH", f"{d / 'bin'}:{os.environ['PATH']}")

    def reply(key, out="", rc=0, n=None):
        f = d / (key if n is None else f"{key}.{n}")
        f.write_text(out)
        (d / f"{f.name}.rc").write_text(str(rc))

    def calls(name):
        rows = [ln.split("\x1f") for ln in (d / "calls.log").read_text().splitlines()] if (d / "calls.log").exists() else []
        return [r[1:] for r in rows if r[0] == name]

    return SimpleNamespace(reply=reply, calls=calls, env=lambda n: (d / f"{n}.env").read_text())


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="session")
def origin_template(tmp_path_factory):  # per xdist worker: a bare origin with `init` on main and a clone of it; each test gets copies of both
    base = tmp_path_factory.mktemp("origin_template")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def sh(*a, cwd=base):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, env=env, check=True, capture_output=True)

    sh("init", "-q", "--bare", "--template=", "-b", "main", "origin.git")   # no template: a git dir without its 16 sample files is copied per test in a fraction of the time
    sh("clone", "-q", "--template=", "origin.git", "seed")
    (base / "seed" / "README").write_text("x")
    for a in (["add", "."], ["commit", "-qm", "init"], ["push", "-q", "origin", "main"]):
        sh(*a, cwd=base / "seed")
    sh("clone", "-q", "--template=", "origin.git", "root")   # after the push, so origin/HEAD is set as in a real clone
    return base


def copy_repo(src, dst, *names):   # src/<name> for each name, "root" (the main checkout) among them, with the absolute paths git keeps in its pointer files moved to dst: a copy costs no git process
    for n in names:
        shutil.copytree(src / n, dst / n)
    for f in (dst / "root/.git/config", *dst.glob("root/.git/worktrees/*/gitdir"), *(dst / n / ".git" for n in names)):
        if f.is_file():
            f.write_text(f.read_text().replace(str(src), str(dst)))


@pytest.fixture
def repo(tmp_path, origin_template):   # a worktree a module's own template registers is copied too
    root = tmp_path / "root"
    copy_repo(origin_template, tmp_path, "origin.git", "root", *(p.name for p in origin_template.glob("root/.git/worktrees/*")))
    (root / ".claude" / "hooks").mkdir(parents=True)
    (root / ".claude" / "hooks" / "guard.sh").write_text("#!/bin/sh\n")

    def wt(b):
        git(root, "worktree", "add", "-q", "-b", b, str(tmp_path / b))
        return tmp_path / b

    return SimpleNamespace(root=root, wt=wt)


@pytest.fixture
def run():
    return lambda argv, cwd=None, **env: subprocess.run(
        argv, cwd=cwd, env={**os.environ, **{k: str(v) for k, v in env.items()}}, capture_output=True, text=True)
