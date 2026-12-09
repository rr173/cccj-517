# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Coordinator for review drafts.

A single :class:`ReviewManager` lives inside the serving process and owns the
single in-process serialization lock ``_txn`` that orders:

* editor namespace commits (atomic temp-file rename / unlink / mkdir),
* seal snapshots (tree walk + blob link + draft record commit),
* withdrawal status changes,
* GC sweep batches.

Because every one of those operations takes the same lock for its
namespace/metadata critical section, a seal observes one serialization point:
it either sees the complete state before a concurrent commit or the complete
state after it.  A upload whose body is still streaming into its temp file is
invisible to the seal (the temp name is skipped and the target name is only
published by an atomic rename after fsync).
"""

import logging
import os
import threading
import time

from wsgidav.review.store import (
    UPLOAD_TMP_PREFIX,
    ReviewStore,
    draft_id_for_seq,
    fsync_dir,
)

__docformat__ = "reStructuredText"

_logger = logging.getLogger("wsgidav.review.manager")

GC_BATCH_SIZE = 64


class DraftUnavailable(KeyError):
    """Raised when a draft reference does not resolve to an active draft."""


class LeasedBlobFile:
    """File wrapper that releases the manager's reader lease on close."""

    def __init__(self, fh, manager, draft_id):
        self._fh = fh
        self._manager = manager
        self._draft_id = draft_id
        self._closed = False

    def read(self, *args, **kwargs):
        return self._fh.read(*args, **kwargs)

    def seek(self, *args, **kwargs):
        return self._fh.seek(*args, **kwargs)

    def tell(self, *args, **kwargs):
        return self._fh.tell(*args, **kwargs)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.close()
        finally:
            self._manager.release_reader(self._draft_id)

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ReviewManager:
    """Thread-safe draft lifecycle and garbage collection coordinator."""

    def __init__(
        self,
        state_root,
        *,
        users=None,
        admin_token=None,
        gc_auto_resume=True,
        gc_batch_size=GC_BATCH_SIZE,
    ):
        self.store = ReviewStore(state_root)
        self.state_root = self.store.state_root
        self.live_dir = self.store.live_dir
        self.users = users or {}
        self.admin_token = admin_token or os.environ.get("REVIEW_ADMIN_TOKEN") or ""
        self.gc_batch_size = int(gc_batch_size)

        # Single re-entrant lock serializing all namespace+metadata
        # transitions in this process.
        self._txn = threading.RLock()

        # In-flight draft body downloads (for observability and for tests).
        self._readers = {}
        self._readers_lock = threading.Lock()

        self._gc_thread = None
        self._gc_start_lock = threading.Lock()
        self._gc_stop = threading.Event()
        self._gc_status = None

        # Recover a consistent store after a possible crash and resume an
        # interrupted reclamation so a restarted service keeps reclaiming.
        self.store.recover()
        if gc_auto_resume and self.store.has_withdrawn_drafts():
            try:
                self.start_gc()
            except Exception:  # noqa: BLE001
                _logger.exception("Auto-resume GC failed on startup")

    # ------------------------------------------------------------------ info

    def draft_href(self, draft_id):
        return f"/drafts/{draft_id}/"

    def draft_info(self, draft, *, base_url=None):
        info = {
            "id": draft["id"],
            "draft_id": draft["id"],
            "draft_number": draft["id"],
            "seq": draft["seq"],
            "number": draft["seq"],
            "revision": draft["seq"],
            "created_at": draft["created_at"],
            "note": draft.get("note"),
            "status": draft["status"],
            "withdrawn_at": draft.get("withdrawn_at"),
            "entry_count": draft["entry_count"],
            "total_bytes": draft["total_bytes"],
            "href": self.draft_href(draft["id"]),
            "paths": [e["path"] for e in draft["entries"]],
        }
        if base_url:
            info["url"] = base_url.rstrip("/") + self.draft_href(draft["id"])
        return info

    def list_drafts(self, *, include_withdrawn=True, base_url=None):
        drafts = self.store.list_drafts()
        if not include_withdrawn:
            drafts = [d for d in drafts if d["status"] == "active"]
        return [self.draft_info(d, base_url=base_url) for d in drafts]

    def get_draft_info(self, ref, *, base_url=None):
        draft = self.store.resolve_draft(ref)
        if draft is None:
            return None
        return self.draft_info(draft, base_url=base_url)

    def status(self, *, base_url=None):
        drafts = self.store.list_drafts()
        active = [d for d in drafts if d["status"] == "active"]
        withdrawn = [d for d in drafts if d["status"] == "withdrawn"]
        return {
            "service": "wsgidav-review-drafts",
            "state": "ok",
            "state_root": self.state_root,
            "live_root": self.live_dir,
            "draft_prefix": "/drafts/",
            "admin_prefixes": ["/__review", "/review-admin", "/admin/review", "/api/review"],
            "drafts_total": len(drafts),
            "drafts_active": len(active),
            "drafts_withdrawn": len(withdrawn),
            "active_readers": self.active_reader_count(),
            "gc": self.gc_status(),
        }

    # ------------------------------------------------------------------ seal

    def seal(self, note=None, *, base_url=None):
        """Seal the complete current committed file group; return draft info."""
        with self._txn:
            seq = self.store.next_seq()
            draft_id = draft_id_for_seq(seq)
            entries, total = self._snapshot_tree(draft_id, seq)
            now, total = self.store.commit_seal(
                seq, draft_id, note, entries
            )
            draft = self.store.get_draft(draft_id=draft_id)
        _logger.info(
            "Sealed draft %s: %d files, %d bytes (note=%r)",
            draft_id, len(entries), total, note,
        )
        return self.draft_info(draft, base_url=base_url)

    def _snapshot_tree(self, draft_id, seq):
        """Walk ``live_dir`` and import every committed regular file.

        The caller holds ``self._txn``; editor commits take the same lock for
        their rename/unlink critical section, so the walk is a single
        serialization point.  In-progress upload temp files are skipped.
        """
        entries = []
        touched_shards = set()
        for dirpath, dirnames, filenames in os.walk(self.live_dir):
            # Do not descend into anything that looks like a staging dir.
            dirnames.sort()
            for name in sorted(filenames):
                if name.startswith(UPLOAD_TMP_PREFIX):
                    continue
                full_path = os.path.join(dirpath, name)
                if os.path.islink(full_path):
                    # Only ordinary regular files are part of a manuscript.
                    continue
                try:
                    st = os.stat(full_path)
                except FileNotFoundError:
                    # Concurrent unlink cannot happen because we hold _txn and
                    # deletes take it; keep the guard for robustness.
                    continue
                if not os.path.isfile(full_path):
                    continue

                rel_posix = os.path.relpath(full_path, self.live_dir).replace(
                    os.sep, "/"
                )
                if rel_posix in (".", "") or rel_posix.startswith("../"):
                    continue

                blob_id = uuid_hex()
                shard, relpath, blob_path = self.store.new_blob_target(blob_id)
                self._import_file(full_path, blob_path, shard)
                touched_shards.add(os.path.dirname(blob_path))

                entries.append(
                    {
                        "path": rel_posix,
                        "blob_id": blob_id,
                        "shard": shard,
                        "relpath": relpath,
                        "size": int(st.st_size),
                        "mode": stat_mode(st),
                        "mtime_ns": int(st.st_mtime_ns),
                    }
                )
        for shard_dir in touched_shards:
            fsync_dir(shard_dir)
        fsync_dir(self.store.blob_root)
        return entries, sum(int(e["size"]) for e in entries)

    @staticmethod
    def _import_file(src, dst, shard):
        """Publish immutable blob bytes at ``dst``.

        A hard link shares the live inode (zero extra blocks and instant);
        fall back to a fsync'ed copy when hard links are unavailable.
        """
        try:
            os.link(src, dst)
            return "link"
        except OSError:
            pass
        # Copy via a temp file in the same shard directory, then atomic rename.
        tmp_path = None
        try:
            import tempfile

            _fd, tmp_path = tempfile.mkstemp(
                prefix=".blob-", suffix=".tmp", dir=os.path.dirname(dst)
            )
            with os.fdopen(_fd, "wb") as out, open(src, "rb") as inp:
                while True:
                    chunk = inp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_path, dst)
            fsync_dir(os.path.dirname(dst))
            return "copy"
        except Exception:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

    # ------------------------------------------------------- editor commits

    def commit_upload(self, tmp_path, target_path):
        """Atomically publish a fully written upload temp file."""
        with self._txn:
            os.replace(tmp_path, target_path)
            fsync_dir(os.path.dirname(target_path) or ".")

    def discard_upload(self, tmp_path):
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass

    def delete_path(self, path):
        with self._txn:
            os.unlink(path)
            fsync_dir(os.path.dirname(path) or ".")

    def remove_tree(self, path):
        import shutil

        with self._txn:
            shutil.rmtree(path)
            fsync_dir(os.path.dirname(path) or ".")

    def mkdir_path(self, path):
        with self._txn:
            os.mkdir(path)
            fsync_dir(os.path.dirname(path) or ".")

    def rename_path(self, src, dst):
        with self._txn:
            os.replace(src, dst)
            fsync_dir(os.path.dirname(dst) or ".")
            fsync_dir(os.path.dirname(src) or ".")

    # -------------------------------------------------------------- withdraw

    def withdraw(self, ref):
        """Mark a draft withdrawn. Confirmation is the durable status commit."""
        with self._txn:
            draft = self.store.resolve_draft(ref)
            if draft is None:
                return None
            if draft["status"] == "withdrawn":
                return self.draft_info(draft)
            changed = self.store.withdraw_draft(draft["id"])
            if not changed:
                draft = self.store.get_draft(draft_id=draft["id"])
                return self.draft_info(draft)
            draft = self.store.get_draft(draft_id=draft["id"])
        _logger.info("Withdrew draft %s", draft["id"])
        return self.draft_info(draft)

    # ------------------------------------------------------------------ GC

    def start_gc(self):
        """Start a background reclamation run (idempotent while running)."""
        with self._gc_start_lock:
            running = self.store.get_running_gc_job()
            if running is not None:
                thread = self._gc_thread
                if thread is not None and thread.is_alive():
                    self._gc_status = self._job_status(running)
                    return self._gc_status
            self._gc_stop.clear()
            job_id = self.store.create_gc_job()
            self._gc_status = self._job_status(
                self.store.get_running_gc_job() or {"id": job_id, "state": "running"}
            )
            thread = threading.Thread(
                target=self._gc_worker,
                args=(job_id,),
                name="wsgidav-review-gc",
                daemon=True,
            )
            self._gc_thread = thread
            thread.start()
            return self._gc_status

    def gc_status(self):
        job = self.store.get_running_gc_job()
        if job is None:
            job = self.store.get_last_gc_job()
        if job is None:
            return {"state": "idle", "running": False}
        return self._job_status(job)

    @staticmethod
    def _job_status(job):
        state = job.get("state")
        return {
            "job_id": job.get("id"),
            "state": state,
            "running": state == "running",
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "removed_blobs": job.get("removed_blobs", 0),
            "removed_bytes": job.get("removed_bytes", 0),
            "removed_links": job.get("removed_links", 0),
            "error": job.get("error"),
        }

    def gc_wait(self, timeout=120):
        """Wait for the current/last GC worker to finish (tests/CLI)."""
        thread = self._gc_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        return self.gc_status()

    def _gc_worker(self, job_id):
        totals = {"removed_blobs": 0, "removed_bytes": 0, "removed_links": 0}
        try:
            while not self._gc_stop.is_set():
                batch = self._gc_sweep_batch()
                if not batch:
                    break
                for row, _blocks in batch:
                    totals["removed_blobs"] += 1
                    totals["removed_bytes"] += int(row["size"])
                    totals["removed_links"] += 1
                self.store.gc_job_totals(job_id, **totals)
            # All unreferenced blob entries are gone; drop withdrawn records.
            with self._txn:
                self.store.delete_withdrawn_drafts()
            # Fold the transaction log into the main database and truncate the
            # WAL so the persistent directory's disk usage reflects the
            # reclaimed blocks promptly.
            self.store.checkpoint_wal()
            self.store.set_meta(
                "last_gc",
                {"finished_at": time.time(), **totals},
            )
            self.store.finish_gc_job(job_id, "done", **totals)
            _logger.info("GC %s completed: %s", job_id, totals)
        except Exception as exc:  # noqa: BLE001
            _logger.exception("GC %s failed", job_id)
            try:
                self.store.finish_gc_job(job_id, "failed", error=str(exc), **totals)
            except Exception:  # noqa: BLE001
                _logger.exception("Failed to record GC failure")

    def _gc_sweep_batch(self):
        """Unlink one batch of blob entries not referenced by active drafts."""
        batch_stats = []
        with self._txn:
            keep = self.store.active_blob_ids()
            rows = self.store.list_blob_rows()
            garbage = [r for r in rows if r["id"] not in keep]
            for row in garbage[: self.gc_batch_size]:
                path = self.store.blob_abspath(row)
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                self.store.delete_blob_row(row["id"])
                batch_stats.append((row, 0))
            if batch_stats:
                fsync_dir(self.store.blob_root)
                # Remove now-empty shard directories.
                for shard in os.listdir(self.store.blob_root):
                    shard_dir = os.path.join(self.store.blob_root, shard)
                    if os.path.isdir(shard_dir):
                        try:
                            if not os.listdir(shard_dir):
                                os.rmdir(shard_dir)
                        except OSError:
                            pass
        return batch_stats

    # ------------------------------------------------------------- readers

    def active_reader_count(self):
        with self._readers_lock:
            return sum(self._readers.values())

    def _add_reader(self, draft_id):
        with self._readers_lock:
            self._readers[draft_id] = self._readers.get(draft_id, 0) + 1

    def release_reader(self, draft_id):
        with self._readers_lock:
            n = self._readers.get(draft_id, 0)
            if n <= 1:
                self._readers.pop(draft_id, None)
            else:
                self._readers[draft_id] = n - 1

    def open_blob_reader(self, draft, entry):
        """Open an immutable draft blob for streaming.

        The active-status re-check and the ``open()`` happen while holding the
        same lock used by withdrawal/GC decisions, so a download that reaches
        this point owns an open inode before any GC unlink; Linux keeps the
        data alive until the stream closes even if the directory entry is
        removed meanwhile.
        """
        with self._txn:
            current = self.store.get_draft(draft_id=draft["id"])
            if current is None or current["status"] != "active":
                raise DraftUnavailable(draft["id"])
            path = self.store.blob_abspath(entry["relpath"])
            fh = open(path, "rb")  # noqa: SIM115 - wrapped/closed by caller
            self._add_reader(draft["id"])
        return LeasedBlobFile(fh, self, draft["id"])

    # ------------------------------------------------------- DAV resolution

    def resolve_dav_node(self, path):
        """Resolve a share-relative DAV path to a virtual draft-tree node.

        Returns a descriptor dict, or ``None`` when the path does not exist
        (including references to withdrawn/unknown drafts).
        """
        from urllib.parse import unquote

        if path is None:
            path = "/"
        path = str(path)
        if path == "*":
            return {"kind": "index"}
        raw_parts = [p for p in path.strip("/").split("/") if p != ""]
        parts = [unquote(p) for p in raw_parts]
        if not parts:
            return {"kind": "index"}

        draft = self.store.resolve_draft(parts[0])
        if draft is None or draft["status"] != "active":
            return None

        if len(parts) == 1:
            return {"kind": "draft_root", "draft": draft}

        rel = "/".join(parts[1:])
        for entry in draft["entries"]:
            if entry["path"] == rel:
                return {"kind": "file", "draft": draft, "entry": entry}
        prefix = rel + "/"
        if any(e["path"].startswith(prefix) for e in draft["entries"]):
            return {"kind": "dir", "draft": draft, "dir": rel}
        return None

    def list_children(self, draft, dir_rel=""):
        """Return direct children of a draft directory.

        Returns ``[(name, is_collection), ...]`` sorted by name.
        """
        prefix = (dir_rel + "/") if dir_rel else ""
        names = {}
        for entry in draft["entries"]:
            p = entry["path"]
            if dir_rel:
                if not p.startswith(prefix):
                    continue
                rest = p[len(prefix):]
            else:
                rest = p
            if not rest:
                continue
            first = rest.split("/", 1)[0]
            is_dir = "/" in rest
            if first not in names or is_dir:
                names[first] = is_dir
        return sorted(names.items(), key=lambda kv: (not kv[1], kv[0]))

    def list_draft_refs(self):
        """Active draft ids for the /drafts/ index collection."""
        return [d["id"] for d in self.store.list_drafts(status="active")]

    def shutdown(self):
        self._gc_stop.set()
        thread = self._gc_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self.store.close()


def uuid_hex():
    import uuid

    return uuid.uuid4().hex


def stat_mode(st_result):
    import stat as stat_module

    try:
        return stat_module.S_IMODE(st_result.st_mode)
    except Exception:  # noqa: BLE001
        return 0o644
