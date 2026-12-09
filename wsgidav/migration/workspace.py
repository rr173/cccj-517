# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
A :class:`Workspace` is an independent, self-contained WebDAV unit.

It bundles

* a file system directory (the on-disk storage of the workspace),
* a :class:`~wsgidav.fs_dav_provider.FilesystemProvider` serving that
  directory,
* a dedicated :class:`~wsgidav.lock_man.lock_manager.LockManager` with its
  own lock storage, so lock tokens never collide or leak between workspaces,
* a set of user accounts used to authenticate requests for this workspace.

Workspaces are isolated by design: two workspaces may use identical relative
paths and identical account names, but files and locks of one workspace are
invisible to the other.
"""

import os
import threading

from wsgidav import util
from wsgidav.fs_dav_provider import FilesystemProvider
from wsgidav.lock_man.lock_manager import LockManager
from wsgidav.lock_man.lock_storage import LockStorageDict

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")

#: HTTP methods that modify workspace state and therefore have to be drained
#: before a cutover can commit.
WRITE_METHODS = frozenset(("PUT", "DELETE", "MKCOL", "MOVE", "COPY", "LOCK", "UNLOCK", "PROPPATCH"))


class Workspace:
    """An independently served WebDAV workspace.

    Args:
        name (str): unique, stable identifier of the workspace (also used as
            share/realm name).
        root_folder (str): existing directory that holds the workspace files.
        users (dict | bool): ``True`` for anonymous access or a mapping
            ``{user_name: {"password": ..., "roles": [...]}}``.
        readonly (bool): serve the workspace read-only.
        lock_storage: an initialized lock storage instance (defaults to an
            in-memory :class:`LockStorageDict`).
        fs_opts (dict | None): options forwarded to FilesystemProvider.
    """

    def __init__(
        self,
        name,
        root_folder,
        *,
        users=True,
        readonly=False,
        lock_storage=None,
        fs_opts=None,
    ):
        if not name:
            raise ValueError("Workspace name must not be empty")
        self.name = name
        self.root_folder = os.path.abspath(root_folder)
        if not os.path.isdir(self.root_folder):
            raise ValueError(f"Workspace root folder does not exist: {self.root_folder}")

        self.users = users
        self.readonly = readonly
        self._fs_opts = fs_opts or {}

        # Each workspace gets its own lock table: tokens and URL2TOKEN maps
        # never bleed between workspaces.
        storage = lock_storage if lock_storage is not None else LockStorageDict()
        self.lock_manager = LockManager(storage)
        self.lock_storage = storage

        # The provider shares the workspace's lock manager. share_path is
        # always '/': relative paths inside a workspace are the same before
        # and after a migration, which keeps lock roots valid.
        self.provider = FilesystemProvider(
            self.root_folder, readonly=readonly, fs_opts=self._fs_opts
        )
        self.provider.set_share_path("/")
        self.provider.set_lock_manager(self.lock_manager)
        # Property manager is attached by the gateway when one is configured.

        # In-flight request counters, used by the router to serialize a
        # cutover with mutating requests. Blocking (if any) is handled by the
        # router's per-route gate, not here, so requests can never stay pinned
        # to a workspace that was replaced underneath them.
        self._req_lock = threading.Condition()
        self._in_flight = 0
        self._in_flight_writes = 0

    def __repr__(self):
        return f"Workspace({self.name!r}, root={self.root_folder!r})"

    # -- request lifecycle -------------------------------------------------

    def begin_request(self, *, is_write):
        """Register an incoming request on this workspace."""
        with self._req_lock:
            if is_write:
                self._in_flight_writes += 1
            self._in_flight += 1

    def end_request(self, *, is_write):
        """Unregister a completed request and wake up a pending cutover."""
        with self._req_lock:
            self._in_flight -= 1
            if is_write:
                self._in_flight_writes -= 1
            if self._in_flight_writes <= 0:
                self._req_lock.notify_all()

    def wait_until_idle(self):
        """Block until no mutating request is in flight on this workspace."""
        with self._req_lock:
            while self._in_flight_writes > 0:
                self._req_lock.wait()

    @property
    def in_flight_writes(self):
        with self._req_lock:
            return self._in_flight_writes

    # -- lock snapshot helpers --------------------------------------------

    def export_locks(self):
        """Return a serializable snapshot of all valid locks."""
        return self.lock_storage.export_locks()

    def import_locks(self, locks, *, replace=False):
        """Restore locks (expired ones are silently dropped)."""
        return self.lock_storage.import_locks(locks, replace=replace)

    def close(self):
        """Release resources held by the workspace."""
        try:
            self.lock_storage.close()
        except Exception:
            _logger.exception("Error closing lock storage of %s", self)
