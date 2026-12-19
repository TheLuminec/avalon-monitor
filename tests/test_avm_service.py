"""`avm service` and `avm check --service` (1.20) against the real hub, in-process (the Env of test_avm.py: avm pinned
to a temp config, Hub.call spied on)."""
import json
import sys

import pytest

from avalon_monitor import core
from test_avm import Env, FakeOut, live_hub  # noqa: F401  (live_hub: the module's uvicorn fixture)

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="shares test_avm's POSIX fixtures")


@pytest.fixture
def env(tmp_path, monkeypatch, host, live_hub):  # noqa: F811
    return Env(tmp_path, monkeypatch, host, live_hub)


def _out(env, *argv):
    out = FakeOut()
    rc = env.run(*argv, stdout=out)
    return rc, out.data.decode()


def test_service_lifecycle_from_the_command_line(env, capsys):
    hid = env.row.id
    assert env.run("check", "add", "tcp", "127.0.0.1:8095", "--label", "nginx listener") == 0
    lone = core.db.checks_list(hid)[0]["id"]
    rc, out = _out(env, "service", "add", "qslicer", "--title", "Quantum slicer", "--desc", "public demo", "--url", "https://q.example.test",
                   "--link", "repo=https://git.example.test/q", "--link", "https://docs.example.test", "--category", "public",
                   "--unit", "system:qslicer.service", "--http", "http://127.0.0.1:8000/::200", "--optional", "http", "https://q.example.test/",
                   "--probe", "file", "~/beat:600", "--adopt", str(lone), "--grace", "30s", "--cooldown", "1h", "--notify", "new", "--cwd", "/tmp")
    assert rc == 0 and "service qslicer: 5 probes -> notifies new" in out
    s = core.db.service_by_name(hid, "qslicer")
    assert (s["title"], s["url"], s["category"], s["grace_sec"], s["cooldown_min"], s["notify"], s["notify_cwd"]) == \
           ("Quantum slicer", "https://q.example.test", "public", 30, 60, "new", "/tmp")
    assert json.loads(s["links"]) == [{"label": "repo", "url": "https://git.example.test/q"}, {"label": "", "url": "https://docs.example.test"}]
    probes = {(r["key"], r["target"]): r for r in core.db.checks_list(hid)}
    assert all(r["service_id"] == s["id"] for r in probes.values()) and len(probes) == 5
    assert probes[("AVM_WATCH_HTTP", "https://q.example.test/")]["optional"] == 1
    assert probes[("AVM_WATCH_HTTP", "http://127.0.0.1:8000/::200")]["optional"] == 0
    assert any(t.endswith("/beat:600") and not t.startswith("~") for _, t in probes)       # paths are expanded on the host
    cfg = core.db.host_by_id(hid).check_config
    assert cfg["AVM_WATCH_UNITS"] == "system:qslicer.service" and "https://q.example.test/" in cfg["AVM_WATCH_HTTP"]

    rc, out = _out(env, "service", "list")
    assert rc == 0 and "qslicer" in out and "0/5 ok" in out
    rc, out = _out(env, "service", "list", "--json")
    assert json.loads(out)["services"][0]["name"] == "qslicer"
    rc, out = _out(env, "service", "show", "qslicer")
    assert "Quantum slicer" in out and "repo: https://git.example.test/q" in out and "(optional)" in out and "grace 30s" in out
    rc, out = _out(env, "check", "list")
    assert out.count("via its service") == 5

    # a check added straight into the service, moved out, back in as optional
    assert env.run("check", "add", "tcp", "127.0.0.1:1", "--service", "qslicer", "--optional") == 0
    cid = next(r["id"] for r in core.db.checks_list(hid) if r["target"] == "127.0.0.1:1")
    assert core.db.check_get(cid)["optional"] == 1
    assert env.run("check", "set", str(cid), "--service", "none") == 0 and core.db.check_get(cid)["service_id"] is None
    assert env.run("service", "set", "qslicer", "--adopt-optional", str(cid), "--drop", str(lone), "--title", "Slicer", "--name", "slicer") == 0
    assert core.db.check_get(cid)["service_id"] == s["id"] and core.db.check_get(lone)["service_id"] is None
    assert core.db.service_get(s["id"])["name"] == "slicer" and core.db.service_get(s["id"])["title"] == "Slicer"
    assert env.run("check", "set", str(cid), "--required") == 0 and core.db.check_get(cid)["optional"] == 0

    rc, out = _out(env, "service", "mute", "slicer", "30m", "deploying v2")
    assert rc == 0 and "muted until" in out and core.db.service_get(s["id"])["muted_until"]
    assert "deploying v2" in core.db.service_events(s["id"])[0]["detail"]
    rc, out = _out(env, "service", "unmute", "slicer")
    assert "not muted" in out and core.db.service_get(s["id"])["muted_until"] is None

    assert env.run("service", "rm", "slicer") == 0
    assert core.db.services_list(hid) == [] and len(core.db.checks_list(hid)) == 6        # probes kept
    assert env.run("service", "add", "tmp", "--adopt", f"{cid},{lone}") == 0
    assert env.run("service", "rm", "tmp", "--delete-probes") == 0
    assert core.db.check_get(cid) is None and core.db.check_get(lone) is None


def test_service_command_errors_are_plain(env, capsys):
    assert env.run("service", "add", "x", "--link", "not-a-url") == 2
    assert "LABEL=URL" in capsys.readouterr().err
    assert env.run("service", "add", "x", "--probe", "dns", "example.org") == 2
    assert "unknown probe kind" in capsys.readouterr().err
    assert env.run("service", "add", "x", "--adopt", "abc") == 2
    assert env.run("service", "mute", "x", "0") == 2
    assert env.run("service", "set", "x") == 2
    assert env.run("service", "show", "missing") == 1                                      # the hub's 404
    assert "no service missing" in capsys.readouterr().err
    assert env.run("service", "add", "has space") == 1 and env.run("service", "add", "ok-name") == 0
    assert env.run("service", "add", "ok-name") == 1                                       # 409: already there
    assert env.run("service", "mute", "ok-name", "5h") == 1                                # avm: 4 h at most
    assert env.run("check", "add", "http", "http://127.0.0.1:1/", "--service", "nope") == 1
    assert core.db.service_by_name(env.row.id, "x") is None
