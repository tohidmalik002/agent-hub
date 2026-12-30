"""Tests for the read-only local web dashboard."""
from __future__ import annotations

import argparse
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest

from hub import web as web_pkg
from hub.db import Db
from hub.hubwrite import write_entry
from hub.web import app as web_app
from hub.web import make_server, register


@contextmanager
def _running(server) -> Iterator[str]:
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(url: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, dict(e.headers.items()), e.read()
        finally:
            e.close()


def _json(body: bytes):
    return json.loads(body.decode("utf-8"))


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Db]:
    monkeypatch.setenv("HUB_HOME", str(tmp_path / "home"))
    database = Db(tmp_path / "hub.db")
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    hub = root / ".hub"
    hub.mkdir(parents=True)
    (hub / "state.md").write_text("# State\n\n- now: build web\n", encoding="utf-8", newline="\n")
    write_entry(
        hub, kind="journal", title="First entry", body="did a thing", instance="coder",
        device="dev", tags=["alpha"], when=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    write_entry(
        hub, kind="journal", title="Second entry", body="did more", instance="coder",
        device="dev", tags=["beta"], when=datetime(2026, 1, 3, 3, 4, 5, tzinfo=timezone.utc),
    )
    return root


def test_serves_html_and_json_endpoints(tmp_path: Path, db: Db, project: Path) -> None:
    inst = db.add_instance(
        "coder", "proj", node="laptop", harness="opencode", model="m", workdir="/work/proj"
    )
    db.update_instance(inst.id, state="working")
    first_event = db.log("task_created", inst.id, title="do it")
    second_event = db.log("task_done", inst.id)

    server = make_server(port=0, db=db, project=project)
    with _running(server) as base:
        status, headers, body = _request(base + "/")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        html = body.decode("utf-8")
        assert "Agent Hub" in html
        for marker in ("instances-body", "events-list", "state-text", "journal-list"):
            assert marker in html
        assert "prefers-color-scheme" in html

        status, headers, body = _request(base + "/api/instances")
        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        rows = _json(body)
        assert len(rows) == 1
        assert rows[0]["id"] == inst.id
        assert rows[0]["persona"] == "coder"
        assert rows[0]["group"] == "proj"
        assert rows[0]["state"] == "working"
        assert rows[0]["model"] == "m"
        assert datetime.fromisoformat(rows[0]["created"]).tzinfo is not None
        assert datetime.fromisoformat(rows[0]["updated"]).tzinfo is not None

        status, _, body = _request(base + "/api/events")
        assert status == 200
        events = _json(body)
        assert [e["id"] for e in events] == [first_event, second_event]
        assert events[0]["kind"] == "task_created"
        assert events[0]["instance"] == inst.id
        assert events[0]["data"] == {"title": "do it"}
        assert datetime.fromisoformat(events[0]["at"]).tzinfo is not None

        status, _, body = _request(base + f"/api/events?since={first_event}")
        assert status == 200
        assert [e["id"] for e in _json(body)] == [second_event]

        status, _, body = _request(base + "/api/events?limit=1")
        assert status == 200
        assert [e["id"] for e in _json(body)] == [first_event]

        status, _, body = _request(base + "/api/events?limit=999999")
        assert status == 200
        assert len(_json(body)) == 2

        status, _, body = _request(base + "/api/state")
        assert status == 200
        state = _json(body)
        assert set(state) == {"project", "state"}
        assert state["project"] == "proj"
        assert "# State" in state["state"]
        assert str(tmp_path) not in state["state"]

        status, _, body = _request(base + "/api/journal")
        assert status == 200
        entries = _json(body)
        assert [e["title"] for e in entries] == ["Second entry", "First entry"]
        assert entries[0]["tags"] == ["beta"]
        assert set(entries[0]) == {"id", "title", "created", "tags"}
        assert datetime.fromisoformat(entries[0]["created"]).tzinfo is not None

        status, _, body = _request(base + "/api/journal?limit=1")
        assert status == 200
        assert [e["title"] for e in _json(body)] == ["Second entry"]

        status, _, body = _request(base + "/api/journal?limit=0")
        assert status == 200
        assert _json(body) == []

    # A caller-supplied db is not closed by the server.
    assert len(db.instances()) == 1


def test_errors_are_json_and_do_not_leak_paths(tmp_path: Path, db: Db, project: Path) -> None:
    server = make_server(port=0, db=db, project=project)
    with _running(server) as base:
        for path in ("/nope", "/api/unknown", "/api"):
            status, headers, body = _request(base + path)
            assert status == 404
            assert headers["Content-Type"].startswith("application/json")
            payload = _json(body)
            assert "error" in payload
            assert str(tmp_path) not in body.decode("utf-8")

        for path in (
            "/api/events?since=abc",
            "/api/events?since=-1",
            "/api/events?limit=-5",
            "/api/events?limit=xyz",
            "/api/journal?limit=abc",
            "/api/journal?limit=-1",
        ):
            status, headers, body = _request(base + path)
            assert status == 400, path
            assert headers["Content-Type"].startswith("application/json")
            payload = _json(body)
            assert set(payload) == {"error"}
            text = body.decode("utf-8")
            assert str(tmp_path) not in text
            assert "Traceback" not in text

        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
            status, headers, body = _request(base + "/api/instances", method=method)
            assert status == 405, method
            assert headers.get("Allow") == "GET"
            if method != "HEAD":
                assert headers["Content-Type"].startswith("application/json")
                assert "error" in _json(body)

        # A HEAD response carries no body.
        status, _, body = _request(base + "/", method="HEAD")
        assert status == 405
        assert body == b""


def test_missing_project_state_and_journal_are_empty(
    tmp_path: Path, db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    server = make_server(port=0, db=db, project=empty)
    with _running(server) as base:
        status, _, body = _request(base + "/api/state")
        assert status == 200
        assert _json(body) == {"project": "empty", "state": ""}

        status, _, body = _request(base + "/api/journal")
        assert status == 200
        assert _json(body) == []

    # With no explicit project, find_project_root looks up from the cwd.
    monkeypatch.chdir(empty)
    server = make_server(port=0, db=db)
    with _running(server) as base:
        status, _, body = _request(base + "/api/state")
        assert status == 200
        assert _json(body)["state"] == ""

    # With no explicit db, HUB_HOME selects the database and the server owns/closes it.
    monkeypatch.setenv("HUB_HOME", str(tmp_path / "alt-home"))
    owned = make_server(port=0, project=empty)
    try:
        assert (tmp_path / "alt-home" / "hub.db").is_file()
    finally:
        owned.server_close()


def test_refuses_non_local_host_without_explicit_flag(tmp_path: Path, db: Db) -> None:
    for host in ("0.0.0.0", "192.168.1.10", "example.com", "", "   "):
        with pytest.raises(ValueError):
            make_server(port=0, host=host, db=db, project=tmp_path)
    with pytest.raises(ValueError):
        make_server(port=-1, db=db, project=tmp_path)
    with pytest.raises(ValueError):
        make_server(port=70000, db=db, project=tmp_path)


def test_cli_register_and_host_flag_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register(sub)
    default_args = parser.parse_args(["web"])
    assert default_args.port == 8765
    assert default_args.host is None
    assert default_args.fn is web_app.cmd_web
    explicit_args = parser.parse_args(["web", "--host", "0.0.0.0", "--port", "9000"])
    assert explicit_args.host == "0.0.0.0"
    assert explicit_args.port == 9000

    calls: list[dict] = []

    class FakeServer:
        server_port = 9999

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            return None

        def server_close(self) -> None:
            return None

    def fake_make_server(**kwargs):
        calls.append(kwargs)
        return FakeServer()

    monkeypatch.setattr(web_app, "make_server", fake_make_server)

    assert web_app.cmd_web(argparse.Namespace(port=8765, host=None)) == 0
    out, err = capsys.readouterr()
    assert calls[-1]["host"] == "127.0.0.1"
    assert calls[-1]["allow_non_local"] is False
    assert "warning" not in err.lower()
    assert "http://127.0.0.1:9999/" in out

    assert web_app.cmd_web(argparse.Namespace(port=8765, host="0.0.0.0")) == 0
    out, err = capsys.readouterr()
    assert calls[-1]["host"] == "0.0.0.0"
    assert calls[-1]["allow_non_local"] is True
    assert "warning" in err.lower()
    assert "http://0.0.0.0:9999/" in out

    # Binding failure is reported without a traceback.
    def failing_make_server(**kwargs):
        raise OSError("address already in use")

    monkeypatch.setattr(web_app, "make_server", failing_make_server)
    assert web_app.cmd_web(argparse.Namespace(port=8765, host=None)) == 1
    _, err = capsys.readouterr()
    assert "address already in use" in err
    assert "Traceback" not in err


def test_make_server_allow_non_local_binds_when_explicit(tmp_path: Path, db: Db) -> None:
    # Explicit permission is honoured (port 0 avoids a fixed port).
    server = make_server(port=0, host="0.0.0.0", db=db, project=tmp_path, allow_non_local=True)
    try:
        assert server.server_address[1] > 0
    finally:
        server.server_close()


def test_module_exports() -> None:
    assert web_pkg.make_server is make_server
    assert web_pkg.register is register


def test_rejects_foreign_host_header_dns_rebinding(tmp_path, monkeypatch):
    import http.client
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    from hub.web.app import make_server
    import threading
    server = make_server(port=0, db=None, project=None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        for host, want in ((f"evil.example:{port}", 403), (f"127.0.0.1:{port}", 200), (f"localhost:{port}", 200)):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/", headers={"Host": host})
            assert c.getresponse().status == want, host
            c.close()
    finally:
        server.shutdown()
        server.server_close()
