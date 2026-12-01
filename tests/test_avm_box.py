"""`avm box`: the filebox client embedded in avm. A stub HTTP server stands in for filebox, so the test sees exactly
what avm sends. No real agent.conf, key or network is touched: the config lookup is pinned to a temp file."""
import hashlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import avm


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _seen(self, body=b""):
        self.server.seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("Authorization"),
                                 "sha": self.headers.get("X-Filebox-Sha256"), "body": body})

    def do_GET(self):
        self._seen()
        if self.headers.get("Authorization") != "Bearer " + self.server.good_key:
            return self._reply(401, {"error": "unknown or revoked key"})
        self._reply(200, {"name": "host-key", "role": "agent", "remarkable": False, "readonly": False, "used_bytes": 0,
                          "quota_bytes": 1048576, "home": "home/host-key/", "inbox": "to/host-key/"})

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._seen(body)
        self._reply(201, {"path": "home/host-key/" + self.path.rsplit("/", 1)[1], "size": len(body),
                          "sha256": hashlib.sha256(body).hexdigest()})


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    server.seen, server.good_key = [], "fbx_host-key_secret"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    conf = tmp_path / "agent.conf"
    dua = tmp_path / "dua-project"
    free = tmp_path / "free-project"
    dua.mkdir(), free.mkdir()
    for k in ("FILEBOX_KEY", "FILEBOX_URL", "AVM_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(avm, "_candidates", lambda: [str(conf)])
    monkeypatch.chdir(free)

    class Box:
        url = "http://127.0.0.1:%d" % server.server_address[1]
        seen = server.seen
        good_key = server.good_key

        def write_conf(self, key=None, off_dirs=None):
            lines = ["AVM_FILEBOX_URL=%s" % self.url]
            if key:
                lines.append("AVM_FILEBOX_KEY=%s" % key)
            if off_dirs:
                lines.append("AVM_TASK_LOG_OFF_DIRS=%s" % off_dirs)
            conf.write_text("\n".join(lines) + "\n")

        def run(self, *argv):
            rc = avm.main(["box", *argv])
            out = capsys.readouterr()
            return rc, out.out, out.err
    b = Box()
    b.dua, b.free = dua, free
    yield b
    server.shutdown()


def test_key_and_address_come_from_agent_conf(box):
    box.write_conf(key=box.good_key)
    rc, out, err = box.run("whoami")
    assert rc == 0 and "host-key" in out
    assert box.seen[-1]["auth"] == "Bearer " + box.good_key and box.seen[-1]["path"] == "/api/v1/whoami"


def test_the_sessions_own_key_wins_over_agent_conf(box, monkeypatch):
    box.write_conf(key="fbx_host-key_other")
    monkeypatch.setenv("FILEBOX_KEY", box.good_key)
    rc, out, _ = box.run("whoami")
    assert rc == 0 and box.seen[-1]["auth"] == "Bearer " + box.good_key


def test_works_with_no_agent_config_at_all(box, monkeypatch):
    monkeypatch.setattr(avm, "_candidates", lambda: [])
    monkeypatch.setenv("FILEBOX_KEY", box.good_key)
    monkeypatch.setenv("FILEBOX_URL", box.url)
    assert box.run("whoami")[0] == 0


def test_no_key_is_a_clear_error_and_sends_nothing(box):
    box.write_conf()
    rc, out, err = box.run("whoami")
    assert rc == 1 and "FILEBOX_KEY is not set" in err and box.seen == []


def test_bad_key_reports_the_servers_message(box):
    box.write_conf(key="fbx_host-key_wrong")
    rc, _, err = box.run("whoami")
    assert rc == 1 and "unknown or revoked key" in err and "401" in err


def test_put_sends_the_file_with_its_checksum(box):
    box.write_conf(key=box.good_key)
    (box.free / "report.pdf").write_bytes(b"%PDF-1.7 hello")
    rc, out, _ = box.run("put", "report.pdf")
    assert rc == 0 and "stored home/host-key/report.pdf" in out
    sent = box.seen[-1]
    assert sent["method"] == "PUT" and sent["path"] == "/api/v1/files/~/report.pdf"
    assert sent["body"] == b"%PDF-1.7 hello" and sent["sha"] == hashlib.sha256(b"%PDF-1.7 hello").hexdigest()


@pytest.mark.parametrize("cmd", [("put", "data.bin"), ("send", "data.bin", "someone"), ("remarkable", "data.bin")])
def test_uploads_from_a_data_use_agreement_directory_are_refused(box, monkeypatch, cmd):
    box.write_conf(key=box.good_key, off_dirs=str(box.dua))
    (box.dua / "data.bin").write_bytes(b"covered data")
    monkeypatch.chdir(box.dua)
    rc, _, err = box.run(*cmd)
    assert rc == 3 and "data-use agreement" in err and "--dua-ok" in err
    assert box.seen == []                                   # nothing left the host


def test_a_file_inside_a_data_use_agreement_directory_is_refused_from_anywhere(box):
    box.write_conf(key=box.good_key, off_dirs=str(box.dua))
    (box.dua / "sub").mkdir()
    (box.dua / "sub" / "data.bin").write_bytes(b"covered data")
    link = box.free / "innocent.bin"
    link.symlink_to(box.dua / "sub" / "data.bin")          # a symlink out of the directory does not get around it
    for target in (str(box.dua / "sub" / "data.bin"), "innocent.bin"):
        rc, _, err = box.run("put", target)
        assert rc == 3, target
    assert box.seen == []


def test_dua_ok_lets_a_cleared_file_through_and_reads_stay_allowed(box, monkeypatch):
    box.write_conf(key=box.good_key, off_dirs=str(box.dua))
    (box.dua / "figure.pdf").write_bytes(b"%PDF-1.7 a figure")
    monkeypatch.chdir(box.dua)
    assert box.run("whoami")[0] == 0                        # not an upload: never blocked
    rc, out, _ = box.run("put", "figure.pdf", "--dua-ok")
    assert rc == 0 and box.seen[-1]["method"] == "PUT" and box.seen[-1]["body"] == b"%PDF-1.7 a figure"


def test_files_outside_the_agreement_directories_are_not_affected(box):
    box.write_conf(key=box.good_key, off_dirs=str(box.dua))
    (box.free / "notes.txt").write_bytes(b"notes")
    assert box.run("put", "notes.txt")[0] == 0


def test_box_is_listed_in_avm_help_and_documented(capsys):
    with pytest.raises(SystemExit):
        avm.main(["--help"])
    text = capsys.readouterr().out
    assert "avm box put" in text and "--dua-ok" in text


def test_vendored_client_matches_the_filebox_repo():
    src = os.path.expanduser(os.environ.get("FILEBOX_CLIENT_SRC", "~/Projects/filebox/client/filebox"))
    if not os.path.isfile(src):
        pytest.skip("filebox repo not on this machine")
    with open(src) as f:
        assert avm._FILEBOX_CLIENT == f.read(), "re-vendor: the client in avm.py differs from filebox/client/filebox"
