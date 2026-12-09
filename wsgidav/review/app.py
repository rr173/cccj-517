# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Assemble the review-draft enabled WsgiDAV application.

:func:`build_review_app` creates

* a :class:`~wsgidav.review.manager.ReviewManager` rooted at the configured
  persistent directory (``<state_root>/live`` is the editor share),
* the atomic-write editor provider at the original ``/`` WebDAV share,
* the read-only draft provider at the ``/drafts`` share,
* the standard WsgiDAV middleware stack (CORS, error printer, shared HTTP
  authentication, directory browser, request resolver),
* the JSON management API as an outermost WSGI dispatcher, reachable on the
  same port under ``/__review`` (and aliases),
* several draft URL aliases (``/review/<id>/...``, ``/draft/<id>/...``,
  ``/review-drafts/<id>/...``) rewritten to the canonical ``/drafts`` route.

The returned :class:`ReviewServerApp` is a plain WSGI application ready for
``cheroot``/``wsgiref``/WebTest.
"""

import copy
import os

from wsgidav.review.admin import ADMIN_PREFIXES, ReviewAdminApp
from wsgidav.review.draft_provider import DraftShareProvider
from wsgidav.review.live_provider import ReviewLiveProvider
from wsgidav.review.manager import ReviewManager
from wsgidav.wsgidav_app import WsgiDAVApp

__docformat__ = "reStructuredText"

#: Virtual URL prefixes that expose the read-only draft tree.  The canonical
#: one is ``/drafts``; the others are convenience aliases.
DRAFT_PREFIX_ALIASES = (
    "/review-drafts",
    "/reviews",
    "/review",
    "/snapshots",
    "/versions",
    "/draft",
)

DEFAULT_STATE_ROOT = os.path.join(os.getcwd(), "review-data")


class ReviewServerApp:
    """Top-level WSGI dispatcher: admin API + draft aliases + WsgiDAV stack."""

    def __init__(self, wsgidav_app, admin_app, manager, *, draft_aliases=DRAFT_PREFIX_ALIASES):
        self.wsgidav_app = wsgidav_app
        self.admin_app = admin_app
        self.manager = manager
        self.draft_aliases = tuple(draft_aliases)

    def _is_admin_path(self, path):
        for prefix in ADMIN_PREFIXES:
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    def _rewrite_draft_alias(self, environ, path):
        for alias in self.draft_aliases:
            if path == alias or path.startswith(alias + "/"):
                rest = path[len(alias):]
                environ["PATH_INFO"] = "/drafts" + rest
                return True
        return False

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/") or "/"
        if not isinstance(path, str):
            path = str(path)

        if self._is_admin_path(path):
            return self.admin_app(environ, start_response)

        self._rewrite_draft_alias(environ, path)
        return self.wsgidav_app(environ, start_response)

    # -- lifecycle ---------------------------------------------------------

    def shutdown(self):
        self.manager.shutdown()


def _build_user_mapping(users, existing_mapping):
    """Build SimpleDomainController user_mapping from review.users."""
    if existing_mapping:
        return existing_mapping
    if not users:
        # No accounts configured: the share is anonymous (the operator may
        # still protect the admin API with a token or run behind a proxy).
        return {"*": True}
    mapping = {}
    for name, spec in users.items():
        if isinstance(spec, dict):
            mapping[name] = {
                "password": str(spec.get("password", "")),
                "roles": list(spec.get("roles") or []),
            }
        else:  # pragma: no cover - tolerant shorthand
            mapping[name] = {"password": str(spec), "roles": []}
    return {"*": mapping}


def build_review_app(config=None, *, manager=None):
    """Build the complete review-draft WSGI application from a config mapping.

    The config may contain a ``review`` section::

        review:
          state_root: /var/lib/wsgidav-review   # dedicated persistent dir
          admin_token: "secret"                 # optional bearer token
          admin_users: [admin]                  # extra basic-admin names
          gc_auto_resume: true
          users:                                # shared WebDAV accounts
            editor:   {password: pw, roles: [editor]}
            reviewer: {password: pw, roles: [reviewer]}
            admin:    {password: pw, roles: [admin]}

    All other top-level keys are passed to :class:`WsgiDAVApp` (standard
    WsgiDAV configuration: ``http_authenticator``, ``dir_browser``, ...).
    """
    config = copy.deepcopy(config or {})
    review_conf = config.pop("review", None) or {}

    state_root = (
        review_conf.get("state_root")
        or os.environ.get("REVIEW_STATE_ROOT")
        or DEFAULT_STATE_ROOT
    )
    state_root = os.path.abspath(os.path.expanduser(str(state_root)))

    users = review_conf.get("users") or {}
    admin_token = review_conf.get("admin_token") or ""
    admin_users = review_conf.get("admin_users") or []
    gc_auto_resume = bool(review_conf.get("gc_auto_resume", True))
    gc_batch_size = int(review_conf.get("gc_batch_size", 64))

    if manager is None:
        manager = ReviewManager(
            state_root,
            users=users,
            admin_token=admin_token,
            gc_auto_resume=gc_auto_resume,
            gc_batch_size=gc_batch_size,
        )
    else:
        # A shared manager (tests/CLI) still gets the configured accounts for
        # the admin app's basic-auth checks.
        if users:
            manager.users = users
        if admin_token:
            manager.admin_token = admin_token

    live_provider = ReviewLiveProvider(
        manager.live_dir,
        manager,
        readonly=bool(review_conf.get("live_readonly", False)),
        fs_opts=config.get("fs_dav_provider") or {},
    )
    draft_provider = DraftShareProvider(manager)

    # Build the WsgiDAV config: force our two shares and shared auth accounts,
    # while letting the YAML/config override anything else.
    wsgidav_config = config
    wsgidav_config.setdefault("provider_mapping", {})
    # Our providers own these shares; remove any conflicting static mapping.
    wsgidav_config["provider_mapping"] = {
        "/": live_provider,
        "/drafts": draft_provider,
    }

    auth_conf = wsgidav_config.setdefault("http_authenticator", {})
    auth_conf.setdefault("domain_controller", None)
    auth_conf.setdefault("accept_basic", True)
    auth_conf.setdefault("accept_digest", False)
    auth_conf.setdefault("default_to_digest", False)

    simple_dc = wsgidav_config.setdefault("simple_dc", {})
    simple_dc["user_mapping"] = _build_user_mapping(
        users, simple_dc.get("user_mapping")
    )

    # Keep the stock middleware stack unless explicitly customized.
    wsgidav_config.setdefault("middleware_stack", None)
    if wsgidav_config.get("middleware_stack") is None:
        wsgidav_config.pop("middleware_stack", None)
        from wsgidav.default_conf import DEFAULT_CONFIG

        wsgidav_config["middleware_stack"] = copy.deepcopy(
            DEFAULT_CONFIG["middleware_stack"]
        )

    wsgidav_config.setdefault("verbose", review_conf.get("verbose", 2))
    logging_conf = wsgidav_config.setdefault("logging", {})
    if "enable" not in logging_conf:
        logging_conf["enable"] = False  # library/embedded usage: no root reconfig

    wsgidav_app = WsgiDAVApp(wsgidav_config)
    admin_app = ReviewAdminApp(
        manager, admin_token=admin_token, admin_users=admin_users
    )
    return ReviewServerApp(wsgidav_app, admin_app, manager)
