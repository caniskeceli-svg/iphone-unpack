import http.client
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from fake_backup import PASSWORD, UDID, make_backup
from iphone_unpack import Problem, usb
from iphone_unpack.app import App, Job
from iphone_unpack.server import Server, host_allowed
from test_unpack import tree

FAKE = str(Path(__file__).with_name("fake_phone.py"))


class Client:
    def __init__(self, app, **options):
        self.server = Server(app, "127.0.0.1", 0, **options)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def send(self, method, path, body=None, **headers):
        headers = {k.replace("_", "-"): v for k, v in headers.items() if v is not None}
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        link.request(method, path, body if body is None or isinstance(body, bytes) else json.dumps(body), headers)
        answer = link.getresponse()
        data = answer.read()
        link.close()
        return answer.status, json.loads(data) if answer.headers["Content-Type"] == "application/json" else data, answer.headers

    def post(self, path, body, **headers):
        origin = f"http://127.0.0.1:{self.port}"
        return self.send("POST", path, body, **{"Content_Type": "application/json", "X_Token": self.server.token, "Origin": origin} | headers)

    def wait(self):
        for _ in range(400):
            job = self.send("GET", "/api/job")[1]
            if job.get("state") != "running":
                return job
            time.sleep(0.05)
        raise AssertionError("the job did not end")


@pytest.fixture
def client(roots):
    made = Client(App(roots))
    yield made
    made.server.shutdown()
    made.server.server_close()


def test_whole_flow(client, roots, answers, capfd):
    make_backup(roots.backups, True)
    status, page, headers = client.send("GET", "/")
    assert status == 200 and b"iPhone Unpack" in page and b"{{" not in page
    assert b"http://" not in page and b"https://" not in page
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    state = client.send("GET", "/api/state")[1]
    assert state["ready"] is False and state["backups"][0]["name"] == "Test Phone"
    login = {"backup": UDID, "password": PASSWORD}
    status, error, _ = client.post("/api/unpack", login)
    assert status == 409 and "setup" in error["error"]
    answers["copy"] = {"on": True, "folder": ""}
    assert client.post("/api/check-setup", answers)[1]["copy"]["same_disk"] is True
    assert client.post("/api/setup", answers)[0] == 200
    choices = client.send("GET", "/api/state")[1]["backups"][0]["choices"]
    assert choices["photos"]["folder"] == "Photos/Test Phone"
    assert client.post("/api/device", {**choices, "backup": UDID})[0] == 200
    assert client.post("/api/preview", login)[0] == 200
    assert client.wait()["result"]["preview"]["photos"]["new"] == 4
    assert tree(roots.output) == {}
    assert client.post("/api/unpack", {**login, "password": "wrong"})[0] == 200
    assert "wrong" in client.wait()["message"]
    assert client.post("/api/unpack", login)[0] == 200
    job = client.wait()
    assert job["state"] == "done" and job["result"]["unpacked"]["new"] == 12 and job["result"]["copy"]["copied"] > 10
    # The password is nowhere: not in the program's output, its folder or its answers.
    printed = capfd.readouterr()
    assert "Unpack: done" in printed.out and PASSWORD not in printed.out + printed.err
    assert "Alex" not in printed.out + printed.err and "IMG_" not in printed.out + printed.err
    assert not any(PASSWORD.encode() in content for content in tree(roots.data).values())
    assert PASSWORD not in json.dumps([job, client.send("GET", "/api/state")[1]])


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"}, {"Origin": "null"}, {"X_Token": "guess"}, {"X_Token": None},
    {"Sec_Fetch_Site": "cross-site"}, {"Host": "evil.example"}, {"Content_Type": "text/plain"}])
def test_requests_from_elsewhere_are_refused(client, roots, answers, headers):
    status, _, _ = client.post("/api/setup", answers, **headers)
    assert status in (400, 403) and not client.server.app.settings.ready


def test_rebound_name_cannot_read(client):
    assert client.send("GET", "/api/state", Host="evil.example")[0] == 403
    status, answer, _ = client.send("GET", "/", Host="evil.example")
    assert status == 403 and '"evil.example" is not allowed' in answer["error"] and "IPHONE_UNPACK_HOSTS" in answer["error"]


def test_host_names():
    for good in ("192.168.1.5:8480", "localhost", "[::1]:8480", "server:8480", "server.local"):
        assert host_allowed(good)
    for bad in ("", None, "example.com", "localhost.example.com:8480", "192.168.1.5.example.com"):
        assert not host_allowed(bad)
    assert host_allowed("box.example.com", {"box.example.com"})


def test_bad_bodies(client):
    assert client.post("/api/setup", b"{")[0] == 400
    assert client.post("/api/setup", b"[]")[0] == 400
    assert client.post("/api/setup", b"x" * 70_000)[0] == 400
    assert client.post("/api/preview", {"backup": "../../etc", "password": ""})[0] == 409
    assert client.post("/api/nothing", {})[0] == 404


def test_page_password(roots):
    client = Client(App(roots), page_password="door")
    assert client.send("GET", "/api/state")[0] == 401
    assert client.send("GET", "/api/state", Authorization="Basic eDp3cm9uZw==")[0] == 401
    assert client.send("GET", "/api/state", Authorization="Basic eDpkb29y")[0] == 200
    assert client.send("GET", "/health")[0] == 200
    client.server.shutdown()
    client.server.server_close()


# ------------------------------------------------------------ USB, with a stand-in for the real programs

def plug_in(monkeypatch, mode):
    monkeypatch.setattr(usb, "command", lambda name: [sys.executable, FAKE, mode, name])


def test_without_the_programs_the_rest_works(client, monkeypatch):
    monkeypatch.setattr(usb, "command", lambda name: None)
    assert client.send("GET", "/api/state")[1]["usb"] == "missing"
    status, error, _ = client.post("/api/phones", {})
    assert status == 409 and "not installed" in error["error"]


def test_usb_switched_off(client, monkeypatch):
    plug_in(monkeypatch, "normal")
    assert client.send("GET", "/api/state")[1]["usb"] == "ready"
    monkeypatch.setenv("USB", "0")
    assert client.send("GET", "/api/state")[1]["usb"] == "off"
    status, error, _ = client.post("/api/phones", {})
    assert status == 409 and "switched off" in error["error"]


def test_existing_backup_needs_confirmation(app, monkeypatch):
    plug_in(monkeypatch, "normal")
    before = tree(app.roots.backups)
    assert app.phones()[0]["existing"] == "complete"
    with pytest.raises(Problem, match="updates it in place"):
        app.make_backup(UDID, False)
    with pytest.raises(Problem, match="switched off"):
        app.make_backup(UDID, False, True, copy_first=True)
    assert tree(app.roots.backups) == before
    app.settings.save_setup({**app.settings.data["defaults"], "copy": {"on": True, "folder": ""}})
    monkeypatch.setattr("iphone_unpack.app.usb.make_backup", lambda *_: (_ for _ in ()).throw(Problem("interrupted")))
    job = app.run(Job("Backup"), app.make_backup(UDID, False, True, copy_first=True))
    assert job.state == "failed"
    saved = next(Path(app.roots.copy, UDID).iterdir()) / UDID  # the old backup was copied before the run
    assert {f"{UDID}/{k}": v for k, v in tree(saved).items()} == before


def test_failed_first_copy_leaves_the_backup_alone(app, monkeypatch):
    app.settings.save_setup({**app.settings.data["defaults"], "copy": {"on": True, "folder": ""}})
    started = []
    monkeypatch.setattr("iphone_unpack.app.usb.make_backup", lambda *_: started.append(1))
    monkeypatch.setattr("iphone_unpack.app.copy_backup", lambda *_: (_ for _ in ()).throw(Problem("disk trouble")))
    job = app.run(Job("Backup"), app.make_backup(UDID, False, True, copy_first=True))
    assert job.state == "failed" and "disk trouble" in job.message and not started


def test_interrupted_backup_says_what_it_means(app, monkeypatch):
    plug_in(monkeypatch, "halfway")
    job = app.run(Job("Backup"), app.make_backup(UDID, False, True))
    assert job.state == "failed" and "cannot be unpacked until" in job.message
    assert app.phones()[0]["existing"] == "unfinished"


def test_backup_from_the_stand_in(app, monkeypatch):
    plug_in(monkeypatch, "normal")
    assert usb.phones() == [{"device": UDID, "paired": True, "name": "Test Phone", "ios": "18.5", "encrypted": True}]
    job = app.run(Job("Backup"), app.make_backup(UDID, True, True))
    assert job.state == "done", job.message
    assert job.result["backup_made"] == UDID and job.done == 100


@pytest.mark.parametrize("mode, text", [("broken", "error 105"), ("unencrypted", "encryption is off")])
def test_backup_that_fails(app, monkeypatch, mode, text):
    plug_in(monkeypatch, mode)
    job = app.run(Job("Backup"), app.make_backup(UDID, False, True))
    assert job.state == "failed" and text in job.message


def test_backup_can_be_cancelled(app, monkeypatch):
    plug_in(monkeypatch, "slow")
    job = app.start("Backup", app.make_backup(UDID, False, True))
    for _ in range(200):
        if job.done == 41:
            break
        time.sleep(0.05)
    assert job.done == 41
    job.cancel()
    for _ in range(100):
        if job.state != "running":
            break
        time.sleep(0.05)
    assert job.state == "cancelled"


def test_strange_phone_ids_are_refused(app):
    for bad in ("--help", "x; rm", "", None, "../" * 10):
        with pytest.raises(Exception, match="Unknown phone"):
            app.make_backup(bad, False)
