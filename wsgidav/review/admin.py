# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""JSON management API for review drafts.

The application is a plain WSGI app (same style as
``wsgidav.migration.management.ManagementApp``) and is mounted by
:class:`wsgidav.review.app.ReviewServerApp` on the main WebDAV port under
several operator-friendly prefixes::

    GET  /__review/status                 overall status + GC state
    POST /__review/seal                   seal current group -> draft number
    GET  /__review/drafts                  list drafts (incl. withdrawn)
    GET  /__review/drafts/<ref>           one draft + its paths
    POST /__review/withdraw               body {"draft_id": "<ref>"}
    POST /__review/drafts/<ref>/withdraw  path-parameter variant
    POST /__review/gc                     start historical reclamation
    GET  /__review/gc                     GC progress / completion state

The same routes are also reachable under ``/review-admin``,
``/admin/review`` and ``/api/review``.

Authentication: a configured bearer ``admin_token`` is accepted, as is HTTP
Basic authentication for a configured user with the ``admin`` role (or a name
listed in ``admin_users``).  When neither token nor users are configured the
API is open, which is convenient for ephemeral loopback/test setups and mirrors
the migration management app's default.
"""

import base64
import hmac
import json
import urllib.parse

from wsgidav import util
from wsgidav.review.manager import DraftUnavailable

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.review.admin")

#: URL prefixes under which the management API is mounted on the main port.
ADMIN_PREFIXES = (
    "/__review",
    "/review-admin",
    "/admin/review",
    "/api/review",
)


class ReviewAdminApp:
    def __init__(self, manager, *, admin_token=None, admin_users=None):
        self.manager = manager
        self.admin_token = admin_token if admin_token is not None else manager.admin_token
        self.admin_users = set(admin_users or [])

    # -- WSGI plumbing ------------------------------------------------------

    def _json_response(self, start_response, status, payload, *, headers=None):
        body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        hdrs = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ]
        if headers:
            hdrs.extend(headers)
        start_response(status, hdrs)
        return [body]

    def _error(self, start_response, code, message, *, status_text=None, headers=None):
        status = f"{code} {status_text or _STATUS_TEXT.get(code, 'Error')}"
        return self._json_response(
            start_response, status, {"ok": False, "error": message}, headers=headers
        )

    def _read_body(self, environ):
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            length = 0
        raw = environ["wsgi.input"].read(length) if length > 0 else b""
        if not raw:
            return {}
        ctype = (environ.get("CONTENT_TYPE") or "").lower()
        if "application/json" in ctype or raw[:1] in (b"{", b"["):
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {"_": data}
            except (ValueError, UnicodeDecodeError):
                return {}
        try:
            parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {k: v[-1] if len(v) == 1 else v for k, v in parsed.items()}
        except UnicodeDecodeError:
            return {}

    def _base_url(self, environ):
        scheme = environ.get("wsgi.url_scheme", "http")
        host = environ.get("HTTP_HOST") or environ.get("SERVER_NAME") or "127.0.0.1"
        return f"{scheme}://{host}"

    def _normalize_path(self, path):
        path = path or "/"
        for prefix in ADMIN_PREFIXES:
            if path == prefix:
                return "/"
            if path.startswith(prefix + "/"):
                return path[len(prefix):] or "/"
        return path

    # -- authentication ----------------------------------------------------

    def _check_auth(self, environ):
        """Return None when authorized, else a (code, message) tuple."""
        token = self.admin_token or ""
        users = self.manager.users or {}
        if not token and not users:
            return None  # open loopback/ephemeral deployment

        auth = environ.get("HTTP_AUTHORIZATION", "") or ""
        if auth.startswith("Bearer "):
            presented = auth[7:].strip()
            if token and hmac.compare_digest(presented, token):
                return None
            return (401, "invalid admin token")

        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
                user_name, _, password = decoded.partition(":")
            except Exception:  # noqa: BLE001
                return (401, "malformed basic credentials")
            spec = users.get(user_name)
            if not spec:
                return (401, "unknown user")
            expected = str(spec.get("password", ""))
            if not hmac.compare_digest(password, expected):
                return (401, "bad password")
            roles = spec.get("roles") or []
            if "admin" in roles or user_name in self.admin_users:
                return None
            return (403, "user is not an administrator")

        return (401, "authentication required (bearer token or admin basic auth)")

    # -- main entry --------------------------------------------------------

    def __call__(self, environ, start_response):
        try:
            auth_error = self._check_auth(environ)
            if auth_error is not None:
                code, message = auth_error
                extra = []
                if code == 401:
                    extra.append(("WWW-Authenticate", 'Basic realm="review-admin"'))
                return self._error(start_response, code, message, headers=extra)

            method = environ.get("REQUEST_METHOD", "GET").upper()
            path = self._normalize_path(environ.get("PATH_INFO", "/"))
            # Drop a trailing slash for routing (but keep "/" as root).
            route = path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(environ.get("QUERY_STRING", "") or "")
            base_url = self._base_url(environ)

            if method == "GET" and route in ("/", "/help"):
                return self._json_response(start_response, "200 OK", self._help(base_url))
            if method == "GET" and route == "/status":
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, **self.manager.status(base_url=base_url)},
                )
            if method == "GET" and route == "/gc":
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "gc": self.manager.gc_status()},
                )
            if method == "GET" and route in ("/gc/status", "/gc/state"):
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "gc": self.manager.gc_status()},
                )
            if method == "POST" and route in ("/gc", "/gc/start", "/reclaim", "/gc/reclaim"):
                gc = self.manager.start_gc()
                return self._json_response(
                    start_response, "202 Accepted", {"ok": True, "gc": gc}
                )
            if method == "POST" and route in ("/seal", "/drafts", "/draft", "/snapshot"):
                body = self._read_body(environ)
                note = body.get("note") if isinstance(body, dict) else None
                info = self.manager.seal(note=note, base_url=base_url)
                return self._json_response(
                    start_response, "201 Created",
                    {"ok": True, "draft": info, **_flatten(info)},
                )
            if method == "GET" and route == "/drafts":
                include_withdrawn = query.get("include_withdrawn", ["1"])[0] not in (
                    "0", "false", "False", "no"
                )
                drafts = self.manager.list_drafts(
                    include_withdrawn=include_withdrawn, base_url=base_url
                )
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "count": len(drafts), "drafts": drafts},
                )
            if method == "GET" and route.startswith("/drafts/"):
                ref = urllib.parse.unquote(route[len("/drafts/"):])
                if ref.endswith("/withdraw") or ref.endswith("/revoke"):
                    ref = ref.rsplit("/", 1)[0]
                info = self.manager.get_draft_info(ref, base_url=base_url)
                if info is None:
                    return self._error(start_response, 404, f"unknown draft: {ref}")
                return self._json_response(start_response, "200 OK", {"ok": True, "draft": info})
            if method in ("POST", "DELETE") and route in ("/withdraw", "/revoke"):
                body = self._read_body(environ) if method == "POST" else {}
                ref = _pick_ref(body, query)
                if not ref:
                    return self._error(start_response, 400, "missing draft_id")
                info = self.manager.withdraw(ref)
                if info is None:
                    return self._error(start_response, 404, f"unknown draft: {ref}")
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "draft": info, "draft_id": info["id"], "status": info["status"]},
                )
            if method == "POST" and route.startswith("/drafts/") and (
                route.endswith("/withdraw") or route.endswith("/revoke")
            ):
                ref = urllib.parse.unquote(
                    route[len("/drafts/"):].rsplit("/", 1)[0]
                )
                info = self.manager.withdraw(ref)
                if info is None:
                    return self._error(start_response, 404, f"unknown draft: {ref}")
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "draft": info, "draft_id": info["id"], "status": info["status"]},
                )
            if method == "DELETE" and route.startswith("/drafts/"):
                ref = urllib.parse.unquote(route[len("/drafts/"):])
                info = self.manager.withdraw(ref)
                if info is None:
                    return self._error(start_response, 404, f"unknown draft: {ref}")
                return self._json_response(
                    start_response, "200 OK",
                    {"ok": True, "draft": info, "draft_id": info["id"], "status": info["status"]},
                )
            return self._error(start_response, 404, f"unknown endpoint: {method} {path}")
        except DraftUnavailable as exc:
            return self._error(start_response, 404, f"draft unavailable: {exc}")
        except Exception as exc:  # noqa: BLE001
            _logger.exception("Review admin API error")
            return self._error(start_response, 500, f"internal error: {exc}")

    def _help(self, base_url):
        return {
            "ok": True,
            "service": "wsgidav-review-drafts",
            "endpoints": {
                "seal": "POST /__review/seal",
                "list": "GET /__review/drafts",
                "detail": "GET /__review/drafts/<draft-id>",
                "withdraw": "POST /__review/withdraw {\"draft_id\": \"D000001\"}",
                "gc_start": "POST /__review/gc",
                "gc_status": "GET /__review/gc",
                "status": "GET /__review/status",
                "draft_webdav": f"{base_url}/drafts/<draft-id>/<path>",
            },
        }


_STATUS_TEXT = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
}


def _flatten(info):
    """Top-level convenience fields for callers that expect ``draft_id``."""
    return {
        "draft_id": info["id"],
        "draft_number": info["id"],
        "id": info["id"],
        "seq": info["seq"],
        "number": info["seq"],
        "revision": info["seq"],
        "href": info["href"],
    }


def _pick_ref(body, query):
    if isinstance(body, dict):
        for key in ("draft_id", "id", "ref", "number", "seq"):
            value = body.get(key)
            if value not in (None, ""):
                return str(value)
    for key in ("draft_id", "id", "ref"):
        if key in query:
            return query[key][0]
    return None
