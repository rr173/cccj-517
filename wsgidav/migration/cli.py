# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Command line interface for a migration-enabled WsgiDAV gateway.

Two sub-commands:

* ``serve``  -- run the gateway (WebDAV traffic plus, optionally, the
  management API) from a YAML configuration file,
* ``migrate`` -- drive a migration *inside a running gateway process* by
  attaching to its management API over HTTP.

A typical operator workflow (the management API lives on a separate
loopback port)::

    # 1. start both instances (each serves its own workspace)
    wsgidav-migrate serve gateway.yaml

    # 2. prepare and observe the migration
    wsgidav-migrate migrate --url http://127.0.0.1:9090 start \
        --route a.example.com:/ --source plate-a --target plate-b
    wsgidav-migrate migrate --url http://127.0.0.1:9090 prepare --route a.example.com:/
    wsgidav-migrate migrate --url http://127.0.0.1:9090 sync    --route a.example.com:/

    # 3. atomic cutover (no editor request fails)
    wsgidav-migrate migrate --url http://127.0.0.1:9090 cutover --route a.example.com:/

    # 4. 'detached' is the signal that the source instance may be shut down
    wsgidav-migrate migrate --url http://127.0.0.1:9090 detach --route a.example.com:/
"""

import argparse
import json
import sys
from urllib import request as urlrequest
from urllib.error import HTTPError

import yaml

from wsgidav import util

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


# ---------------------------------------------------------------------------
# HTTP client for the management API
# ---------------------------------------------------------------------------


def _parse_route(value):
    """Parse ``host:prefix`` (prefix defaults to ``/``) into a list."""
    if ":" in value:
        host, prefix = value.split(":", 1)
    else:
        host, prefix = value, "/"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    return [host, prefix]


def _api_call(base_url, endpoint, payload, token=None):
    data = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        base_url.rstrip("/") + endpoint, data=data, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urlrequest.urlopen(req, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Management API error {exc.code}: {body}") from None


def _api_get(base_url, endpoint, token=None):
    req = urlrequest.Request(base_url.rstrip("/") + endpoint, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urlrequest.urlopen(req, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 'migrate' sub-command
# ---------------------------------------------------------------------------

_MIGRATION_ACTIONS = ("start", "prepare", "sync", "cutover", "detach", "abort")


def _cmd_migrate(args):
    route = _parse_route(args.route)
    token = args.token
    if args.action == "status":
        result = _api_get(args.url, "/migration/status", token)
        print(json.dumps(result, indent=2))
        return
    if args.action not in _MIGRATION_ACTIONS:
        raise SystemExit(f"Unknown action {args.action!r}")

    if args.action == "start":
        if not args.source or not args.target:
            raise SystemExit("'start' requires --source and --target")
        payload = {
            "route": route, "source": args.source, "target": args.target,
        }
    else:
        payload = {"route": route}
    result = _api_call(args.url, f"/migration/{args.action}", payload, token)
    print(json.dumps(result, indent=2))
    if args.action == "detach" and result.get("state") == "detached":
        print(
            "\nSource workspace detached: the source instance can now be "
            "shut down.",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# 'serve' sub-command
# ---------------------------------------------------------------------------


def _cmd_serve(args):
    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    from wsgidav.migration.config import build_gateway_from_config
    from wsgidav.migration.management import ManagementApp

    gateway = build_gateway_from_config(config)

    import cheroot.wsgi

    server = cheroot.wsgi.Server(
        (args.host, args.port), gateway, numthreads=args.threads
    )
    mgmt_conf = (config.get("migration") or {}).get("management") or {}
    mgmt_port = mgmt_conf.get("port", args.management_port)
    mgmt_token = mgmt_conf.get("token")
    mgmt_server = None
    if mgmt_port:
        import threading

        management = ManagementApp(gateway, management_token=mgmt_token)
        mgmt_server = cheroot.wsgi.Server(
            (mgmt_conf.get("host", "127.0.0.1"), mgmt_port),
            management,
            numthreads=4,
        )
        mgmt_server.prepare()
        threading.Thread(target=mgmt_server.serve, daemon=True).start()
        _logger.info("Migration management API listening on port %s", mgmt_port)
    try:
        _logger.info("Migration gateway serving WebDAV on %s:%s", args.host, args.port)
        server.start()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        if mgmt_server is not None:
            mgmt_server.stop()


def build_parser():
    parser = argparse.ArgumentParser(
        prog="wsgidav-migrate",
        description="Run and control a migration-enabled WsgiDAV gateway.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the migration gateway.")
    serve.add_argument("config", help="Path to the YAML gateway configuration.")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--management-port", type=int, default=9090)
    serve.add_argument("--threads", type=int, default=32)
    serve.set_defaults(func=_cmd_serve)

    migrate = sub.add_parser("migrate", help="Drive a migration via the API.")
    migrate.add_argument("action", choices=_MIGRATION_ACTIONS + ("status",))
    migrate.add_argument("--url", default="http://127.0.0.1:9090",
                         help="Base URL of the management API.")
    migrate.add_argument("--route", default="*:/",
                         help="Route as host:prefix (default '*:/').")
    migrate.add_argument("--source")
    migrate.add_argument("--target")
    migrate.add_argument("--token", help="Bearer token for the management API.")
    migrate.set_defaults(func=_cmd_migrate)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
