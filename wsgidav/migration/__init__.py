# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Online workspace migration support for WsgiDAV.

This package adds the ability to move a live WebDAV workspace (its files and
its active write locks) from one storage backend to another without taking
the service offline:

* :class:`~wsgidav.migration.workspace.Workspace` bundles the four things that
  make up an independently served workspace: a file system root, a DAV
  provider, a dedicated lock manager and a (per workspace) set of accounts.
* :class:`~wsgidav.migration.router.WorkspaceRouter` is a WSGI middleware that
  maps incoming requests to a workspace (by virtual host, URL prefix or
  header) and supports an *atomic* hot swap of the workspace that backs a
  route.
* :class:`~wsgidav.migration.manager.MigrationManager` runs the migration
  state machine (prepare -> sync -> cutover -> detached) and knows when the
  source instance can be shut down.

Two workspaces always stay fully isolated: they keep their own file storage,
their own lock tables and their own accounts, even when relative paths and
account names are identical.
"""

from wsgidav.migration.gateway import MigrationGateway, build_gateway
from wsgidav.migration.manager import (
    MigrationError,
    MigrationManager,
    MigrationState,
)
from wsgidav.migration.router import WorkspaceRouter
from wsgidav.migration.workspace import Workspace

__all__ = [
    "MigrationError",
    "MigrationGateway",
    "MigrationManager",
    "MigrationState",
    "Workspace",
    "WorkspaceRouter",
    "build_gateway",
]
