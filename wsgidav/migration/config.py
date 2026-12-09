# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
Build a :class:`~wsgidav.migration.gateway.MigrationGateway` from a plain
configuration mapping (typically loaded from YAML/JSON).

Configuration schema::

    migration:
      route_header: X-Workspace          # optional
      workspaces:
        plate-a:                         # unique workspace name
          path: /var/lib/wsgidav/plate-a
          users:                          # mapping, or true for anonymous
            editor:
              password: secret
              roles: [editor]
          readonly: false
        plate-b:
          path: /var/lib/wsgidav/plate-b
          users:
            editor:
              password: secret
      routes:
        # route key: workspace name
        - host: a.example.com
          prefix: /
          workspace: plate-a
        - host: b.example.com
          prefix: /
          workspace: plate-b
      extra:                            # optional raw WsgiDAV config overrides
        verbose: 3
"""

import os

from wsgidav import util
from wsgidav.migration.gateway import MigrationGateway
from wsgidav.migration.workspace import Workspace

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")


def _build_workspace(name, spec, *, fs_opts):
    root = spec["path"]
    if not os.path.isabs(root):
        raise ValueError(
            f"Workspace {name!r} path must be absolute, got {root!r}"
        )
    os.makedirs(root, exist_ok=True)
    return Workspace(
        name,
        root,
        users=spec.get("users", True),
        readonly=bool(spec.get("readonly", False)),
        fs_opts=fs_opts,
    )


def build_gateway_from_config(config):
    """Create a gateway and all workspaces/routes from a config mapping."""
    migration_conf = config.get("migration")
    if not migration_conf:
        raise ValueError("Configuration must contain a 'migration' section")

    route_header = migration_conf.get("route_header")
    extra = migration_conf.get("extra") or {}
    gateway = MigrationGateway(extra, route_header=route_header)
    fs_opts = gateway.config.get("fs_dav_provider") or {}

    workspaces = {}
    for name, spec in migration_conf.get("workspaces", {}).items():
        workspace = _build_workspace(name, spec, fs_opts=fs_opts)
        gateway.register_workspace(workspace)
        workspaces[name] = workspace

    for route_spec in migration_conf.get("routes", []):
        workspace_name = route_spec["workspace"]
        workspace = workspaces.get(workspace_name)
        if workspace is None:
            raise ValueError(
                f"Route references unknown workspace {workspace_name!r}"
            )
        key = (route_spec.get("host") or "*", route_spec.get("prefix") or "/")
        gateway.add_route(key, workspace)

    return gateway
