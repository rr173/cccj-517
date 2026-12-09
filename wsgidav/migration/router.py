# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Route requests to :class:`~wsgidav.migration.workspace.Workspace` instances.

The router is the piece that makes an online migration possible without any
client-visible URL change. Every route maps an *external address* (a virtual
host and/or URL prefix, optionally forced via an HTTP header) to the
workspace that currently backs it. A migration only changes this mapping:
the swap from the source workspace to the target workspace happens in one
atomic dictionary assignment, so an incoming request is always handled by
exactly one consistent backend -- there is no window in which a request can
fall between the two.

The router deliberately does not replace the rest of the WsgiDAV stack:
authentication, error handling, directory browsing and the request resolver
run unchanged. It simply injects, for each request:

* ``environ["wsgidav.provider"]`` -- the workspace's DAV provider (which
  carries the workspace-private lock manager),
* ``environ["wsgidav.migration.workspace"]`` -- the resolved workspace, used
  by the workspace domain controller for authentication and by the router
  itself for in-flight request accounting.
"""

import threading

from wsgidav import util
from wsgidav.dav_error import HTTP_NOT_FOUND, DAVError
from wsgidav.migration.workspace import WRITE_METHODS
from wsgidav.request_resolver import RequestResolver
from wsgidav.request_server import RequestServer

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


class WorkspaceRouter:
    """WSGI application dispatching requests to the current workspace of a route.

    Args:
        routes (dict): initial ``{route_key: Workspace}`` mapping. A route key
            is a tuple ``(host, prefix)``; ``host`` may be ``"*"`` to match
            every host and ``prefix`` ``"/"`` for the root.
        route_header (str | None): optional HTTP header whose value selects a
            route key, which is convenient for test setups and for reverse
            proxies that front several external addresses.
    """

    def __init__(self, routes=None, *, route_header=None):
        self._lock = threading.RLock()
        # {(host, prefix): Workspace}
        self._routes = {self._norm_key(k): ws for k, ws in (routes or {}).items()}
        # {route_key: {"current": Workspace, "detached": [Workspace, ...]}}
        self._history = {
            key: {"current": ws, "detached": []}
            for key, ws in self._routes.items()
        }
        self.route_header = route_header
        self._resolver = _WorkspaceRequestResolver(self)
        # Per-route cutover gates: while a route is draining, mutating
        # requests wait (they are never rejected) and re-resolve the backend
        # once the atomic swap completed.
        self._route_gates = {
            key: {"draining": False, "cond": threading.Condition()}
            for key in self._routes
        }

    def _gate(self, key):
        # setdefault is atomic under the GIL; gates are otherwise accessed
        # only while their own condition variable is held.
        return self._route_gates.setdefault(
            key, {"draining": False, "cond": threading.Condition()}
        )

    def begin_route_drain(self, key):
        """Start draining mutating requests for a route."""
        key = self._norm_key(key)
        gate = self._gate(key)
        with gate["cond"]:
            gate["draining"] = True

    def end_route_drain(self, key):
        """Release the route gate; waiting mutating requests may proceed."""
        key = self._norm_key(key)
        gate = self._gate(key)
        with gate["cond"]:
            gate["draining"] = False
            gate["cond"].notify_all()

    def gate_route_request(self, key, is_write):
        """Block a mutating request while its route is being cut over."""
        if not is_write:
            return
        key = self._norm_key(key)
        gate = self._gate(key)
        with gate["cond"]:
            while gate["draining"]:
                gate["cond"].wait()

    # -- route management --------------------------------------------------

    def add_route(self, key, workspace):
        """Register ``workspace`` under route ``key``."""
        key = self._norm_key(key)
        with self._lock:
            if key in self._routes:
                raise ValueError(f"Route {key!r} is already registered")
            self._routes[key] = workspace
            self._history[key] = {"current": workspace, "detached": []}
            self._gate(key)
            _logger.info("Route %r -> workspace %r", key, workspace.name)

    def swap_route(self, key, old_workspace, new_workspace):
        """Atomically point ``key`` from ``old_workspace`` to ``new_workspace``.

        The mapping change is a single assignment under a lock; requests that
        already resolved ``old_workspace`` finish against it, every request
        resolving afterwards runs on ``new_workspace``.
        """
        key = self._norm_key(key)
        with self._lock:
            current = self._routes.get(key)
            if current is not old_workspace:
                raise RuntimeError(
                    f"Cannot swap route {key!r}: current backend is "
                    f"{current!r}, expected {old_workspace!r}"
                )
            self._routes[key] = new_workspace
            entry = self._history.setdefault(
                key, {"current": new_workspace, "detached": []}
            )
            entry["current"] = new_workspace
            if current not in entry["detached"]:
                entry["detached"].append(current)
            _logger.info(
                "Route %r hot-swapped: %r -> %r",
                key,
                old_workspace.name,
                new_workspace.name,
            )

    def detach_workspace(self, key, workspace):
        """Forget a detached workspace once a migration is fully completed."""
        key = self._norm_key(key)
        with self._lock:
            entry = self._history.get(key)
            if entry and workspace in entry["detached"]:
                entry["detached"].remove(workspace)
            try:
                workspace.close()
            except Exception:
                _logger.exception("Error while closing detached workspace")

    def get_workspace(self, key):
        with self._lock:
            return self._routes.get(self._norm_key(key))

    def current_routes(self):
        """Return a snapshot ``{route_key: workspace_name}``."""
        with self._lock:
            return {key: ws.name for key, ws in self._routes.items()}

    def reload(self, routes):
        """Atomically replace the whole routing table (hot reload)."""
        normalized = {self._norm_key(k): ws for k, ws in routes.items()}
        with self._lock:
            self._routes = normalized
            for key, ws in normalized.items():
                self._history.setdefault(
                    key, {"current": ws, "detached": []}
                )["current"] = ws
            _logger.info(
                "Routing table hot-reloaded: %s",
                {k: ws.name for k, ws in normalized.items()},
            )

    # -- request resolution ------------------------------------------------

    @staticmethod
    def _norm_key(key):
        if isinstance(key, str):
            return ("*", key if key.startswith("/") else "/" + key)
        host, prefix = key
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        return (host.lower() if host else "*", prefix)

    def _match_route(self, environ):
        """Find the most specific route matching the request.

        Selection order:
        1. the explicit ``route_header`` (if configured and present),
        2. host + longest URL prefix,
        3. wildcard host (``"*"``) + longest URL prefix.
        """
        host = (
            environ.get("HTTP_HOST") or environ.get("SERVER_NAME") or ""
        ).split(":")[0].lower()
        path = environ.get("PATH_INFO", "/") or "/"

        if self.route_header:
            header = "HTTP_" + self.route_header.upper().replace("-", "_")
            forced = environ.get(header)
            if forced:
                key = self._norm_key((forced, "/"))
                with self._lock:
                    if key in self._routes:
                        return key, self._routes[key]

        candidates = []
        with self._lock:
            for (route_host, prefix), ws in self._routes.items():
                # A host-specific route only matches its own host; wildcard
                # routes match every host.
                if route_host != "*" and route_host != host:
                    continue
                if path == prefix or path.startswith(
                    prefix if prefix.endswith("/") else prefix + "/"
                ):
                    host_match = 0 if route_host == "*" else 1
                    candidates.append((host_match, len(prefix), (route_host, prefix), ws))

        if not candidates:
            return None, None
        # Prefer exact host over wildcard, then the longest prefix.
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, key, ws = candidates[0]
        return key, ws

    # -- WSGI --------------------------------------------------------------

    def resolve(self, environ):
        """Resolve the request to a route and its current workspace.

        Mutating requests block while the matched route is draining; once the
        cutover swapped the backend they re-resolve, so they always run on the
        workspace that currently owns the route. Read requests never block.
        """
        method = environ.get("REQUEST_METHOD", "GET").upper()
        is_write = method in WRITE_METHODS
        key, workspace = self._match_route(environ)
        if workspace is None:
            return None, None
        if is_write:
            # Wait outside the routing lock; the cutover releases this gate
            # after the atomic swap. Re-resolve afterwards.
            self.gate_route_request(key, True)
            key, workspace = self._match_route(environ)
        return key, workspace

    def __call__(self, environ, start_response):
        # The outer WorkspaceResolverMiddleware already performed the (possibly
        # gated) resolution so authentication could see the workspace.
        workspace = environ.get("wsgidav.migration.workspace")
        key = environ.get("wsgidav.migration.route")
        if workspace is None or key is None:
            key, workspace = self.resolve(environ)
        if workspace is None:
            err = DAVError(HTTP_NOT_FOUND, "No workspace route matches this request")
            return util.send_status_response(environ, start_response, err)

        method = environ.get("REQUEST_METHOD", "GET").upper()
        is_write = method in WRITE_METHODS

        workspace.begin_request(is_write=is_write)
        environ["wsgidav.migration.route"] = key
        environ["wsgidav.migration.workspace"] = workspace
        # The standard WsgiDAV stack resolves the provider from environ.
        environ["wsgidav.provider"] = workspace.provider
        try:
            # The standard resolver (and therefore RequestServer) runs with
            # the workspace provider we just injected; its asterisk/root
            # OPTIONS handling keeps working unchanged.
            app_iter = self._resolver(environ, start_response)
            yield from app_iter
            if hasattr(app_iter, "close"):
                app_iter.close()
        finally:
            workspace.end_request(is_write=is_write)


class _WorkspaceRequestResolver(RequestResolver):
    """RequestResolver variant that never overrides the injected provider."""

    def __init__(self, router):
        # Bypass RequestResolver.__init__ requirements (no wsgidav_app needed)
        self.router = router
        self.next_app = None
        self.verbose = 3

    def __call__(self, environ, start_response):
        provider = environ["wsgidav.provider"]
        path = environ["PATH_INFO"]
        config = environ["wsgidav.config"]
        hotfixes = util.get_dict_value(config, "hotfixes", as_dict=True)

        is_asterisk_options = (
            environ["REQUEST_METHOD"] == "OPTIONS" and path == "*"
        )
        if path == "/":
            if hotfixes.get("treat_root_options_as_asterisk"):
                is_asterisk_options = True

        if is_asterisk_options:
            dav_compliance_level = "1,2"
            if (
                provider is None
                or provider.is_readonly()
                or provider.lock_manager is None
            ):
                dav_compliance_level = "1"
            headers = [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", "0"),
                ("DAV", dav_compliance_level),
                ("Date", util.get_rfc1123_time()),
            ]
            if config.get("add_header_MS_Author_Via", False):
                headers.append(("MS-Author-Via", "DAV"))
            start_response("200 OK", headers)
            yield b""
            return

        if provider is None:
            raise DAVError(
                HTTP_NOT_FOUND, f"Could not find resource provider for {path!r}"
            )

        app = RequestServer(provider)
        app_iter = app(environ, start_response)
        yield from app_iter
        if hasattr(app_iter, "close"):
            app_iter.close()
