# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Tests for the migration configuration builder and management API."""

import json
import os
import shutil
import tempfile

import pytest
import webtest

from wsgidav.migration.config import build_gateway_from_config
from wsgidav.migration.management import ManagementApp


@pytest.fixture()
def config_sandbox():
    root = tempfile.mkdtemp(prefix="wsgidav-mgmt-config-")
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _config(root):
    return {
        "migration": {
            "route_header": "X-Workspace",
            "workspaces": {
                "plate-a": {
                    "path": os.path.join(root, "a"),
                    "users": {"editor": {"password": "pw"}},
                },
                "plate-b": {
                    "path": os.path.join(root, "b"),
                    "users": {"editor": {"password": "pw"}},
                },
            },
            "routes": [
                {"host": "a.example.com", "prefix": "/", "workspace": "plate-a"},
                {"host": "b.example.com", "prefix": "/", "workspace": "plate-b"},
            ],
            "management": {"port": 0, "token": "s3cret"},
        }
    }


class TestConfigBuilder:
    def test_builds_workspaces_and_routes(self, config_sandbox):
        gateway = build_gateway_from_config(_config(config_sandbox))
        assert gateway.list_workspaces() == ["plate-a", "plate-b"]
        routes = gateway.workspace_router.current_routes()
        assert routes[("a.example.com", "/")] == "plate-a"
        assert routes[("b.example.com", "/")] == "plate-b"
        # Routes actually resolve to the right workspace objects
        assert gateway.workspace_router.get_workspace(
            ("a.example.com", "/")
        ).name == "plate-a"
        # Roots were created on demand
        assert os.path.isdir(os.path.join(config_sandbox, "a"))

    def test_rejects_unknown_route_workspace(self, config_sandbox):
        config = _config(config_sandbox)
        config["migration"]["routes"][0]["workspace"] = "ghost"
        with pytest.raises(ValueError):
            build_gateway_from_config(config)


class TestManagementApi:
    @pytest.fixture()
    def gateway(self, config_sandbox):
        return build_gateway_from_config(_config(config_sandbox))

    @pytest.fixture()
    def mgmt(self, gateway):
        return webtest.TestApp(
            ManagementApp(gateway, management_token="s3cret")
        )

    def test_requires_token(self, mgmt):
        resp = mgmt.get("/migration/status", expect_errors=True)
        assert resp.status_code == 401
        resp = mgmt.get(
            "/migration/status",
            headers={"Authorization": "Bearer s3cret"},
        )
        assert resp.status_code == 200
        body = json.loads(resp.body)
        assert "routes" in body and "workspaces" in body
        assert ["a.example.com", "/"] in [r[0] for r in body["routes"]]

    def test_full_migration_via_api(self, gateway, mgmt):
        headers = {"Authorization": "Bearer s3cret"}
        route = ["a.example.com", "/"]

        resp = mgmt.post_json(
            "/migration/start",
            {"route": route, "source": "plate-a", "target": "plate-b"},
            headers=headers,
        )
        assert resp.json["state"] == "idle"
        assert mgmt.post_json(
            "/migration/prepare", {"route": route}, headers=headers
        ).json["state"] == "prepared"
        cutover = mgmt.post_json(
            "/migration/cutover", {"route": route}, headers=headers
        ).json
        assert cutover["state"] == "active"
        detached = mgmt.post_json(
            "/migration/detach", {"route": route}, headers=headers
        ).json
        assert detached["state"] == "detached"

        routes = gateway.workspace_router.current_routes()
        assert routes[("a.example.com", "/")] == "plate-b"

    def test_unknown_migration_returns_404(self, mgmt):
        resp = mgmt.post_json(
            "/migration/cutover",
            {"route": ["nobody.example.com", "/"]},
            headers={"Authorization": "Bearer s3cret"},
            expect_errors=True,
        )
        assert resp.status_code == 404

    def test_route_reload(self, gateway, mgmt):
        resp = mgmt.post_json(
            "/routes/reload",
            {"routes": [[["a.example.com", "/"], "plate-b"]]},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert resp.status_code == 200
        assert gateway.workspace_router.current_routes() == {
            ("a.example.com", "/"): "plate-b"
        }
