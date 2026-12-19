"""Services (1.20): a named group of probes with one state, one alert that lists every failing probe (after a grace
period, never during a mute), a history that uptime is worked out from, and the API the dashboard and avm use."""
import time

import pytest

from avalon_monitor import checks as ck
from avalon_monitor import core
from avalon_monitor import services as sv
from avalon_monitor.db import Database
from conftest import WRITE

UNIT, TCP, HTTP, MOUNT, MEM = "AVM_WATCH_UNITS", "AVM_WATCH_TCP", "AVM_WATCH_HTTP", "AVM_WATCH_MOUNTS", "AVM_MEM_AVAILABLE_WARN_GB"
POLICY = {"max_mode": "plan", "actions": True, "jobs": True, "transcript": "full", "snippets": True}
CLAUDE = {"available": True, "features": ["agent_actions", "fork_session"], "agents": [], "policy": POLICY}
T0 = 1_800_000_000.0


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "x.db"))
    yield d
    d.close()


@pytest.fixture
def h(db):
    return db.create_host("h1")[0]


def _res(key, target, ok, **more):
    return {"name": target, "kind": ck.KIND_OF_KEY[key], "ok": ok, "key": key, "src": target, "detail": "fine" if ok else "broken", **more}


def _sample(*results, claude=CLAUDE):
    return {"host": {"hostname": "h1", "agent_version": "1.20.0"}, "checks": list(results), "claude": claude}


def _service(db, h, name="web", notify="new", **fields):
    s = db.service_add(h.id, name, {"notify": notify, **fields}, "test")
    unit = db.check_add(h.id, UNIT, "system:web.service", {"service_id": s["id"]}, "test")
    port = db.check_add(h.id, TCP, "127.0.0.1:8095", {"service_id": s["id"]}, "test")
    return s, unit, port


def _report(db, h, t, unit=True, port=True, extra=()):
    sample = _sample(_res(UNIT, "system:web.service", unit), _res(TCP, "127.0.0.1:8095", port), *extra)
    _, jobs = ck.evaluate(db, h, sample, t)
    changed, svc_jobs = sv.evaluate(db, h, sample, t)
    return jobs, changed, svc_jobs


def _alerts(db, h):
    return [j for j in db.job_list(h.id) if j["created_by"] == "check responder"]


# -------------------------------------------------------------------- state
def test_a_service_is_ok_down_or_degraded_from_its_probes(db, h):
    s, unit, port = _service(db, h)
    timer = db.check_add(h.id, UNIT, "user:bridge.timer", {"service_id": s["id"], "optional": 1}, "test")
    assert db.service_get(s["id"])["state"] is None
    _report(db, h, T0, extra=[_res(UNIT, "user:bridge.timer", True)])
    assert db.service_get(s["id"])["state"] == "ok"
    _report(db, h, T0 + 5, extra=[_res(UNIT, "user:bridge.timer", False)])
    row = db.service_get(s["id"])
    assert row["state"] == "degraded" and "1 of 3 probes failing" in row["detail"] and "bridge.timer" in row["detail"]
    _report(db, h, T0 + 10, port=False, extra=[_res(UNIT, "user:bridge.timer", False)])
    row = db.service_get(s["id"])
    assert row["state"] == "down" and row["since"] == T0 + 10 and row["bad_since"] == T0 + 5
    assert row["detail"].index("127.0.0.1:8095") < row["detail"].index("bridge.timer")   # required failures first
    _report(db, h, T0 + 15, extra=[_res(UNIT, "user:bridge.timer", True)])
    row = db.service_get(s["id"])
    assert row["state"] == "ok" and row["bad_since"] is None and row["detail"] is None
    assert [e["state"] for e in db.service_events(s["id"], kind="state")] == ["ok", "down", "degraded", "ok"]


def test_a_warning_level_probe_only_degrades(db, h):
    s = db.service_add(h.id, "system", {}, "test")
    db.check_add(h.id, MEM, "8", {"service_id": s["id"]}, "test")
    db.check_add(h.id, MOUNT, "/mnt/data", {"service_id": s["id"]}, "test")
    sample = _sample(_res(MEM, "8", False, level="warning"), _res(MOUNT, "/mnt/data", True))
    ck.evaluate(db, h, sample, T0)
    sv.evaluate(db, h, sample, T0)
    assert db.service_get(s["id"])["state"] == "degraded"


def test_no_probes_or_no_reports_is_unknown_and_never_alerts(db, h):
    s = db.service_add(h.id, "empty", {"notify": "new"}, "test")
    assert sv.evaluate(db, h, _sample(), T0 + 600)[1] == []
    s2, unit, port = _service(db, h, "web")
    ck.evaluate(db, h, _sample(), T0 + 600)
    sv.evaluate(db, h, _sample(), T0 + 600)
    assert db.service_get(s2["id"])["state"] == "unknown" and db.service_get(s["id"])["state"] == "unknown"
    assert not _alerts(db, h)


# ------------------------------------------------------------------- alerts
def test_one_alert_per_service_after_the_grace_period_lists_every_failing_probe(db, h):
    s, unit, port = _service(db, h, title="Web site", url="https://web.example.test")
    _report(db, h, T0)
    jobs, _, svc_jobs = _report(db, h, T0 + 5, unit=False)                 # the unit stops first...
    assert not jobs and not svc_jobs
    row = db.service_get(s["id"])
    assert row["pending"] == 1 and "waiting 45 s" in row["hold_reason"]
    _report(db, h, T0 + 10, unit=False, port=False)                        # ...then its port
    jobs, _, svc_jobs = _report(db, h, T0 + 55, unit=False, port=False)    # still down after the grace period
    assert not jobs and len(svc_jobs) == 1 and len(_alerts(db, h)) == 1    # the probes never alert by themselves
    j = svc_jobs[0]
    assert j["title"] == "alert · Web site down" and j["mode"] == "plan"
    p = j["prompt"]
    assert "Service down on host h1: web (Web site) - https://web.example.test" in p
    assert "Failing probes (2 of 2):" in p and "unit system:web.service (broken)" in p and "tcp 127.0.0.1:8095 (broken)" in p
    assert "READ-ONLY" in p
    row = db.service_get(s["id"])
    assert row["open_job"] == j["id"] and not row["pending"] and row["hold_reason"] is None
    _report(db, h, T0 + 600, unit=False, port=False)
    assert len(_alerts(db, h)) == 1                                        # one open alert until it recovers
    _report(db, h, T0 + 700)
    row = db.service_get(s["id"])
    assert row["state"] == "ok" and row["open_job"] is None
    assert [e["kind"] for e in db.service_events(s["id"])][:2] == ["state", "alert"]


def test_a_restart_blip_inside_the_grace_period_never_alerts(db, h):
    s, *_ = _service(db, h)
    _report(db, h, T0)
    _report(db, h, T0 + 5, unit=False, port=False)
    _report(db, h, T0 + 20)
    row = db.service_get(s["id"])
    assert row["state"] == "ok" and not row["pending"] and row["hold_reason"] is None
    _report(db, h, T0 + 100)
    assert not _alerts(db, h)


def test_grace_zero_alerts_on_the_first_failing_report(db, h):
    _service(db, h, grace_sec=0)
    _report(db, h, T0)
    assert len(_report(db, h, T0 + 5, port=False)[2]) == 1


def test_a_muted_service_alerts_only_after_the_mute_if_it_is_still_down(db, h):
    s, *_ = _service(db, h, muted_until=T0 + 1800)
    _report(db, h, T0)
    _report(db, h, T0 + 5, unit=False)
    assert not _report(db, h, T0 + 900, unit=False)[2]
    assert "muted until" in db.service_get(s["id"])["hold_reason"]
    assert len(_report(db, h, T0 + 1801, unit=False)[2]) == 1


def test_a_service_added_while_already_down_alerts_after_the_new_check_grace(db, h):
    s, *_ = _service(db, h)
    db.service_update(s["id"], {})   # created = now (real clock)
    now = time.time()
    assert not _report(db, h, now + 5, unit=False)[2]
    assert len(_report(db, h, now + ck.NEW_CHECK_GRACE_SEC + 10, unit=False)[2]) == 1


def test_a_probes_own_responder_is_not_used_inside_a_service(db, h):
    s = db.service_add(h.id, "web", {}, "test")                            # the service itself has no responder
    c = db.check_add(h.id, UNIT, "system:web.service", {"service_id": s["id"], "notify": "new"}, "test")
    for t, ok in ((T0, True), (T0 + 5, False), (T0 + 600, False)):
        sample = _sample(_res(UNIT, "system:web.service", ok))
        assert not ck.evaluate(db, h, sample, t)[1] and not sv.evaluate(db, h, sample, t)[1]
    assert db.check_get(c["id"])["state"] == "failing" and not db.check_get(c["id"])["pending"]


def test_a_content_probe_never_puts_file_text_in_the_alert(db, h):
    s = db.service_add(h.id, "queue", {"notify": "new", "grace_sec": 0}, "test")
    db.check_add(h.id, "AVM_WATCH_CONTENT", "/srv/current.txt", {"service_id": s["id"]}, "test")
    res = {"name": "current.txt", "kind": "content", "key": "AVM_WATCH_CONTENT", "src": "/srv/current.txt"}
    for t, ok, detail in ((T0, True, "secret line"), (T0 + 5, False, "unreadable: secret-ish")):
        sample = _sample(dict(res, ok=ok, detail=detail))
        ck.evaluate(db, h, sample, t)
        _, jobs = sv.evaluate(db, h, sample, t)
    assert len(jobs) == 1 and "secret" not in jobs[0]["prompt"] and "secret" not in (db.service_get(s["id"])["detail"] or "")


def test_a_unit_that_restarts_between_reports_is_noted_in_the_history(db, h):
    s, unit, port = _service(db, h)

    def push(t, since, restarts):
        sample = _sample(_res(UNIT, "system:web.service", True, meta={"active": "active", "since": since, "restarts": restarts, "memory": 5}),
                         _res(TCP, "127.0.0.1:8095", True))
        ck.evaluate(db, h, sample, t)
        sv.evaluate(db, h, sample, t)

    push(T0, 1000, 0)
    push(T0 + 5, 1000, 0)
    assert not db.service_events(s["id"], kind="restart")
    push(T0 + 10, 1500, 1)
    push(T0 + 15, 1500, 1)
    push(T0 + 20, 1900, 1)                                                  # restarted by hand: the count stays
    notes = [e["detail"] for e in db.service_events(s["id"], kind="restart")]
    assert len(notes) == 2 and "restarted by systemd (1 time" in notes[1] and notes[0].endswith("restarted")


# ------------------------------------------------------------------ history
def test_uptime_counts_known_time_only(db, h):
    now = T0 + 10 * 86400
    ev = lambda ago, state: {"ts": now - ago, "kind": "state", "state": state}   # noqa: E731
    events = [ev(40 * 86400, "ok"), ev(12 * 3600, "down"), ev(6 * 3600, "ok")]
    pct, strip = sv.uptime(events, now)
    assert pct["24h"] == 75.0 and round(pct["7d"], 2) == round(100 * (7 * 24 - 6) / (7 * 24), 2)
    assert len(strip) == sv.STRIP_BUCKETS and strip[0] == "ok" and strip[30] == "down" and strip[-1] == "ok"
    # time the host was offline (unknown) is neither up nor down
    pct, strip = sv.uptime([ev(40 * 86400, "ok"), ev(12 * 3600, "unknown"), ev(6 * 3600, "down")], now)
    assert pct["24h"] == round(100 * 12 / 18, 3) and strip[30] == "unknown"
    assert sv.uptime([], now)[0] == {"24h": None, "7d": None, "30d": None}
    assert sv.uptime([ev(3600, "ok")], now)[0]["30d"] == 100.0             # before its first event: not counted


def test_host_offline_is_recorded_and_a_service_that_comes_back_down_still_alerts(db, h):
    s, *_ = _service(db, h)
    _report(db, h, T0)
    assert len(sv.host_offline(db, h.id, T0 + 100)) == 1 and not sv.host_offline(db, h.id, T0 + 101)
    assert db.service_get(s["id"])["state"] == "unknown" and db.service_get(s["id"])["known_state"] == "ok"
    _report(db, h, T0 + 4000, unit=False)                                  # rebooted, the unit did not come up
    assert len(_report(db, h, T0 + 4060, unit=False)[2]) == 1
    assert [e["state"] for e in db.service_events(s["id"], kind="state")] == ["down", "unknown", "ok"]
    sv.host_offline(db, h.id, T0 + 5000)
    _report(db, h, T0 + 6000, unit=False)                                  # back, still down: the gap ends in the history
    assert [e["state"] for e in db.service_events(s["id"], kind="state")][:2] == ["down", "unknown"]
    assert len(_alerts(db, h)) == 1


def test_removing_a_service_keeps_or_deletes_its_probes(db, h):
    s, unit, port = _service(db, h)
    db.service_delete(s["id"])
    assert db.check_get(unit["id"])["service_id"] is None and db.check_get(port["id"]) is not None
    s, unit, port = _service(db, h, "again")
    db.service_delete(s["id"], delete_probes=True)
    assert db.check_get(unit["id"]) is None and db.services_list(h.id) == []


def test_an_older_database_gains_the_probe_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    d = Database(path)
    d.close()
    con = sqlite3.connect(path)
    for col in ("service_id", "optional", "meta"):
        con.execute(f"ALTER TABLE host_checks DROP COLUMN {col}")
    con.execute("DROP TABLE service_events")
    con.execute("DROP TABLE services")
    con.commit()
    con.close()
    d = Database(path)
    host = d.create_host("old")[0]
    c = d.check_add(host.id, UNIT, "system:x.service", {}, "t")
    assert c["service_id"] is None and c["optional"] == 0 and d.services_list() == []
    d.close()


# ---------------------------------------------------------------------- API
def _push(agent, *results):
    body = {"ts": time.time(), "interval": 5, "host": {"hostname": agent.host_row.name, "agent_version": "1.20.0"},
            "checks": list(results), "claude": CLAUDE}
    r = agent.post("/api/v1/ingest", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_operator_builds_a_service_and_the_agent_gets_its_probes(tunnel, client, agent):
    name = agent.host_row.name
    lone = core.db.check_add(agent.host_row.id, TCP, "127.0.0.1:8095", {"notify": "new"}, "test")
    body = {"name": "qslicer", "title": "Quantum slicer", "description": "public site", "url": "https://q.example.test",
            "links": [{"label": "repo", "url": "https://git.example.test/q"}], "category": "public", "notify": "new", "grace_sec": 30,
            "probes": [{"kind": "unit", "target": "system:qslicer.service"},
                       {"kind": "http", "target": "https://q.example.test/::200", "optional": True, "label": "public URL"}],
            "adopt": [lone["id"]]}
    assert client.post(f"/api/v1/hosts/{name}/services", json=body, headers=WRITE).status_code == 403    # viewers read
    r = tunnel.post(f"/api/v1/hosts/{name}/services", json=body, headers=WRITE)
    assert r.status_code == 200, r.text
    s = r.json()["service"]
    assert s["name"] == "qslicer" and s["links"] == [{"label": "repo", "url": "https://git.example.test/q"}] and s["grace_sec"] == 30
    assert {(p["kind"], p["target"], p["optional"]) for p in s["probes"]} == {
        ("unit", "system:qslicer.service", False), ("http", "https://q.example.test/::200", True), ("tcp", "127.0.0.1:8095", False)}
    assert tunnel.post(f"/api/v1/hosts/{name}/services", json={"name": "QSlicer"}, headers=WRITE).status_code == 409
    assert tunnel.post(f"/api/v1/hosts/{name}/services", json={"name": "bad name"}, headers=WRITE).status_code == 422
    reply = _push(agent, _res(UNIT, "system:qslicer.service", True, meta={"active": "active", "since": 1000, "restarts": 2, "memory": 4096}),
                  _res(TCP, "127.0.0.1:8095", True), _res(HTTP, "https://q.example.test/::200", True, meta={"status": 200, "ms": 41.5}))
    cfg = reply["config"]["settings"]
    assert cfg["AVM_WATCH_HTTP"] == "https://q.example.test/::200" and cfg["AVM_WATCH_UNITS"] == "system:qslicer.service"
    listing = client.get("/api/v1/services").json()
    mine = next(x for x in listing["services"] if x["id"] == s["id"])
    assert mine["state"] == "ok" and mine["host"] == name and mine["host_online"] is True
    assert mine["info"] == {"since": 1000, "restarts": 2, "memory": 4096, "ms": 41.5}
    assert mine["uptime"]["24h"] == 100.0 and mine["counts"] == {"total": 3, "failing": 0, "ok": 3}
    assert any(k["kind"] == "http" for k in listing["kinds"])
    host = next(x for x in client.get("/api/v1/hosts").json()["hosts"] if x["name"] == name)
    assert host["services"][0]["name"] == "qslicer" and host["services"][0]["state"] == "ok"
    assert f"{TCP}|127.0.0.1:8095" in host["service_probes"]
    detail = client.get(f"/api/v1/services/{s['id']}").json()
    assert detail["events"][0]["kind"] == "state" and detail["events"][0]["state"] == "ok"
    hs = client.get(f"/api/v1/hosts/{name}/services").json()
    assert [x["name"] for x in hs["services"]] == ["qslicer"] and hs["standalone"] == []
    # edit, drop a probe, mute, remove
    r = tunnel.patch(f"/api/v1/services/{s['id']}", json={"title": "Slicer", "url": "", "drop": [lone["id"]]}, headers=WRITE)
    assert r.status_code == 200 and r.json()["service"]["title"] == "Slicer" and r.json()["service"]["url"] is None
    assert core.db.check_get(lone["id"])["service_id"] is None and len(r.json()["service"]["probes"]) == 2
    r = tunnel.post(f"/api/v1/services/{s['id']}/mute", json={"seconds": 600, "note": "deploy"}, headers=WRITE)
    assert r.json()["service"]["muted"] is True
    assert "deploy" in client.get(f"/api/v1/services/{s['id']}").json()["events"][0]["detail"]
    assert tunnel.post(f"/api/v1/services/{s['id']}/mute", json={"seconds": 0}, headers=WRITE).json()["service"]["muted"] is False
    assert tunnel.delete(f"/api/v1/services/{s['id']}?probes=delete", headers=WRITE).status_code == 200
    assert [r["id"] for r in core.db.checks_list(agent.host_row.id)] == [lone["id"]]
    assert client.get(f"/api/v1/services/{s['id']}").status_code == 404


def test_avm_manages_its_own_hosts_services(agent, app_obj, host):
    from fastapi.testclient import TestClient
    r = agent.post("/api/v1/agent/services", json={"name": "relay", "description": "walkie relay", "notify": "new",
                                                   "probes": [{"kind": "unit", "target": "system:relay.service"}]})
    assert r.status_code == 200, r.text
    sid = r.json()["service"]["id"]
    assert core.db.service_get(sid)["created_by"] == f"avm@{agent.host_row.name}"
    r = agent.post("/api/v1/agent/checks", json={"kind": "tcp", "target": "127.0.0.1:8097", "service": "relay", "optional": True})
    assert r.status_code == 200 and core.db.check_get(r.json()["check"]["id"])["service_id"] == sid
    cid = r.json()["check"]["id"]
    assert agent.post("/api/v1/agent/checks", json={"kind": "tcp", "target": "127.0.0.1:1", "service": "nope"}).status_code == 404
    got = agent.get("/api/v1/agent/services").json()
    assert [s["name"] for s in got["services"]] == ["relay"] and len(got["services"][0]["probes"]) == 2
    assert agent.get("/api/v1/agent/services/relay").json()["service"]["events"] == []
    assert agent.patch(f"/api/v1/agent/checks/{cid}", json={"service": "none"}).status_code == 200
    assert core.db.check_get(cid)["service_id"] is None and core.db.check_get(cid)["optional"] == 0
    assert agent.patch("/api/v1/agent/services/relay", json={"adopt_optional": [cid], "grace_sec": 10}).status_code == 200
    assert core.db.check_get(cid)["optional"] == 1
    assert agent.post("/api/v1/agent/services/relay/mute", json={"seconds": 5 * 3600}).status_code == 422   # avm: 4 h at most
    assert agent.post("/api/v1/agent/services/relay/mute", json={"seconds": 600}).json()["service"]["muted"] is True
    # another host's token cannot see or touch it
    other, token = core.db.create_host("t-other-" + host[0].name[-4:])
    c2 = TestClient(app_obj, client=("100.64.0.10", 50003))
    c2.headers.update({"Authorization": f"Bearer {token}"})
    assert c2.get("/api/v1/agent/services").json()["services"] == []
    assert c2.patch(f"/api/v1/agent/services/{sid}", json={"title": "x"}).status_code == 404
    assert c2.delete("/api/v1/agent/services/relay").status_code == 404
    assert agent.delete("/api/v1/agent/services/relay").status_code == 200
    assert core.db.check_get(cid)["service_id"] is None                    # probes are kept unless asked


def test_an_agent_token_cannot_reshape_a_service_an_operator_raised(tunnel, agent):
    name = agent.host_row.name
    r = tunnel.post(f"/api/v1/hosts/{name}/services", json={"name": "db", "notify": "new", "alert_mode": "acceptEdits",
                                                            "probes": [{"kind": "tcp", "target": "127.0.0.1:5432"}]}, headers=WRITE)
    assert r.status_code == 200, r.text
    sid, cid = r.json()["service"]["id"], r.json()["service"]["probes"][0]["id"]
    lone = core.db.check_add(agent.host_row.id, TCP, "127.0.0.1:1", {}, "test")["id"]
    assert agent.post("/api/v1/agent/services", json={"name": "mine", "alert_mode": "acceptEdits"}).status_code == 403
    for body in ({"notify": "none"}, {"notify_cwd": "/tmp/elsewhere"}, {"adopt": [lone]}, {"drop": [cid]},
                 {"probes": [{"kind": "tcp", "target": "127.0.0.1:2"}]}, {"alert_mode": "full", "confirm_full": True}):
        assert agent.patch("/api/v1/agent/services/db", json=body).status_code == 403, body
    assert agent.patch("/api/v1/agent/services/db", json={"description": "postgres"}).status_code == 200   # harmless edits pass
    assert agent.post("/api/v1/agent/checks", json={"kind": "tcp", "target": "127.0.0.1:3", "service": "db"}).status_code == 403
    assert agent.patch(f"/api/v1/agent/checks/{cid}", json={"service": "none"}).status_code == 403
    assert agent.patch(f"/api/v1/agent/checks/{cid}", json={"target": "127.0.0.1:9"}).status_code == 403
    assert agent.patch(f"/api/v1/agent/checks/{cid}", json={"optional": True}).status_code == 403
    assert agent.delete("/api/v1/agent/services/db").status_code == 403
    assert agent.post("/api/v1/agent/services/db/mute", json={"seconds": 600}).status_code == 403
    assert core.db.service_get(sid)["alert_mode"] == "acceptEdits" and core.db.check_get(cid)["service_id"] == sid
    # a check raised by an operator cannot be tucked into a service (it would stop alerting by itself)
    raised = tunnel.post(f"/api/v1/hosts/{name}/checklist", json={"kind": "mount", "target": "/mnt/x", "notify": "new", "alert_mode": "acceptEdits"},
                         headers=WRITE).json()["check"]["id"]
    assert agent.post("/api/v1/agent/services", json={"name": "hide", "adopt": [raised]}).status_code == 403
    assert core.db.service_by_name(agent.host_row.id, "hide") is None      # all or nothing
    assert agent.patch(f"/api/v1/agent/checks/{raised}", json={"service": "db"}).status_code == 403
    assert agent.patch("/api/v1/agent/services/db", json={"alert_mode": "plan"}).status_code == 200       # lowering is allowed
    assert agent.patch("/api/v1/agent/services/db", json={"notify": "none"}).status_code == 200


def test_a_service_alert_goes_out_through_ingest(tunnel, agent):
    name = agent.host_row.name
    r = tunnel.post(f"/api/v1/hosts/{name}/services", json={"name": "web", "notify": "new", "grace_sec": 0,
                                                            "probes": [{"kind": "unit", "target": "system:web.service"}]}, headers=WRITE)
    sid = r.json()["service"]["id"]
    _push(agent, _res(UNIT, "system:web.service", True))
    _push(agent, _res(UNIT, "system:web.service", False))
    jobs = [j for j in core.db.job_list(agent.host_row.id) if j["created_by"] == "check responder"]
    assert len(jobs) == 1 and jobs[0]["title"] == "alert · web down"
    assert core.db.service_get(sid)["open_job"] == jobs[0]["id"]
    host = next(x for x in tunnel.get("/api/v1/hosts").json()["hosts"] if x["name"] == name)
    assert host["services"][0]["state"] == "down"
