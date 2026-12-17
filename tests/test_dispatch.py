import json
import shutil
import time

import pytest
from conftest import V2, copy_repo, git

DISPATCH = str(V2 / "scripts/dispatch.sh")
ISSUE = {"number": 7, "title": "Add Hello, World!", "body": "Do it.\n\nScope: hello.py tests/\nGate: plan\n"}
NAME = "7-add-hello-world"


def strip(argv):
    """Drop the replay id and --json that orca_mutate/orca_json add, so the argv reads like the design."""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a == "--retry-request":
            skip = True
        elif a != "--json":
            out.append(a)
    return out


@pytest.fixture(scope="session")
def origin_template(origin_template, tmp_path_factory):   # per xdist worker: the shared origin and clone plus the worktree NAME; each test gets a copy
    base = tmp_path_factory.mktemp("dispatch_template")
    copy_repo(origin_template, base, "origin.git", "root")
    git(base / "root", "worktree", "add", "-q", "-b", NAME, str(base / NAME))
    return base


@pytest.fixture
def d(stubs, repo, run, tmp_path):
    wt = tmp_path / NAME
    (wt / ".ai-toolkit").mkdir()
    (wt / ".ai-toolkit/setup-done").write_text("")
    root = str(repo.root.resolve())
    stubs.reply("gh.issue_view", json.dumps(ISSUE))
    stubs.reply("orca.worktree_create", json.dumps({"result": {"worktree": {"path": str(wt), "branch": f"refs/heads/{NAME}"}}}))
    stubs.reply("orca.terminal_create", '{"result":{"terminal":{"handle":"term_agent"}}}')
    stubs.reply("orca.terminal_show", '{"result":{"terminal":{"agentIdentity":"claude"}}}')
    stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_1","state":"ready"}}')

    def go(*args, **env):
        e = {"RUN": "run_t", "ORCA_TERMINAL_HANDLE": "term_coord", "AI_TOOLKIT_POLL": 0, "AITK_STATE_DIR": tmp_path / "state", **env}   # never the real ~/.ai-toolkit
        return run(["bash", DISPATCH, *args], cwd=repo.root, **e)

    def orca():
        return [strip(c) for c in stubs.calls("orca")]

    return type("D", (), {"go": staticmethod(go), "orca": staticmethod(orca), "wt": wt, "root": root, "stubs": stubs, "repo": repo,
                          "stubs_dir": wt.parent / "stubs", "record": tmp_path / "state/run_t/dispatch"})


def worker_start(d):
    return next(c for c in d.orca() if c[:2] == ["orchestration", "worker-start"])


def test_two_step_launch_runs_the_exact_orca_calls_in_order(d):
    r = d.go("7")
    assert r.returncode == 0, r.stderr
    calls = d.orca()
    assert [c[:2] for c in calls] == [["worktree", "create"], ["terminal", "create"], ["terminal", "show"],
                                      ["orchestration", "worker-start"], ["worktree", "set"]]
    assert calls[0] == ["worktree", "create", "--repo", f"path:{d.root}", "--name", NAME, "--base-branch", "origin/main", "--issue", "7", "--setup", "run"]
    term = next(c for c in calls if c[:2] == ["terminal", "create"])
    assert term[2:6] == ["--worktree", f"path:{d.wt}", "--title", f"{NAME}-agent"]
    assert term[6] == "--command" and term[7].endswith(
        "/bin/claude-spoke --model claude-sonnet-5-5 --effort high --dangerously-skip-permissions")
    ws = worker_start(d)
    seed = ws[ws.index("--spec") + 1]
    assert ws == ["orchestration", "worker-start", "--run", "run_t", "--from", "term_coord", "--worktree", f"path:{d.wt}",
                  "--terminal", "term_agent", "--task-title", "#7 Add Hello, World!", "--spec", seed, "--timeout-ms", "120000"]
    assert calls[-1] == ["worktree", "set", "--worktree", f"path:{d.wt}", "--issue", "7", "--workspace-status", "in-progress"]
    assert json.loads(r.stdout) == {"issue": 7, "dispatch": "ctx_1", "worktree": str(d.wt), "terminal": "term_agent"}
    assert (d.record / "ctx_1").read_text() == "7\n" and oct((d.record / "ctx_1").stat().st_mode & 0o777) == "0o600" and oct(d.record.stat().st_mode & 0o777) == "0o700"   # which issue this dispatch was given, outside every worktree
    assert d.stubs.calls("gh") == [["issue", "view", "7", "--json", "number,title,body"], ["issue", "edit", "7", "--add-label", "status:in-progress"]]


def test_seed_for_a_plan_gate_asks_before_coding_and_never_touches_the_base(d):
    d.go("7")
    ws = worker_start(d)
    seed = ws[ws.index("--spec") + 1]
    for part in (".ai-toolkit/task.md", "Run /solo-cycle.", "approve,revise", "do not edit code before approve", "RED", "git push -u origin HEAD",
                 "worker_done --outcome succeeded", "Never merge or push the base branch", "in-spoke code-review",
                 "approve with: <change>", "do NOT ask again", "An ask that times out is still pending: resume it with orca orchestration ask --resume <message id> and keep waiting",
                 "never send worker_done --outcome failed because a question got no reply yet", "revise: <change>, amend the plan and ask again",
                 "Any other message on the plan question, such as Orca's 'Decide it yourself' notice, is not an answer: run orca orchestration ask --resume <message id> (the question's id) and keep waiting; never decide the plan yourself.",
                 ".ai-toolkit/rules/bug-triage.md", "DEFERRED: <item>", "Send no heartbeat messages: report only with worker_done, a question, or an escalation.",
                 "In a recursive delete, write the target as a literal path inside the worktree or the scratch directory, never a variable or a command substitution: the guard allows the first and asks for the second."):
        assert part in seed, part


def test_gate_none_and_model_footer_override_the_defaults(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": "x\nScope: a\nGate: none\nModel: claude-opus-5-5 medium\n"}))
    d.go("7")
    term = next(c for c in d.orca() if c[:2] == ["terminal", "create"])
    assert term[7].endswith("--model claude-opus-5-5 --effort medium --dangerously-skip-permissions")
    assert (d.record.parent / "model/ctx_1").read_text() == "claude-opus-5-5\n"   # the model a dispatch ran with, in the loop's own spool (#551)
    ws = worker_start(d)
    seed = ws[ws.index("--spec") + 1]
    assert "approve,revise" not in seed and "approve with" not in seed and "code-review" not in seed  # light lane: no PLAN gate, no in-worker review
    assert "RED" in seed and "git push -u origin HEAD" in seed and "worker_done" in seed
    assert "Read .ai-toolkit/task.md. Run /solo-cycle." in seed  # both lanes tell the worker to load the solo-cycle skill (#527)
    assert "--resume <message id>" in seed and "never send worker_done --outcome failed because a question got no reply yet" in seed  # a timed-out ask is not a failure, in both lanes (#461)
    assert ".ai-toolkit/rules/bug-triage.md" in seed and "DEFERRED: <item>" in seed  # both lanes route discovered bugs and follow-ups to the scopers, and mark what stays unfiled
    assert "Send no heartbeat messages: report only with worker_done, a question, or an escalation." in seed  # nothing consumes heartbeats (#451): both lanes tell the worker to send none
    assert "In a recursive delete, write the target as a literal path inside the worktree or the scratch directory, never a variable or a command substitution: the guard allows the first and asks for the second." in seed  # the guard allows a literal-path recursive delete and asks for a variable one (#452): both lanes tell the worker which form passes


def seeds(d):
    return [c[c.index("--spec") + 1] for c in d.orca() if c[:2] == ["orchestration", "worker-start"]]


def test_a_tracker_footer_puts_its_key_in_the_seed_for_every_commit_subject_and_without_one_the_seed_is_unchanged(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": ISSUE["body"] + "Tracker: PM-17\n"}))
    d.go("7")
    [tracked] = seeds(d)
    sentence = next(s for s in tracked.split(". ") if "PM-17" in s)
    assert "every commit subject" in sentence and "#7" in sentence and "(PM-17, #7)" in sentence
    d.stubs.reply("gh.issue_view", json.dumps(ISSUE))
    d.go("7")
    assert seeds(d)[1] == tracked.replace(f" {sentence}.", "", 1)


HOOK = '#!/bin/bash\nprintf "%s|%s\\n" "$*" "$BASE_BRANCH" >> "$HOOK_LOG"\n[ -z "$HOOK_FAIL" ] || { echo hook-boom >&2; exit 1; }\n'
TRACKED = {**ISSUE, "body": ISSUE["body"] + "Tracker: PM-17\n"}


@pytest.fixture
def hook(d, tmp_path, link_script):   # run(*args, tracked=True, **env) -> (result, lines the POST_DISPATCH_CMD recorded)
    script, log = link_script(tmp_path / "post-dispatch-hook", HOOK), tmp_path / "hook.log"

    def run_hook(*args, tracked=True, cmd=None, **env):
        d.stubs.reply("gh.issue_view", json.dumps(TRACKED if tracked else ISSUE))
        r = d.go(*args, POST_DISPATCH_CMD=str(script) if cmd is None else cmd, **{"HOOK_LOG": log, "HOOK_FAIL": "", **env})
        return r, log.read_text().splitlines() if log.exists() else []
    return run_hook


@pytest.mark.parametrize("args,tracked,cmd", [
    (("7",), False, None),
    (("7",), True, ""),
    (("--retry-of", "ctx_old", "--task", "task_7", "7"), True, None),
    (("--address", "address: fix it", "7"), True, None),
], ids=["no-tracker", "no-command", "retry-of", "address"])
def test_post_dispatch_cmd_is_not_called_without_a_tracker_or_a_command_nor_for_a_retry_or_an_address_round(d, hook, args, tracked, cmd):
    if args[0] != "7":
        stale_worktree(d)
    r, calls = hook(*args, tracked=tracked, cmd=cmd)
    assert r.returncode == 0, r.stderr
    assert calls == []


def test_post_dispatch_cmd_gets_the_issue_and_tracker_key_once_and_its_failure_only_warns_leaving_stdout_one_json_line(d, hook):
    r, calls = hook("7", HOOK_FAIL="1")
    assert r.returncode == 0 and "hook-boom" in r.stderr and "POST_DISPATCH_CMD failed for PM-17" in r.stderr
    assert calls == ["7 PM-17|main"]
    assert len(r.stdout.splitlines()) == 1 and "hook-boom" not in r.stdout and json.loads(r.stdout)["issue"] == 7
    assert any(c[:2] == ["orchestration", "worker-start"] for c in d.orca())


@pytest.mark.parametrize("tail", ["\r", " "])
def test_a_tracker_footer_with_a_trailing_cr_or_space_still_names_the_key(d, tail):   # a body edited in the GitHub web UI comes back with CRLF
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": f"x\nScope: a\nTracker: PM-17{tail}\n"}))
    assert d.go("7").returncode == 0 and "(PM-17, #7)" in seeds(d)[0]


@pytest.mark.parametrize("key", ["PM 17", "PM-17;touch x", "PM-$(id)"])
def test_a_tracker_key_that_is_not_one_token_starts_no_worker(d, key):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": f"x\nScope: a\nTracker: {key}\n"}))
    r = d.go("7")
    assert r.returncode == 1 and "bad Tracker footer" in r.stderr
    assert not any(c[:2] in (["terminal", "create"], ["orchestration", "worker-start"]) for c in d.orca())


@pytest.mark.parametrize("tail, human", [("Land: human\n", True), ("Land: Human\r\n", True), ("Land: auto\n", False), ("", False)])
def test_a_land_human_footer_adds_the_round_report_paragraph_to_the_seed_and_the_default_is_auto(d, tail, human):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": ISSUE["body"] + tail}))
    assert d.go("7").returncode == 0
    ws = worker_start(d)
    seed = ws[ws.index("--spec") + 1]
    assert ("Land: human" in seed) == human and "Never merge or push the base branch." in seed and seed.endswith("Never merge or push the base branch.") != human
    if human:   # one paragraph: the round report (numbers, open items kept off DEFERRED, absolute artefact paths) and what an address: means
        for part in ("round report", "never marked DEFERRED", "absolute paths", "gitignored", "address:", "next round"):
            assert part in seed


@pytest.mark.parametrize("land", ["maybe", "human; touch x", "auto human"])
def test_a_land_footer_that_is_not_auto_or_human_starts_no_worker(d, land):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": f"x\nScope: a\nLand: {land}\n"}))
    r = d.go("7")
    assert r.returncode == 1 and "bad Land footer" in r.stderr and not d.orca()


def test_a_land_human_issue_is_ready_like_any_other(d):
    stub_board(d, [issue(3, "Scope: a.py\nLand: human")], [])
    r = d.go("--next", "--dry-run")
    assert r.returncode == 0 and r.stdout.strip() == "3"


def test_missing_gate_footer_falls_back_to_the_env_default(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": "no footer"}))
    d.go("7")
    ws = worker_start(d)
    assert "approve,revise" in ws[ws.index("--spec") + 1]  # GATE_DEFAULT=plan


@pytest.mark.parametrize("title,slug", [
    ("Fix: the très-long Ünïcode title & other symbols that keep going and going", "fix-the-tr-s-long-n-code-title-other-sym"),
    ("***", "issue"),
])
def test_slug_is_ascii_lowercase_and_bounded(d, title, slug):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "title": title}))
    d.go("7")
    name = d.orca()[0][d.orca()[0].index("--name") + 1]
    assert name == f"7-{slug}"


def test_a_model_footer_cannot_inject_into_the_terminal_command(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": "Model: x; touch /tmp/pwned\n"}))
    r = d.go("7")
    assert r.returncode == 1 and "bad Model footer" in r.stderr
    assert not any(c[:2] in (["terminal", "create"], ["orchestration", "worker-start"]) for c in d.orca())
    d.stubs.reply("gh.issue_view", json.dumps(ISSUE))
    r = d.go("--retry-of", "ctx_1", "--task", "task_7", "--model", "x; touch /tmp/pwned", "7")   # the --model override passes the same check
    assert r.returncode == 1 and "bad Model" in r.stderr
    assert not any(c[:2] in (["terminal", "create"], ["orchestration", "worker-start"]) for c in d.orca())
    assert d.go("--model", "claude-opus-5-5", "7").returncode == 2   # an override only makes sense for a relaunch
    assert d.go("--retry-of", "ctx_1", "--task", "task_7", "--model", "", "7").returncode == 2   # an empty one is no override: not silently ignored


@pytest.mark.parametrize("dialog", ["TRUST_SCREEN", "BYPASS_Q"])   # the bypass dialog has "No, exit" selected too: Down+Enter is its accept (docs/architecture.md, Setup step 5)
def test_a_startup_dialog_with_no_exit_selected_is_dismissed_with_down_then_enter(d, dialog):
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}', n=1)
    d.stubs.reply("orca.terminal_read", globals()[dialog])
    assert d.go("7").returncode == 0
    sends = [c for c in d.orca() if c[:2] == ["terminal", "send"]]
    assert sends == [["terminal", "send", "--terminal", "term_agent", "--text", "\x1b[B"],
                     ["terminal", "send", "--terminal", "term_agent", "--enter"]]
    assert all("--screen" in c for c in d.orca() if c[:2] == ["terminal", "read"])   # a plain read of a live TUI comes back blank (#599)


AGENT_READINESS_FAILED = '{"result":{"state":"failed","failedStage":"agent_readiness"}}'


@pytest.mark.parametrize("retry_ok, rc", [(True, 0), (False, 4)])   # Orca can report claude while the dialog is still up: worker-start then meets it (#547)
def test_a_worker_start_that_meets_the_trust_dialog_answers_it_retries_once_then_asks_for_the_trust(d, retry_ok, rc):
    d.stubs.reply("orca.orchestration_worker_start", AGENT_READINESS_FAILED, rc=1, n=1)
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_1","state":"ready"}}' if retry_ok else AGENT_READINESS_FAILED, rc=0 if retry_ok else 1, n=2)
    d.stubs.reply("orca.terminal_read", TRUST_SCREEN)
    r = d.go("7")
    assert r.returncode == rc, r.stderr
    assert [c for c in d.orca() if c[:2] == ["terminal", "send"]] == [["terminal", "send", "--terminal", "term_agent", "--text", "\x1b[B"],
                                                                      ["terminal", "send", "--terminal", "term_agent", "--enter"]]
    assert len([c for c in d.orca() if c[:2] == ["orchestration", "worker-start"]]) == 2
    assert (any(c[:2] == ["worktree", "set"] for c in d.orca()), d.record.exists(), any(c[:2] == ["issue", "edit"] for c in d.stubs.calls("gh"))) == (retry_ok,) * 3   # a refused dispatch touches no issue
    assert ("claude once in " + d.root in r.stderr) == (not retry_ok)


def test_a_trust_dialog_without_the_no_exit_choice_is_not_answered_and_asks_for_the_trust(d):   # the variant shown when the folder sets up hooks (#547)
    d.stubs.reply("orca.orchestration_worker_start", AGENT_READINESS_FAILED, rc=1)
    d.stubs.reply("orca.terminal_read", '{"result":{"terminal":{"tail":["Do you trust this folder?","1. Yes, I trust this folder","2. No, continue without these permissions"]}}}')
    r = d.go("7")
    assert r.returncode == 4 and "claude once in " + d.root in r.stderr
    assert not [c for c in d.orca() if c[:2] == ["terminal", "send"]] and len([c for c in d.orca() if c[:2] == ["orchestration", "worker-start"]]) == 1


def test_a_trust_dialog_with_yes_selected_first_is_not_answered_while_claude_starts_and_exits_4(d):   # Down+Enter would pick "No, exit" there
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}')
    d.stubs.reply("orca.terminal_read", TRUST_YES_FIRST)
    r = d.go("7", DISPATCH_TRIES=2)
    assert r.returncode == 4 and "claude once in " + d.root in r.stderr
    assert not any(c[:2] in (["terminal", "send"], ["orchestration", "worker-start"]) for c in d.orca())


def test_a_trust_dialog_without_the_no_exit_choice_while_claude_is_not_up_yet_exits_4_without_waiting(d):
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}')
    d.stubs.reply("orca.terminal_read", '{"result":{"terminal":{"tail":["Do you trust this folder?","1. Yes, I trust this folder","2. No, continue without these permissions"]}}}')
    r = d.go("7", DISPATCH_TRIES=2)
    assert r.returncode == 4 and "claude once in " + d.root in r.stderr
    assert not any(c[:2] in (["terminal", "send"], ["orchestration", "worker-start"]) for c in d.orca())


def screen(*lines):
    return json.dumps({"result": {"terminal": {"source": "screen", "tail": list(lines)}}})


FULLSCREEN_Q = screen("", "  Try the new fullscreen renderer?", "", "   \u276f 1. Yes, try it", "     2. Not now", "", "  enter to confirm \u00b7 esc to cancel")
LAUNCH_LINE = "\u276f /Users/x/orca/workspaces/p/7-fix/.ai-toolkit/bin/claude-spoke --model sonnet --effort high --dangerously-skip-permissions"   # the shell prompt and the launch line: it starts with the choice marker too
AUTO_Q = screen(LAUNCH_LINE, "", "  Make auto mode your default permission mode?", "  Auto mode lets Claude handle permission prompts automatically. Claude checks each tool call for risky actions and prompt injection before", "  executing, runs the ones it assesses as lower-risk, and blocks the rest.", "  \u276f Yes, set auto mode as my default permission mode", "    No, keep accept edits", "  enter to confirm \u00b7 esc to decline")   # the screen captured on Claude Code 2.1.351 (#600): unnumbered choices, an esc to decline footer
BYPASS_Q = screen("  WARNING: Claude Code running in Bypass Permissions mode", "  \u276f 1. No, exit", "    2. Yes, I accept", "  Enter to confirm \u00b7 Esc to cancel")
TRUST_SCREEN = screen(" Saying yes trusts that whole repository, including anything added there later, and its settings can run commands.", " \u276f No, exit", "   Yes, I trust this folder and its repository", " enter to confirm \u00b7 esc to cancel")   # the screen captured on Claude Code 2.1.351 (#602): "No, exit" is the selected choice
TRUST_YES_FIRST = screen(" Do you trust the files in this folder?", " \u276f Yes, I trust this folder and its repository", "   No, exit", " enter to confirm \u00b7 esc to cancel")   # Down+Enter would pick "No, exit" here
TRUST_NO_EXIT_CHOICE = screen("Do you trust this folder?", "\u276f 1. Yes, I trust this folder", "  2. No, continue without these permissions")   # the variant shown when the folder sets up hooks (#547)
GONE = screen("  \u276f", "  ? for shortcuts")
NOT_READY = ['{"result":{"dispatchId":"ctx_1","state":"starting"}}', '{"result":{"dispatchId":"ctx_1","state":"outcome_unknown","turnStart":"unobserved"}}']
ESCAPE = ["terminal", "send", "--terminal", "term_agent", "--text", "\x1b"]


@pytest.mark.parametrize("start", NOT_READY, ids=["starting", "unobserved"])
@pytest.mark.parametrize("question", [FULLSCREEN_Q, AUTO_Q], ids=["fullscreen", "auto-mode"])   # #599: Orca reports a start whose turn is not observed with exit 0 while a startup question waits
def test_a_start_that_is_not_ready_with_a_startup_question_on_screen_gets_one_escape_and_succeeds(d, start, question):
    d.stubs.reply("orca.orchestration_worker_start", start)
    d.stubs.reply("orca.terminal_read", question)
    r = d.go("7")
    assert r.returncode == 0, r.stderr
    assert [c for c in d.orca() if c[:2] == ["terminal", "send"]] == [ESCAPE]
    assert all("--screen" in c for c in d.orca() if c[:2] == ["terminal", "read"]) and any(c[:2] == ["terminal", "read"] for c in d.orca())
    assert any(c[:2] == ["worktree", "set"] for c in d.orca()) and d.record.exists()


@pytest.mark.parametrize("start, tail", [
    ('{"result":{"dispatchId":"ctx_1","state":"ready"}}', FULLSCREEN_Q),   # ready: nothing to dismiss, not even read
    (NOT_READY[0], screen("  \u276f", "  ? for shortcuts")),   # no question on the screen
    (NOT_READY[0], screen(LAUNCH_LINE)),   # a shell prompt showing only the launch line: the choice marker alone is not a question
    (NOT_READY[0], '{"result":{"terminal":{"source":"screen-unavailable","tail":["  \u276f 1. Yes, try it","  enter to confirm \u00b7 esc to cancel"]}}}'),   # not the rendered screen: not recognised
    (NOT_READY[0], BYPASS_Q),   # Esc would exit claude
], ids=["ready", "plain-screen", "launch-line-only", "screen-unavailable", "bypass-dialog"])
def test_no_key_is_sent_when_the_start_is_ready_or_the_screen_shows_no_startup_question(d, start, tail):
    d.stubs.reply("orca.orchestration_worker_start", start)
    d.stubs.reply("orca.terminal_read", tail)
    r = d.go("7")
    assert r.returncode == 0, r.stderr
    assert not [c for c in d.orca() if c[:2] == ["terminal", "send"]]


@pytest.mark.parametrize("start", NOT_READY, ids=["starting", "unobserved"])
def test_a_start_that_is_not_ready_with_the_trust_dialog_up_answers_it_once_and_succeeds(d, start):   # #602: Orca reports a start waiting on the dialog with exit 0
    d.stubs.reply("orca.orchestration_worker_start", start)
    d.stubs.reply("orca.terminal_read", TRUST_SCREEN, n=1)
    d.stubs.reply("orca.terminal_read", TRUST_SCREEN, n=2)
    d.stubs.reply("orca.terminal_read", GONE)   # the dialog is gone on the re-read after the answer
    r = d.go("7")
    assert r.returncode == 0, r.stderr
    assert [c for c in d.orca() if c[:2] == ["terminal", "send"]] == [["terminal", "send", "--terminal", "term_agent", "--text", "\x1b[B"],
                                                                      ["terminal", "send", "--terminal", "term_agent", "--enter"]]   # never an Escape: it exits claude here
    assert len([c for c in d.orca() if c[:2] == ["orchestration", "worker-start"]]) == 1   # Orca still holds this dispatch
    assert all("--screen" in c for c in d.orca() if c[:2] == ["terminal", "read"])
    assert any(c[:2] == ["worktree", "set"] for c in d.orca()) and d.record.exists()


@pytest.mark.parametrize("screen_up, keys", [(TRUST_SCREEN, 2), (TRUST_YES_FIRST, 0), (TRUST_NO_EXIT_CHOICE, 0)], ids=["still-up-after-the-answer", "yes-selected-first", "no-exit-choice-missing"])
def test_a_start_that_is_not_ready_with_a_trust_dialog_that_stays_up_stops_the_dispatch_and_exits_4(d, screen_up, keys):
    d.stubs.reply("orca.orchestration_worker_start", NOT_READY[0])
    d.stubs.reply("orca.orchestration_worker_stop", '{"result":{"ok":true}}')
    d.stubs.reply("orca.terminal_read", screen_up)   # the same screen on every read
    r = d.go("7")
    assert r.returncode == 4 and "claude once in " + d.root in r.stderr
    assert len([c for c in d.orca() if c[:2] == ["terminal", "send"]]) == keys   # only Down+Enter, once, and only on the known layout
    assert len([c for c in d.orca() if c[:2] == ["orchestration", "worker-start"]]) == 1
    assert [c for c in d.orca() if c[:2] == ["orchestration", "worker-stop"]] == [["orchestration", "worker-stop", "--dispatch", "ctx_1"]]
    assert not any(c[:2] == ["worktree", "set"] for c in d.orca()) and not d.record.exists() and not any(c[:2] == ["issue", "edit"] for c in d.stubs.calls("gh"))


def test_a_failed_escape_does_not_fail_a_dispatch_orca_already_started(d):
    d.stubs.reply("orca.orchestration_worker_start", NOT_READY[0])
    d.stubs.reply("orca.terminal_read", FULLSCREEN_Q)
    d.stubs.reply("orca.terminal_send", "", rc=1)   # the terminal went away between the read and the send
    r = d.go("7")
    assert r.returncode == 0, r.stderr
    assert any(c[:2] == ["worktree", "set"] for c in d.orca()) and d.record.exists()


def test_a_startup_question_still_up_after_the_escape_gets_no_second_key(d):
    d.stubs.reply("orca.orchestration_worker_start", NOT_READY[0])
    d.stubs.reply("orca.terminal_read", FULLSCREEN_Q)   # the same screen on every read
    assert d.go("7").returncode == 0
    assert [c for c in d.orca() if c[:2] == ["terminal", "send"]] == [ESCAPE]


ZSH_ERROR = "zsh: no such file or directory: Users/x/.ai-toolkit/bin/claude-spoke"


def shell_error_tail(line):
    return json.dumps({"result": {"terminal": {"tail": ["% " + line]}}})


@pytest.mark.parametrize("line", [ZSH_ERROR, "bash: /x/.ai-toolkit/bin/claude-spoke: No such file or directory"])
def test_a_launch_line_eaten_by_a_shell_startup_prompt_is_re_typed_once(d, line):
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}', n=1)
    d.stubs.reply("orca.terminal_read", shell_error_tail(line))
    assert d.go("7").returncode == 0
    calls = d.orca()
    launch = next(c for c in calls if c[:2] == ["terminal", "create"])[7]
    assert [c for c in calls if c[:2] == ["terminal", "send"]] == [["terminal", "send", "--terminal", "term_agent", "--text", launch, "--enter"]]


def test_the_same_shell_error_on_every_poll_re_types_once_then_fails(d):
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}')
    d.stubs.reply("orca.terminal_read", shell_error_tail(ZSH_ERROR))
    r = d.go("7", DISPATCH_TRIES=4)
    assert r.returncode == 1 and "claude did not start" in r.stderr
    assert len([c for c in d.orca() if c[:2] == ["terminal", "send"]]) == 1


def test_setup_that_never_finishes_launches_nothing(d):
    (d.wt / ".ai-toolkit/setup-done").unlink()
    r = d.go("7", DISPATCH_TRIES=2)
    assert r.returncode == 1 and "setup" in r.stderr
    assert [c[:2] for c in d.orca()] == [["worktree", "create"]]


def test_agent_that_never_comes_up_is_not_handed_a_task(d):
    d.stubs.reply("orca.terminal_show", '{"result":{"terminal":{}}}')
    r = d.go("7", DISPATCH_TRIES=2)
    assert r.returncode == 1 and "claude did not start" in r.stderr
    assert not any(c[:2] in (["orchestration", "worker-start"], ["worktree", "set"], ["terminal", "send"]) for c in d.orca())


@pytest.mark.parametrize("out, rc", [('{"result":{"state":"failed","failedStage":"setup"}}', 1), ('{"result":{"state":"ready"}}', 0)])   # failed / no dispatch id to record: nothing could verify the worker
def test_failed_worker_start_exits_non_zero_without_linking_the_issue(d, out, rc):
    d.stubs.reply("orca.orchestration_worker_start", out, rc=rc)
    r = d.go("7")
    assert r.returncode == 1 and "worker-start" in r.stderr
    assert not any(c[:2] == ["worktree", "set"] for c in d.orca()) and not d.record.exists()


def test_a_run_is_required_and_never_inferred(d):
    r = d.go("7", RUN="")
    assert r.returncode == 2 and "Run" in r.stderr and d.orca() == []
    assert d.go().returncode == 2 and d.go("--bogus").returncode == 2
    assert d.go("--run", "run_flag", "7", RUN="").returncode == 0
    assert worker_start(d)[2:4] == ["--run", "run_flag"]
    assert not any(c[:2] == ["orchestration", "run-current"] for c in d.orca())


def test_override_launch_is_a_single_worker_start_on_a_new_worktree(d):
    d.stubs.reply("orca.worktree_show", json.dumps({"result": {"worktree": {"path": str(d.wt)}}}))
    r = d.go("7", DISPATCH_LAUNCH="override")
    assert r.returncode == 0, r.stderr
    ws = worker_start(d)
    seed = ws[ws.index("--spec") + 1]
    assert ws == ["orchestration", "worker-start", "--run", "run_t", "--from", "term_coord", "--worktree", "new-top-level",
                  "--repo", f"path:{d.root}", "--name", NAME, "--base-branch", "origin/main", "--agent", "claude",
                  "--model", "claude-sonnet-5-5", "--effort", "high", "--task-title", "#7 Add Hello, World!", "--spec", seed,
                  "--timeout-ms", "120000"]
    assert not any(c[0] == "terminal" or c[:2] == ["worktree", "create"] for c in d.orca())
    assert d.orca()[-1] == ["worktree", "set", "--worktree", f"name:{NAME}", "--issue", "7", "--workspace-status", "in-progress"]


def issue(n, body="Scope: a.py", labels=(), blocked=()):
    return {"number": n, "body": body, "labels": {"nodes": [{"name": x} for x in labels]},
            "blockedBy": {"nodes": [{"number": b, "state": s} for b, s in blocked]}}


NEXT = [
    ("lowest number first", [issue(5, "Scope: b.py"), issue(3, "Scope: a.py")], [], 3),
    ("priority beats a lower number", [issue(3), issue(9, "Scope: z.py", ["priority"])], [], 9),
    ("hold is skipped", [issue(3, labels=["hold"]), issue(4, "Scope: b.py")], [], 4),
    ("blocked label is skipped", [issue(3, labels=["blocked"]), issue(4, "Scope: b.py")], [], 4),
    ("an issue awaiting its merge into main is skipped", [issue(3, labels=["status:awaiting-main"]), issue(4, "Scope: b.py")], [], 4),
    ("open blocker is skipped", [issue(3, blocked=[(1, "OPEN")]), issue(4, "Scope: b.py")], [], 4),
    ("closed blockers are fine", [issue(3, blocked=[(1, "CLOSED"), (2, "CLOSED")])], [], 3),
    ("overlapping scope with an in-flight issue is skipped",
     [issue(2, "Scope: a.py tests/"), issue(3, "Scope: tests/, b.py"), issue(4, "Scope: c.py")], [2], 4),
    ("an in-flight issue is not picked again", [issue(2), issue(3, "Scope: b.py")], [2], 3),
    ("an exclusive in-flight issue blocks everything", [issue(2, "Scope: *"), issue(3, "Scope: b.py")], [2], None),
    ("an exclusive candidate waits for an idle board", [issue(2, "no scope line"), issue(3, "Scope: b.py")], [3], None),
    ("a glob token is not the exclusive star", [issue(2, "Scope: *.py"), issue(3, "Scope: b.py")], [2], 3),
    ("an exclusive candidate runs on an idle board", [issue(2, "Scope: *")], [], 2),
    ("nothing open", [], [], None),
]


def stub_board(d, nodes, busy):
    d.stubs.reply("gh.api_graphql", json.dumps(nodes))
    d.stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": [{"linkedIssue": None}, *({"linkedIssue": b} for b in busy)]}}))


ALSO_READY = {"lowest number first": [5], "priority beats a lower number": [3]}   # ready too, though not the pick: --next <issue> still starts it


@pytest.mark.parametrize("name,nodes,busy,want", NEXT, ids=[x[0] for x in NEXT])
def test_next_picks_the_first_ready_issue(d, name, nodes, busy, want):
    stub_board(d, nodes, busy)
    r = d.go("--next", "--dry-run")
    if want is None:
        assert r.returncode == 3 and "nothing ready" in r.stderr
    else:
        assert r.returncode == 0 and r.stdout.strip() == str(want), r.stderr
    # a dry run launches nothing; only THIS repo's worktrees are in flight (issue numbers of other registered repos must not collide)
    assert d.orca() == [["worktree", "list", "--repo", f"path:{d.root}"]]
    # --next <issue> is the same pick restricted to that issue (how the coordinator asks "may this one start?"): the one it would pick is ready, an in-flight one never is, and nothing ready refuses every issue
    ready = {want, *ALSO_READY.get(name, ())}
    for i in sorted({*busy, *[n["number"] for n in nodes]}):   # a request for a ready issue starts even when another would be picked first; a held, blocked, in-flight or clashing one never does
        r = d.go("--next", "--dry-run", str(i))
        assert (r.returncode, r.stdout.strip()) == ((0, str(i)) if i in ready else (3, "")) and (i in ready or f"#{i} is not ready" in r.stderr), r.stderr


LABELLED = [issue(3, "Scope: a.py"), issue(4, "Scope: b.py", ["ai-toolkit"]), issue(6, "Scope: c.py", ["ai-toolkit"])]


def test_a_dispatch_label_restricts_the_pick_to_issues_that_carry_it(d):
    stub_board(d, LABELLED, [])
    assert d.go("--next", "--dry-run").stdout.strip() == "3"   # no label set: every ready issue is a candidate
    assert d.go("--next", "--dry-run", DISPATCH_LABEL="ai-toolkit").stdout.strip() == "4"
    r = d.go("--next", "--dry-run", "3", DISPATCH_LABEL="ai-toolkit")
    assert (r.returncode, r.stdout.strip()) == (3, "") and "#3 is not ready" in r.stderr and "lacks the ai-toolkit label" in r.stderr
    assert d.go("--next", "--dry-run", "6", DISPATCH_LABEL="ai-toolkit").stdout.strip() == "6"
    boards = [c for c in d.stubs.calls("gh") if c[:2] == ["api", "graphql"]]   # the label filters on the server too, so foreign issues cannot fill the 100-issue window
    assert ["labels[]=ai-toolkit" in c for c in boards] == [False, True, True, True]
    stub_board(d, LABELLED[:1], [])
    r = d.go("--next", "--dry-run", DISPATCH_LABEL="ai-toolkit")
    assert r.returncode == 3 and "nothing ready" in r.stderr


def test_a_fresh_dispatch_of_an_issue_without_the_dispatch_label_starts_nothing(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "labels": [{"name": "bug"}]}))
    r = d.go("7", DISPATCH_LABEL="ai-toolkit")
    assert r.returncode == 1 and "issue 7 lacks the ai-toolkit label" in r.stderr
    assert d.orca() == [] and not d.record.exists()
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "labels": [{"name": "bug"}, {"name": "ai-toolkit"}]}))
    assert d.go("7", DISPATCH_LABEL="ai-toolkit").returncode == 0


def test_next_dispatches_the_pick(d):
    stub_board(d, [issue(5, "Scope: b.py"), issue(3, "Scope: a.py")], [])
    r = d.go("--next")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["issue"] == 3 and d.stubs.calls("gh")[-2:] == [["issue", "view", "3", "--json", "number,title,body"], ["issue", "edit", "3", "--add-label", "status:in-progress"]]
    assert any(c[:2] == ["orchestration", "worker-start"] for c in d.orca())


def test_nothing_ready_dispatches_nothing(d):
    stub_board(d, [], [])
    assert d.go("--next").returncode == 3
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in d.orca())


def stale_worktree(d):
    """A kept worktree provisioned before main's .claude moved on; setup.local.sh in main marks WHEN the refresh ran in the call log."""
    d.stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": [{"path": str(d.wt), "linkedIssue": 7, "branch": f"refs/heads/{NAME}"},
                                                                             {"path": "/other-project", "linkedIssue": 7, "repoId": "other"}]}}))   # another repo's #7 must never be relaunched (#531)
    d.stubs.reply("orca.worktree_show", json.dumps({"result": {"worktree": {"path": str(d.wt), "branch": f"refs/heads/{NAME}"}}}))   # setup.sh --refresh reads the link by path
    (d.wt / ".claude/hooks").mkdir(parents=True)
    (d.wt / ".claude/hooks/guard.sh").write_text("stale\n")
    (d.wt / ".ai-toolkit/spoke-run-id").write_text("keep-me\n")
    (d.repo.root / ".ai-toolkit").mkdir(exist_ok=True)
    (d.repo.root / ".ai-toolkit/sync-manifest").write_text(".claude/hooks/guard.sh\n")
    (d.repo.root / ".ai-toolkit/setup.local.sh").write_text('echo refreshed >> "$STUB_DIR/calls.log"\necho noise from the host hook\n')


def assert_refreshed_before_the_agent_starts(d, r):
    assert len(r.stdout.splitlines()) == 1 and json.loads(r.stdout) and "noise from the host hook" in r.stderr   # the refresh's output never reaches stdout
    assert (d.wt / ".claude/hooks/guard.sh").read_text() == (d.repo.root / ".claude/hooks/guard.sh").read_text() != "stale\n"
    assert (d.wt / ".ai-toolkit/spoke-run-id").read_text() == "keep-me\n" and (d.wt / ".ai-toolkit/setup-done").exists()
    log = (d.stubs_dir / "calls.log").read_text().splitlines()
    assert log.index("refreshed") < next(i for i, ln in enumerate(log) if ln.startswith("orca\x1fterminal\x1fcreate"))


def test_retry_relaunches_through_the_same_two_step_path_and_reseeds_the_task(d):
    stale_worktree(d)
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_2","state":"ready"}}')
    r = d.go("--retry-of", "ctx_old", "--task", "task_7", "7", AI_TOOLKIT_POLL=0)
    assert r.returncode == 0, r.stderr
    assert_refreshed_before_the_agent_starts(d, r)
    calls = d.orca()
    assert [c[:2] for c in calls] == [["worktree", "list"], ["worktree", "show"], ["terminal", "create"], ["terminal", "show"], ["orchestration", "worker-start"], ["worktree", "set"]]
    assert calls[0][2:4] == ["--repo", f"path:{d.root}"] and calls[1][2:4] == ["--worktree", f"path:{d.wt}"]   # the issue is resolved within this repo only (#531)
    assert calls[2][2:6] == ["--worktree", f"path:{d.wt}", "--title", f"{NAME}-agent"] and calls[2][7].endswith(
        "/bin/claude-spoke --model claude-sonnet-5-5 --effort high --dangerously-skip-permissions")   # keeps the shim's OTel env
    assert calls[4] == ["orchestration", "worker-start", "--run", "run_t", "--from", "term_coord", "--worktree", f"path:{d.wt}",
                        "--terminal", "term_agent", "--task", "task_7", "--retry-of", "ctx_old", "--timeout-ms", "120000"]
    assert json.loads(r.stdout)["terminal"] == "term_agent" and ["issue", "edit", "7", "--add-label", "status:in-progress"] in d.stubs.calls("gh")
    assert (d.record / "ctx_2").read_text() == "7\n"   # the retry's own dispatch id, not the one it replaces


def test_a_model_retry_overrides_the_footer_and_is_recorded_a_later_retry_inherits_it_and_a_model_retry_spends_no_relaunch(d):
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": ISSUE["body"] + "Model: claude-sonnet-5-5 medium\n"}))
    stale_worktree(d)
    spool = d.record.parent
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_2","state":"ready"}}')
    assert d.go("--retry-of", "ctx_1", "--task", "task_7", "--model", "claude-opus-5-5", "7").returncode == 0
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_3","state":"ready"}}')
    assert d.go("--retry-of", "ctx_2", "--task", "task_7", "7").returncode == 0   # no --model: the retry keeps the model of the dispatch it replaces
    cmds = [c[7] for c in d.orca() if c[:2] == ["terminal", "create"]]
    assert [c.split("/bin/claude-spoke ")[1] for c in cmds] == ["--model claude-opus-5-5 --effort medium --dangerously-skip-permissions"] * 2
    assert [(spool / "model" / x).read_text() for x in ("ctx_2", "ctx_3")] == ["claude-opus-5-5\n"] * 2
    assert (spool / "failover/ctx_2").exists() and not (spool / "failover/ctx_3").exists()   # rounds() leaves a model relaunch out, as an account failover (#556)


@pytest.mark.parametrize("args", [("--retry-of", "ctx_old", "--task", "task_7"), ("--address", "fix it")], ids=["retry", "address"])
def test_a_failed_refresh_keeps_the_agent_off_the_worktree(d, args):
    stale_worktree(d)
    shutil.rmtree(d.repo.root / ".claude")   # setup.sh refuses a main checkout with no .claude to copy
    r = d.go(*args, "7")
    assert r.returncode == 1 and "refresh" in r.stderr
    assert not any(c[:2] in (["terminal", "create"], ["orchestration", "worker-start"]) for c in d.orca())


def test_retry_needs_a_task_and_an_existing_worktree(d):
    assert d.go("--retry-of", "ctx_old", "7").returncode == 2
    d.stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": [{"path": "/other-project", "linkedIssue": 7, "repoId": "other"}]}}))   # only another repo has a #7 worktree: fail closed (#531)
    r = d.go("--retry-of", "ctx_old", "--task", "task_7", "7")
    assert r.returncode == 1 and "this repo" in r.stderr and not any(c[:2] == ["terminal", "create"] for c in d.orca())


def test_address_starts_a_new_task_with_the_given_spec_on_a_fresh_terminal_in_the_existing_worktree(d):
    stale_worktree(d)
    d.stubs.reply("gh.issue_edit", "boom", rc=1)
    d.stubs.reply("gh.label_create", "boom", rc=1)
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_3","state":"ready"}}')
    r = d.go("--address", "address: fix the blocker", "7")
    assert r.returncode == 0, r.stderr   # a label that cannot be set warns and changes nothing else
    assert "warning" in r.stderr and ["issue", "edit", "7", "--add-label", "status:in-progress"] in d.stubs.calls("gh") and ["label", "create", "status:in-progress", "--color", "FBCA04"] in d.stubs.calls("gh")
    assert_refreshed_before_the_agent_starts(d, r)
    calls = d.orca()
    assert [c[:2] for c in calls] == [["worktree", "list"], ["worktree", "show"], ["terminal", "create"], ["terminal", "show"], ["orchestration", "worker-start"], ["worktree", "set"]]
    assert calls[2][7].endswith("/bin/claude-spoke --model claude-sonnet-5-5 --effort high --dangerously-skip-permissions")
    assert calls[4] == ["orchestration", "worker-start", "--run", "run_t", "--from", "term_coord", "--worktree", f"path:{d.wt}", "--terminal", "term_agent",
                        "--task-title", "#7 address", "--spec", "address: fix the blocker", "--timeout-ms", "120000"]
    assert (d.record / "ctx_3").read_text() == "7\n"
    assert ["issue", "edit", "7", "--remove-label", "status:awaiting-main"] in d.stubs.calls("gh")   # a reviewer asked for changes: the issue is being worked again


def test_a_round_requested_by_the_human_is_a_task_titled_round_so_the_retry_budget_can_skip_it(d):
    stale_worktree(d)
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_3","state":"ready"}}')
    assert d.go("--address", "address: try the second prompt", "--round", "7").returncode == 0
    ws = worker_start(d)
    assert ws[ws.index("--task-title") + 1] == "#7 round" and ws[ws.index("--spec") + 1] == "address: try the second prompt"


def test_a_round_requested_on_a_land_human_issue_repeats_the_round_report_reminder_in_its_spec(d):
    stale_worktree(d)
    d.stubs.reply("gh.issue_view", json.dumps({**ISSUE, "body": ISSUE["body"] + "Land: human\n"}))
    assert d.go("--address", "address: try the second prompt", "--round", "7").returncode == 0
    ws = worker_start(d)
    spec = ws[ws.index("--spec") + 1]   # the fresh agent reads no seed: the guidance and the reminder are all it gets
    assert spec.startswith("address: try the second prompt") and "round report" in spec and "never marked DEFERRED" in spec and "absolute paths" in spec


FUTURE = str(int(time.time()) + 3600)   # an exhausted account's reset, as epoch seconds: an hour ahead


def exhaust(d, account, until):
    """The loop's own record, in the Run's spool: the account is known to be at its usage limit until the epoch."""
    f = d.record.parent / "exhausted" / account
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(until + "\n")
    return f


def launch_line(d):
    return next(c for c in d.orca() if c[:2] == ["terminal", "create"])[7]


@pytest.mark.parametrize("exhausted,account", [({}, "max"), ({"max": FUTURE}, "client")])   # which records count is test_lib's free_account
def test_a_fresh_dispatch_runs_on_the_first_listed_account_that_is_not_exhausted(d, exhausted, account):
    files = [exhaust(d, a, until) for a, until in exhausted.items()]
    r = d.go("7", CLAUDE_ACCOUNTS="max client")
    assert r.returncode == 0, r.stderr
    assert launch_line(d).endswith(f"--dangerously-skip-permissions --account {account}") and "integer" not in r.stderr
    assert (d.record.parent / "account/ctx_1").read_text() == f"{account}\n" and not (d.record.parent / "failover").exists()   # which account it ran on: the loop's record, never the worker's
    assert all(f.exists() for f in files)


def test_a_dispatch_with_every_account_exhausted_starts_nothing(d):
    exhaust(d, "max", FUTURE)
    exhaust(d, "client", FUTURE)
    r = d.go("7", CLAUDE_ACCOUNTS="max client")
    assert r.returncode == 1 and "exhausted" in r.stderr and not any(c[:2] in (["worktree", "create"], ["terminal", "create"]) for c in d.orca())


def test_a_retry_with_an_account_is_a_failover_and_carries_that_account(d):
    stale_worktree(d)
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_2","state":"ready"}}')
    exhaust(d, "max", FUTURE)
    assert d.go("--retry-of", "ctx_old", "--task", "task_7", "--account", "client", "7", CLAUDE_ACCOUNTS="max client").returncode == 0
    assert launch_line(d).endswith("--dangerously-skip-permissions --account client")
    assert (d.record.parent / "account/ctx_2").read_text() == "client\n" and (d.record.parent / "failover/ctx_2").exists()   # the loop tells a failover from a relaunch by this record only
    d.stubs.reply("orca.orchestration_worker_start", '{"result":{"dispatchId":"ctx_3","state":"ready"}}')
    assert d.go("--retry-of", "ctx_2", "--task", "task_7", "7", CLAUDE_ACCOUNTS="max client").returncode == 0   # a relaunch names no account: the first one not exhausted
    assert launch_line(d).endswith("--account client") and not (d.record.parent / "failover/ctx_3").exists()


@pytest.mark.parametrize("args,env,why", [
    (["--account", "Client"], {"CLAUDE_ACCOUNTS": "max Client"}, "not an account name"),   # listed, and still refused for its shape (the shapes are test_lib's)
    (["--account", "other"], {"CLAUDE_ACCOUNTS": "max client"}, "not listed"),   # an account the project does not list is never launched
    ([], {"CLAUDE_ACCOUNTS": "max client", "DISPATCH_LAUNCH": "override"}, "override"),   # Orca's own agent launch cannot carry an account
])
def test_a_malformed_or_unlisted_account_and_an_override_launch_on_another_account_die(d, args, env, why):
    exhaust(d, "max", FUTURE)
    r = d.go("7", *args, **env)
    assert r.returncode == 1 and why in r.stderr and not any(c[:2] in (["worktree", "create"], ["terminal", "create"], ["orchestration", "worker-start"]) for c in d.orca())
