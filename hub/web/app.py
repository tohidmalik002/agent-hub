"""Read-only local dashboard for Agent Hub state.

Stdlib only: a ThreadingHTTPServer bound to loopback that serves one static HTML page and a few
JSON endpoints backed by the hub SQLite database and the current project's ``.hub/`` folder.
GET only; any other method returns 405. No auth, so non-local binds are refused unless allowed
explicitly (the CLI warns when ``--host`` is passed).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from ..db import Db, Event, Instance
from ..hubwrite import Entry, list_entries
from ..worker import find_project_root

logger = logging.getLogger(__name__)

_STATIC_INDEX = Path(__file__).with_name("static") / "index.html"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MAX_LIMIT = 500


class _BadRequest(Exception):
    """A client error that is safe to show as the JSON error message."""


class HubHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying the hub db, project folder and static page path."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        db: Db,
        project: Path | None,
        static_index: Path,
        owns_db: bool,
    ) -> None:
        self.db = db
        self.project = project
        self.static_index = static_index
        self._owns_db = owns_db
        super().__init__(address, handler)

    def server_close(self) -> None:
        super().server_close()
        if self._owns_db:
            self.db.close()
            self._owns_db = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.exception("web request error from %s", client_address)


def _is_local_host(host: str) -> bool:
    return host in _LOCAL_HOSTS


def _project_root(server: HubHTTPServer) -> Path | None:
    if server.project is not None:
        return server.project
    return find_project_root(Path.cwd())


def _instance_json(inst: Instance) -> dict[str, Any]:
    return {
        "id": inst.id,
        "persona": inst.persona,
        "group": inst.group,
        "node": inst.node,
        "harness": inst.harness,
        "model": inst.model,
        "session_id": inst.session_id,
        "thread_id": inst.thread_id,
        "workdir": inst.workdir,
        "state": inst.state,
        "created": inst.created.isoformat(),
        "updated": inst.updated.isoformat(),
    }


def _event_json(event: Event) -> dict[str, Any]:
    return {
        "id": event.id,
        "at": event.at.isoformat(),
        "kind": event.kind,
        "instance": event.instance,
        "data": event.data,
    }


def _journal_json(entry: Entry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "title": entry.title,
        "created": entry.created.isoformat(),
        "tags": list(entry.tags),
    }


def _query_int(query: dict[str, list[str]], name: str, default: int, *, minimum: int = 0) -> int:
    values = query.get(name)
    if not values or values[0] == "":
        return default
    try:
        value = int(values[0])
    except ValueError:
        raise _BadRequest(f"invalid {name}: expected an integer") from None
    if value < minimum:
        raise _BadRequest(f"invalid {name}: must be >= {minimum}")
    return value


class _Handler(BaseHTTPRequestHandler):
    server: HubHTTPServer
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("web: " + fmt, *args)

    def __getattr__(self, name: str) -> Any:
        # Any HTTP method other than GET (POST, PUT, DELETE, ...) gets a JSON 405.
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def _host_allowed(self) -> bool:
        """DNS-rebinding guard: on a loopback bind, only answer requests addressed to a loopback name."""
        bound = self.server.server_address[0]
        if not _is_local_host(str(bound)):
            return True  # explicit non-local bind (--host): the owner chose to expose it
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name = host[1:host.find("]")] if "]" in host else host
        else:
            name = host.rsplit(":", 1)[0] if ":" in host else host
        return name in ("127.0.0.1", "localhost", "::1")

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send_json(403, {"error": "forbidden host"})
            return
        try:
            self._route_get()
        except _BadRequest as e:
            self._send_json(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logger.exception("web: request failed")
            try:
                self._send_json(500, {"error": "internal error"})
            except OSError:
                pass

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"error": "method not allowed"}, headers={"Allow": "GET"})

    def _send_bytes(self, status: int, body: bytes, content_type: str, *,
                    headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any, *,
                   headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", headers=headers)

    def _route_get(self) -> None:
        server = cast(HubHTTPServer, self.server)
        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query, keep_blank_values=True)

        if path == "/":
            html = server.static_index.read_bytes()
            self._send_bytes(200, html, "text/html; charset=utf-8")
            return

        if path == "/api/instances":
            self._send_json(200, [_instance_json(i) for i in server.db.instances()])
            return

        if path == "/api/events":
            since = _query_int(query, "since", 0, minimum=0)
            limit = min(_query_int(query, "limit", 200, minimum=0), _MAX_LIMIT)
            self._send_json(200, [_event_json(e) for e in server.db.events(since_id=since, limit=limit)])
            return

        if path == "/api/state":
            root = _project_root(server)
            if root is None:
                self._send_json(200, {"project": None, "state": ""})
                return
            state_path = root / ".hub" / "state.md"
            try:
                text = state_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            self._send_json(200, {"project": root.resolve().name, "state": text})
            return

        if path == "/api/journal":
            limit = min(_query_int(query, "limit", 20, minimum=0), _MAX_LIMIT)
            root = _project_root(server)
            entries = list_entries(root / ".hub", "journal")[:limit] if root is not None else []
            self._send_json(200, [_journal_json(e) for e in entries])
            return

        self._send_json(404, {"error": "not found"})


def make_server(
    *,
    port: int = 8765,
    host: str = "127.0.0.1",
    db: Db | None = None,
    project: Path | None = None,
    allow_non_local: bool = False,
) -> HubHTTPServer:
    """Create (but don't start) the read-only dashboard server.

    Binds loopback only unless ``allow_non_local=True`` (the CLI sets that only when ``--host``
    is passed explicitly, and warns). Uses ``db`` when given, otherwise opens the default hub db
    (``HUB_HOME``); an owned db is closed by ``server_close()``.
    """
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host must be a non-empty string")
    host = host.strip()
    if not _is_local_host(host) and not allow_non_local:
        raise ValueError(f"refusing to bind non-local host {host!r}; pass --host explicitly")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError(f"invalid port: {port!r}")
    owns_db = db is None
    actual_db = db if db is not None else Db()
    try:
        return HubHTTPServer(
            (host, port),
            _Handler,
            db=actual_db,
            project=Path(project) if project is not None else None,
            static_index=_STATIC_INDEX,
            owns_db=owns_db,
        )
    except Exception:
        if owns_db:
            actual_db.close()
        raise


def cmd_web(a: argparse.Namespace) -> int:
    """Run the dashboard in the foreground until Ctrl+C."""
    host_arg = a.host
    if host_arg is None:
        host = "127.0.0.1"
        allow_non_local = False
    else:
        host = str(host_arg).strip() or "127.0.0.1"
        allow_non_local = True
        if not _is_local_host(host):
            print(
                f"warning: binding non-local host {host}; the dashboard is read-only but has no auth",
                file=sys.stderr,
            )
    try:
        server = make_server(port=a.port, host=host, allow_non_local=allow_non_local)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Agent Hub dashboard: http://{host}:{server.server_port}/")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the ``web`` subcommand to the hub CLI."""
    p = subparsers.add_parser("web", help="serve the read-only local dashboard")
    p.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    p.add_argument(
        "--host",
        default=None,
        help="bind host (default: 127.0.0.1; any other host warns and needs this flag)",
    )
    p.set_defaults(fn=cmd_web)
