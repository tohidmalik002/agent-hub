"""Read-only local web dashboard."""
from __future__ import annotations

from .app import HubHTTPServer, cmd_web, make_server, register

__all__ = ["HubHTTPServer", "cmd_web", "make_server", "register"]
