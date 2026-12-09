# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Tests for the optional WsgiDAV review-draft (sealed snapshot) feature.

Coverage mirrors the task contract:

* editors keep the original WebDAV URL for PUT/GET/DELETE under pre-existing
  directories and the shared authentication protects both planes;
* sealing returns a monotonic draft number and captures one consistent whole
  file group (never partial upload bytes);
* drafts are immutable, many are readable at once and survive later
  overwrites/deletes;
* withdrawal rejects new requests while in-flight body downloads complete;
* background GC is observable, non-blocking and reclaims real disk blocks
  (64 x 1 MiB random drafts -> keep earliest+latest -> >= 48 MiB freed);
* SIGKILL recovery keeps confirmed edits/seals/withdrawals effective and the
  restarted service can download retained drafts, upload and reclaim again.
"""

import base64
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests
import webtest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wsgidav.review.app import build_review_app  # noqa: E402
from wsgidav.review.manager import ReviewManager  # noqa: E402
from wsgidav.review.store import ReviewStore  # noqa: E402

WORKSPACE = Path(__file__).resolve().parent.parent
PYTHON = sys.executable
TOKEN = "test-admin-token"
USERS = {
    "admin": {"password": "admin-pw", "roles": ["admin"]},
    "editor": {"password": "editor-pw", "roles": ["editor"]},
    "reviewer": {"password": "review-pw", "roles": ["reviewer"]},
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def basic_header(user):
    password = USERS[user]["password"]
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def token_header():
    return {"Authorization": f"Bearer {TOKEN}"}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def du_bytes(path):
    out = subprocess.check_output(["du", "-s", "-B1", str(path)], text=True)
    return int(out.split()[0])


def wait_gc(admin, *, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = admin.get("/__review/gc", headers=token_header())
        assert resp.status_code == 200
        gc = resp.json["gc"]
        last = gc
        if gc["state"] in ("done", "failed", "idle", "interrupted"):
            return gc
        time.sleep(0.02)
    raise AssertionError(f"GC did not finish: {last}")


# ---------------------------------------------------------------------------
# in-process WebTest fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def app(tmp_path):
    config = {
        "review": {
            "state_root": str(tmp_path / "share"),
            "admin_token": TOKEN,
            "users": USERS,
            "gc_auto_resume": False,
        },
        "verbose": 0,
        "logging": {"enable": False},
    }
    application = build_review_app(config)
    test_app = webtest.TestApp(application)
    yield test_app, application, tmp_path
    application.shutdown()


@pytest.fixture()
def web(app):
    return app[0]


# ---------------------------------------------------------------------------
# contract tests (in process)
# ---------------------------------------------------------------------------


class TestEditorPlaneUnchanged:
    def test_mkcol_put_get_overwrite_delete_via_original_url(self, web):
        web.request("/pub", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/pub/a.txt", params=b"one", headers=basic_header("editor"), status=201)
        assert web.get("/pub/a.txt", headers=basic_header("editor")).body == b"one"

        web.put("/pub/a.txt", params=b"two-longer", headers=basic_header("editor"), status=204)
        assert web.get("/pub/a.txt", headers=basic_header("editor")).body == b"two-longer"

        web.delete("/pub/a.txt", headers=basic_header("editor"), status=204)
        web.get("/pub/a.txt", headers=basic_header("editor"), status=404)

    def test_put_requires_preexisting_directory(self, web):
        # The task scope is ordinary files under pre-existing directories.
        web.put("/missing-dir/f.txt", params=b"x", headers=basic_header("editor"), status=409)


class TestSealContract:
    def test_seal_returns_monotonic_number_and_captures_group(self, web):
        web.request("/docs", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/docs/a.txt", params=b"aaa", headers=basic_header("editor"), status=201)
        web.put("/docs/b.txt", params=b"bbb",
                headers=basic_header("editor"), status=201)

        resp = web.post_json("/__review/seal", {}, headers=token_header(), status=201)
        body = resp.json
        assert body["ok"] is True
        did = body["draft_id"]
        assert did == "D000001"
        assert body["id"] == "D000001"
        assert body["seq"] == 1 and body["number"] == 1
        assert body["draft_number"] == "D000001"
        draft = body["draft"]
        assert draft["entry_count"] == 2
        assert draft["total_bytes"] == 6
        assert sorted(draft["paths"]) == ["docs/a.txt", "docs/b.txt"]
        assert draft["href"] == "/drafts/D000001/"

        # Reviewer fetches every path through the read-only WebDAV address.
        r = web.get(f"/drafts/{did}/docs/a.txt", headers=basic_header("reviewer"))
        assert r.body == b"aaa"
        r = web.get(f"/drafts/{did}/docs/b.txt", headers=basic_header("reviewer"))
        assert r.body == b"bbb"

        # List + detail endpoints.
        lst = web.get("/__review/drafts", headers=token_header()).json
        assert [d["id"] for d in lst["drafts"]] == ["D000001"]
        detail = web.get(f"/__review/drafts/{did}", headers=token_header()).json["draft"]
        assert detail["paths"] == ["docs/a.txt", "docs/b.txt"]

        # PROPFIND on the draft root is a standard WebDAV 207 with hrefs.
        prop = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:propfind xmlns:D="DAV:"><D:prop>'
            "<D:displayname/><D:getcontentlength/>"
            "</D:prop></D:propfind>"
        )
        r = web.request(
            f"/drafts/{did}", method="PROPFIND",
            headers={**basic_header("reviewer"), "Depth": "1"},
            body=prop.encode("utf-8"), status=207,
        )
        assert "/drafts/D000001/" in r.text
        assert "docs" in r.text

    @pytest.mark.parametrize("alias", ["/review", "/reviews", "/draft",
                                       "/review-drafts", "/snapshots", "/versions"])
    def test_draft_url_aliases(self, web, alias):
        web.request("/d", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/d/f.bin", params=b"alias-bytes", headers=basic_header("editor"), status=201)
        did = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]
        r = web.get(f"{alias}/{did}/d/f.bin", headers=basic_header("reviewer"))
        assert r.status_code == 200 and r.body == b"alias-bytes"

    def test_seal_accepts_rest_alias_post_collection(self, web):
        web.request("/x", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/x/f", params=b"z", headers=basic_header("editor"), status=201)
        r = web.post_json("/__review/drafts", {}, headers=token_header(), status=201)
        assert r.json["draft_id"] == "D000001"
        r = web.post_json("/review-admin/seal", {}, headers=token_header(), status=201)
        assert r.json["draft_id"] == "D000002"


class TestImmutabilityAndMultiDraft:
    def test_overwrite_and_delete_do_not_change_draft(self, web):
        web.request("/p", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/p/f.txt", params=b"v1", headers=basic_header("editor"), status=201)
        d1 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]

        web.put("/p/f.txt", params=b"v2-much-longer", headers=basic_header("editor"), status=204)
        d2 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]
        assert d2 == "D000002"

        web.delete("/p/f.txt", headers=basic_header("editor"), status=204)
        web.get("/p/f.txt", headers=basic_header("editor"), status=404)

        assert web.get(f"/drafts/{d1}/p/f.txt", headers=basic_header("reviewer")).body == b"v1"
        assert web.get(f"/drafts/{d2}/p/f.txt", headers=basic_header("reviewer")).body == b"v2-much-longer"

    def test_group_state_reflects_seal_moment(self, web):
        web.request("/g", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/g/a", params=b"A1", headers=basic_header("editor"), status=201)
        web.put("/g/b", params=b"B1", headers=basic_header("editor"), status=201)
        d1 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft"]
        assert sorted(d1["paths"]) == ["g/a", "g/b"]

        web.put("/g/a", params=b"A2", headers=basic_header("editor"), status=204)
        web.delete("/g/b", headers=basic_header("editor"), status=204)
        d2 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft"]
        assert d2["paths"] == ["g/a"]
        # Old draft keeps the deleted file and old bytes.
        assert web.get("/drafts/D000001/g/b", headers=basic_header("reviewer")).body == b"B1"
        assert web.get("/drafts/D000001/g/a", headers=basic_header("reviewer")).body == b"A1"
        assert web.get("/drafts/D000002/g/a", headers=basic_header("reviewer")).body == b"A2"


class TestAuthorization:
    def test_shared_auth_protects_editor_and_drafts(self, web):
        web.get("/", status=401)
        web.get("/drafts/", status=401)
        web.get("/__review/status", status=401)
        web.get("/", headers=basic_header("editor"), status=200)  # dir browser / root

        # Wrong password rejected by the shared DC.
        bad = {"Authorization": "Basic " + base64.b64encode(b"reviewer:nope").decode()}
        web.get("/drafts/", headers=bad, status=401)

        # Reviewer can read the draft plane once a draft exists.
        web.request("/s", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/s/f", params=b"secret", headers=basic_header("editor"), status=201)
        did = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]
        web.get(f"/drafts/{did}/s/f", headers=basic_header("reviewer"), status=200)

    def test_admin_api_accepts_token_or_admin_basic(self, web):
        web.get("/__review/status", headers=token_header(), status=200)
        web.get("/__review/status", headers=basic_header("admin"), status=200)
        # Editor account is authenticated for WebDAV but not an administrator.
        web.get("/__review/drafts", headers=basic_header("editor"), status=403)
        # A bearer token mismatch is 401 even with a valid-looking user.
        web.get("/__review/status", headers={"Authorization": "Bearer wrong"}, status=401)


class TestWithdrawAndGC:
    def test_withdraw_blocks_new_reads_but_keeps_other_drafts(self, web):
        web.request("/w", method="MKCOL", headers=basic_header("editor"), status=201)
        web.put("/w/a", params=b"aaa", headers=basic_header("editor"), status=201)
        d1 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]
        web.put("/w/a", params=b"bbb", headers=basic_header("editor"), status=204)
        d2 = web.post_json("/__review/seal", {}, headers=token_header(), status=201).json["draft_id"]

        r = web.post_json("/__review/withdraw", {"draft_id": d1}, headers=token_header())
        assert r.json["status"] == "withdrawn"
        # Idempotent repeat.
        r = web.post_json("/__review/withdraw", {"draft_id": d1}, headers=token_header())
        assert r.json["status"] == "withdrawn"

        web.get(f"/drafts/{d1}/w/a", headers=basic_header("reviewer"), status=404)
        web.get(f"/review/{d1}/w/a", headers=basic_header("reviewer"), status=404)
        assert web.get(f"/drafts/{d2}/w/a", headers=basic_header("reviewer")).body == b"bbb"

        # Path-parameter and DELETE/revoke aliases all work.
        web.post(f"/__review/drafts/{d2}/revoke", headers=token_header(), status=200)
        web.get(f"/drafts/{d2}/w/a", headers=basic_header("reviewer"), status=404)

    def test_gc_reclaims_unreferenced_blobs_and_reports_done(self, web, app):
        _wt, application, tmp_path = app
        web.request("/gc", method="MKCOL", headers=basic_header("editor"), status=201)
        for i in range(5):
            web.put("/gc/f.bin", params=bytes([i]) * (256 * 1024),
                    headers=basic_header("editor"), status=(201 if i == 0 else 204))
            web.post_json("/__review/seal", {}, headers=token_header(), status=201)
        # Keep only the latest draft; withdraw the first four.
        for seq in range(1, 5):
            web.post_json("/__review/withdraw", {"draft_id": f"D{seq:06d}"},
                          headers=token_header())
        r = web.post_json("/__review/gc", {}, headers=token_header(), status=202)
        assert r.json["gc"]["state"] in ("running", "done")
        gc = wait_gc(web)
        assert gc["state"] == "done", gc
        assert gc["removed_blobs"] == 4, gc
        # Only the latest blob (and the live hardlink target) remains.
        remaining = [p for p in (tmp_path / "share" / "review" / "blobs").rglob("*") if p.is_file()]
        assert len(remaining) == 1
        # Latest draft still readable.
        assert web.get("/drafts/D000005/gc/f.bin",
                       headers=basic_header("reviewer")).body == bytes([4]) * (256 * 1024)

    def test_gc_status_endpoint_aliases(self, web):
        r = web.get("/__review/gc/status", headers=token_header(), status=200)
        assert r.json["gc"]["state"] in ("idle", "done", "running", "interrupted")
        r = web.post_json("/api/review/reclaim", {}, headers=token_header(), status=202)
        assert "gc" in r.json
        wait_gc(web)


class TestConcurrentSealUpload:
    def test_every_sealed_version_is_complete_under_overlap(self, app):
        _wt, application, _tmp = app
        import cheroot.wsgi

        port = free_port()
        server = cheroot.wsgi.Server(("127.0.0.1", port), application, numthreads=24)
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    requests.get(base + "/__review/status", headers=token_header(), timeout=1)
                    break
                except requests.RequestException:
                    time.sleep(0.05)

            requests.request("MKCOL", base + "/overlap", headers=basic_header("editor"), timeout=10)
            payloads = [os.urandom(128 * 1024 + i * 1024) for i in range(12)]
            payload_set = set(payloads)
            # Publish the first version before the load starts, so every seal
            # in the stress loop observes the file present (atomic replace then
            # keeps a complete target at all times).
            requests.put(base + "/overlap/f.bin", data=payloads[0],
                         headers=basic_header("editor"), timeout=30).raise_for_status()
            errors = []
            sealed = []
            lock = threading.Lock()
            stop = threading.Event()

            def writer():
                i = 0
                while not stop.is_set():
                    data = payloads[i % len(payloads)]
                    r = requests.put(base + "/overlap/f.bin", data=data,
                                    headers=basic_header("editor"), timeout=30)
                    if r.status_code not in (201, 204):
                        errors.append(("PUT", r.status_code, r.text[:200]))
                    i += 1

            def sealer():
                while not stop.is_set():
                    r = requests.post(base + "/__review/seal", json={},
                                      headers=token_header(), timeout=30)
                    if r.status_code != 201:
                        errors.append(("SEAL", r.status_code, r.text[:200]))
                        continue
                    did = r.json()["draft_id"]
                    g = requests.get(base + f"/drafts/{did}/overlap/f.bin",
                                      headers=basic_header("reviewer"), timeout=30)
                    if g.status_code != 200:
                        errors.append(("DRAFT-GET", g.status_code))
                    elif g.content not in payload_set:
                        errors.append(("PARTIAL-OR-UNKNOWN", len(g.content),
                                       hashlib.sha256(g.content).hexdigest()[:16]))
                    with lock:
                        sealed.append(did)

            tw = threading.Thread(target=writer, daemon=True)
            ts = [threading.Thread(target=sealer, daemon=True) for _ in range(3)]
            tw.start()
            for t in ts:
                t.start()
            time.sleep(4.0)
            stop.set()
            tw.join(timeout=10)
            for t in ts:
                t.join(timeout=10)

            assert errors == [], errors[:5]
            assert len(sealed) >= 10, f"only {len(sealed)} seals"
            assert len(set(sealed)) == len(sealed), "draft ids must be unique"
            seqs = sorted(int(d[1:]) for d in sealed)
            # Numbering is assigned under the manager lock; completion order
            # across threads need not match the assigned sequence.
            assert seqs == list(range(1, len(seqs) + 1)), seqs[:10]
        finally:
            server.stop()


class TestGcOverlap:
    def test_gc_runs_while_edits_and_draft_reads_continue(self, app):
        _wt, application, _tmp = app
        import cheroot.wsgi

        port = free_port()
        server = cheroot.wsgi.Server(("127.0.0.1", port), application, numthreads=24)
        thread_errors = []

        def _serve():
            try:
                server.start()
            except BaseException:  # noqa: BLE001
                import traceback
                thread_errors.append(traceback.format_exc())

        threading.Thread(target=_serve, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        try:
            ready = False
            deadline = time.time() + 20
            while time.time() < deadline:
                if thread_errors:
                    raise AssertionError(f"server thread crashed: {thread_errors[0]}")
                try:
                    r = requests.get(base + "/__review/status",
                                     headers=token_header(), timeout=1)
                    if r.status_code == 200:
                        ready = True
                        break
                except requests.RequestException:
                    time.sleep(0.05)
            assert ready, "in-process cheroot server never became ready"

            requests.request("MKCOL", base + "/gco",
                             headers=basic_header("editor"), timeout=10).raise_for_status()
            payloads = [os.urandom(256 * 1024) for _ in range(12)]
            ids = []
            for payload in payloads:
                requests.put(base + "/gco/f.bin", data=payload,
                              headers=basic_header("editor"), timeout=30).raise_for_status()
                seal_body = requests.post(base + "/__review/seal", json={},
                                          headers=token_header(), timeout=30).json()
                ids.append(seal_body["draft_id"])
            # Retain the earliest and latest; withdraw the middle ten.
            for did in ids[1:-1]:
                r = requests.post(base + "/__review/withdraw", json={"draft_id": did},
                                  headers=token_header(), timeout=30)
                assert r.status_code == 200

            errors = []
            stop = threading.Event()

            def editor_loop():
                while not stop.is_set():
                    data = os.urandom(4096)
                    r = requests.put(base + "/gco/live.bin", data=data,
                                     headers=basic_header("editor"), timeout=30)
                    if r.status_code not in (201, 204):
                        errors.append(("PUT", r.status_code))
                    r = requests.delete(base + "/gco/live.bin",
                                        headers=basic_header("editor"), timeout=30)
                    if r.status_code not in (204, 404):
                        errors.append(("DELETE", r.status_code))

            def reader_loop():
                while not stop.is_set():
                    for did, payload in ((ids[0], payloads[0]), (ids[-1], payloads[-1])):
                        r = requests.get(base + f"/drafts/{did}/gco/f.bin",
                                         headers=basic_header("reviewer"), timeout=30)
                        if r.status_code != 200 or r.content != payload:
                            errors.append(("DRAFT-READ", did, r.status_code))

            te = threading.Thread(target=editor_loop, daemon=True)
            tr = threading.Thread(target=reader_loop, daemon=True)
            te.start()
            tr.start()

            r = requests.post(base + "/__review/gc", json={},
                              headers=token_header(), timeout=30)
            assert r.status_code == 202
            # Let the load overlap the sweep (and any later batches).
            time.sleep(2.0)
            stop.set()
            te.join(timeout=10)
            tr.join(timeout=10)

            gc = None
            for _ in range(200):
                g = requests.get(base + "/__review/gc", headers=token_header(),
                                 timeout=10).json()["gc"]
                gc = g
                if g["state"] in ("done", "failed"):
                    break
                time.sleep(0.05)
            assert gc and gc["state"] == "done", gc
            assert errors == [], errors[:5]

            # The two retained drafts and the current file stay readable.
            assert requests.get(base + f"/drafts/{ids[0]}/gco/f.bin",
                                 headers=basic_header("reviewer")).content == payloads[0]
            assert requests.get(base + f"/drafts/{ids[-1]}/gco/f.bin",
                                 headers=basic_header("reviewer")).content == payloads[-1]
        finally:
            server.stop()


# ---------------------------------------------------------------------------
# persistence / recovery unit tests
# ---------------------------------------------------------------------------


class TestStoreRecovery:
    def test_reopen_preserves_seal_and_withdrawal(self, tmp_path):
        root = tmp_path / "store"
        mgr = ReviewManager(root, users=USERS, admin_token=TOKEN, gc_auto_resume=False)
        (Path(mgr.live_dir) / "docs").mkdir(parents=True)
        live_file = Path(mgr.live_dir) / "docs" / "a.txt"
        live_file.write_bytes(b"persisted-v1")
        info = mgr.seal()
        assert info["draft_id"] == "D000001"
        # Simulate a crashed upload temp and an orphan blob file.
        Path(mgr.live_dir, ".review-tmp-dead.part").write_bytes(b"partial")
        orphan_dir = Path(mgr.store.blob_root) / "zz"
        orphan_dir.mkdir(parents=True)
        (orphan_dir / "orphanblob").write_bytes(b"orphan")
        mgr.shutdown()

        store = ReviewStore(root)
        store.recover()
        assert not (Path(mgr.live_dir) / ".review-tmp-dead.part").exists()
        assert not (orphan_dir / "orphanblob").exists()
        draft = store.resolve_draft("D000001")
        assert draft is not None and draft["status"] == "active"
        blob_path = store.blob_abspath(draft["entries"][0])
        assert Path(blob_path).exists() and Path(blob_path).read_bytes() == b"persisted-v1"
        store.close()

        # Withdrawal is durable across reopen (checked at the store layer).
        mgr2 = ReviewManager(root, users=USERS, admin_token=TOKEN, gc_auto_resume=False)
        mgr2.withdraw("D000001")
        mgr2.shutdown()
        store2 = ReviewStore(root)
        d = store2.resolve_draft("D000001")
        assert d["status"] == "withdrawn"
        store2.close()
        mgr3 = ReviewManager(root, users=USERS, admin_token=TOKEN, gc_auto_resume=False)
        assert mgr3.resolve_dav_node("/D000001/docs/a.txt") is None
        mgr3.shutdown()


# ---------------------------------------------------------------------------
# real subprocess server helpers (disk / inflight / crash)
# ---------------------------------------------------------------------------


class RealServer:
    def __init__(self, tmp_path, name, port=None, *, extra_config=None):
        self.root = Path(tmp_path) / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = self.root / "share"
        self.config_path = self.root / "server.yaml"
        self.log_path = self.root / "server.log"
        self.port = port or free_port()
        self.proc = None
        self.log_fh = None
        config = {
            "host": "127.0.0.1",
            "port": self.port,
            "verbose": 1,
            "review": {
                "state_root": str(self.state),
                "admin_token": TOKEN,
                "admin_users": ["admin"],
                "gc_auto_resume": True,
                "users": USERS,
            },
        }
        if extra_config:
            config.update(extra_config)
        self.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self, *, script=None):
        self.log_fh = open(self.log_path, "wb")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(WORKSPACE)
        cmd = [PYTHON, "-m", "wsgidav.review.cli", "serve",
               str(self.config_path), "--port", str(self.port), "--no-management"]
        if script is not None:
            cmd = ["bash", str(script), str(self.config_path),
                   "--port", str(self.port), "--no-management"]
        self.proc = subprocess.Popen(
            cmd, cwd=str(WORKSPACE), env=env,
            stdout=self.log_fh, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid,
        )
        self.wait_ready()
        return self

    def wait_ready(self, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                log = self.log_path.read_text(errors="replace") if self.log_path.exists() else ""
                raise RuntimeError(f"server exited rc={self.proc.returncode}\n{log[-3000:]}")
            try:
                r = requests.get(self.base + "/__review/status", headers=token_header(), timeout=2)
                if r.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.2)
        raise RuntimeError("server not ready")

    def stop(self):
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            self.proc.wait(timeout=15)
        except Exception:
            self.kill9()
        finally:
            if self.log_fh:
                self.log_fh.close()
                self.log_fh = None

    def kill9(self):
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(timeout=15)
        if self.log_fh:
            self.log_fh.close()
            self.log_fh = None

    def seal(self, note=None):
        r = requests.post(self.base + "/__review/seal", json={"note": note} if note else {},
                          headers=token_header(), timeout=60)
        assert r.status_code == 201, (r.status_code, r.text[:500])
        return r.json()["draft_id"]

    def withdraw(self, did):
        r = requests.post(self.base + "/__review/withdraw", json={"draft_id": did},
                          headers=token_header(), timeout=30)
        assert r.status_code == 200, (r.status_code, r.text[:500])
        return r.json()["status"]

    def gc_wait(self, timeout=180):
        r = requests.post(self.base + "/__review/gc", json={},
                          headers=token_header(), timeout=30)
        assert r.status_code == 202, (r.status_code, r.text[:500])
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = requests.get(self.base + "/__review/gc", headers=token_header(), timeout=10)
            gc = r.json()["gc"]
            if gc["state"] in ("done", "failed"):
                return gc
            time.sleep(0.1)
        raise AssertionError("GC timeout")

    def put(self, path, data, user="editor"):
        r = requests.put(self.base + path, data=data, headers=basic_header(user), timeout=120)
        assert r.status_code in (201, 204), (path, r.status_code, r.text[:300])
        return r

    def get(self, path, user="reviewer", **kw):
        headers = basic_header(user) if user else {}
        headers.update(kw.pop("headers", {}) or {})
        return requests.get(self.base + path, headers=headers, timeout=120, **kw)


class TestDiskReclamation64:
    def test_64_random_1mib_drafts_keep_ends_reclaim_48mib(self, tmp_path):
        server = RealServer(tmp_path, "disk64").start()
        try:
            r = requests.request("MKCOL", server.base + "/layout",
                                 headers=basic_header("editor"), timeout=30)
            assert r.status_code in (201, 405), r.status_code

            rng = random.Random(20261209)
            contents = {}
            ids = []
            for i in range(1, 65):
                data = bytes(rng.getrandbits(8) for _ in range(1024 * 1024))
                contents[i] = data
                server.put("/layout/master.bin", data)
                did = server.seal()
                assert did == f"D{i:06d}", (i, did)
                ids.append(did)

            before = du_bytes(server.state)
            for did in ids[1:-1]:
                assert server.withdraw(did) == "withdrawn"

            gc = server.gc_wait()
            assert gc["state"] == "done", gc
            assert gc["removed_blobs"] == 62, gc
            time.sleep(0.3)  # let namespace accounting settle

            after = du_bytes(server.state)
            reclaimed = before - after
            assert reclaimed >= 48 * 1024 * 1024, (
                f"reclaimed {reclaimed} bytes ({reclaimed/1048576:.2f} MiB), "
                f"before={before} after={after}"
            )

            # Current file and the two retained drafts are separately readable.
            assert server.get("/layout/master.bin", user="editor").content == contents[64]
            assert server.get(f"/drafts/{ids[0]}/layout/master.bin").content == contents[1]
            assert server.get(f"/drafts/{ids[-1]}/layout/master.bin").content == contents[64]
            r = server.get(f"/drafts/{ids[2]}/layout/master.bin")
            assert r.status_code == 404
        finally:
            server.stop()


class TestInFlightDownload:
    def test_slow_download_survives_withdraw_and_gc(self, tmp_path):
        server = RealServer(tmp_path, "inflight").start()
        try:
            requests.request("MKCOL", server.base + "/big",
                             headers=basic_header("editor"), timeout=30).raise_for_status()
            rng = random.Random(4242)
            big = bytes(rng.getrandbits(8) for _ in range(4 * 1024 * 1024))
            want = hashlib.sha256(big).hexdigest()
            server.put("/big/blob.bin", big)
            did = server.seal()

            parsed = urlparse(server.base)
            sock = socket.create_connection(("127.0.0.1", parsed.port), timeout=60)
            req = (
                f"GET /drafts/{did}/big/blob.bin HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                f"Authorization: {basic_header('reviewer')['Authorization']}\r\n"
                "Connection: close\r\n\r\n"
            )
            sock.sendall(req.encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            head, _, body = buf.partition(b"\r\n\r\n")
            assert b"200 OK" in head.split(b"\r\n")[0], head[:200]

            # Read a meaningful prefix while the server streams slowly enough.
            while len(body) < 300_000:
                piece = sock.recv(65536)
                if not piece:
                    break
                body += piece
                time.sleep(0.01)

            assert server.withdraw(did) == "withdrawn"
            assert server.get(f"/drafts/{did}/big/blob.bin").status_code == 404
            gc = server.gc_wait()
            assert gc["state"] == "done", gc

            sock.settimeout(60)
            while True:
                piece = sock.recv(65536)
                if not piece:
                    break
                body += piece
            sock.close()
            assert len(body) == len(big), (len(body), len(big))
            assert hashlib.sha256(body).hexdigest() == want
        finally:
            server.stop()


class TestCrashRecovery:
    def test_sigkill_during_gc_then_restart(self, tmp_path):
        server = RealServer(tmp_path, "crash").start()
        try:
            requests.request("MKCOL", server.base + "/docs",
                             headers=basic_header("editor"), timeout=30).raise_for_status()
            a = b"version-A-" + os.urandom(2048)
            server.put("/docs/a.txt", a)
            d1 = server.seal()
            b = b"version-B-" + os.urandom(2048)
            server.put("/docs/a.txt", b)
            d2 = server.seal()

            server.withdraw(d1)
            requests.post(server.base + "/__review/gc", json={}, headers=token_header(), timeout=10)
            time.sleep(0.05)
            server.kill9()

            # Restart with the SAME persistent directory/config.
            server.start()
            assert server.get(f"/drafts/{d1}/docs/a.txt").status_code == 404
            r = server.get(f"/drafts/{d2}/docs/a.txt")
            assert r.status_code == 200 and r.content == b

            gc = server.gc_wait()
            assert gc["state"] == "done", gc

            c = b"version-C-after-restart-" + os.urandom(1024)
            server.put("/docs/c.txt", c)
            d3 = server.seal()
            assert server.get(f"/drafts/{d3}/docs/c.txt").content == c
            assert server.get("/docs/a.txt", user="editor").content == b

            import sqlite3
            con = sqlite3.connect(server.state / "review" / "review.sqlite3")
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            con.close()

            # A second abrupt restart keeps everything readable.
            server.kill9()
            server.start()
            assert server.get(f"/drafts/{d2}/docs/a.txt").content == b
            assert server.get(f"/drafts/{d3}/docs/c.txt").content == c
        finally:
            server.stop()


class TestShippedLauncher:
    def test_start_script_and_sample_config(self, tmp_path):
        script = WORKSPACE / "start_review.sh"
        assert script.exists()
        subprocess.run(["bash", "-n", str(script)], check=True)
        sample = yaml.safe_load((WORKSPACE / "review_wsgidav.yaml").read_text())
        assert sample["review"]["state_root"].endswith("/review-data")
        assert sample["review"]["users"]["editor"]["password"]

        # The shipped script can launch with a test config on an ephemeral port.
        server = RealServer(tmp_path, "launcher")
        try:
            server.start(script=script)
            r = requests.get(server.base + "/__review/status", headers=token_header(), timeout=10)
            # The sample-style config written by RealServer uses TOKEN; the
            # launcher only wraps the module, so readiness proves the script.
            assert r.status_code == 200
        finally:
            server.stop()

    def test_cli_client_against_running_server(self, tmp_path):
        server = RealServer(tmp_path, "cli").start()
        try:
            out = subprocess.run(
                [PYTHON, "-m", "wsgidav.review.cli", "status",
                 "--url", server.base + "/__review", "--token", TOKEN],
                cwd=str(WORKSPACE), env={**os.environ, "PYTHONPATH": str(WORKSPACE)},
                capture_output=True, text=True, timeout=30,
            )
            assert out.returncode == 0, out.stderr
            body = json.loads(out.stdout)
            assert body["service"] == "wsgidav-review-drafts"
        finally:
            server.stop()
