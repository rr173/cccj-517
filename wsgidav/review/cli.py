# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Command line interface for the review-draft WsgiDAV extension.

Usage::

    # Start the shared service (editor WebDAV at /, draft WebDAV at
    # /drafts/<id>/..., management API at /__review on the same port):
    python -m wsgidav.review.cli serve review_wsgidav.yaml --port 8080

    # Drive the management API (same-port prefix):
    python -m wsgidav.review.cli seal   --url http://127.0.0.1:8080/__review \
        --token <admin-token>
    python -m wsgidav.review.cli list   --url http://127.0.0.1:8080/__review \
        -u admin -p admin-pass
    python -m wsgidav.review.cli withdraw D000003 --url ...
    python -m wsgidav.review.cli gc     --url ...
    python -m wsgidav.review.cli status --url ...

Optionally the YAML may configure a separate loopback management port
(``review.management: {host: 127.0.0.1, port: 9091, token: ...}``); the same
commands then use ``--url http://127.0.0.1:9091`` (the API paths are mounted
at the root of that standalone app).
"""

import argparse
import base64
import json
import logging
import sys
import threading
from urllib import request as urlrequest
from urllib.error import HTTPError

import yaml

__docformat__ = "reStructuredText"


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def _request(base_url, method, path, payload=None, *, token=None, user=None, password=None, timeout=120):
    url = base_url.rstrip("/") + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif user is not None:
        cred = base64.b64encode(f"{user}:{password or ''}".encode()).decode()
        headers["Authorization"] = f"Basic {cred}"
    req = urlrequest.Request(url, data=data, headers=headers, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {"error": body}
        return exc.code, parsed


def _print_result(status, body):
    print(json.dumps(body, indent=2, ensure_ascii=False))
    if status >= 400:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Client subcommands
# ---------------------------------------------------------------------------


def _cmd_client(args):
    base = args.url
    token = args.token or None
    user = args.user
    password = args.password
    rc = 0
    if args.action == "status":
        status, body = _request(base, "GET", "/status", token=token, user=user, password=password)
        rc = _print_result(status, body)
    elif args.action == "list":
        path = "/drafts"
        if not args.include_withdrawn:
            path += "?include_withdrawn=0"
        status, body = _request(base, "GET", path, token=token, user=user, password=password)
        rc = _print_result(status, body)
    elif args.action == "seal":
        payload = {"note": args.note} if args.note else {}
        status, body = _request(base, "POST", "/seal", payload, token=token, user=user, password=password)
        rc = _print_result(status, body)
        if status < 300 and body.get("draft_id"):
            print(f"\nDraft number: {body['draft_id']}", file=sys.stderr)
            print(f"Review URL:   {body.get('draft', {}).get('href', '/drafts/' + body['draft_id'] + '/')}",
                  file=sys.stderr)
    elif args.action == "withdraw":
        ref = args.ref
        status, body = _request(
            base, "POST", "/withdraw", {"draft_id": ref},
            token=token, user=user, password=password,
        )
        rc = _print_result(status, body)
    elif args.action == "gc":
        if args.wait:
            status, body = _request(base, "POST", "/gc", {}, token=token, user=user, password=password)
            if status >= 400:
                rc = _print_result(status, body)
                return rc
            import time

            deadline = time.time() + args.timeout
            final = None
            while time.time() < deadline:
                st, gcb = _request(base, "GET", "/gc", token=token, user=user, password=password)
                gc = gcb.get("gc", {})
                if gc.get("state") in ("done", "failed", "idle", "interrupted"):
                    final = (st, gcb)
                    break
                time.sleep(args.poll_interval)
            if final is None:
                print("GC did not finish within timeout", file=sys.stderr)
                return 2
            st, gcb = final
            rc = _print_result(st, gcb)
            return 0 if gcb.get("gc", {}).get("state") == "done" else 1
        else:
            status, body = _request(base, "POST", "/gc", {}, token=token, user=user, password=password)
            rc = _print_result(status, body)
    elif args.action == "gc-status":
        status, body = _request(base, "GET", "/gc", token=token, user=user, password=password)
        rc = _print_result(status, body)
    else:  # pragma: no cover
        raise SystemExit(f"Unknown action {args.action!r}")
    return rc


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


def _cmd_serve(args):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    with open(args.config, encoding="utf-8") as fh:
        config = yaml.safe_load(fh) or {}

    import cheroot.wsgi

    from wsgidav.review.admin import ReviewAdminApp
    from wsgidav.review.app import build_review_app

    app = build_review_app(config)
    manager = app.manager

    servers = []
    mgmt_conf = (config.get("review") or {}).get("management") or {}
    mgmt_host = args.management_host or mgmt_conf.get("host", "127.0.0.1")
    mgmt_port = args.management_port or mgmt_conf.get("port")
    if args.no_management:
        mgmt_port = None
    if mgmt_port:
        mgmt_app = ReviewAdminApp(
            manager,
            admin_token=mgmt_conf.get("token") or (config.get("review") or {}).get("admin_token"),
            admin_users=(config.get("review") or {}).get("admin_users"),
        )
        mgmt_server = cheroot.wsgi.Server(
            (mgmt_host, int(mgmt_port)), mgmt_app, numthreads=4
        )
        mgmt_server.prepare()
        threading.Thread(target=mgmt_server.serve, daemon=True).start()
        servers.append(mgmt_server)
        logging.getLogger("wsgidav.review.cli").info(
            "Review management API on http://%s:%s/", mgmt_host, mgmt_port
        )

    host = args.host or config.get("host", "0.0.0.0")
    port = int(args.port or config.get("port", 8080))
    server = cheroot.wsgi.Server((host, port), app, numthreads=args.threads)
    servers.append(server)
    logging.getLogger("wsgidav.review.cli").info(
        "Review-enabled WsgiDAV serving on http://%s:%s "
        "(editor WebDAV: /, drafts: /drafts/<draft-id>/)",
        host, port,
    )
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            try:
                srv.stop()
            except Exception:  # noqa: BLE001
                pass
        app.shutdown()


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="wsgidav-review",
        description="Run and control the optional WsgiDAV review-draft feature.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the review-draft enabled server.")
    serve.add_argument("config", help="Path to the YAML configuration file.")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--threads", type=int, default=32)
    serve.add_argument("--management-host", default=None)
    serve.add_argument("--management-port", type=int, default=None)
    serve.add_argument("--no-management", action="store_true")
    serve.set_defaults(func=_cmd_serve)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--url",
        default="http://127.0.0.1:8080/__review",
        help="Management API base URL (same-port prefix or standalone mgmt port).",
    )
    common.add_argument("--token", default=None, help="Bearer admin token.")
    common.add_argument("--user", default=None, help="Basic auth admin user.")
    common.add_argument("--password", default=None, help="Basic auth password.")

    seal = sub.add_parser("seal", parents=[common], help="Seal the current manuscript.")
    seal.add_argument("--note", default=None)
    seal.set_defaults(func=_cmd_client, action="seal")

    lst = sub.add_parser("list", parents=[common], help="List draft numbers.")
    lst.add_argument("--include-withdrawn", action="store_true", default=True)
    lst.add_argument("--exclude-withdrawn", dest="include_withdrawn", action="store_false")
    lst.set_defaults(func=_cmd_client, action="list")

    wd = sub.add_parser("withdraw", parents=[common], help="Withdraw a draft number.")
    wd.add_argument("ref", help="Draft id or sequence number (e.g. D000003 or 3).")
    wd.set_defaults(func=_cmd_client, action="withdraw")

    gc = sub.add_parser("gc", parents=[common], help="Start historical space reclamation.")
    gc.add_argument("--wait", action="store_true", help="Poll until GC completes.")
    gc.add_argument("--timeout", type=float, default=300)
    gc.add_argument("--poll-interval", type=float, default=0.2)
    gc.set_defaults(func=_cmd_client, action="gc")

    gcs = sub.add_parser("gc-status", parents=[common], help="Show GC status.")
    gcs.set_defaults(func=_cmd_client, action="gc-status")

    st = sub.add_parser("status", parents=[common], help="Show service status.")
    st.set_defaults(func=_cmd_client, action="status")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    if isinstance(result, int):
        sys.exit(result)


if __name__ == "__main__":
    main()
