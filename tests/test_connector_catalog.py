import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.admin import BuiltinConnector, RemoteConnector, save_builtin_settings, save_connector
from app.connections import list_connector_platforms, read_connections
from app.connector_catalog import PLATFORMS
from app.harnesses import harness_status


class ConnectorCatalogTests(unittest.IsolatedAsyncioTestCase):
    def make_request(self, managed=None, core=None):
        rows = {
            "connector_platforms": [{"definition": item.model_dump_json()} for item in PLATFORMS],
            "knowledge_connectors": managed or [],
            "core_mcp_overrides": core or [],
            "connector_checks": [],
        }

        async def fetch(sql):
            return rows[sql.split(" FROM ")[1].split()[0]]

        state = SimpleNamespace(
            db=SimpleNamespace(fetch=fetch),
            harness=SimpleNamespace(
                id="example", name="Example Harness", version=AsyncMock(return_value="1.2.3"),
                mcp_status=AsyncMock(return_value={"supplemental": "connected", "native-mcp": "pending"}),
            ),
            settings_cipher=Fernet(Fernet.generate_key()),
        )
        return SimpleNamespace(app=SimpleNamespace(state=state)), rows

    async def test_fresh_workspace_shows_platforms_without_harness_servers(self):
        request, _ = self.make_request()
        catalog = await list_connector_platforms(request)
        self.assertEqual([item.id for item in catalog], [item.id for item in PLATFORMS])
        self.assertTrue(all(not item.connections for item in catalog))
        request.app.state.harness.mcp_status.assert_not_awaited()

        diagnostics = await harness_status(request)
        self.assertEqual(diagnostics.id, "example")
        self.assertEqual([item.name for item in diagnostics.mcp_servers], ["native-mcp", "supplemental"])

    async def test_saved_connection_joins_its_platform_without_exposing_credential(self):
        request, rows = self.make_request()
        private = {"provider": "notion", "settings": {"NOTION_TOKEN": "private-credential"}}
        rows["knowledge_connectors"].append({
            "name": "team-wiki", "kind": "builtin", "enabled": True,
            "encrypted_config": request.app.state.settings_cipher.encrypt(json.dumps(private).encode()),
        })
        flat = await read_connections(request.app.state)
        self.assertEqual([item.name for item in flat], ["team-wiki"])
        self.assertEqual(flat[0].configuration, {})
        groups = {item.id: item.connections for item in await list_connector_platforms(request)}
        self.assertEqual(groups["notion"], flat)
        self.assertEqual(groups["azure_devops"], [])

    async def test_existing_external_connection_can_keep_a_new_builtin_name(self):
        request, _ = self.make_request()
        cipher = request.app.state.settings_cipher
        existing = {"url": "https://mcp.example.com/", "tool": "search", "bearer_token": "fixture-credential"}

        @asynccontextmanager
        async def transaction():
            yield

        conn = SimpleNamespace(
            transaction=transaction,
            fetchrow=AsyncMock(return_value={"kind": "mcp", "encrypted_config": cipher.encrypt(json.dumps(existing).encode())}),
            execute=AsyncMock(),
        )

        @asynccontextmanager
        async def acquire():
            yield conn

        request.app.state.db.acquire = acquire
        body = RemoteConnector(kind="mcp", url=existing["url"], tool=existing["tool"], enabled=False)
        result = await save_connector("linear", body, request)
        self.assertFalse(result.enabled)
        saved_row = conn.execute.await_args_list[1].args[-1]
        self.assertEqual(json.loads(cipher.decrypt(saved_row))["bearer_token"], "fixture-credential")

    def test_new_builtin_requires_a_new_token_if_its_api_host_changes(self):
        previous = {"settings": {"WRIKE_API_URL": "https://www.wrike.com/api/v4", "WRIKE_TOKEN": "fixture",
                                 "WRIKE_FOLDER_ID": "a"}}
        body = BuiltinConnector(kind="builtin", provider="wrike", settings={"WRIKE_API_URL": "https://www.wrike.eu/api/v4"})
        with self.assertRaises(HTTPException) as error:
            save_builtin_settings(body, previous)
        self.assertEqual(error.exception.status_code, 422)

    def test_affine_requires_a_workspace_endpoint_and_mcp_credential(self):
        valid = {"AFFINE_MCP_URL": "https://app.affine.pro/api/workspaces/example/mcp", "AFFINE_MCP_TOKEN": "aff_mcp_v1.fixture"}
        body = BuiltinConnector(kind="builtin", provider="affine", settings=valid)
        self.assertEqual(save_builtin_settings(body, {})["settings"], valid)
        for overrides in ({"AFFINE_MCP_URL": "https://affine.pro/api/public/mcp"}, {"AFFINE_MCP_TOKEN": "ordinary-api-key"}):
            with self.subTest(overrides=overrides), self.assertRaises(HTTPException) as error:
                body = BuiltinConnector(kind="builtin", provider="affine", settings={**valid, **overrides})
                save_builtin_settings(body, {})
            self.assertEqual(error.exception.status_code, 422)
