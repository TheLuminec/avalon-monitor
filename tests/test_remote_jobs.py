"""Remote jobs: a dashboard prompt can be started as a background session with Remote Control on (owner request,
2026-11-18: dashboard-started agents were headless `claude -p` runs, unreachable from `claude agents` and the Claude
app). The operator ticks it per prompt (off by default); the host decides whether it may (AVM_ALLOW_REMOTE_JOBS in its
own agent.conf, off by default); the agent then runs `claude --bg --remote-control` and reports the session's link.
Before this the hub accepted no `remote` field, the job row had no such column and the agent only ever ran `-p`."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import avalon_agent as a
from conftest import WRITE, report_policy
from avalon_monitor import core
from test_agent import _Runner, _finish

STATIC = Path(__file__).resolve().parents[1] / "server" / "avalon_monitor" / "static"
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
POLICY = {"max_mode": "auto", "actions": True, "jobs": True, "transcript": "full", "snippets": True}
REMOTE = ["agent_actions", "fork_session", "deliver_session", "respawn_deliver", "remote_session"]


def _queue(tunnel, host, **body):
    return tunnel.post("/api/v1/claude/jobs", headers=WRITE, json={"host": host[0].name, "prompt": "do the thing", "mode": "plan", **body})


# ------------------------------------------------------------------ hub
def test_remote_prompt_reaches_the_agent_marked_remote(tunnel, agent, host):
    """Remote jobs: on a host that allows it, a prompt ticked Remote Control is stored and handed to the agent with
    remote=1; an ordinary prompt carries no such key (it looks as it always did)."""
    report_policy(agent, policy={**POLICY, "remote": True}, features=REMOTE)
    r = _queue(tunnel, host, remote=True)
    assert r.status_code == 200, r.text
    assert r.json()["job"]["remote"] == 1
    plain = _queue(tunnel, host)
    assert plain.status_code == 200 and not plain.json()["job"]["remote"]
    queued, _ = core.db.jobs_pending_for(host[0].id, actions_ok=True)
    assert [q.get("remote") for q in queued] == [1, None] and "remote" not in queued[1]


def test_remote_is_off_unless_asked(tunnel, agent, host):
    """Remote jobs: the default is a headless run - a request that says nothing about remote is not remote."""
    report_policy(agent, policy={**POLICY, "remote": True}, features=REMOTE)
    assert not _queue(tunnel, host).json()["job"]["remote"]
    assert not _queue(tunnel, host, remote=False).json()["job"]["remote"]


def test_hub_refuses_remote_where_the_host_does_not_allow_it(tunnel, agent, host):
    """Remote jobs: the host's own agent.conf decides. Policy off (the default) or absent -> 409 naming the setting."""
    for pol in ({**POLICY, "remote": False}, POLICY):
        report_policy(agent, policy=pol, features=REMOTE)
        r = _queue(tunnel, host, remote=True)
        assert r.status_code == 409 and "AVM_ALLOW_REMOTE_JOBS" in r.json()["detail"], r.text
    assert core.db.jobs_pending_for(host[0].id, actions_ok=True)[0] == []


def test_hub_refuses_remote_for_agents_that_would_run_it_headless(tunnel, agent, host):
    """Remote jobs: an agent older than 1.12 ignores the key and would run the prompt headless without saying so; the
    hub refuses up front instead."""
    report_policy(agent, policy={**POLICY, "remote": True}, features=REMOTE[:-1])
    r = _queue(tunnel, host, remote=True)
    assert r.status_code == 409 and "1.12" in r.json()["detail"], r.text


def test_remote_cannot_resume_a_session(tunnel, agent, host):
    """Remote jobs: a remote prompt starts a new session (resuming one that may be live would write into it twice)."""
    report_policy(agent, policy={**POLICY, "remote": True}, features=REMOTE)
    r = _queue(tunnel, host, remote=True, resume_session="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert r.status_code == 422 and "new session" in r.json()["detail"]


# ------------------------------------------------------------------ agent
def test_agent_reports_remote_off_by_default_and_on_when_configured():
    """Remote jobs: the agent advertises that it understands the job, and reports its own setting (off by default)."""
    assert "remote_session" in a.ClaudeRunner.FEATURES
    assert _Runner().policy()["remote"] is False
    assert _Runner(AVM_ALLOW_REMOTE_JOBS="true").policy()["remote"] is (not a.IS_WINDOWS)


def test_agent_refuses_remote_when_its_own_config_says_no():
    """Remote jobs: the hub can't turn it on - a remote job on a host with the setting off is refused, by name."""
    why = _Runner(AVM_MAX_JOB_MODE="auto")._refusal({"id": 1, "prompt": "x", "mode": "plan", "remote": 1})
    assert why and "AVM_ALLOW_REMOTE_JOBS" in why
    ok = _Runner(AVM_MAX_JOB_MODE="auto", AVM_ALLOW_REMOTE_JOBS="true")
    assert ok._refusal({"id": 1, "prompt": "x", "mode": "plan", "remote": 1}) is None
    assert "new session" in ok._refusal({"id": 1, "prompt": "x", "mode": "plan", "remote": 1, "resume_session": "s"})
    # the mode cap still applies to a remote job
    assert "above this host's limit" in ok._refusal({"id": 1, "prompt": "x", "mode": "full", "remote": 1})


def _remote_run(monkeypatch, tmp_path, job, state=None, rc=0, out="backgrounded · 174a3199 · name\n", **cfg):
    """Run one remote job with a fake `claude --bg`; `state` is what Claude Code records for the new session."""
    seen = {}
    home = tmp_path / "home"
    (home / ".claude" / "jobs" / "174a3199").mkdir(parents=True, exist_ok=True)
    if state is not None:
        (home / ".claude" / "jobs" / "174a3199" / "state.json").write_text(json.dumps(state))

    def run(args, **kw):
        seen["args"], seen["kw"] = args, kw
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr="boom" if rc else "")

    def popen(*args, **kw):
        raise AssertionError("a remote job must not start a headless `claude -p`")

    monkeypatch.setattr(a.subprocess, "run", run)
    monkeypatch.setattr(a.subprocess, "Popen", popen)
    monkeypatch.setattr(a.time, "sleep", lambda s: None)
    r = _Runner(AVM_MAX_JOB_MODE="auto", AVM_ALLOW_REMOTE_JOBS="true", **cfg)
    r.home = str(home)
    r.REMOTE_LINK_SEC = 0
    r._run_job({"cwd": str(tmp_path), **job})
    return r, seen


@pytest.mark.skipif(a.IS_WINDOWS, reason="remote jobs are not offered on Windows")
def test_remote_job_starts_a_background_remote_control_session(monkeypatch, tmp_path):
    """Remote jobs: the agent runs `claude --bg --remote-control <name> --name <name>` in the job's cwd and mode (never
    `-p`), with the prompt last after `--`, and finishes the job at once with the session id and its claude.ai link."""
    state = {"sessionId": "11111111-2222-3333-4444-555555555555", "bridgeSessionId": "cse_01ABCxyz"}
    r, seen = _remote_run(monkeypatch, tmp_path, {"id": 7, "prompt": "--help me\nsecond line", "mode": "auto", "remote": 1,
                                                 "model": "haiku"}, state=state)
    args = seen["args"]
    assert args[1:3] == ["--bg", "--remote-control"] and "-p" not in args
    name = args[3]
    assert name.startswith("avm #7") and args[args.index("--name") + 1] == name and "\n" not in name
    assert args[args.index("--permission-mode") + 1] == "auto" and "--dangerously-skip-permissions" not in args
    assert args[args.index("--model") + 1] == "haiku"
    assert args[-2:] == ["--", "--help me\nsecond line"]          # a prompt starting with "-" is never an option
    assert seen["kw"]["cwd"] == str(tmp_path)
    fin = _finish(r)
    assert fin["status"] == "done" and fin["session_id"] == state["sessionId"]
    assert "https://claude.ai/code/session_01ABCxyz" in fin["result"] and "174a3199" in fin["result"]
    assert state["sessionId"] in r.job_sessions


@pytest.mark.skipif(a.IS_WINDOWS, reason="remote jobs are not offered on Windows")
def test_remote_job_without_a_link_says_how_to_turn_it_on(monkeypatch, tmp_path):
    """Remote jobs: the session started but its Remote Control link never appeared - the job still ends done (the
    session is running) and says so, with the way to switch it on by hand."""
    r, _ = _remote_run(monkeypatch, tmp_path, {"id": 8, "prompt": "x", "mode": "plan", "remote": 1},
                       state={"sessionId": "11111111-2222-3333-4444-555555555555"})
    fin = _finish(r)
    assert fin["status"] == "done" and "/remote-control" in fin["result"] and "claude.ai" not in fin["result"]


@pytest.mark.skipif(a.IS_WINDOWS, reason="remote jobs are not offered on Windows")
def test_remote_job_that_does_not_start_fails_with_the_reason(monkeypatch, tmp_path):
    """Remote jobs: `claude --bg` exiting non-zero, or printing no session id, fails the job with what it said."""
    r, _ = _remote_run(monkeypatch, tmp_path, {"id": 9, "prompt": "x", "mode": "plan", "remote": 1}, rc=1, out="")
    fin = _finish(r)
    assert fin["status"] == "failed" and "boom" in fin["error"]
    r2, _ = _remote_run(monkeypatch, tmp_path, {"id": 10, "prompt": "x", "mode": "plan", "remote": 1}, out="something else\n")
    assert _finish(r2)["status"] == "failed"


def test_ordinary_job_still_runs_headless(monkeypatch, tmp_path):
    """Remote jobs: a job without the flag is unchanged - `claude -p`, never `--bg`."""
    import io
    seen = {}

    class P:
        def __init__(self, args, **kw):
            seen["args"] = args
            self.stdout, self.stderr = io.StringIO(""), io.StringIO("")

        def wait(self):
            return 0

    monkeypatch.setattr(a.subprocess, "Popen", P)
    _Runner(AVM_MAX_JOB_MODE="auto", AVM_ALLOW_REMOTE_JOBS="true")._run_job({"id": 3, "prompt": "hi", "mode": "plan", "cwd": str(tmp_path)})
    assert "-p" in seen["args"] and "--bg" not in seen["args"] and "--remote-control" not in seen["args"]


# ------------------------------------------------------------------ dashboard
@needs_node
def test_form_offers_remote_only_where_the_host_allows_it():
    """Remote jobs: the prompt form's checkbox is enabled only for a host whose agent knows the job and allows it; else
    it is greyed out with the reason (remoteBlocked returns it)."""
    js = """
import { remoteBlocked } from %s;
const F = %s;
console.log(JSON.stringify([
  remoteBlocked({features: F, policy: {remote: true}}),
  remoteBlocked({features: F, policy: {remote: false}}),
  remoteBlocked({features: F, policy: {}}),
  remoteBlocked({features: F.slice(0, -1), policy: {remote: true}}),
  remoteBlocked(null),
]));
""" % (json.dumps((STATIC / "core.js").as_uri()), json.dumps(REMOTE))
    out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30, check=True).stdout)
    assert out[0] == ""
    assert "AVM_ALLOW_REMOTE_JOBS" in out[1] and "AVM_ALLOW_REMOTE_JOBS" in out[2]
    assert "1.12" in out[3] and out[4]


def test_form_has_the_toggle_unchecked_and_sends_it_only_when_ticked():
    """Remote jobs: the form builds an unchecked checkbox, sends remote only when it is ticked and enabled, unticks it
    after sending, and clears it when an existing session is picked to continue."""
    src = (STATIC / "views.js").read_text()
    assert 'const remote = h("input", { type: "checkbox", disabled: remoteWhy ? "" : null });' in src   # no `checked`
    assert "if (remote.checked && !remote.disabled) body.remote = true;" in src
    assert "remote.checked = false;   // off again for the next prompt" in src
    assert "if (resume.value) remote.checked = false;" in src
    assert "mode, resume, cwd, model, remoteLabel, sendBtn" in src
