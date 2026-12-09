"""Stress test: cutover under continuous concurrent writes must lose no request."""

import base64
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.client import HTTPConnection

import cheroot.wsgi

from wsgidav.migration import build_gateway

logging.disable(logging.CRITICAL)

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
DURATION_PRE = 1.5
DURATION_POST = 2.5


def main():
    root = tempfile.mkdtemp(prefix="mg-stress-")
    try:
        for ws in ("src", "dst"):
            os.makedirs(os.path.join(root, ws))
        for i in range(20):
            with open(os.path.join(root, "src", f"f{i:03d}.txt"), "wb") as f:
                f.write(b"v0")

        gw = build_gateway(
            root,
            workspaces_spec={
                "src": {"path": "src", "users": {"editor": {"password": "pw"}}},
                "dst": {"path": "dst", "users": {"editor": {"password": "pw"}}},
            },
            routes={("s.local", "/"): "src", ("d.local", "/"): "dst"},
            route_header="X-Workspace",
        )

        server = cheroot.wsgi.Server(("127.0.0.1", PORT), gw, numthreads=32)
        threading.Thread(target=server.start, daemon=True).start()
        time.sleep(1)

        auth = "Basic " + base64.b64encode(b"editor:pw").decode()
        failures = []
        stats = {
            "get": 0, "put": 0, "del": 0,
            "lock": 0, "unlock": 0, "refresh": 0,
        }
        stats_lock = threading.Lock()
        stop = threading.Event()

        def req(method, path, body=None, headers=None):
            conn = HTTPConnection("127.0.0.1", PORT, timeout=30)
            h = {"Authorization": auth, "X-Workspace": "s.local"}
            if headers:
                h.update(headers)
            conn.request(method, path, body=body, headers=h)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        def writer(tid):
            i = 0
            while not stop.is_set():
                name = f"w{tid}-{i}.txt"
                try:
                    st, _ = req(
                        "PUT", f"/{name}", b"x" * 64,
                        {"Content-Type": "application/octet-stream"},
                    )
                    if st not in (200, 201, 204):
                        failures.append(("PUT", name, st))
                    with stats_lock:
                        stats["put"] += 1
                    st, data = req("GET", f"/{name}")
                    if st != 200 or data != b"x" * 64:
                        failures.append(("GET", name, st))
                    with stats_lock:
                        stats["get"] += 1
                    if i % 7 == 0:
                        st, _ = req("DELETE", f"/{name}")
                        if st not in (200, 204):
                            failures.append(("DEL", name, st))
                        with stats_lock:
                            stats["del"] += 1
                except Exception as e:  # noqa: BLE001
                    failures.append(("EXC", name, repr(e)))
                i += 1

        def locker(tid):
            i = 0
            while not stop.is_set():
                name = f"lock{tid}.txt"
                body = (
                    b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:">'
                    b'<D:lockscope><D:exclusive/></D:lockscope>'
                    b'<D:locktype><D:write/></D:locktype>'
                    b'<D:owner/></D:lockinfo>'
                )
                try:
                    st, data = req(
                        "LOCK", f"/{name}", body,
                        {"Content-Type": "application/xml", "Timeout": "Second-120"},
                    )
                    if st not in (200, 201):
                        failures.append(("LOCK", name, st))
                        continue
                    tok = re.search(
                        rb"opaquelocktoken:[0-9a-fx]+", data
                    ).group(0).decode()
                    with stats_lock:
                        stats["lock"] += 1
                    for _ in range(3):
                        st, _ = req(
                            "LOCK", f"/{name}", b"",
                            {"If": f"(<{tok}>)", "Timeout": "Second-120"},
                        )
                        if st != 200:
                            failures.append(("REFRESH", name, st))
                        with stats_lock:
                            stats["refresh"] += 1
                        time.sleep(0.05)
                    st, _ = req(
                        "UNLOCK", f"/{name}", b"",
                        {"Lock-Token": f"<{tok}>"},
                    )
                    if st != 204:
                        failures.append(("UNLOCK", name, st))
                    with stats_lock:
                        stats["unlock"] += 1
                except Exception as e:  # noqa: BLE001
                    failures.append(("EXC-LOCK", name, repr(e)))
                i += 1

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(6)]
        threads += [threading.Thread(target=locker, args=(t,)) for t in range(3)]
        for t in threads:
            t.start()

        time.sleep(DURATION_PRE)
        mgr = gw.migrate(("s.local", "/"), "src", "dst")
        mgr.prepare()
        mgr.sync()
        t0 = time.time()
        info = mgr.cutover()
        cutover_ms = (time.time() - t0) * 1000
        mgr.detach()
        print(
            f"cutover done in {cutover_ms:.1f} ms, state={info['state']}, "
            f"locks={info['locks_transferred']}", flush=True,
        )

        time.sleep(DURATION_POST)
        stop.set()
        for t in threads:
            t.join()
        server.stop()
        print("stats:", stats, flush=True)
        print("FAILURES:", len(failures), failures[:10], flush=True)

        if failures:
            return 1
        print("ZERO-FAILURE CUTOVER OK", flush=True)
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
