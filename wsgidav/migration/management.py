# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
HTTP management API for the migration gateway.

The endpoints are mounted on a separate WSGI application that is *not* part of
the WebDAV middleware stack, so they never interfere with editor traffic::

    GET  /migration/status                 list workspaces, routes, migrations
    POST /migration/start                  body: {"route": [host, prefix],
                                                  "source": "<workspace>",
                                                  "target": "<workspace>"}
    POST /migration/prepare                body: {"route": ...}
    POST /migration/sync                   body: {"route": ...}
    POST /migration/cutover                body: {"route": ...}
    POST /migration/detach                 body: {"route": ...}
    POST /migration/abort                  body: {"route": ...}
    POST /routes/reload                    body: {"routes": {[host,prefix]: ws}}

A response of ``{"state": "detached"}`` from ``/migration/detach`` is the
operator's signal that the source instance may be shut down.

Access control is intentionally simple: the management app is expected to be
bound to a loopback interface or placed behind an operator-only reverse proxy.
Optionally a bearer token may be configured via ``management_token``.
"""

import json

from wsgidav import util

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


class ManagementApp:
    """Small JSON WSGI application exposing the gateway's migration API."""

    def __init__(self, gateway, *, management_token=None):
        self.gateway = gateway
        self.management_token = management_token

    def _send_json(self, start_response, status, payload):
        body = json.dumps(payload, indent=2).encode("utf-8")
        start_response(
            status,
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]

    def _read_json(self, environ):
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = environ["wsgi.input"].read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/").rstrip("/") or "/"
        method = environ.get("REQUEST_METHOD", "GET")

        if self.management_token:
            presented = environ.get("HTTP_AUTHORIZATION", "")
            if presented != f"Bearer {self.management_token}":
                return self._send_json(
                    start_response, "401 Unauthorized", {"error": "unauthorized"}
                )

        try:
            if method == "GET" and path == "/migration/status":
                return self._send_json(start_response, "200 OK", self._status())
            if method == "POST" and path == "/migration/start":
                return self._start(environ, start_response)
            if method == "POST" and path in (
                "/migration/prepare",
                "/migration/sync",
                "/migration/cutover",
                "/migration/detach",
                "/migration/abort",
            ):
                return self._transition(path.rsplit("/", 1)[-1], environ, start_response)
            if method == "POST" and path == "/routes/reload":
                return self._reload(environ, start_response)
            return self._send_json(
                start_response, "404 Not Found", {"error": "unknown endpoint"}
            )
        except Exception as exc:  # noqa: BLE001
            _logger.exception("Management API error")
            return self._send_json(
                start_response, "400 Bad Request", {"error": str(exc)}
            )

    # -- handlers ----------------------------------------------------------

    def _status(self):
        return {
            "workspaces": self.gateway.list_workspaces(),
            "routes": [
                [list(key), name]
                for key, name in
                self.gateway.workspace_router.current_routes().items()
            ],
            "migrations": self.gateway.list_migrations(),
        }

    def _start(self, environ, start_response):
        body = self._read_json(environ)
        manager = self.gateway.migrate(
            tuple(body["route"]), body["source"], body["target"]
        )
        return self._send_json(start_response, "200 OK", manager.info())

    def _transition(self, name, environ, start_response):
        body = self._read_json(environ)
        manager = self.gateway.get_migration(tuple(body["route"]))
        if manager is None:
            return self._send_json(
                start_response, "404 Not Found",
                {"error": "no migration for route"},
            )
        action = getattr(manager, name)
        return self._send_json(start_response, "200 OK", action())

    def _reload(self, environ, start_response):
        body = self._read_json(environ)
        # JSON cannot carry tuple keys, so routes arrive as a list of
        # [[host, prefix], workspace_name] pairs.
        routes = {
            tuple(route_key): workspace
            for route_key, workspace in body["routes"]
        }
        self.gateway.reload_routes(routes)
        return self._send_json(
            start_response, "200 OK",
            {"routes": [
                [list(key), name]
                for key, name in
                self.gateway.workspace_router.current_routes().items()
            ]},
        )
