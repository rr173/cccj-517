# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Middleware that resolves the target workspace *before* authentication.

The :class:`~wsgidav.migration.router.WorkspaceRouter` is the innermost WSGI
application, but the HTTP authenticator runs further out and already needs to
know which workspace (and therefore which account table and realm) applies to
the request. :class:`WorkspaceResolverMiddleware` performs only the route
lookup up-front and stores the result in ``environ``; the router reuses that
resolution later instead of doing it twice.
"""

from wsgidav import util
from wsgidav.dav_error import HTTP_NOT_FOUND, DAVError
from wsgidav.mw.base_mw import BaseMiddleware

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


class WorkspaceResolverMiddleware(BaseMiddleware):
    """Inject the routed workspace into ``environ`` before auth runs.

    Requests that do not match any configured route are answered with 404
    here, before authentication: there is no workspace that could possibly
    authenticate them, so demanding credentials would be misleading.
    """

    def __init__(self, wsgidav_app, next_app, config):
        super().__init__(wsgidav_app, next_app, config)
        self.router = wsgidav_app.workspace_router

    def __call__(self, environ, start_response):
        key, workspace = self.router.resolve(environ)
        if workspace is None:
            err = DAVError(
                HTTP_NOT_FOUND, "No workspace route matches this request"
            )
            return util.send_status_response(environ, start_response, err)
        environ["wsgidav.migration.route"] = key
        environ["wsgidav.migration.workspace"] = workspace
        environ["wsgidav.provider"] = workspace.provider
        return self.next_app(environ, start_response)
