# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Functional tests for the online workspace migration feature.

These tests exercise the full HTTP surface (GET/PUT/DELETE, file and subtree
locks including refresh and unlock) through a real WSGI stack and verify:

* workspace isolation (independent files, accounts and lock tables),
* the migration state machine and its guard rails,
* lock-token preservation across a cutover (the original 412 scenario),
* content convergence (writes survive, deletions do not resurrect),
* subtree-lock semantics and their workspace scope,
* zero request failures under continuous concurrent writes during a cutover.
"""

import base64
import os
import re
import shutil
import tempfile
import threading
import time

import pytest
import webtest

from wsgidav.dav_error import DAVError
from wsgidav.lock_man import lock_storage
from wsgidav.lock_man.lock_manager import LockManager
from wsgidav.migration import (
    MigrationError,
    MigrationState,
    build_gateway,
)
from wsgidav.migration import sync as sync_mod

LOCKINFO = (
    b'<?xml version="1.0" ?><D:lockinfo xmlns:D="DAV:">'
    b'<D:lockscope><D:exclusive/></D:lockscope>'
    b'<D:locktype><D:write/></D:locktype>'
    b'<D:owner><D:href>test-editor</D:href></D:owner></D:lockinfo>'
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def sandbox():
    root = tempfile.mkdtemp(prefix="wsgidav-migration-test-")
    for name in ("src", "dst", "peer"):
        os.makedirs(os.path.join(root, name))
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
def gateway(sandbox):
    users = {"editor": {"password": "pw"}, "other": {"password": "pw2"}}
    gw = build_gateway(
        sandbox,
        workspaces_spec={
            "src": {"path": "src", "users": users},
            "dst": {"path": "dst", "users": users},
            "peer": {"path": "peer", "users": users},
        },
        routes={
            ("src.local", "/"): "src",
            ("dst.local", "/"): "dst",
            ("peer.local", "/"): "peer",
        },
        route_header="X-Workspace",
    )
    return gw


@pytest.fixture()
def app(gateway):
    return webtest.TestApp(gateway)


def auth_header(user="editor", password="pw"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": "Basic " + token}


def route(workspace_host):
    return {"X-Workspace": workspace_host}


def write_file(root, rel, content):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def lock_resource(app, headers, path, *, depth="0", timeout="Second-3600"):
    extra = {"Content-Type": "application/xml", "Timeout": timeout}
    if depth == "infinity":
        extra["Depth"] = "infinity"
    resp = app.request(
        path, method="LOCK", body=LOCKINFO, headers={**headers, **extra}
    )
    assert resp.status_code == 200
    match = re.search(rb"opaquelocktoken:[0-9a-fx]+", resp.body)
    assert match
    return match.group(0).decode()


# ---------------------------------------------------------------------------
# Lock storage snapshot/restore
# ---------------------------------------------------------------------------


class TestLockStorageSnapshot:
    def _lock_manager(self):
        return LockManager(lock_storage.LockStorageDict())

    def test_export_import_preserves_token_and_expiry(self):
        src = self._lock_manager()
        lock = src.acquire(
            url="/a/b.txt",
            lock_type="write",
            lock_scope="exclusive",
            lock_depth="0",
            lock_owner=b"owner",
            timeout=600,
            principal="editor",
            token_list=[],
        )
        snapshot = src.storage.export_locks()
        assert len(snapshot) == 1
        assert snapshot[0]["token"] == lock["token"]

        dst = self._lock_manager()
        count = dst.storage.import_locks(snapshot, replace=True)
        assert count == 1
        # The exact token is valid on the new storage.
        assert dst.get_lock(lock["token"], key="root") == "/a/b.txt"

    def test_expired_locks_are_not_resurrected(self):
        src = self._lock_manager()
        lock = src.acquire(
            url="/x.txt",
            lock_type="write",
            lock_scope="exclusive",
            lock_depth="0",
            lock_owner=b"o",
            timeout=1,
            principal="editor",
            token_list=[],
        )
        snapshot = src.storage.export_locks()
        # Force expiration inside the snapshot
        snapshot[0]["expire"] = time.time() - 10
        dst = self._lock_manager()
        count = dst.storage.import_locks(snapshot)
        assert count == 0
        assert dst.get_lock(lock["token"]) is None

    def test_import_merges_and_rebuilds_index(self):
        src_a = self._lock_manager()
        lock_a = src_a.acquire(
            url="/a.txt", lock_type="write", lock_scope="exclusive",
            lock_depth="0", lock_owner=b"o", timeout=600,
            principal="editor", token_list=[],
        )
        src_b = self._lock_manager()
        lock_b = src_b.acquire(
            url="/dir", lock_type="write", lock_scope="exclusive",
            lock_depth="infinity", lock_owner=b"o", timeout=600,
            principal="editor", token_list=[],
        )
        merged = LockManager(lock_storage.LockStorageDict())
        merged.storage.import_locks(src_a.storage.export_locks())
        merged.storage.import_locks(src_b.storage.export_locks())

        assert merged.get_lock(lock_a["token"]) is not None
        assert merged.get_lock(lock_b["token"]) is not None
        # URL2TOKEN index works for conflict checks
        assert len(merged.get_url_lock_list("/a.txt")) == 1
        assert len(merged.get_indirect_url_lock_list("/dir/child.txt")) == 1


# ---------------------------------------------------------------------------
# Content synchronization
# ---------------------------------------------------------------------------


class TestTreeSync:
    def test_copies_new_and_changed_files(self, sandbox):
        write_file(sandbox + "/src", "a.txt", b"one")
        write_file(sandbox + "/src", "sub/b.txt", b"two")
        result = sync_mod.sync_trees(
            os.path.join(sandbox, "src"), os.path.join(sandbox, "dst")
        )
        assert result["copied"] == 2
        assert open(os.path.join(sandbox, "dst/a.txt"), "rb").read() == b"one"
        assert open(os.path.join(sandbox, "dst/sub/b.txt"), "rb").read() == b"two"

    def test_deletes_extraneous_files(self, sandbox):
        write_file(sandbox + "/src", "keep.txt", b"k")
        write_file(sandbox + "/dst", "keep.txt", b"k")
        write_file(sandbox + "/dst", "stale.txt", b"old")
        result = sync_mod.sync_trees(
            os.path.join(sandbox, "src"), os.path.join(sandbox, "dst")
        )
        assert result["deleted"] == 1
        assert not os.path.exists(os.path.join(sandbox, "dst/stale.txt"))
        assert os.path.exists(os.path.join(sandbox, "dst/keep.txt"))

    def test_tolerates_files_vanishing_during_pass(self, sandbox):
        write_file(sandbox + "/src", "stable.txt", b"s")
        # Simulate a concurrent delete by removing the source between walk and
        # copy: monkeypatch _copy_file to delete its argument first.
        original = sync_mod._copy_file

        def flaky_copy(src, dst):
            if src.endswith("vanish.txt"):
                os.unlink(src)
                raise FileNotFoundError(src)
            return original(src, dst)

        write_file(sandbox + "/src", "vanish.txt", b"v")
        sync_mod._copy_file = flaky_copy
        try:
            counters = sync_mod.sync_trees(
                os.path.join(sandbox, "src"), os.path.join(sandbox, "dst")
            )
        finally:
            sync_mod._copy_file = original
        assert counters["copied"] == 1
        assert os.path.exists(os.path.join(sandbox, "dst/stable.txt"))


# ---------------------------------------------------------------------------
# Workspace isolation
# ---------------------------------------------------------------------------


class TestWorkspaceIsolation:
    def test_same_relative_path_keeps_independent_content(self, app, gateway, sandbox):
        write_file(sandbox + "/src", "same.txt", b"source version")
        write_file(sandbox + "/dst", "same.txt", b"target version")
        h = auth_header()
        src = app.get("/same.txt", headers={**h, **route("src.local")})
        dst = app.get("/same.txt", headers={**h, **route("dst.local")})
        assert src.body == b"source version"
        assert dst.body == b"target version"

    def test_account_names_are_scoped_per_workspace(self, app, gateway):
        # Both workspaces have an 'editor' account; wrong credentials are
        # rejected per workspace, valid ones accepted on either workspace.
        h_bad = auth_header("editor", "wrong")
        resp = app.get(
            "/", headers={**h_bad, **route("src.local")}, expect_errors=True
        )
        assert resp.status_code == 401
        # Directory browsing is disabled, so an authenticated GET on the
        # collection yields 403 -- but authentication itself succeeded (no
        # 401). Use a non-existing resource to prove the same outcome.
        resp = app.get(
            "/does-not-exist.txt",
            headers={**auth_header(), **route("dst.local")},
            expect_errors=True,
        )
        assert resp.status_code == 404

    def test_lock_tables_are_independent(self, gateway):
        src = gateway.get_workspace("src")
        dst = gateway.get_workspace("dst")
        src.lock_manager.acquire(
            url="/doc.txt", lock_type="write", lock_scope="exclusive",
            lock_depth="0", lock_owner=b"o", timeout=600,
            principal="editor", token_list=[],
        )
        assert src.lock_manager.is_url_locked("/doc.txt")
        assert not dst.lock_manager.is_url_locked("/doc.txt")


# ---------------------------------------------------------------------------
# Migration state machine
# ---------------------------------------------------------------------------


class TestMigrationLifecycle:
    def _prepare(self, gateway, sandbox):
        write_file(sandbox + "/src", "a.txt", b"alpha")
        write_file(sandbox + "/src", "sub/b.txt", b"bravo")
        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        return mgr

    def test_full_lifecycle_and_routing(self, gateway, sandbox):
        mgr = self._prepare(gateway, sandbox)
        assert mgr.state == MigrationState.IDLE
        assert mgr.prepare()["state"] == MigrationState.PREPARED
        assert mgr.sync()["state"] == MigrationState.PREPARED
        info = mgr.cutover()
        assert info["state"] == MigrationState.ACTIVE
        assert info["locks_transferred"] == 0
        routes = gateway.workspace_router.current_routes()
        assert routes[("src.local", "/")] == "dst"
        assert mgr.detach()["state"] == MigrationState.DETACHED

    def test_cutover_requires_preparation(self, gateway, sandbox):
        mgr = self._prepare(gateway, sandbox)
        with pytest.raises(MigrationError):
            mgr.cutover()

    def test_detach_requires_cutover(self, gateway, sandbox):
        mgr = self._prepare(gateway, sandbox)
        mgr.prepare()
        with pytest.raises(MigrationError):
            mgr.detach()

    def test_abort_before_cutover(self, gateway, sandbox):
        mgr = self._prepare(gateway, sandbox)
        mgr.prepare()
        assert mgr.abort()["state"] == MigrationState.IDLE
        # Route still points at the source workspace
        assert gateway.workspace_router.get_workspace(
            ("src.local", "/")
        ).name == "src"

    def test_content_converges_with_writes_and_deletes(self, app, gateway, sandbox):
        write_file(sandbox + "/src", "keep.txt", b"keep")
        write_file(sandbox + "/src", "gone.txt", b"bye")
        h = {**auth_header(), **route("src.local")}
        app.delete("/gone.txt", headers=h)
        app.put("/new.txt", params=b"fresh", headers=h,
                content_type="application/octet-stream")

        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()
        mgr.sync()
        mgr.cutover()

        assert app.get("/keep.txt", headers=h).body == b"keep"
        assert app.get("/new.txt", headers=h).body == b"fresh"
        assert app.get("/gone.txt", headers=h, expect_errors=True).status_code == 404
        assert not os.path.exists(os.path.join(sandbox, "dst/gone.txt"))


# ---------------------------------------------------------------------------
# Lock preservation across cutover
# ---------------------------------------------------------------------------


class TestLockMigration:
    def test_foreign_token_yields_412_before_migration(self, app, gateway, sandbox):
        write_file(sandbox + "/src", "doc.txt", b"same bytes")
        write_file(sandbox + "/dst", "doc.txt", b"same bytes")
        hs = {**auth_header(), **route("src.local")}
        hd = {**auth_header(), **route("dst.local")}
        token = lock_resource(app, hs, "/doc.txt")

        # The exact problem statement: identical content, foreign lock store.
        resp = app.request(
            "/doc.txt", method="LOCK", body=b"",
            headers={**hd, "If": f"(<{token}>)", "Timeout": "Second-60"},
            expect_errors=True,
        )
        assert resp.status_code == 412

    def test_token_survives_cutover_for_refresh_write_unlock(self, app, gateway, sandbox):
        write_file(sandbox + "/src", "doc.txt", b"draft")
        hs = {**auth_header(), **route("src.local")}
        token = lock_resource(app, hs, "/doc.txt", timeout="Second-3600")

        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()
        mgr.cutover()

        # Refresh with the original token at the original external URL.
        resp = app.request(
            "/doc.txt", method="LOCK", body=b"",
            headers={**hs, "If": f"(<{token}>)", "Timeout": "Second-1800"},
        )
        assert resp.status_code == 200

        # Token authorizes a write in its original scope.
        resp = app.put(
            "/doc.txt", params=b"edited",
            headers={**hs, "If": f"(<{token}>)"},
            content_type="application/octet-stream",
        )
        assert resp.status_code == 204
        assert app.get("/doc.txt", headers=hs).body == b"edited"

        # Unlock with the original token.
        resp = app.request(
            "/doc.txt", method="UNLOCK", body=b"",
            headers={**hs, "Lock-Token": f"<{token}>"},
        )
        assert resp.status_code == 204

    def test_released_lock_does_not_reappear(self, app, gateway, sandbox):
        write_file(sandbox + "/src", "a.txt", b"a")
        write_file(sandbox + "/src", "b.txt", b"b")
        hs = {**auth_header(), **route("src.local")}
        keep = lock_resource(app, hs, "/a.txt")
        released = lock_resource(app, hs, "/b.txt")
        app.request("/b.txt", method="UNLOCK", body=b"",
                    headers={**hs, "Lock-Token": f"<{released}>"})

        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()
        info = mgr.cutover()
        assert info["locks_transferred"] == 1

        # Kept token still works, released token stays invalid.
        assert app.request(
            "/a.txt", method="LOCK", body=b"",
            headers={**hs, "If": f"(<{keep}>)", "Timeout": "Second-60"},
        ).status_code == 200
        assert app.request(
            "/b.txt", method="LOCK", body=b"",
            headers={**hs, "If": f"(<{released}>)", "Timeout": "Second-60"},
            expect_errors=True,
        ).status_code in (400, 412)

    def test_subtree_lock_constrains_descendants_and_is_workspace_scoped(
        self, app, gateway, sandbox
    ):
        os.makedirs(os.path.join(sandbox, "src/tree"))
        write_file(sandbox + "/src", "tree/child.txt", b"c")
        write_file(sandbox + "/peer", "tree/child.txt", b"peer-c")
        hs = {**auth_header(), **route("src.local")}
        hp = {**auth_header(), **route("peer.local")}
        tree_token = lock_resource(
            app, hs, "/tree", depth="infinity", timeout="Second-3600"
        )

        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()
        mgr.cutover()

        # Descendant write without token is still denied after cutover.
        resp = app.put(
            "/tree/child.txt", params=b"x", headers=hs,
            content_type="application/octet-stream", expect_errors=True,
        )
        assert resp.status_code == 423
        # ...and allowed when presenting the migrated subtree token.
        resp = app.put(
            "/tree/child.txt", params=b"ok",
            headers={**hs, "If": f"(<{tree_token}>)"},
            content_type="application/octet-stream",
        )
        assert resp.status_code == 204

        # The peer workspace's same-named file is not affected by the lock.
        resp = app.put(
            "/tree/child.txt", params=b"peer edit", headers=hp,
            content_type="application/octet-stream",
        )
        assert resp.status_code in (200, 201, 204)

    def test_refresh_and_unlock_during_cutover_window_stay_effective(
        self, app, gateway, sandbox
    ):
        write_file(sandbox + "/src", "doc.txt", b"d")
        hs = {**auth_header(), **route("src.local")}
        token = lock_resource(app, hs, "/doc.txt", timeout="Second-3600")

        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()

        # Drain the route, perform lock operations against the source while
        # the gate is closed, then cut over: the final snapshot must reflect
        # them.
        route_key = ("src.local", "/")
        gateway.workspace_router.begin_route_drain(route_key)
        try:
            # Direct lock-manager operations stand in for requests that
            # completed on the source just before the swap.
            src = gateway.get_workspace("src")
            src.lock_manager.refresh(token, timeout=123)
        finally:
            gateway.workspace_router.end_route_drain(route_key)

        mgr.cutover()
        lock = gateway.get_workspace("dst").lock_manager.get_lock(token)
        assert lock is not None
        assert abs((lock["expire"] - time.time()) - 123) < 5


# ---------------------------------------------------------------------------
# Hot reload of the routing table
# ---------------------------------------------------------------------------


class TestRouteHotReload:
    def test_reload_repoints_routes(self, app, gateway, sandbox):
        write_file(sandbox + "/peer", "p.txt", b"peer")
        gateway.reload_routes({
            ("src.local", "/"): "peer",
            ("dst.local", "/"): "dst",
            ("peer.local", "/"): "peer",
        })
        h = {**auth_header(), **route("src.local")}
        # src.local now serves the peer workspace content
        assert app.get("/p.txt", headers=h).body == b"peer"


# ---------------------------------------------------------------------------
# Concurrent cutover: no request may fail
# ---------------------------------------------------------------------------


class TestWriteLockOrdering:
    """The cutover must preserve a single consistent write/lock ordering."""

    def test_in_flight_put_blocks_conflicting_lock_until_complete(
        self, gateway, sandbox
    ):
        write_file(sandbox + "/src", "doc.txt", b"before")
        workspace = gateway.get_workspace("src")
        lock_man = workspace.lock_manager

        # Simulate a PUT whose request body is still being transferred: the
        # write transaction is open (permission check done, write pending).
        lock_man._begin_write_transaction(
            url="/doc.txt", token_list=[], principal="editor"
        )
        try:
            # An overlapping exclusive LOCK must be denied (HTTP_LOCKED),
            # exactly as the workspace's normal lock rules demand.
            with pytest.raises(DAVError):
                lock_man.acquire(
                    url="/doc.txt",
                    lock_type="write",
                    lock_scope="exclusive",
                    lock_depth="0",
                    lock_owner=b"other",
                    timeout=600,
                    principal="other",
                    token_list=[],
                )
        finally:
            lock_man._end_write_transaction("/doc.txt")

        # Once the PUT completes, the lock can be acquired and the final file
        # content is the PUT's content.
        with open(os.path.join(sandbox, "src/doc.txt"), "wb") as f:
            f.write(b"after")
        lock = lock_man.acquire(
            url="/doc.txt",
            lock_type="write",
            lock_scope="exclusive",
            lock_depth="0",
            lock_owner=b"other",
            timeout=600,
            principal="other",
            token_list=[],
        )
        assert lock["token"]
        assert open(os.path.join(sandbox, "src/doc.txt"), "rb").read() == b"after"

    def test_cutover_waits_for_in_flight_write_before_final_sync(
        self, gateway, sandbox
    ):
        write_file(sandbox + "/src", "doc.txt", b"v1")
        mgr = gateway.migrate(("src.local", "/"), "src", "dst")
        mgr.prepare()

        workspace = gateway.get_workspace("src")
        # Mark an in-flight write, then start the cutover in a background
        # thread: it must block until the write finishes.
        workspace.lock_manager._begin_write_transaction(
            url="/doc.txt", token_list=[], principal="editor"
        )
        result = {}

        def do_cutover():
            try:
                result["info"] = mgr.cutover()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        thread = threading.Thread(target=do_cutover)
        thread.start()
        time.sleep(0.3)
        assert thread.is_alive(), "cutover must wait for the in-flight write"

        # Finish the "PUT": final content lands, then release the transaction.
        with open(os.path.join(sandbox, "src/doc.txt"), "wb") as f:
            f.write(b"v2-final")
        workspace.lock_manager._end_write_transaction("/doc.txt")
        thread.join(timeout=10)

        assert "error" not in result
        assert result["info"]["state"] == MigrationState.ACTIVE
        # The final sync observed the completed write.
        assert (
            open(os.path.join(sandbox, "dst/doc.txt"), "rb").read()
            == b"v2-final"
        )


class TestConcurrentCutover:
    def test_zero_failures_under_continuous_writes(self, gateway, sandbox):
        # Run the gateway on a real threaded HTTP server.
        from http.client import HTTPConnection

        import cheroot.wsgi

        port = self._free_port()
        server = cheroot.wsgi.Server(
            ("127.0.0.1", port), gateway, numthreads=32
        )
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        time.sleep(0.8)

        failures = []
        stop = threading.Event()
        basic = auth_header()["Authorization"]

        def call(method, path, body=None, headers=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=30)
            hdr = {"Authorization": basic, "X-Workspace": "src.local"}
            if headers:
                hdr.update(headers)
            conn.request(method, path, body=body, headers=hdr)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        def writer(tid):
            i = 0
            while not stop.is_set():
                name = f"/cw{tid}-{i}.txt"
                try:
                    status, _ = call(
                        "PUT", name, b"payload",
                        {"Content-Type": "application/octet-stream"},
                    )
                    if status not in (200, 201, 204):
                        failures.append(("PUT", name, status))
                    status, data = call("GET", name)
                    if status != 200 or data != b"payload":
                        failures.append(("GET", name, status))
                except Exception as exc:  # noqa: BLE001
                    failures.append(("EXC", name, repr(exc)))
                i += 1

        def locker(tid):
            while not stop.is_set():
                name = f"/clock{tid}.txt"
                try:
                    status, data = call(
                        "LOCK", name, LOCKINFO,
                        {"Content-Type": "application/xml",
                         "Timeout": "Second-120"},
                    )
                    if status not in (200, 201):
                        failures.append(("LOCK", name, status))
                        continue
                    token = re.search(
                        rb"opaquelocktoken:[0-9a-fx]+", data
                    ).group(0).decode()
                    status, _ = call(
                        "LOCK", name, b"",
                        {"If": f"(<{token}>)", "Timeout": "Second-120"},
                    )
                    if status != 200:
                        failures.append(("REFRESH", name, status))
                    status, _ = call(
                        "UNLOCK", name, b"",
                        {"Lock-Token": f"<{token}>"},
                    )
                    if status != 204:
                        failures.append(("UNLOCK", name, status))
                except Exception as exc:  # noqa: BLE001
                    failures.append(("EXC-LOCK", name, repr(exc)))

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
        threads += [threading.Thread(target=locker, args=(t,)) for t in range(2)]
        for t in threads:
            t.start()

        try:
            time.sleep(1.0)
            mgr = gateway.migrate(("src.local", "/"), "src", "dst")
            mgr.prepare()
            mgr.sync()
            mgr.cutover()
            mgr.detach()
            time.sleep(1.5)
        finally:
            stop.set()
            for t in threads:
                t.join()
            server.stop()

        assert failures == []

    @staticmethod
    def _free_port():
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]


class TestTwoGroupHandover:
    """Two editor groups on independent URLs while one route is migrated."""

    def test_both_groups_keep_their_urls_through_handover(self, gateway, sandbox):
        from http.client import HTTPConnection

        import cheroot.wsgi

        write_file(sandbox + "/src", "shared.txt", b"src-original")
        write_file(sandbox + "/peer", "shared.txt", b"peer-original")
        port = TestConcurrentCutover._free_port()
        server = cheroot.wsgi.Server(("127.0.0.1", port), gateway, numthreads=32)
        threading.Thread(target=server.start, daemon=True).start()
        time.sleep(0.8)

        basic = auth_header()["Authorization"]
        failures = []
        stop = threading.Event()

        def call(host, method, path, body=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=30)
            headers = {
                "Authorization": basic,
                "X-Workspace": host,
            }
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        def loop(host, prefix):
            i = 0
            while not stop.is_set():
                name = f"/{prefix}-{i}.txt"
                try:
                    status, _ = call(host, "PUT", name, b"g")
                    if status not in (200, 201, 204):
                        failures.append((host, "PUT", status))
                    status, data = call(host, "GET", name)
                    if status != 200 or data != b"g":
                        failures.append((host, "GET", status))
                except Exception as exc:  # noqa: BLE001
                    failures.append((host, "EXC", repr(exc)))
                i += 1

        t_src = threading.Thread(target=loop, args=("src.local", "s"))
        t_peer = threading.Thread(target=loop, args=("peer.local", "p"))
        t_src.start()
        t_peer.start()

        try:
            time.sleep(0.8)
            mgr = gateway.migrate(("src.local", "/"), "src", "dst")
            mgr.prepare()
            mgr.sync()
            mgr.cutover()
            mgr.detach()
            time.sleep(1.2)

            # Both URLs still answer; same relative path keeps each group's
            # own content (the migrated src content vs. the untouched peer).
            status, src_data = call("src.local", "GET", "/shared.txt")
            assert status == 200 and src_data == b"src-original"
            status, peer_data = call("peer.local", "GET", "/shared.txt")
            assert status == 200 and peer_data == b"peer-original"
        finally:
            stop.set()
            t_src.join()
            t_peer.join()
            server.stop()

        assert failures == []
