"""Agent probes added or changed in 1.20: the http probe (status, text, redirects, timeouts, caching) and the systemd
unit check, which now passes only while the unit is ACTIVE (a stopped, restarting or unknown unit used to pass)."""
import http.server
import threading

import pytest

import avalon_agent as a


class _Handler(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):   # noqa: N802
        type(self).hits += 1
        code, body, headers = {
            "/healthz": (200, b'{"status":"ok","version":"0.2.0"}', {}),
            "/admin": (302, b"", {"Location": "/healthz"}),
            "/ws": (401, b"token required", {}),
            "/boom": (500, b"oops", {}),
        }.get(self.path, (404, b"nope", {}))
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def web():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Handler.hits = 0
    a._HTTP_CACHE.clear()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()
    srv.server_close()
    a._HTTP_CACHE.clear()


def test_parse_http_probe():
    assert a.parse_http_probe("http://h/x") == ("http://h/x", [(200, 399)], "")
    assert a.parse_http_probe("https://h/x::401") == ("https://h/x", [(401, 401)], "")
    assert a.parse_http_probe("https://h/x::2xx|401::\"ok\"") == ("https://h/x", [(200, 299), (401, 401)], '"ok"')
    assert a.parse_http_probe("http://[::1]:8000/a::200-204") == ("http://[::1]:8000/a", [(200, 204)], "")
    assert a.parse_http_probe("http://h/x::::needle")[2] == "needle"           # default status, a text
    for bad in ("ftp://h/x", "h/x", "file:///etc/passwd", "http://h/x::20", "http://h/x::ok"):
        with pytest.raises(ValueError):
            a.parse_http_probe(bad)


def test_http_probe_status_text_and_redirects(web):
    ok = a._http_probe(web + "/healthz")
    assert ok["ok"] and ok["kind"] == "http" and ok["key"] == "AVM_WATCH_HTTP" and ok["src"] == web + "/healthz"
    assert ok["meta"]["status"] == 200 and ok["value"] == ok["meta"]["ms"] and "200 in" in ok["detail"]
    assert a._http_probe(web + '/healthz::200::"status":"ok"')["ok"]
    miss = a._http_probe(web + "/healthz::200::degraded")
    assert not miss["ok"] and "expected text" in miss["detail"] and "status" not in miss["detail"]   # never the body
    assert a._http_probe(web + "/ws::401")["ok"]                                # an expected refusal is a pass
    assert not a._http_probe(web + "/ws")["ok"] and "expected 200-399" in a._http_probe(web + "/ws")["detail"]
    red = a._http_probe(web + "/admin::302")                                    # the redirect itself, not its target
    assert red["ok"] and red["meta"]["status"] == 302
    assert a._http_probe(web + "/admin")["meta"]["status"] == 302
    assert not a._http_probe(web + "/boom")["ok"]
    assert a._http_probe(web + "/ws::401::token required")["ok"]                # text is read from error replies too
    bad = a._http_probe("ftp://example.test/x")
    assert not bad["ok"] and bad["detail"].startswith("bad entry")


def test_http_probe_that_cannot_connect_fails_without_raising(monkeypatch):
    monkeypatch.setattr(a, "HTTP_PROBE_TIMEOUT", 0.5)
    r = a._http_probe("http://127.0.0.1:9/x")
    assert not r["ok"] and r["detail"].startswith("no answer") and "value" not in r


def test_http_probes_are_cached_between_reports_and_dropped_when_removed(web):
    items = [web + "/healthz", web + "/ws::401"]
    first = a._http_checks(items, now=1000.0)
    assert [c["ok"] for c in first] == [True, True] and _Handler.hits == 2
    again = a._http_checks(items, now=1010.0)                                   # inside HTTP_PROBE_EVERY: no new request
    assert _Handler.hits == 2 and again == first
    a._http_checks(items, now=1000.0 + a.HTTP_PROBE_EVERY + 1)
    assert _Handler.hits == 4
    a._http_checks(items[:1], now=1040.0)
    assert list(a._HTTP_CACHE) == items[:1]
    assert a._http_checks([]) == [] and not a._HTTP_CACHE


def test_a_hanging_url_never_holds_the_report_up(web, monkeypatch):
    """A probe that does not come back (dead resolver, black-holed route) must not stall the agent's report: the report
    waits HTTP_PROBE_WAIT at most, shows "no answer yet" (a failure) for it, and does not start a second fetch on top."""
    import time
    release, started = threading.Event(), []
    real = a._http_probe

    def slow(item):
        if "/hang" in item:
            started.append(item)
            release.wait(10)
            return {"name": "hang", "kind": "http", "ok": True, "key": "AVM_WATCH_HTTP", "src": item, "detail": "late"}
        return real(item)

    monkeypatch.setattr(a, "_http_probe", slow)
    monkeypatch.setattr(a, "HTTP_PROBE_WAIT", 0.3)
    a._HTTP_BUSY.clear()
    items = [web + "/healthz", web + "/hang"]
    t0 = time.monotonic()
    got = {c["src"]: c for c in a._http_checks(items, now=1000.0)}
    assert time.monotonic() - t0 < 2.0
    assert got[web + "/healthz"]["ok"] and not got[web + "/hang"]["ok"] and "no answer yet" in got[web + "/hang"]["detail"]
    a._http_checks(items, now=1005.0)
    assert started == [web + "/hang"]                                           # still in flight: not fetched again
    release.set()
    for _ in range(100):
        if not a._HTTP_BUSY:
            break
        time.sleep(0.02)
    got = {c["src"]: c for c in a._http_checks(items, now=1010.0)}
    assert got[web + "/hang"]["detail"] == "late" and not a._HTTP_BUSY


def test_collect_checks_includes_http_and_the_hub_may_set_it(web):
    assert "AVM_WATCH_HTTP" in a.REMOTE_KEYS and a.DEFAULTS["AVM_WATCH_HTTP"] == ""
    cfg = dict(a.DEFAULTS, AVM_WATCH_HTTP=web + "/healthz")
    got = [c for c in a.collect_checks(cfg) if c["kind"] == "http"]
    assert len(got) == 1 and got[0]["ok"]


# ------------------------------------------------------------------ systemd
def _show(**props):
    base = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running", "UnitFileState": "enabled", "NRestarts": "0",
            "MemoryCurrent": "1048576", "ActiveEnterTimestamp": "@1700000000"}
    base.update(props)
    return "".join(f"{k}={v}\n" for k, v in base.items())


@pytest.fixture
def systemctl(monkeypatch):
    """Answers `systemctl show` (one unit) and `list-units` (a glob) from a table; records the commands."""
    state = {"show": _show(), "list": "", "calls": []}

    def run(cmd, timeout=5.0):
        state["calls"].append(cmd)
        if "show" in cmd:
            return state["show"]
        if "list-units" in cmd:
            return state["list"]
        return None

    monkeypatch.setattr(a, "_run", run)
    monkeypatch.setattr(a, "_SYSTEMD_UNIX_TS", None)
    return state


def test_an_active_unit_passes_and_reports_what_the_services_page_shows(systemctl):
    c = a._systemd_check("system:web.service", "unit")
    assert c["ok"] and c["value"] == 1.0 and c["detail"].startswith("active: web")
    assert c["meta"] == {"scope": "system", "active": "active", "sub": "running", "enabled": "enabled", "since": 1700000000,
                         "restarts": 0, "memory": 1048576}
    assert len(systemctl["calls"]) == 1 and systemctl["calls"][0][-1] == "web.service"   # one process per unit
    assert "--user" not in systemctl["calls"][0]
    systemctl["show"] = _show(NRestarts="3", MemoryCurrent="[not set]")
    c = a._systemd_check("user:web.service", "unit")
    assert "3 restarts" in c["detail"] and "memory" not in c["meta"] and "--user" in systemctl["calls"][-1]


@pytest.mark.parametrize("props, why", [
    ({"ActiveState": "inactive", "SubState": "dead"}, "inactive (enabled)"),
    ({"ActiveState": "failed", "SubState": "failed"}, "FAILED: web.service"),
    ({"ActiveState": "activating", "SubState": "auto-restart"}, "restarting (auto-restart) (enabled)"),
    ({"ActiveState": "deactivating", "SubState": "stop-sigterm"}, "deactivating (enabled)"),
    ({"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead", "UnitFileState": ""}, "not found: no such unit in the system scope"),
])
def test_a_unit_that_is_not_active_fails(systemctl, props, why):
    """The 1.19 rule was "ok unless failed": a stopped service, a crash loop and a mistyped unit name all stayed green."""
    systemctl["show"] = _show(**props)
    c = a._systemd_check("system:web.service", "unit")
    assert not c["ok"] and c["value"] == 0.0 and c["detail"] == why and c["level"] == ""


def test_a_starting_unit_passes_and_idle_allows_a_resting_oneshot(systemctl):
    systemctl["show"] = _show(ActiveState="activating", SubState="start")
    assert a._systemd_check("system:web.service", "unit")["ok"]
    systemctl["show"] = _show(ActiveState="inactive", SubState="dead", UnitFileState="static")
    c = a._systemd_check("system:backup.service::idle", "unit")
    assert c["ok"] and c["name"] == "backup.service" and c["detail"] == "inactive (static)"
    assert systemctl["calls"][-1][-1] == "backup.service"                       # the option is not part of the unit name
    systemctl["show"] = _show(ActiveState="failed", SubState="failed")
    assert not a._systemd_check("system:backup.service::idle", "unit")["ok"]    # idle never excuses a failure
    systemctl["show"] = _show(LoadState="not-found", ActiveState="inactive", SubState="dead")
    assert not a._systemd_check("system:typo.service::idle", "unit")["ok"]      # ... nor a unit that does not exist


def test_a_job_check_never_fails_and_counts_running_jobs(systemctl):
    systemctl["show"] = _show(ActiveState="inactive", SubState="dead")
    c = a._systemd_check("user:train.scope", "job")
    assert c["ok"] and c["level"] == "info" and c["value"] == 0.0
    systemctl["list"] = "train-a.scope loaded active running A\ntrain-b.scope loaded active running B\n"
    c = a._systemd_check("user:train-*.scope", "job")
    assert c["ok"] and c["value"] == 2.0 and c["detail"] == "active: train-a, train-b"


def test_a_glob_unit_check_needs_a_match(systemctl):
    systemctl["list"] = ""
    c = a._systemd_check("user:web-*.service", "unit")
    assert not c["ok"] and c["detail"] == "inactive: nothing matches"
    assert a._systemd_check("user:web-*.service::idle", "unit")["ok"]
    systemctl["list"] = "web-1.service loaded active running one\nweb-2.service loaded failed failed two\n"
    c = a._systemd_check("user:web-*.service", "unit")
    assert not c["ok"] and c["detail"] == "FAILED: web-2.service"


def test_old_systemd_without_unix_timestamps_still_works(monkeypatch):
    calls = []

    def run(cmd, timeout=5.0):
        calls.append(cmd)
        return None if "--timestamp=unix" in cmd else _show(ActiveEnterTimestamp="Fri 2026-12-18 19:24:11 CST")

    monkeypatch.setattr(a, "_run", run)
    monkeypatch.setattr(a, "_SYSTEMD_UNIX_TS", None)
    c = a._systemd_check("system:web.service", "unit")
    assert c["ok"] and "since" not in c["meta"] and len(calls) == 2
    a._systemd_check("system:web.service", "unit")
    assert len(calls) == 3 and "--timestamp=unix" not in calls[-1]             # found out once, not on every report
    monkeypatch.setattr(a, "_run", lambda cmd, timeout=5.0: None)
    monkeypatch.setattr(a, "_SYSTEMD_UNIX_TS", None)
    c = a._systemd_check("system:web.service", "unit")
    assert not c["ok"] and c["detail"] == "systemctl unavailable"
