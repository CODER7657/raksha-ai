"""Pins the deploy-config fixes in .github/workflows, which nothing else runs.

A workflow is only exercised on GitHub, after merge, on its own schedule. The
feed refresh failed 35 nights running (GH006: it pushed to protected master)
before anyone read a log, so the properties that fix it are asserted here,
where a PR that undoes one goes red the same day.
"""

import http.server
import os
import pathlib
import re
import shutil
import subprocess
import threading
from typing import ClassVar

import pytest
import yaml

WORKFLOWS = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as the boolean True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def _steps(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def _step(workflow: dict, job: str, name: str) -> dict:
    matches = [s for s in _steps(workflow, job) if s.get("name") == name]
    assert matches, f"no step named {name!r} in {job}"
    return matches[0]


# --- refresh-threat-feeds.yml ------------------------------------------------


@pytest.fixture(scope="module")
def feeds():
    return _load("refresh-threat-feeds.yml")


def _all_run_text(workflow: dict) -> str:
    return "\n".join(s.get("run", "") for job in workflow["jobs"] for s in _steps(workflow, job))


def test_feeds_never_push_to_master(feeds):
    """Master requires a reviewed PR. A push to it can only fail."""
    run = _all_run_text(feeds)
    for line in run.splitlines():
        if "git push" in line:
            assert "BOT_BRANCH" in line, f"push without the bot branch: {line.strip()}"
            assert "master" not in line
    assert not re.search(r"^\s*git push\s*$", run, re.MULTILINE), "a bare push targets the checked-out master"


def test_feeds_use_a_dedicated_bot_branch(feeds):
    branch = feeds["env"]["BOT_BRANCH"]
    assert branch.startswith("bot/")
    assert branch not in {"master", "main"}


def test_feeds_open_or_reuse_a_pr_against_master(feeds):
    run = _step(feeds, "refresh", "Open or update the feed refresh PR")["run"]
    assert "gh pr list --head \"$BOT_BRANCH\" --base master --state open" in run
    assert "gh pr create --base master --head \"$BOT_BRANCH\"" in run
    # A refused PR must be loud, and say which setting fixes it.
    assert "Allow GitHub Actions to create and approve pull requests" in run
    assert "exit 1" in run


def test_feeds_skip_the_pr_when_nothing_changed(feeds):
    run = _step(feeds, "refresh", "Open or update the feed refresh PR")["run"]
    assert run.index("git diff --quiet -- data/feeds/") < run.index("git commit")


def test_feeds_have_exactly_the_permissions_they_need(feeds):
    assert feeds["permissions"] == {"actions": "write", "contents": "write", "pull-requests": "write"}


def test_feeds_run_backend_ci_on_the_bot_branch(feeds):
    """A PR opened with github.token gets its pull_request runs held as
    "action_required", so CI never ran on the feed PR. A dispatch does run."""
    run = _step(feeds, "refresh", "Open or update the feed refresh PR")["run"]
    assert 'gh workflow run backend-ci.yml --ref "$BOT_BRANCH"' in run
    # Both an updated PR and a new one must reach the dispatch.
    before_dispatch = run[: run.index("gh workflow run")]
    assert "exit 0" not in before_dispatch.split('git diff --quiet -- data/feeds/', 1)[1].split("fi", 1)[1]
    assert "workflow_dispatch" in _load("backend-ci.yml")["on"]


def test_feeds_read_the_urlhaus_key_from_secrets_only(feeds):
    step = _step(feeds, "refresh", "Rebuild the hash lists")
    assert step["env"]["URLHAUS_AUTH_KEY"] == "${{ secrets.URLHAUS_AUTH_KEY }}"


def test_no_script_uses_the_retired_keyless_urlhaus_downloads():
    """Every urlhaus.abuse.ch/downloads/ URL has answered 410 since 2026-10-21."""
    backend = pathlib.Path(__file__).resolve().parents[1]
    for path in [*backend.glob("scripts/*.py"), *backend.glob("app/**/*.py")]:
        text = path.read_text(encoding="utf-8")
        assert "urlhaus.abuse.ch/downloads" not in text, path


# --- frontend-ci.yml ---------------------------------------------------------


@pytest.fixture(scope="module")
def frontend_ci():
    return _load("frontend-ci.yml")


def test_frontend_ci_builds_with_well_formed_env(frontend_ci):
    env = _step(frontend_ci, "build", "Build")["env"]
    assert env["VITE_API_BASE_URL"].startswith("https://")
    assert not env["VITE_API_BASE_URL"].endswith("/")
    assert env["VITE_SUPABASE_URL"].startswith("https://")
    assert env["VITE_SUPABASE_ANON_KEY"]


def test_frontend_ci_proves_the_guard_rejects_the_live_placeholder(frontend_ci):
    step = _step(frontend_ci, "build", "Build refuses a placeholder API URL")
    assert step["env"]["VITE_API_BASE_URL"] == "[SENSITIVE]"
    assert "VITE_API_BASE_URL is not an absolute URL" in step["run"]


def test_frontend_ci_runs_the_unit_tests(frontend_ci):
    assert _step(frontend_ci, "build", "Unit tests")["run"] == "npm test"


# --- keep-alive.yml ----------------------------------------------------------


def test_keep_alive_stays_off_the_actions_quota():
    """The backend is a serverless function and does not sleep, so the health
    check is manual; a schedule would add runs that prove nothing (and bill
    minutes if the repository goes private again)."""
    workflow = _load("keep-alive.yml")
    assert "schedule" not in (workflow["on"] or {})


# --- backend-ci.yml ----------------------------------------------------------


def test_backend_ci_lints_with_the_pinned_ruff():
    """An unpinned `pip install ruff` pulled 0.17.4, whose new rules failed lint
    on code nobody had touched. The version lives in requirements-dev.txt only."""
    workflow = _load("backend-ci.yml")
    install = _step(workflow, "build", "Install dependencies")["run"]
    assert "pip install -r requirements-dev.txt" in install
    for line in install.splitlines():
        if "pip install" in line:
            assert "ruff" not in line, f"ruff installed outside requirements-dev.txt: {line.strip()}"

    dev = (pathlib.Path(__file__).resolve().parents[1] / "requirements-dev.txt").read_text(encoding="utf-8")
    assert re.search(r"^ruff==\d+\.\d+\.\d+$", dev, re.MULTILINE), "ruff must be pinned exactly"


# --- supabase-keep-alive.yml -------------------------------------------------
#
# Supabase pauses a free project after 7 days idle. The schedule and the query
# are pinned below, and the step's own shell script is run against a local
# fake so its pass, warn and fail paths are exercised rather than read.


@pytest.fixture(scope="module")
def supabase_keep_alive():
    return _load("supabase-keep-alive.yml")


def _cron_day_step(cron: str) -> int:
    _minute, _hour, day, month, weekday = cron.split()
    assert (month, weekday) == ("*", "*"), "only a day-of-month step is reasoned about here"
    return 1 if day == "*" else int(day.removeprefix("*/"))


def test_supabase_ping_runs_daily(supabase_keep_alive):
    """Every 3 days passed each run and the project was paused anyway
    (2026-11-16), for not seeing "sufficient activity". Daily is the floor."""
    (entry,) = supabase_keep_alive["on"]["schedule"]
    assert _cron_day_step(entry["cron"]) == 1, "the 3-day schedule is the one that let the project pause"
    assert "workflow_dispatch" in supabase_keep_alive["on"]


def test_supabase_ping_needs_no_token_permissions(supabase_keep_alive):
    assert supabase_keep_alive["permissions"] == {}
    assert "permissions" not in supabase_keep_alive["jobs"]["ping"]


def test_supabase_report_may_only_touch_issues(supabase_keep_alive):
    assert supabase_keep_alive["jobs"]["report"]["permissions"] == {"issues": "write"}


def test_supabase_report_runs_after_every_scheduled_ping(supabase_keep_alive):
    report = supabase_keep_alive["jobs"]["report"]
    assert report["needs"] == "ping"
    # always(): a plain `if` is skipped when ping fails, which is the one case
    # that matters. Scheduled only: a manual run has someone watching it.
    assert report["if"] == "always() && github.event_name == 'schedule'"


def test_supabase_report_matches_the_issue_title_exactly(supabase_keep_alive):
    """gh's --search is fuzzy; an unrelated open issue must not get the comment."""
    run = _step(supabase_keep_alive, "report", "Open, update or close the outage issue")["run"]
    assert 'select(.title == \\"$title\\")' in run


def test_supabase_ping_reads_credentials_from_secrets(supabase_keep_alive):
    env = _step(supabase_keep_alive, "ping", "Query the database")["env"]
    assert env == {
        "SUPABASE_URL": "${{ secrets.SUPABASE_URL }}",
        "SUPABASE_ANON_KEY": "${{ secrets.SUPABASE_ANON_KEY }}",
    }


def test_supabase_ping_sends_the_key_in_headers_only(supabase_keep_alive):
    run = _step(supabase_keep_alive, "ping", "Query the database")["run"]
    url_lines = [line for line in run.splitlines() if "/rest/v1/" in line]
    assert url_lines and all("SUPABASE_ANON_KEY" not in line for line in url_lines)
    assert not re.search(r"echo[^\n]*SUPABASE_ANON_KEY", run), "the key must never be echoed"


def _find_bash() -> str | None:
    """bash as on the runner. On Windows, `bash` on PATH is often WSL's
    launcher, which cannot see this checkout, so Git's own bash is preferred."""
    if os.name == "nt" and (git := shutil.which("git")):
        candidate = pathlib.Path(git).resolve().parents[1] / "bin" / "bash.exe"
        if candidate.exists():
            return str(candidate)
    return shutil.which("bash")


BASH = _find_bash()
SHELL = BASH and shutil.which("curl")


class _FakeSupabase(http.server.BaseHTTPRequestHandler):
    status = 200
    body = b'[{"id":1}]'
    # Per-table status overrides, keyed by table name.
    statuses: ClassVar[dict] = {}
    seen: ClassVar[list] = []

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("apikey"), self.headers.get("Authorization")))
        table = self.path.removeprefix("/rest/v1/").split("?")[0]
        self.send_response(type(self).statuses.get(table, self.status))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def fake_supabase():
    _FakeSupabase.seen = []
    _FakeSupabase.statuses = {}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeSupabase)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _run_ping(workflow: dict, env: dict, tmp_path) -> subprocess.CompletedProcess:
    script = _step(workflow, "ping", "Query the database")["run"]
    # Drop retries so the failure cases finish in seconds, not 30.
    script = script.replace("--retry 3 --retry-delay 10 --retry-all-errors", "")
    path = tmp_path / "ping.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    full_env = {**os.environ, "RUNNER_TEMP": tmp_path.as_posix(), **env}
    return subprocess.run(
        [BASH, "-e", path.as_posix()], env=full_env, capture_output=True, text=True, timeout=60, check=False
    )


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
def test_supabase_ping_passes_against_a_live_project(supabase_keep_alive, fake_supabase, tmp_path):
    _FakeSupabase.status, _FakeSupabase.body = 200, b'[{"id":1}]'
    url = f"http://127.0.0.1:{fake_supabase.server_port}/"
    result = _run_ping(supabase_keep_alive, {"SUPABASE_URL": url, "SUPABASE_ANON_KEY": "anon-test"}, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "scam_patterns -> HTTP 200" in result.stdout
    assert "community_reports -> HTTP 200" in result.stdout
    assert "::warning::" not in result.stdout
    # Both anon-readable tables, so each run is more than one tiny read.
    assert [path for path, _, _ in _FakeSupabase.seen] == [
        "/rest/v1/scam_patterns?select=id&limit=1",
        "/rest/v1/community_reports?select=id&limit=1",
    ], "trailing slash on the URL must not double up"
    for _path, apikey, auth in _FakeSupabase.seen:
        assert apikey == "anon-test"
        assert auth is None, "publishable keys are not JWTs and break as a Bearer token"
    assert "anon-test" not in result.stdout + result.stderr


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
def test_supabase_ping_fails_when_any_table_fails(supabase_keep_alive, fake_supabase, tmp_path):
    _FakeSupabase.status, _FakeSupabase.body = 200, b'[{"id":1}]'
    _FakeSupabase.statuses = {"community_reports": 500}
    url = f"http://127.0.0.1:{fake_supabase.server_port}"
    result = _run_ping(supabase_keep_alive, {"SUPABASE_URL": url, "SUPABASE_ANON_KEY": "k"}, tmp_path)

    assert result.returncode == 1
    assert "scam_patterns -> HTTP 200" in result.stdout
    assert "community_reports -> HTTP 500" in result.stdout
    assert "Supabase answered 500" in result.stdout


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
def test_supabase_ping_warns_on_an_unseeded_project(supabase_keep_alive, fake_supabase, tmp_path):
    _FakeSupabase.status, _FakeSupabase.body = 200, b"[]\n"
    url = f"http://127.0.0.1:{fake_supabase.server_port}"
    result = _run_ping(supabase_keep_alive, {"SUPABASE_URL": url, "SUPABASE_ANON_KEY": "k"}, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::scam_patterns is empty" in result.stdout


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
@pytest.mark.parametrize("status", [401, 503])
def test_supabase_ping_fails_on_an_error_status(supabase_keep_alive, fake_supabase, tmp_path, status):
    _FakeSupabase.status, _FakeSupabase.body = status, b"{}"
    url = f"http://127.0.0.1:{fake_supabase.server_port}"
    result = _run_ping(supabase_keep_alive, {"SUPABASE_URL": url, "SUPABASE_ANON_KEY": "k"}, tmp_path)

    assert result.returncode == 1
    assert f"Supabase answered {status}" in result.stdout


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
def test_supabase_ping_fails_when_the_host_is_gone(supabase_keep_alive, tmp_path):
    """The shape of the original outage: the project's host stopped resolving."""
    env = {"SUPABASE_URL": "http://does-not-exist.invalid", "SUPABASE_ANON_KEY": "k"}
    result = _run_ping(supabase_keep_alive, env, tmp_path)

    assert result.returncode == 1
    assert "scam_patterns -> HTTP 000" in result.stdout, "curl's own 000 must not be doubled to 000000"
    assert "Supabase answered 000" in result.stdout


@pytest.mark.skipif(not SHELL, reason="needs bash and curl, as on the Actions runner")
@pytest.mark.parametrize("missing", ["SUPABASE_URL", "SUPABASE_ANON_KEY"])
def test_supabase_ping_names_a_missing_secret(supabase_keep_alive, tmp_path, missing):
    env = {"SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_ANON_KEY": "k", missing: ""}
    result = _run_ping(supabase_keep_alive, env, tmp_path)

    assert result.returncode == 1
    assert f"Missing repository secrets: {missing}" in result.stdout


# The report step runs against a fake `gh` on PATH that records its arguments
# and answers `issue list` with whatever issue number the test sets, so the
# step's branching is exercised without touching GitHub.

_FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GH_LOG"
if [ "$1 $2" = "issue list" ]; then
  [ -n "$FAKE_LIST_FAILS" ] && { echo "HTTP 502" >&2; exit 1; }
  printf '%s' "$FAKE_OPEN_ISSUE"
fi
"""


def _run_report(
    workflow: dict, ping_result: str, open_issue: str, tmp_path, *, list_fails: bool = False
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8", newline="\n")
    gh.chmod(0o755)
    log = tmp_path / "gh.log"
    log.touch()

    script = _step(workflow, "report", "Open, update or close the outage issue")["run"]
    path = tmp_path / "report.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    # Git's bash on Windows wants a POSIX PATH entry; bin_dir goes first so
    # the fake shadows any real gh.
    bash_bin = subprocess.run(
        [BASH, "-c", f"cygpath -u '{bin_dir}' 2>/dev/null || echo '{bin_dir.as_posix()}'"],
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout.strip()
    env = {
        **os.environ,
        "GH_LOG": log.as_posix(),
        "FAKE_OPEN_ISSUE": open_issue,
        "FAKE_LIST_FAILS": "1" if list_fails else "",
        "PING_RESULT": ping_result,
        "RUN_URL": "https://github.example/run/1",
        "GH_TOKEN": "test-token",
    }
    result = subprocess.run(
        [BASH, "-e", "-c", f'export PATH="{bash_bin}:$PATH"; . "{path.as_posix()}"'],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
def test_supabase_report_opens_an_issue_on_the_first_failure(supabase_keep_alive, tmp_path):
    result, calls = _run_report(supabase_keep_alive, "failure", "", tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls[0].startswith("issue list --state open")
    assert calls[1].startswith("issue create --title Supabase keep-alive is failing")
    # The body spans lines, so the rest of the log is that one call's body.
    body = "\n".join(calls[1:])
    assert "https://github.example/run/1" in body
    assert "Could not resolve host" in body, "the body must name the paused-project symptom"
    assert not any(c.startswith(("issue comment", "issue close")) for c in calls)
    assert "Opened an issue" in result.stdout


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
def test_supabase_report_comments_instead_of_opening_a_duplicate(supabase_keep_alive, tmp_path):
    result, calls = _run_report(supabase_keep_alive, "failure", "42", tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls[1:] == ["issue comment 42 --body Still failing: https://github.example/run/1"]


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
def test_supabase_report_closes_the_issue_when_the_ping_recovers(supabase_keep_alive, tmp_path):
    result, calls = _run_report(supabase_keep_alive, "success", "42", tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls[1:] == ["issue close 42 --comment Supabase answered again: https://github.example/run/1"]


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
@pytest.mark.parametrize(("ping_result", "open_issue"), [("success", ""), ("cancelled", ""), ("cancelled", "42")])
def test_supabase_report_stays_quiet_otherwise(supabase_keep_alive, tmp_path, ping_result, open_issue):
    """A healthy day writes nothing; a cancelled run says nothing about health."""
    result, calls = _run_report(supabase_keep_alive, ping_result, open_issue, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [c for c in calls if not c.startswith("issue list")] == []


# ---------- backend deploy (Vercel) ----------

@pytest.fixture
def backend_deploy() -> dict:
    return _load("backend-deploy.yml")


def _deploy_steps(workflow: dict) -> list[dict]:
    return workflow["jobs"]["deploy"]["steps"]


def test_backend_deploy_never_runs_on_pull_requests(backend_deploy):
    """A pull_request run of a same-repo branch can read VERCEL_TOKEN and runs
    the workflow as the branch wrote it; see the note in frontend-deploy.yml."""
    assert "pull_request" not in backend_deploy["on"]
    assert "pull_request_target" not in backend_deploy["on"]


def test_backend_deploy_redeploys_when_testdata_changes(backend_deploy):
    paths = backend_deploy["on"]["push"]["paths"]
    assert "backend/**" in paths and "testdata/**" in paths
    assert backend_deploy["on"]["push"]["branches"] == ["master"]


def test_backend_deploy_ships_the_bundle_not_the_checkout(backend_deploy):
    steps = _deploy_steps(backend_deploy)
    build = next(s for s in steps if "build_vercel_bundle.py" in s.get("run", ""))
    deploy = next(s for s in steps if "vercel deploy" in s.get("run", ""))
    assert steps.index(build) < steps.index(deploy)
    assert deploy["working-directory"] == "${{ runner.temp }}/bundle"
    assert "$RUNNER_TEMP/bundle" in build["run"]


def test_backend_deploy_is_health_checked_after_deploying(backend_deploy):
    steps = _deploy_steps(backend_deploy)
    deploy = next(i for i, s in enumerate(steps) if "vercel deploy" in s.get("run", ""))
    health = next(i for i, s in enumerate(steps) if "HEALTH_URL" in s.get("run", ""))
    assert health > deploy
    assert backend_deploy["jobs"]["deploy"]["env"]["HEALTH_URL"].endswith("/health")


def test_backend_deploy_has_read_only_token_permissions(backend_deploy):
    assert backend_deploy["permissions"] == {"contents": "read"}


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
def test_supabase_report_tolerates_an_api_error_on_a_healthy_day(supabase_keep_alive, tmp_path):
    """A GitHub API blip must not turn a green database check red."""
    result, calls = _run_report(supabase_keep_alive, "success", "", tmp_path, list_fails=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::Could not list issues" in result.stdout
    assert [c for c in calls if not c.startswith("issue list")] == []


@pytest.mark.skipif(not BASH, reason="needs bash, as on the Actions runner")
def test_supabase_report_fails_loudly_when_it_cannot_record_an_outage(supabase_keep_alive, tmp_path):
    """Never open a duplicate on a blind lookup, and never go quiet about an outage."""
    result, calls = _run_report(supabase_keep_alive, "failure", "", tmp_path, list_fails=True)

    assert result.returncode == 1
    assert "::error::Could not list issues" in result.stdout
    assert not any(c.startswith("issue create") for c in calls)


# ---------- leak-guard ----------
# The term list is a secret. These pin what keeps it unreadable from a teammate's
# branch or PR: which triggers can see it, the environment, and never running PR code.


@pytest.fixture(scope="module")
def leak_guard():
    return _load("leak-guard.yml")


@pytest.fixture(scope="module")
def leak_guard_terms():
    return _load("leak-guard-terms.yml")


def test_no_workflow_uses_pull_request_target():
    """Blocked by default on public repos since Dec 2026: the run never starts."""
    for path in WORKFLOWS.glob("*.yml"):
        assert "pull_request_target" not in _load(path.name)["on"], path.name


def test_leak_guard_pr_job_has_no_secrets(leak_guard):
    """A `pull_request` run uses the PR's own copy of this file, so it gets no secrets."""
    assert set(leak_guard["on"]) == {"pull_request", "push"}
    assert leak_guard["on"]["pull_request"]["branches"] == ["master"]
    assert leak_guard["on"]["push"]["branches"] == ["master"]
    job = leak_guard["jobs"]["leak-guard"]
    assert job["if"] == "github.event_name == 'pull_request'"
    assert "environment" not in job
    assert "secrets." not in str(job)


def test_leak_guard_main_push_reads_the_secret_through_the_environment(leak_guard):
    job = leak_guard["jobs"]["leak-guard-main"]
    assert job["if"] == "github.event_name == 'push'"
    assert job["environment"] == "leak-guard"
    assert leak_guard["permissions"] == {"contents": "read"}


def test_leak_guard_never_cancels_a_master_push_check(leak_guard):
    """Each push checks only its own range; a cancelled one leaves commits unchecked."""
    assert leak_guard["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_leak_guard_terms_runs_default_branch_code_only(leak_guard_terms):
    """workflow_run always runs master's copy; the PR is fetched as data, never checked out."""
    assert leak_guard_terms["on"] == {"workflow_run": {"workflows": ["leak-guard"], "types": ["completed"]}}
    job = leak_guard_terms["jobs"]["terms"]
    assert job["if"] == "github.event.workflow_run.event == 'pull_request'"
    assert job["environment"] == "leak-guard"
    checkout = [s for s in job["steps"] if "uses" in s]
    assert len(checkout) == 1 and checkout[0]["uses"].startswith("actions/checkout@")
    assert "ref" not in checkout[0]["with"], "checking out the PR would run its script"
    assert checkout[0]["with"]["persist-credentials"] is False
    run = _step(leak_guard_terms, "terms", "check the pull request")["run"]
    assert 'git fetch --no-tags --quiet origin "$HEAD_SHA"' in run
    assert "python3 .github/scripts/leak_guard.py" in run
    assert "${{" not in run, "event data reaches the shell only through env"


def test_leak_guard_terms_has_exactly_the_permissions_it_needs(leak_guard_terms):
    assert leak_guard_terms["permissions"] == {
        "contents": "read", "statuses": "write", "pull-requests": "read"}
    users = [s.get("name") for s in leak_guard_terms["jobs"]["terms"]["steps"]
             if "LEAK_DENYLIST" in str(s.get("env", {}))]
    assert users == ["check the pull request"]


def test_leak_guard_terms_always_reports_a_final_status(leak_guard_terms):
    report = _step(leak_guard_terms, "terms", "report")
    assert report["if"] == "always()"
    assert "context=leak-guard-terms" in report["run"]


def test_leak_guard_selftest_gets_no_secrets():
    selftest = _load("leak-guard-selftest.yml")
    assert "secrets." not in (WORKFLOWS / "leak-guard-selftest.yml").read_text(encoding="utf-8")
    assert set(selftest["on"]) == {"pull_request", "push"}
