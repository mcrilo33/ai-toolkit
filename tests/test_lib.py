import json
import time

import pytest
from conftest import V2


def lib(run, code, **env):
    return run(["bash", "-euo", "pipefail", "-c", f". {V2}/scripts/lib.sh; {code}"], **env)


def test_env_precedence_is_caller_then_local_then_defaults(run, tmp_path):
    (tmp_path / "d.env").write_text('A=default\nB=default\nC="two words"\nD=default\n# c\n')
    (tmp_path / "l.env").write_text("B=local\nD=\n")
    r = lib(run, 'load_env; echo "$A|$B|$C|$D"', AI_TOOLKIT_ENV=tmp_path / "d.env", AI_TOOLKIT_LOCAL_ENV=tmp_path / "l.env", A="caller")
    assert r.stdout.strip() == "caller|local|two words|"   # an empty local value opts out of a non-empty default
    shipped = lib(run, 'unset DISPATCH_LABEL; load_env; echo "$DISPATCH_LABEL"', AI_TOOLKIT_LOCAL_ENV=tmp_path / "none.env")
    assert shipped.stdout.strip() == "ai-toolkit"   # the dispatch label is on by default
    assert len(lib(run, 'load_env; echo "$SPOKE_MODEL $BASE_BRANCH $OTEL_ENDPOINT"').stdout.split()) == 3
    for named in ("lib.sh", "./lib.sh", f"{V2}/scripts/lib.sh"):   # sourced by its bare name too: the shipped defaults are found from the file's own directory, not from the spelling
        r = run(["bash", "-euo", "pipefail", "-c", f". {named}; load_env; echo \"$AI_TOOLKIT_LIB_DIR $SPOKE_MODEL\""], cwd=V2 / "scripts")
        assert r.stdout.split()[0] == str(V2 / "scripts") and len(r.stdout.split()) == 2, r.stderr


def test_orca_mutate_replays_an_unsettled_call_with_the_same_request_id(run, stubs):
    stubs.reply("orca.orchestration_reply", '{"error":{"code":"runtime_unavailable"}}', rc=1, n=1)
    stubs.reply("orca.orchestration_reply", '{"ok":true}', n=2)
    r = lib(run, "orca_mutate orchestration reply --id m1", ORCA_RETRY_SLEEP=0)
    first, second = stubs.calls("orca")
    assert r.returncode == 0 and r.stdout.strip() == '{"ok":true}' and first == second and "--retry-request" in first


def test_orca_mutate_does_not_replay_a_definite_failure(run, stubs):
    stubs.reply("orca", '{"error":{"code":"worktree_dirty"}}', rc=1)
    assert lib(run, "orca_mutate worktree rm --worktree x", ORCA_RETRY_SLEEP=0).returncode == 1
    assert len(stubs.calls("orca")) == 1


def test_issue_footer_reads_the_last_matching_line(run):
    r = lib(run, 'b=$(printf "t\\nScope: a.py\\nScope: hello.py tests/\\n"); issue_footer "$b" Scope; issue_footer "$b" Model; echo end')
    assert r.stdout.splitlines() == ["hello.py tests/", "end"]


MAIN_ROW = {"path": "MAIN", "repoId": "this", "isMainWorktree": True}   # the main checkout's own row, as a real scoped list returns it


@pytest.mark.parametrize("rows, want", [
    ([MAIN_ROW, {"path": "/w5", "linkedIssue": 5, "repoId": "this"}, {"path": "/other", "linkedIssue": 5, "repoId": "other"}], "path:/w5"),
    ([MAIN_ROW, {"path": "/w1", "linkedIssue": 1, "repoId": "this"}], None),
    ([MAIN_ROW, {"path": "/w5", "linkedIssue": 5, "repoId": "this"}, {"path": "/w5b", "linkedIssue": 5, "repoId": "this"}], None),
    ([MAIN_ROW, {"path": "/other", "linkedIssue": 5, "repoId": "other"}], None),
    (None, None),
], ids=["one", "none", "two-in-this-repo", "another-repo-only", "orca-failed"])   # #531: a worktree of another Orca repo linked to the same number never resolves
def test_worktree_of_resolves_only_this_repos_worktree_for_an_issue(run, stubs, repo, rows, want):
    if rows is None:
        stubs.reply("orca.worktree_list", "boom", rc=1)
    else:
        rows = [{**r, "path": str(repo.root.resolve()) if r["path"] == "MAIN" else r["path"]} for r in rows]
        stubs.reply("orca.worktree_list", json.dumps({"result": {"worktrees": rows}}))
    r = run(["bash", "-euo", "pipefail", "-c", f". {V2}/scripts/lib.sh; worktree_of 5"], cwd=repo.root)
    assert (r.returncode, r.stdout) == ((0, want) if want else (1, ""))
    assert stubs.calls("orca")[0][:4] == ["worktree", "list", "--repo", f"path:{repo.root.resolve()}"]


def test_gh_binary_can_be_swapped_by_env_for_stubbed_runs(run, stubs, tmp_path, link_script):
    alt = link_script(tmp_path / "alt-gh", '#!/bin/sh\necho "alt $*"\n')
    assert lib(run, "gh issue view 4", AI_TOOLKIT_GH=alt).stdout.strip() == "alt issue view 4"
    lib(run, "gh issue view 4")
    assert stubs.calls("gh") == [["issue", "view", "4"]]


HOLD = 3601   # the one-hour hold reads its own bare +%s, which the fake answers a second after the combined read
NOV25 = "2026 11 25"   # the zone's calendar date in the faked clock below (the time-of-day cases never read it)


@pytest.mark.parametrize("text, hms, seconds, ymd", [
    ("6pm (Europe/Paris)", "12 00 00", 6 * 3600, NOV25), ("6:30pm (Europe/Paris)", "12 00 00", 6 * 3600 + 1800, NOV25),   # later today, in the zone's own clock
    ("6pm (Europe/Paris)", "18 00 30", 300, NOV25),   # the reset passed while the loop read the message: stale, a short hold, never tomorrow's 6pm
    ("6pm (Europe/Paris)", "23 00 00", 19 * 3600, NOV25), ("12am (Europe/Paris)", "23 00 00", 3600, NOV25), ("12pm (Europe/Paris)", "11 00 00", 3600, NOV25),   # long past or midnight: the next one
    ("soon", "12 00 00", HOLD, NOV25), ("6pm (Nowhere/Land)", "12 00 00", HOLD, NOV25), ("13pm (Europe/Paris)", "12 00 00", HOLD, NOV25),   # unreadable: a one-hour hold, never unbounded
    ("Nov 28, 6pm (Europe/Paris)", "12 00 00", 3 * 86400 + 6 * 3600, NOV25),   # #565: a dated reset (a weekly limit): days ahead in the zone's own calendar
    ("Dec 7, 6pm (Europe/Paris)", "12 00 00", 3 * 86400 + 6 * 3600, "2026 12 04"),   # #589: what a weekly limit's "Dec 7 at 6pm" reads as, a date days ahead, not a one-hour hold
    ("Dec 1, 6:30pm (Europe/Paris)", "12 00 00", 2 * 86400 + 6 * 3600 + 1800, "2026 11 29"),   # across a month end
    ("Jan 2, 6pm (Europe/Paris)", "12 00 00", 3 * 86400 + 6 * 3600, "2026 12 30"),   # across the year end: next year's date
    ("Mar 1, 6pm (Europe/Paris)", "12 00 00", 2 * 86400 + 6 * 3600, "2028 02 28"),   # a leap year has a 29 February
    ("Nov 25, 6pm (Europe/Paris)", "12 00 00", 6 * 3600, NOV25),   # the same day, later
    ("Nov 25, 6pm (Europe/Paris)", "18 00 30", 300, NOV25), ("Nov 20, 6pm (Europe/Paris)", "12 00 00", 300, NOV25),   # a dated reset already passed: the short hold, never next year's
    ("Dec 31, 6pm (Europe/Paris)", "12 00 00", 300, "2027 01 01"),   # December's date read in January: passed, not next December
    ("Foo 28, 6pm (Europe/Paris)", "12 00 00", HOLD, NOV25), ("Nov 40, 6pm (Europe/Paris)", "12 00 00", HOLD, NOV25),   # unreadable date: a one-hour hold
])
def test_reset_epoch_is_the_next_reset_in_the_zone_and_never_an_unbounded_hold(run, text, hms, seconds, ymd):
    fake = 'date() { case "$1" in +%s) echo 1000001;; "+%s %H %M %S %Y %m %d") echo "1000000 $HMS $YMD";; *) return 1;; esac; }'   # the combined format answers now = 1000000 with the zone's clock = $HMS on $YMD; a bare +%s answers 1000001, one second later, so any readable case that reads the clock twice is off by one second (only the one-hour holds read it bare)
    r = lib(run, f'{fake}; echo $(( $(reset_epoch "$T") - 1000000 ))', T=text, HMS=hms, YMD=ymd)
    assert r.returncode == 0 and r.stdout.strip() == str(seconds), r.stderr


def orca_body(details, error="Error: Claude hit its usage limit."):   # Orca's real escalation body for a stop: its worker line, then its error line, then the agent's own text
    return f'Worker term_63bf8f45 hit an error while running task "#16 round" (task_59fdfe7ae703).\n{error}\nDetails from the agent: {details}\nOrca has not scheduled a continue for this worker (the agent gave no reset time).'


@pytest.mark.parametrize("body, rc, want", [
    (orca_body("You've hit your weekly limit · resets Nov 28, 6pm (Europe/Paris)"), 0, "Nov 28, 6pm (Europe/Paris)"),
    (orca_body("You've hit your weekly limit · resets Dec 3, 6:30pm (Europe/Paris)"), 0, "Dec 3, 6:30pm (Europe/Paris)"),
    (orca_body("You've hit your limit · resets 6pm (Europe/Paris)"), 0, "6pm (Europe/Paris)"),
    (orca_body("You've hit your Fable limit · resets Dec 7 at 6pm (Europe/Paris)"), 0, "Dec 7, 6pm (Europe/Paris)"),   # #589: a weekly reset reads "Dec 7 at 6pm", no comma
    (orca_body("Try again later."), 0, ""),
    ("Error: Claude hit its usage limit.\nA worker says: resets Nov 28, 6pm (Europe/Paris)", 1, ""),
    (orca_body("I read this line:\nError: Claude hit its usage limit.\nresets Nov 28, 6pm (Europe/Paris)", error="Error: something else."), 1, ""),
    ("Worker term_1\nError: Claude hit its usage limit.\nDetails from the agent: Worker t hit an error while running task y resets 6pm (Europe/Paris)", 1, ""),   # the worker line is the first line: it cannot sit in the agent's text further down
    ('Worker term_1 hit an error while running task "resets 5am (UTC)" (task_1).\nError: Claude hit its usage limit.\nDetails from the agent: resets Dec 7 at 6pm (Europe/Paris)', 0, "Dec 7, 6pm (Europe/Paris)"),   # the reset is read from the agent's details, not from Orca's own line
], ids=["dated", "dated-minutes", "time-of-day", "at", "no-reset", "not-orcas-text", "details-quote", "worker-line-not-first", "reset-in-the-task-title"])   # #565: a weekly limit's reset starts with a date; #589: Orca's worker line comes first, the agent's text never counts
def test_usage_limit_reset_prints_the_reset_text_with_its_date_when_it_has_one(run, body, rc, want):
    r = lib(run, 'rc=0; usage_limit_reset "$B" || rc=$?; echo "|$rc"', B=body)
    assert r.stdout == f"{want}|{rc}\n", r.stderr


NOW = int(time.time())


@pytest.mark.parametrize("record, kept", [(NOW + 3 * 86400, True), (NOW + 7 * 86400, True), (NOW + 30 * 86400, False), (1, False), ("garbage", False)],
                         ids=["3-days", "7-days", "30-days", "passed", "not-an-epoch"])   # a weekly reset is kept; one far beyond the cap (forged), one passed or one unreadable is dropped
def test_free_account_keeps_a_record_up_to_a_week_ahead_and_drops_one_beyond(run, tmp_path, record, kept):
    (tmp_path / "state/run_t/exhausted").mkdir(parents=True)
    f = tmp_path / "state/run_t/exhausted/max"
    f.write_text(f"{record}\n")
    r = lib(run, "free_account run_t || true", CLAUDE_ACCOUNTS="max client", AITK_STATE_DIR=tmp_path / "state")
    assert (r.stdout, f.exists()) == (("client", True) if kept else ("max", False)) and "integer" not in r.stderr, r.stderr


LIMIT = "You've hit your limit · resets 6pm (Europe/Paris)"   # what claude -p prints at a usage limit: the whole output, one line


def on_free(run, tmp_path, calls, accounts="max client", exhausted=(), run_id="run_t", warn=False, login=True):
    """Run on_free_account on a command that answers its nth run with calls[n] = (rc, stdout, stderr) and logs the config directory and stdin it ran with; returns (result, runs, accounts marked exhausted)."""
    home, plan, state = tmp_path / "home", tmp_path / "plan", tmp_path / "state/run_t/exhausted"
    for d in (home / ".claude", home / ".claude-client", plan, state):
        d.mkdir(parents=True, exist_ok=True)
    if login:
        (home / ".claude-client/.claude.json").write_text('{"oauthAccount": {"emailAddress": "x"}}')
    if warn:   # a real file where the shared account's link goes: use_account says so on stderr, whatever it runs
        (home / ".claude/settings.json").write_text("{}\n")
        (home / ".claude-client/settings.json").write_text("{}\n")
    for i, (rc, out, err) in enumerate(calls, 1):
        (plan / f"{i}.rc").write_text(str(rc))
        (plan / f"{i}.out").write_text(out)
        (plan / f"{i}.err").write_text(err)
    cmd = tmp_path / "cmd.sh"
    cmd.write_text(f"""#!/bin/bash
d={plan}; n=$(($(cat "$d/n" 2>/dev/null || echo 0) + 1)); echo $n > "$d/n"
printf '%s|%s\\n' "${{CLAUDE_CONFIG_DIR:-stored}}" "$(cat)" >> "$d/log"
[ -f "$d/$n.rc" ] || exit 99
cat "$d/$n.out"; cat "$d/$n.err" >&2; exit "$(cat "$d/$n.rc")"
""")
    cmd.chmod(0o755)
    for a in exhausted:
        (state / a).write_text(f"{NOW + 3600}\n")
    before = {f.name: f.read_text() for f in state.iterdir()}
    r = lib(run, f'load_env; rc=0; printf %s "the plan" | on_free_account "{run_id}" {cmd} || rc=$?; echo "rc=$rc"',
            HOME=home, CLAUDE_ACCOUNTS=accounts, CLAUDE_CONFIG_DIR="", AITK_STATE_DIR=tmp_path / "state", AI_TOOLKIT_LOCAL_ENV=tmp_path / "none.env")
    runs = [ln.split("|") for ln in (plan / "log").read_text().splitlines()] if (plan / "log").exists() else []
    marks = {f.name: f.read_text() for f in state.iterdir() if before.get(f.name) != f.read_text()}
    return r, [(a.rsplit("/", 1)[-1], i) for a, i in runs], marks


@pytest.mark.parametrize("exhausted, ran", [((), "stored"), (("max",), ".claude-client")], ids=["first-free", "first-exhausted"])
def test_on_free_account_runs_the_command_on_the_first_account_not_exhausted(run, tmp_path, exhausted, ran):
    r, runs, marks = on_free(run, tmp_path, [(0, "ok", "")], exhausted=exhausted)
    assert (r.stdout, r.returncode, runs, marks) == ("ok" + "rc=0\n", 0, [(ran, "the plan")], {})   # the stdin reaches the command


@pytest.mark.parametrize("calls, kw, ran, rc, marked", [
    ([(1, LIMIT, ""), (0, "ok", "")], {}, ["stored", ".claude-client"], 0, {"max"}),   # usage limit: the account is exhausted until the reset, one retry on the next free one, with the same stdin
    ([(1, "", LIMIT + "\n"), (0, "ok", "")], {}, ["stored", ".claude-client"], 0, {"max"}),   # on either stream
    ([(1, LIMIT, "tracing off\n"), (0, "ok", "")], {}, ["stored", ".claude-client"], 0, {"max"}),   # a stray line on the other stream does not disable the failover
    ([(1, LIMIT, ""), (0, "ok", "")], {"warn": True, "accounts": "client max"}, [".claude-client", "stored"], 0, {"client"}),   # nor does use_account's own warning
    ([(1, LIMIT, ""), (1, LIMIT, "")], {}, ["stored", ".claude-client"], 1, {"max", "client"}),   # a second failure is the call's failure: no third run
    ([(1, LIMIT, "")], {"exhausted": ("client",)}, ["stored"], 1, {"max"}),   # no free account for the retry
    ([(1, "boom", "")], {}, ["stored"], 1, set()),   # any other failure
    ([(0, LIMIT, "")], {}, ["stored"], 0, set()),   # the text on a success is the answer's own, never a limit
    ([(1, "thinking\n" + LIMIT, "")], {}, ["stored"], 1, set()),   # one line is the whole output of a limit: a longer one is not
    ([(1, LIMIT, "")], {"accounts": "max", "exhausted": ()}, ["stored"], 1, set()),   # unchanged: one listed account
    ([(1, LIMIT, "")], {"accounts": ""}, ["stored"], 1, set()),   # zero
    ([(1, LIMIT, "")], {"run_id": ""}, ["stored"], 1, set()),   # no run id
    ([(1, LIMIT, "")], {"exhausted": ("max", "client")}, ["stored"], 1, set()),   # every account exhausted: as today, on the login it has, nothing picked so nothing marked
], ids=["limit-stdout", "limit-stderr", "other-stream-line", "use-account-warning", "second-limit", "no-free-account", "other-failure", "limit-on-success", "longer-output", "one-account", "no-account", "no-run", "all-exhausted"])
def test_on_free_account_marks_a_usage_limit_and_retries_once_else_fails_as_today(run, tmp_path, calls, kw, ran, rc, marked):
    r, runs, marks = on_free(run, tmp_path, calls, **kw)
    assert [a for a, _ in runs] == ran and {i for _, i in runs} == {"the plan"} and r.stdout.endswith(f"rc={rc}\n"), r.stderr
    assert set(marks) == marked and all(NOW < int(v) < NOW + 2 * 86400 for v in marks.values())   # until the reset
    assert ("tracing off" in r.stderr) == ("tracing off" in calls[len(runs) - 1][2]) and ("is not a link" in r.stderr) == bool(kw.get("warn"))   # each stream stays its own
    assert r.stdout == calls[len(runs) - 1][1] + f"rc={rc}\n"   # the last run's own stdout and the call's exit code come through


def test_on_free_account_never_marks_a_retry_account_whose_login_is_refused(run, tmp_path):
    r, runs, marks = on_free(run, tmp_path, [(1, LIMIT, "")], login=False)   # max hits its limit, use_account refuses client before the command opens its output: max's limit line must not be read again as client's
    assert [a for a, _ in runs] == ["stored"] and set(marks) == {"max"} and r.stdout.endswith("rc=1\n") and "no login in" in r.stderr, r.stderr


@pytest.mark.parametrize("name, listing, valid, listed", [
    ("max", "max client", True, True), ("a-1", "a-1", True, True),
    ("other", "max client", True, False), ("cli", "max client", True, False), ("client", "", True, False),   # a whole entry of the list, never a part of one
    ("a b", "max client", False, False), ("client;x", "max client", False, False), ("", "max client", False, False),
    ("Client", "max Client", False, True), ("a_b", "max a_b", False, True), ("-x", "max -x", False, True),   # one name, one directory: lower case, digits and - only, listed or not
])
def test_an_account_name_is_lower_case_digits_and_dash_and_listed_only_as_a_whole_entry(run, name, listing, valid, listed):
    r = lib(run, 'v=0; l=0; valid_account "$N" || v=$?; account_listed "$N" || l=$?; echo "$v $l"', N=name, CLAUDE_ACCOUNTS=listing)
    assert r.stdout.split() == [str(int(not valid)), str(int(not listed))], r.stderr


def test_scrub_identities_drops_every_providers_variables_and_only_the_other_providers_routes(run):
    code = 'scrub_identities a-b; echo "${AK-x} ${AR-x} ${CK-x} ${C_ONE-x} ${C_TWO-x} ${CR-x} ${KEEP-x}"'
    r = lib(run, code, PROVIDER_A_B_SCRUB="AK", PROVIDER_A_B_ROUTE="AR", PROVIDER_C_SCRUB="CK C_*", PROVIDER_C_ROUTE="CR", AK=1, AR=1, CK=1, C_ONE=1, C_TWO=1, CR=1, KEEP=1)
    assert r.stdout.split() == ["x", "1", "x", "x", "x", "x", "1"], r.stderr   # a-b's own route stays: its launcher decides about it


def test_the_account_helpers_read_the_list_they_are_given_instead_of_the_claude_one(run):
    code = 'first_account "x y"; echo; account_listed y "x y" && echo listed; account_listed max "" || echo none; multi_account "x" || echo one'
    r = lib(run, code, CLAUDE_ACCOUNTS="max client")
    assert r.stdout.split() == ["x", "listed", "none", "one"], r.stderr
