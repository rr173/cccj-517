# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Domain controller that authenticates against the workspace resolved by the
:class:`~wsgidav.migration.router.WorkspaceRouter`.

Two workspaces may define the same account names (e.g. both have an
``editor`` user): they are still independent because the credentials are
looked up on the workspace that serves the request, not in a global table.
The realm is derived from the workspace name, so digest authentication
challenges also stay workspace-scoped.
"""

from wsgidav import util
from wsgidav.dc.base_dc import BaseDomainController

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


class WorkspaceDomainController(BaseDomainController):
    """Authenticate requests using the resolved workspace's account table."""

    def __init__(self, wsgidav_app, config):
        super().__init__(wsgidav_app, config)
        # The router registers itself on the app during gateway construction.
        self.router = getattr(wsgidav_app, "workspace_router", None)

    def __str__(self):
        return "WorkspaceDomainController()"

    def _workspace(self, environ):
        if environ is None:
            return None
        return environ.get("wsgidav.migration.workspace")

    def get_domain_realm(self, path_info, environ):
        workspace = self._workspace(environ)
        if workspace is not None:
            return f"/{workspace.name}"
        # Startup probes (environ is None) or requests that the router could
        # not resolve: use a stable default realm.
        return "/workspace"

    def require_authentication(self, realm, environ):
        workspace = self._workspace(environ)
        if workspace is None:
            # Unknown route: demand auth, the router will later answer 404.
            return True
        # ``users=True`` means anonymous access for this workspace.
        return workspace.users is not True

    def basic_auth_user(self, realm, user_name, password, environ):
        workspace = self._workspace(environ)
        if workspace is None or not isinstance(workspace.users, dict):
            return False
        user = workspace.users.get(user_name)
        if user is not None and password == user.get("password"):
            environ["wsgidav.auth.roles"] = tuple(user.get("roles", []) or [])
            return True
        return False

    def supports_http_digest_auth(self):
        return True

    def digest_auth_user(self, realm, user_name, environ):
        workspace = self._workspace(environ)
        if workspace is None or not isinstance(workspace.users, dict):
            return False
        user = workspace.users.get(user_name)
        if user is None:
            return False
        environ["wsgidav.auth.roles"] = tuple(user.get("roles", []) or [])
        return self._compute_http_digest_a1(
            realm, user_name, user.get("password")
        )
