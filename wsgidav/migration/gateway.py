# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Gateway WSGI application hosting multiple migratable workspaces.

:class:`MigrationGateway` is a standalone WSGI application that reuses the
standard WsgiDAV middleware stack (CORS, error printer, HTTP authentication,
directory browser) but terminates the stack on a
:class:`~wsgidav.migration.router.WorkspaceRouter` instead of the share-based
request resolver.

The gateway

* owns the router and exposes it as ``self.workspace_router`` (so the
  workspace domain controller and the migration manager can reach it),
* keeps a registry of named
  :class:`~wsgidav.migration.workspace.Workspace` objects and the routes that
  point at them,
* offers a small, thread-safe management API to create workspaces, register
  routes, hot-reload the routing table and run migrations.

Two workspaces always stay fully isolated: they keep their own file storage,
their own lock tables and their own accounts, even when relative paths and
account names are identical.
"""

import copy
import inspect
import os
import platform
import threading
import time
from urllib.parse import unquote

from wsgidav import __version__, util
from wsgidav.dav_error import DAVError
from wsgidav.default_conf import DEFAULT_CONFIG
from wsgidav.dir_browser import WsgiDavDirBrowser
from wsgidav.error_printer import ErrorPrinter
from wsgidav.http_authenticator import HTTPAuthenticator
from wsgidav.migration.dc import WorkspaceDomainController
from wsgidav.migration.manager import MigrationManager
from wsgidav.migration.mw_resolver import WorkspaceResolverMiddleware
from wsgidav.migration.router import WorkspaceRouter
from wsgidav.migration.workspace import Workspace
from wsgidav.mw.cors import Cors
from wsgidav.prop_man.property_manager import PropertyManager
from wsgidav.request_resolver import RequestResolver
from wsgidav.wsgidav_app import _check_config

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


#: Lean middleware stack for the gateway: the workspace router replaces the
#: default RequestResolver as the innermost application.
DEFAULT_GATEWAY_CONFIG = {
    "provider_mapping": {},
    "http_authenticator": {
        "domain_controller": WorkspaceDomainController,
        "accept_basic": True,
        "accept_digest": False,
        "default_to_digest": False,
    },
    "middleware_stack": [
        WorkspaceResolverMiddleware,
        Cors,
        ErrorPrinter,
        HTTPAuthenticator,
        WsgiDavDirBrowser,
        # NOTE: no RequestResolver -- the WorkspaceRouter terminates the stack
    ],
    "lock_storage": False,
    "property_manager": None,
    "verbose": 2,
    "logging": {"enable_loggers": []},
    "dir_browser": {"enable": False},
}


class MigrationGateway:
    """A WSGI application whose shares are independent, migratable workspaces."""

    def __init__(self, config=None, *, route_header=None):
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        # The middleware stack must be replaced, not concatenated with the
        # default stack (which ends in the share-based RequestResolver).
        gateway_config = copy.deepcopy(DEFAULT_GATEWAY_CONFIG)
        default_stack = gateway_config.pop("middleware_stack")
        util.deep_update(self.config, gateway_config)
        custom_stack = None
        if config:
            custom_stack = config.get("middleware_stack")
            util.deep_update(self.config, copy.deepcopy(config))
        self.config["middleware_stack"] = (
            copy.deepcopy(custom_stack) if custom_stack else default_stack
        )
        config = self.config

        if config["logging"].get("enable") is not False:
            util.init_logging(config)
        self.logger = util._logger

        _check_config(config)
        self.verbose = config.get("verbose", 3)

        hotfixes = util.get_dict_value(config, "hotfixes", as_dict=True)
        self.re_encode_path_info = hotfixes.get("re_encode_path_info", True)
        self.unquote_path_info = hotfixes.get("unquote_path_info", False)

        self.mount_path = config.get("mount_path") or ""

        # The gateway keeps no global lock manager: locks live inside the
        # workspaces. An optional shared property manager is supported.
        self.lock_manager = None
        prop_manager = config.get("property_manager")
        if prop_manager is True:
            prop_manager = PropertyManager()
        self.prop_manager = prop_manager or None

        self._gateway_lock = threading.RLock()
        self.workspace_router = WorkspaceRouter(route_header=route_header)
        self._workspaces = {}
        self._migrations = {}
        # Minimal provider map for middleware that expects one (e.g. the
        # directory browser registers its read-only asset share here).
        self.provider_map = {}
        self.sorted_share_list = []

        self.http_authenticator = None
        self._build_application(config)

        _logger.info(
            "MigrationGateway WsgiDAV/%s Python/%s %s",
            __version__,
            util.PYTHON_VERSION,
            platform.platform(aliased=True),
        )

    # -- application stack -------------------------------------------------

    def _build_application(self, config):
        # Innermost app is the router. Mirror WsgiDAVApp semantics: the first
        # middleware in the configured list must run first (outermost), so the
        # list is traversed in reverse while wrapping.
        self.application = self.workspace_router
        mw_list = []
        for mw in reversed(config.get("middleware_stack", [])):
            if inspect.isclass(mw) and issubclass(mw, RequestResolver):
                continue
            if isinstance(mw, str) and mw.endswith("request_resolver.RequestResolver"):
                continue
            if util.is_basestring(mw):
                app_class = util.dynamic_import_class(mw)
                app = app_class(self, self.application, config)
            elif type(mw) is dict:
                app = util.dynamic_instantiate_class_from_opts(
                    mw, expand={"${application}": self.application}
                )
            elif inspect.isclass(mw):
                app = mw(self, self.application, config)
            else:
                app = mw
            if isinstance(app, HTTPAuthenticator):
                self.http_authenticator = app
            if app and callable(getattr(app, "is_disabled", None)) and app.is_disabled():
                _logger.warning("App %s.is_disabled() returned True: skipping.", app)
                continue
            if app:
                mw_list.append(app)
                self.application = app
        if self.verbose >= 4:
            _logger.info("Gateway middleware stack:")
            for mw in reversed(mw_list):
                _logger.info("  - %s", mw)

    # -- share/provider hooks used by stock middleware --------------------

    def add_provider(self, share, provider, *, readonly=False):
        """Allow stock middleware (dir browser) to register helper providers."""
        share = "/" + share.strip("/")
        if not isinstance(provider, str):
            if hasattr(provider, "set_share_path"):
                provider.set_share_path(share)
            self.provider_map[share] = provider
            self.sorted_share_list = sorted(
                [s.lower() for s in self.provider_map.keys()], key=len, reverse=True
            )
            return provider
        # String helper providers are only used by the dir browser assets.
        from wsgidav.fs_dav_provider import FilesystemProvider

        fs_opts = self.config.get("fs_dav_provider") or {}
        provider = FilesystemProvider(
            util.fix_path(provider, self.config), readonly=True, fs_opts=fs_opts
        )
        provider.set_share_path(share)
        self.provider_map[share] = provider
        self.sorted_share_list = sorted(
            [s.lower() for s in self.provider_map.keys()], key=len, reverse=True
        )
        return provider

    def resolve_provider(self, path):
        # The router performs the real per-request resolution; middleware
        # startup probes (domain controller anonymous checks) only use this on
        # helper shares such as the dir-browser assets.
        lower_path = path.lower()
        for share in self.sorted_share_list:
            if share == "/" or lower_path == share or lower_path.startswith(share + "/"):
                return share, self.provider_map.get(share)
        return None, None

    # -- workspace management ----------------------------------------------

    def register_workspace(self, workspace):
        """Add an existing :class:`Workspace` to the gateway."""
        with self._gateway_lock:
            if workspace.name in self._workspaces:
                raise ValueError(f"Workspace {workspace.name!r} already registered")
            if self.prop_manager is not None:
                workspace.provider.set_prop_manager(self.prop_manager)
            self._workspaces[workspace.name] = workspace
            _logger.info(
                "Registered workspace %r at %r", workspace.name, workspace.root_folder
            )
            return workspace

    def create_workspace(self, name, root_folder, *, users=True, readonly=False):
        """Create a workspace backed by a freshly ensured directory."""
        os.makedirs(root_folder, exist_ok=True)
        workspace = Workspace(
            name,
            root_folder,
            users=users,
            readonly=readonly,
            fs_opts=self.config.get("fs_dav_provider") or {},
        )
        return self.register_workspace(workspace)

    def get_workspace(self, name):
        return self._workspaces.get(name)

    def list_workspaces(self):
        return sorted(self._workspaces.keys())

    def add_route(self, key, workspace):
        self.workspace_router.add_route(key, workspace)

    def reload_routes(self, routes):
        """Hot-reload the full routing table without dropping any request."""
        resolved = {}
        for key, workspace_name in routes.items():
            ws = self._workspaces.get(workspace_name)
            if ws is None:
                raise ValueError(f"Unknown workspace {workspace_name!r}")
            resolved[key] = ws
        self.workspace_router.reload(resolved)

    # -- migration API -----------------------------------------------------

    def migrate(self, route, source_name, target_name):
        """Create and remember a :class:`MigrationManager` for a route."""
        with self._gateway_lock:
            source = self._workspaces[source_name]
            target = self._workspaces[target_name]
            manager = MigrationManager(
                self.workspace_router, self._norm_route(route), source, target
            )
            self._migrations[route] = manager
            return manager

    def get_migration(self, route):
        return self._migrations.get(route)

    def list_migrations(self):
        return {route: mgr.info() for route, mgr in self._migrations.items()}

    @staticmethod
    def _norm_route(route):
        if isinstance(route, str):
            return ("*", route if route.startswith("/") else "/" + route)
        host, prefix = route
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        return (host.lower() if host else "*", prefix)

    # -- WSGI --------------------------------------------------------------

    def __call__(self, environ, start_response):
        path = environ["PATH_INFO"]

        if self.re_encode_path_info:
            path = environ["PATH_INFO"] = util.re_encode_wsgi(path)
        if self.unquote_path_info:
            path = unquote(environ["PATH_INFO"])
        if not util.is_str(path):
            path = util.to_str(path)

        if path != "*":
            try:
                path = environ["PATH_INFO"] = util.normalize_path(path)
            except DAVError as e:
                return util.send_status_response(environ, start_response, e)

        environ["wsgidav.app"] = self
        environ["wsgidav.config"] = self.config
        environ["wsgidav.verbose"] = self.verbose
        environ.setdefault("wsgidav.provider", None)

        start_time = time.time()

        def _start_response_wrapper(status, response_headers, exc_info=None):
            header_dict = {}
            for header, value in response_headers:
                header_dict[header.lower()] = value
            force_close = False
            status_code = int(status.split(" ", 1)[0])
            content_length_required = (
                environ["REQUEST_METHOD"] != "HEAD"
                and status_code >= 200
                and status_code not in (204, 304)
            )
            if content_length_required and header_dict.get("content-length") in (
                None,
                "",
            ):
                force_close = True

            # Consume request input so the client can always read the response.
            util.read_and_discard_input(environ)
            if util.get_content_length(environ) != 0 and not environ.get(
                "wsgidav.all_input_read"
            ):
                force_close = True
            if force_close and header_dict.get("connection") != "close":
                response_headers.append(("Connection", "close"))

            if self.verbose >= 3:
                user = environ.get("wsgidav.auth.user_name") or "(anonymous)"
                _logger.info(
                    '%s - %s - [%s] "%s %s" -> %s (%.3fs)',
                    environ.get("REMOTE_ADDR", ""),
                    user,
                    util.get_log_time(),
                    environ.get("REQUEST_METHOD"),
                    path,
                    status,
                    time.time() - start_time,
                )
            return start_response(status, response_headers, exc_info)

        app_iter = self.application(environ, _start_response_wrapper)
        try:
            yield from app_iter
        finally:
            if hasattr(app_iter, "close"):
                app_iter.close()


def build_gateway(
    root_dir,
    *,
    workspaces_spec,
    routes,
    route_header=None,
    extra_config=None,
):
    """Convenience factory used by tests and the CLI.

    Args:
        root_dir (str): base directory; relative workspace roots are created
            below it.
        workspaces_spec (dict): ``{name: {"path": ..., "users": ...}}``.
        routes (dict): ``{route_key: workspace_name}``.
        route_header (str | None): header name for forced route selection.
        extra_config (dict | None): additional WsgiDAV configuration.
    """
    gateway = MigrationGateway(extra_config, route_header=route_header)
    for name, spec in workspaces_spec.items():
        path = spec["path"]
        if not os.path.isabs(path):
            path = os.path.join(root_dir, path)
        gateway.create_workspace(
            name,
            path,
            users=spec.get("users", True),
            readonly=spec.get("readonly", False),
        )
    for key, workspace_name in routes.items():
        gateway.add_route(key, gateway.get_workspace(workspace_name))
    return gateway
