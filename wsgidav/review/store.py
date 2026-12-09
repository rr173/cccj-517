# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Durable on-disk persistence for review drafts.

Layout of the *dedicated persistent directory* (``state_root``)::

    <state_root>/
        live/                     # the editor WebDAV root (ordinary files)
        review/
            review.sqlite3        # drafts, blob index, GC jobs (atomic txns)
            blobs/<aa>/<blob_id>  # immutable sealed file data (hard links or
                                  # copies of the live bytes at seal time)
            tmp/                  # staging area for copy-imported blobs

The SQLite database runs in WAL mode with ``synchronous=FULL``; every state
transition (seal commit, withdrawal, GC batch) is a single transaction.  Blob
data is created as a hard link (or a fsync'ed copy) before its index row is
committed, so a crash can only leave *orphan* data files (cleaned on the next
open), never a draft pointing at missing or partial bytes.
"""

import json
import os
import shutil
import sqlite3
import threading
import time
import uuid

__docformat__ = "reStructuredText"

#: Prefix used for in-progress editor upload temp files inside ``live/``.
UPLOAD_TMP_PREFIX = ".review-tmp-"

#: Draft number format: ``D`` + zero-padded monotonic sequence.
DRAFT_ID_TEMPLATE = "D{seq:06d}"


def draft_id_for_seq(seq):
    return DRAFT_ID_TEMPLATE.format(seq=int(seq))


def parse_draft_ref(ref):
    """Resolve a user/URL draft reference to a sequence number.

    Accepts ``D000001``, ``d1``, ``draft-7``, ``#7`` or plain ``7``.
    Returns ``None`` if the reference is not a numeric draft reference.
    """
    if ref is None:
        return None
    s = str(ref).strip()
    if not s:
        return None
    lowered = s.lower()
    for prefix in ("draft-", "draft_", "draft", "d", "#"):
        if lowered.startswith(prefix) and len(lowered) > len(prefix):
            s = s[len(prefix):] if prefix in ("d", "#") else s[len(prefix):]
            lowered = s.lower()
            break
    s = s.strip("-_ ")
    if s.isdigit():
        return int(s)
    return None


def fsync_dir(path):
    """Fsync a directory so that namespace changes (link/unlink/rename) survive."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        # Some filesystems (e.g. certain overlay/tmp mounts) do not support
        # directory fsync; the data itself is still durable where possible.
        pass
    finally:
        os.close(fd)


class ReviewStore:
    """Thread-safe SQLite-backed store for draft metadata and blob index."""

    def __init__(self, state_root):
        self.state_root = os.path.abspath(str(state_root))
        self.live_dir = os.path.join(self.state_root, "live")
        self.meta_dir = os.path.join(self.state_root, "review")
        self.blob_root = os.path.join(self.meta_dir, "blobs")
        self.tmp_dir = os.path.join(self.meta_dir, "tmp")
        for path in (
            self.state_root,
            self.live_dir,
            self.meta_dir,
            self.blob_root,
            self.tmp_dir,
        ):
            os.makedirs(path, exist_ok=True)

        self.db_path = os.path.join(self.meta_dir, "review.sqlite3")
        self._db_lock = threading.RLock()
        # autocommit-ish connection; we issue explicit BEGIN/COMMIT.
        self._conn = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    # -- schema / recovery -------------------------------------------------

    def _init_schema(self):
        with self._db_lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS drafts (
                    seq           INTEGER PRIMARY KEY,
                    id            TEXT NOT NULL UNIQUE,
                    created_at    REAL NOT NULL,
                    note          TEXT,
                    status        TEXT NOT NULL DEFAULT 'active',
                    withdrawn_at  REAL,
                    entry_count   INTEGER NOT NULL DEFAULT 0,
                    total_bytes   INTEGER NOT NULL DEFAULT 0,
                    manifest      TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS blobs (
                    id          TEXT PRIMARY KEY,
                    shard       TEXT NOT NULL,
                    relpath     TEXT NOT NULL UNIQUE,
                    size        INTEGER NOT NULL,
                    mode        INTEGER NOT NULL DEFAULT 420,
                    created_at  REAL NOT NULL,
                    draft_seq   INTEGER
                );
                CREATE TABLE IF NOT EXISTS gc_jobs (
                    id             TEXT PRIMARY KEY,
                    started_at     REAL NOT NULL,
                    finished_at    REAL,
                    state          TEXT NOT NULL,
                    removed_blobs  INTEGER NOT NULL DEFAULT 0,
                    removed_bytes  INTEGER NOT NULL DEFAULT 0,
                    removed_links  INTEGER NOT NULL DEFAULT 0,
                    error          TEXT
                );
                """
            )

    def recover(self):
        """Bring the store to a consistent state after (possibly crashy) open.

        * an GC job left ``running`` by a sudden exit is marked interrupted;
        * leftover upload temp files in the live tree are removed (they can
          never be part of a committed draft);
        * staged blob copies in ``tmp/`` are removed;
        * blob files without an index row (a seal that died between linking
          and its commit) are removed as orphans.
        """
        now = time.time()
        with self._db_lock:
            self._conn.execute(
                "UPDATE gc_jobs SET state='interrupted', finished_at=?, "
                "error=COALESCE(error, 'process exited during GC') "
                "WHERE state='running'",
                (now,),
            )
            self._conn.commit()

        self._cleanup_live_temps()
        self._cleanup_tmp_dir()
        self._cleanup_orphan_blobs()
        fsync_dir(self.meta_dir)

    def _cleanup_live_temps(self):
        for dirpath, _dirnames, filenames in os.walk(self.live_dir):
            for name in filenames:
                if name.startswith(UPLOAD_TMP_PREFIX):
                    try:
                        os.unlink(os.path.join(dirpath, name))
                    except FileNotFoundError:
                        pass
        fsync_dir(self.live_dir)

    def _cleanup_tmp_dir(self):
        for name in os.listdir(self.tmp_dir):
            path = os.path.join(self.tmp_dir, name)
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
            except FileNotFoundError:
                pass

    def _cleanup_orphan_blobs(self):
        with self._db_lock:
            known = {
                row["relpath"]
                for row in self._conn.execute("SELECT relpath FROM blobs")
            }
        touched_shards = set()
        for shard in os.listdir(self.blob_root):
            shard_dir = os.path.join(self.blob_root, shard)
            if not os.path.isdir(shard_dir):
                continue
            for name in os.listdir(shard_dir):
                path = os.path.join(shard_dir, name)
                rel = os.path.relpath(path, self.meta_dir).replace(os.sep, "/")
                if rel not in known:
                    try:
                        os.unlink(path)
                        touched_shards.add(shard_dir)
                    except FileNotFoundError:
                        pass
            try:
                if not os.listdir(shard_dir):
                    os.rmdir(shard_dir)
            except OSError:
                pass
        for shard_dir in touched_shards:
            fsync_dir(shard_dir)
        fsync_dir(self.blob_root)

    def close(self):
        with self._db_lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def checkpoint_wal(self):
        """Merge the WAL into the main DB and truncate it (space accounting)."""
        with self._db_lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError:
                pass

    # -- small helpers -----------------------------------------------------

    def set_meta(self, key, value):
        with self._db_lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()

    def get_meta(self, key, default=None):
        with self._db_lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        if row is None:
            return default
        return json.loads(row["value"])

    # -- drafts ------------------------------------------------------------

    def next_seq(self):
        with self._db_lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM drafts"
            ).fetchone()
            return int(row["n"])

    def commit_seal(self, seq, draft_id, note, entries, now=None):
        """Atomically persist a sealed draft plus all of its blob index rows.

        ``entries`` is a list of dicts with keys
        ``path, blob_id, relpath, size, mode``.  The blob data files already
        exist (hard-linked/copied and fsync'ed) before this call.
        """
        now = float(now if now is not None else time.time())
        total_bytes = sum(int(e["size"]) for e in entries)
        manifest = json.dumps(entries, ensure_ascii=False, sort_keys=True)
        with self._db_lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                for e in entries:
                    self._conn.execute(
                        "INSERT INTO blobs(id, shard, relpath, size, mode, "
                        "created_at, draft_seq) VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (
                            e["blob_id"],
                            e["shard"],
                            e["relpath"],
                            int(e["size"]),
                            int(e.get("mode", 0o644)),
                            now,
                            seq,
                        ),
                    )
                self._conn.execute(
                    "INSERT INTO drafts(seq, id, created_at, note, status, "
                    "entry_count, total_bytes, manifest) "
                    "VALUES(?, ?, ?, ?, 'active', ?, ?, ?)",
                    (
                        seq,
                        draft_id,
                        now,
                        note,
                        len(entries),
                        total_bytes,
                        manifest,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return now, total_bytes

    def _row_to_draft(self, row):
        draft = dict(row)
        draft["entries"] = json.loads(draft.pop("manifest") or "[]")
        draft["number"] = draft["seq"]
        return draft

    def list_drafts(self, *, status=None):
        sql = "SELECT * FROM drafts"
        params = ()
        if status:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY seq ASC"
        with self._db_lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_draft(r) for r in rows]

    def get_draft(self, draft_id=None, seq=None):
        with self._db_lock:
            if seq is not None:
                row = self._conn.execute(
                    "SELECT * FROM drafts WHERE seq=?", (int(seq),)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM drafts WHERE id=?", (str(draft_id),)
                ).fetchone()
        return self._row_to_draft(row) if row else None

    def resolve_draft(self, ref):
        """Resolve a URL/API draft reference to a draft row or None."""
        if ref is None:
            return None
        draft = self.get_draft(draft_id=str(ref))
        if draft is not None:
            return draft
        seq = parse_draft_ref(ref)
        if seq is not None:
            return self.get_draft(seq=seq)
        return None

    def withdraw_draft(self, draft_id, now=None):
        now = float(now if now is not None else time.time())
        with self._db_lock:
            cur = self._conn.execute(
                "UPDATE drafts SET status='withdrawn', withdrawn_at=? "
                "WHERE id=? AND status='active'",
                (now, draft_id),
            )
            self._conn.commit()
            return cur.rowcount

    def active_blob_ids(self):
        keep = set()
        for draft in self.list_drafts(status="active"):
            for entry in draft["entries"]:
                keep.add(entry["blob_id"])
        return keep

    def has_withdrawn_drafts(self):
        with self._db_lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM drafts WHERE status='withdrawn'"
            ).fetchone()
        return int(row["n"]) > 0

    # -- blobs / GC --------------------------------------------------------

    def list_blob_rows(self):
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM blobs ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def delete_blob_row(self, blob_id):
        with self._db_lock:
            self._conn.execute("DELETE FROM blobs WHERE id=?", (blob_id,))
            self._conn.commit()

    def delete_withdrawn_drafts(self):
        """Drop withdrawn draft records after their blobs were swept."""
        with self._db_lock:
            cur = self._conn.execute(
                "DELETE FROM drafts WHERE status='withdrawn'"
            )
            self._conn.commit()
            return cur.rowcount

    def create_gc_job(self, job_id=None):
        job_id = job_id or ("gc-" + uuid.uuid4().hex[:12])
        now = time.time()
        with self._db_lock:
            self._conn.execute(
                "INSERT INTO gc_jobs(id, started_at, state) VALUES(?, ?, 'running')",
                (job_id, now),
            )
            self._conn.commit()
        return job_id

    def get_running_gc_job(self):
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM gc_jobs WHERE state='running' ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def get_last_gc_job(self):
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM gc_jobs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def finish_gc_job(
        self,
        job_id,
        state,
        *,
        removed_blobs=0,
        removed_bytes=0,
        removed_links=0,
        error=None,
    ):
        now = time.time()
        with self._db_lock:
            self._conn.execute(
                "UPDATE gc_jobs SET finished_at=?, state=?, removed_blobs=?, "
                "removed_bytes=?, removed_links=?, error=? WHERE id=?",
                (
                    now,
                    state,
                    int(removed_blobs),
                    int(removed_bytes),
                    int(removed_links),
                    error,
                    job_id,
                ),
            )
            self._conn.commit()

    def gc_job_totals(self, job_id, **kwargs):
        """Add batch totals to a running GC job."""
        with self._db_lock:
            sets = ", ".join(f"{k}={k}+?" for k in kwargs)
            params = list(kwargs.values()) + [job_id]
            self._conn.execute(
                f"UPDATE gc_jobs SET {sets} WHERE id=?", params
            )
            self._conn.commit()

    # -- path helpers ------------------------------------------------------

    def blob_abspath(self, blob_row_or_relpath):
        if isinstance(blob_row_or_relpath, dict):
            rel = blob_row_or_relpath["relpath"]
        else:
            rel = blob_row_or_relpath
        return os.path.join(self.meta_dir, rel.replace("/", os.sep))

    def new_blob_target(self, blob_id):
        shard = blob_id[:2]
        shard_dir = os.path.join(self.blob_root, shard)
        os.makedirs(shard_dir, exist_ok=True)
        relpath = f"blobs/{shard}/{blob_id}"
        return shard, relpath, os.path.join(self.meta_dir, relpath.replace("/", os.sep))
