# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Migration state machine.

A migration moves one route from a *source* :class:`Workspace` to a
*target* :class:`Workspace` while both keep serving traffic on their
original external addresses. The manager coordinates three things that must
happen as one logical step at the cutover:

1. the on-disk content must be identical (last confirmed writes and
   deletions included),
2. the source's live locks must be installed on the target **with their
   original tokens**, so editors can keep renewing, using and releasing the
   locks they already hold,
3. the route must atomically start dispatching to the target backend.

The cutover is serialized with in-flight mutating requests through a
per-route gate inside the :class:`~wsgidav.migration.router.WorkspaceRouter`
(see :meth:`Workspace.wait_until_idle`), but requests are never rejected:
they either complete against the old backend or, once the swap is visible,
run against the new one.

States
------

``IDLE``
    No migration configured for the route.
``PREPARED``
    Target workspace exists; an initial (background) content copy has run.
    Traffic still flows to the source.
``SYNCING``
    Incremental convergence passes are running; traffic still flows to the
    source.
``CUTOVER``
    Short-lived state while backends are drained and swapped.
``ACTIVE``
    The route is served by the target workspace. The source is kept around
    (frozen) until :meth:`detach` is called.
``DETACHED``
    The source workspace is released: this is the signal that the source
    instance can be shut down.
"""

import threading
import time

from wsgidav import util
from wsgidav.migration import sync as sync_mod

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


class MigrationState:
    IDLE = "idle"
    PREPARED = "prepared"
    SYNCING = "syncing"
    CUTOVER = "cutover"
    ACTIVE = "active"
    DETACHED = "detached"

    ALL = (IDLE, PREPARED, SYNCING, CUTOVER, ACTIVE, DETACHED)


class MigrationError(RuntimeError):
    """Raised when a migration operation is invalid in the current state."""


class MigrationManager:
    """Drive the migration of one route between two workspaces.

    Args:
        router: the :class:`~wsgidav.migration.router.WorkspaceRouter` that
            owns the route.
        route (str): route identifier (virtual host / prefix) as registered
            with the router.
        source (Workspace): workspace currently backing the route.
        target (Workspace): workspace that will take over the route.
    """

    def __init__(self, router, route, source, target):
        if source.name == target.name:
            raise ValueError("Source and target workspace names must differ")
        self.router = router
        self.route = route
        self.source = source
        self.target = target
        self._state = MigrationState.IDLE
        self._lock = threading.RLock()
        self._stats = {"copied": 0, "deleted": 0, "dirs": 0, "passes": 0}
        self._cutover_at = None
        self._lock_count = 0

    # -- introspection -----------------------------------------------------

    @property
    def state(self):
        with self._lock:
            return self._state

    def info(self):
        """Return a JSON-serializable status dictionary."""
        with self._lock:
            return {
                "route": self.route,
                "state": self._state,
                "source": self.source.name,
                "target": self.target.name,
                "stats": dict(self._stats),
                "locks_transferred": self._lock_count,
                "cutover_at": self._cutover_at,
            }

    # -- state transitions -------------------------------------------------

    def prepare(self):
        """Create the target workspace content snapshot (first full copy)."""
        with self._lock:
            if self._state not in (MigrationState.IDLE, MigrationState.PREPARED):
                raise MigrationError(
                    f"prepare() not allowed in state {self._state!r}"
                )
            counters = sync_mod.sync_trees(
                self.source.root_folder, self.target.root_folder
            )
            self._accumulate(counters, passes=1)
            self._state = MigrationState.PREPARED
            _logger.info(
                "Migration %s -> %s prepared: %s",
                self.source.name,
                self.target.name,
                counters,
            )
            return self.info()

    def sync(self):
        """Run incremental convergence passes while traffic stays on source."""
        with self._lock:
            if self._state not in (MigrationState.PREPARED, MigrationState.SYNCING):
                raise MigrationError(
                    f"sync() requires a prepared migration, state is {self._state!r}"
                )
            self._state = MigrationState.SYNCING
            totals, passes = sync_mod.converge(
                self.source.root_folder, self.target.root_folder
            )
            self._accumulate(totals, passes=passes)
            self._state = MigrationState.PREPARED
            return self.info()

    def cutover(self):
        """Atomically move the route, the files and the locks to the target.

        The sequence, while both backends are briefly drained of mutating
        requests (read requests keep flowing)::

            1. freeze target writes (nothing else writes the target route)
            2. drain in-flight source mutations
            3. final content sync (picks up every last confirmed write/delete)
            4. snapshot source locks and install them on the target,
               preserving tokens and expiration times
            5. atomically repoint the route at the target workspace
            6. release the source drain; the source stays mounted but frozen

        No request fails because of the switch: a mutating request that
        arrives while draining simply waits for the swap and is then served
        by the target with the migrated locks in place.
        """
        with self._lock:
            if self._state not in (MigrationState.PREPARED, MigrationState.SYNCING):
                raise MigrationError(
                    f"cutover() requires a prepared migration, state is {self._state!r}"
                )
            self._state = MigrationState.CUTOVER
            route_key = self.router._norm_key(self.route)
            try:
                # 1: close the per-route gate. New mutating requests on this
                #    route now block (they are never rejected); reads keep
                #    flowing.
                self.router.begin_route_drain(route_key)
                try:
                    # 2: let every in-flight source mutation finish, so the
                    #    final sync sees a quiescent source tree. Two signals
                    #    are drained: requests tracked by the workspace and,
                    #    more precisely, PUT bodies tracked by the lock
                    #    manager's write-transaction guard (CWE-367).
                    self.source.wait_until_idle()
                    self.source.lock_manager.wait_for_write_transactions()

                    # 3: final, authoritative content convergence
                    counters = sync_mod.sync_trees(
                        self.source.root_folder,
                        self.target.root_folder,
                        delete_extraneous=True,
                    )
                    self._accumulate(counters, passes=1)

                    # 4: carry over every still-valid lock, token included.
                    #    Locks released or expired on the source are absent
                    #    from the snapshot and cannot reappear.
                    locks = self.source.export_locks()
                    self._lock_count = self.target.import_locks(
                        locks, replace=True
                    )

                    # 5: atomic route swap. After this returns, every request
                    #    that was waiting at the gate re-resolves to the
                    #    target workspace.
                    self.router.swap_route(
                        self.route, self.source, self.target
                    )
                    self._cutover_at = time.time()
                finally:
                    # 6: release the gate; blocked writes now proceed against
                    #    the target backend (they re-resolve on wake-up).
                    self.router.end_route_drain(route_key)
            except Exception:
                self._state = MigrationState.PREPARED
                self.router.end_route_drain(route_key)
                raise

            self._state = MigrationState.ACTIVE
            _logger.info(
                "Cutover complete for route %r: %s -> %s (%d locks, %s)",
                self.route,
                self.source.name,
                self.target.name,
                self._lock_count,
                counters,
            )
            return self.info()

    def detach(self):
        """Release the (now unused) source workspace.

        After ``detach()`` the source instance may be shut down: all
        confirmed data and all live locks are owned by the target workspace.
        """
        with self._lock:
            if self._state != MigrationState.ACTIVE:
                raise MigrationError(
                    f"detach() requires an active cutover, state is {self._state!r}"
                )
            self.router.detach_workspace(self.route, self.source)
            self._state = MigrationState.DETACHED
            _logger.info(
                "Source workspace %r detached; route %r is fully hosted by %r",
                self.source.name,
                self.route,
                self.target.name,
            )
            return self.info()

    def abort(self):
        """Cancel a prepared/syncing migration before the cutover."""
        with self._lock:
            if self._state in (MigrationState.PREPARED, MigrationState.SYNCING):
                self._state = MigrationState.IDLE
                return self.info()
            raise MigrationError(
                f"abort() not allowed in state {self._state!r}"
            )

    # -- helpers -----------------------------------------------------------

    def _accumulate(self, counters, *, passes):
        for key in ("copied", "deleted", "dirs"):
            self._stats[key] += counters.get(key, 0)
        self._stats["passes"] += passes
