import os
import unittest
from hmac import digest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import asyncpg
import httpx

from app.admin import token_digest
from app.main import app


@unittest.skipUnless(os.getenv("CHAT_TEST_POSTGRES_HOST"), "Requires PostgreSQL for chat lifecycle integration tests")
class ChatManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = {
            "host": os.environ["CHAT_TEST_POSTGRES_HOST"],
            "database": os.environ["POSTGRES_DB"],
            "user": os.environ["POSTGRES_USER"],
            "password": os.environ["POSTGRES_PASSWORD"],
        }
        schema = f"chat_test_{uuid4().hex}"
        self.connection = await asyncpg.connect(**config)
        self.addAsyncCleanup(self.connection.close)
        await self.connection.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(self.connection.execute, f"DROP SCHEMA {schema} CASCADE")
        self.db = await asyncpg.create_pool(**config, min_size=1, max_size=2, server_settings={"search_path": schema})
        self.addAsyncCleanup(self.db.close)
        await self.db.execute((Path(__file__).parents[1] / "app/schema.sql").read_text())

        admin_secret = uuid4().hex
        admin_digest = token_digest(admin_secret)
        admin_token = "adm_" + uuid4().hex
        user_token, other_token = uuid4().hex, uuid4().hex
        self.admin = {"Authorization": "Bearer " + admin_token}
        self.user = {"Authorization": "Bearer " + user_token}
        self.other = {"Authorization": "Bearer " + other_token}
        await self.db.execute(
            "INSERT INTO admin_login_tokens VALUES ($1, now() + interval '1 hour')",
            digest(admin_digest, admin_token.encode(), "sha256"),
        )
        await self.db.executemany("INSERT INTO chat_access_tokens (user_id, token_hash) VALUES ($1, $2)", [
            ("reader", token_digest(user_token)), ("other", token_digest(other_token)),
        ])
        self.harness = SimpleNamespace(delete_session=AsyncMock(), classify=AsyncMock(return_value="GREETING en"))
        state = patch.multiple(app.state, db=self.db, admin_digest=admin_digest, harness=self.harness,
                               live={}, tasks=set(), create=True)
        state.start()
        self.addCleanup(state.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def create_chat(self, headers, title):
        response = await self.client.post("/conversations", headers=headers, json={"title": title})
        return response.raise_for_status().json()["id"]

    async def add_turn(self, conversation):
        turn = uuid4()
        await self.db.execute(
            "INSERT INTO turns (id, conversation_id, question, answer, status) VALUES ($1, $2, $3, $4, 'completed')",
            turn, UUID(conversation), "Question", "Answer",
        )
        return turn

    async def test_owner_can_rename_pin_and_soft_delete_admin_can_purge(self):
        chat = await self.create_chat(self.user, "Old title")
        other_chat = await self.create_chat(self.user, "New conversation")
        path = f"/conversations/{chat}"
        admin_path = "/admin/users/reader" + path
        renamed = await self.client.patch(path, headers=self.user, json={"title": "Renamed", "pinned": True})
        self.assertEqual(renamed.raise_for_status().json()["title"], "Renamed")
        self.assertIsNotNone(renamed.json()["pinned_at"])
        self.assertEqual([row["id"] for row in (await self.client.get("/conversations", headers=self.user)).json()], [chat, other_chat])
        self.assertEqual((await self.client.patch(path, headers=self.other, json={"pinned": False})).status_code, 404)
        self.assertEqual((await self.client.delete(admin_path, headers=self.user)).status_code, 401)
        self.assertEqual((await self.client.patch(path, headers=self.user, json={"title": None})).status_code, 422)

        turn_id = await self.add_turn(chat)
        turn_path = f"{path}/turns/{turn_id}"
        response = await self.client.patch(turn_path, headers=self.user, json={"pinned": True})
        self.assertIsNotNone(response.raise_for_status().json()["pinned_at"])
        self.assertEqual(len((await self.client.get(f"{path}/turns?pinned_only=true", headers=self.user)).json()), 1)
        self.assertEqual((await self.client.delete(turn_path, headers=self.user)).status_code, 204)
        self.assertEqual((await self.client.get(f"{path}/turns", headers=self.user)).json(), [])
        self.assertEqual((await self.client.get(f"{turn_path}/events", headers=self.user)).status_code, 404)
        replay = await self.client.post(f"{path}/turns", headers=self.user, json={"question": "Question", "request_id": str(turn_id)})
        self.assertEqual(replay.status_code, 409)
        admin_turns = await self.client.get(f"{admin_path}/turns", headers=self.admin)
        self.assertEqual(admin_turns.json()[0]["answer"], "Answer")
        self.assertIsNotNone(admin_turns.json()[0]["deleted_at"])

        self.assertEqual((await self.client.delete(path, headers=self.user)).status_code, 204)
        self.assertEqual((await self.client.get(f"{path}/turns", headers=self.user)).status_code, 404)
        admin_history = await self.client.get("/admin/users/reader/conversations", headers=self.admin)
        self.assertIsNotNone(next(row for row in admin_history.json() if row["id"] == chat)["deleted_at"])
        self.harness.delete_session.assert_not_awaited()
        await self.db.execute("INSERT INTO conversation_harness_sessions VALUES ('old-session', $1)", UUID(chat))
        self.assertEqual((await self.client.delete(f"{admin_path}/turns/{turn_id}", headers=self.admin)).status_code, 204)
        self.harness.delete_session.assert_awaited_once_with("old-session")
        self.assertEqual((await self.client.get(f"{admin_path}/turns", headers=self.admin)).json(), [])
        self.assertEqual((await self.client.delete(admin_path, headers=self.admin)).status_code, 204)
        self.assertIsNone(await self.db.fetchval("SELECT id FROM conversations WHERE id = $1", UUID(chat)))

    async def test_admin_can_purge_owned_chat_and_retry_a_failed_harness_cleanup(self):
        chat = await self.create_chat(self.admin, "Admin chat")
        path = f"/conversations/{chat}"
        turn = await self.add_turn(chat)
        await self.db.execute("UPDATE turns SET status = 'running' WHERE id = $1", turn)
        self.assertEqual((await self.client.delete(path, headers=self.admin)).status_code, 409)
        await self.db.execute("UPDATE turns SET status = 'completed' WHERE id = $1", turn)
        await self.db.execute("UPDATE conversations SET opencode_session_id = 'active' WHERE id = $1", UUID(chat))
        self.harness.delete_session.side_effect = [httpx.ConnectError("unavailable"), None]
        self.assertEqual((await self.client.delete(path, headers=self.admin)).status_code, 503)
        self.assertIsNotNone(await self.db.fetchval("SELECT id FROM turns WHERE id = $1", turn))
        self.assertEqual((await self.client.delete(path, headers=self.admin)).status_code, 204)
        self.assertIsNone(await self.db.fetchval("SELECT id FROM turns WHERE id = $1", turn))

    async def test_follow_up_excludes_deleted_turns_and_detaches_the_previous_harness_session(self):
        chat = await self.create_chat(self.user, "Context test")
        path = f"/conversations/{chat}"
        turn = await self.add_turn(chat)
        await self.db.execute("UPDATE conversations SET opencode_session_id = 'previous' WHERE id = $1", UUID(chat))
        await self.db.execute("INSERT INTO conversation_harness_sessions VALUES ('previous', $1)", UUID(chat))
        self.assertEqual((await self.client.delete(f"{path}/turns/{turn}", headers=self.user)).status_code, 204)
        session = await self.db.fetchval("SELECT opencode_session_id FROM conversations WHERE id = $1", UUID(chat))
        self.assertIsNone(session)
        pending = await self.client.post(f"{path}/turns", headers=self.user, json={"question": "Hello"})
        stream = await self.client.get(pending.raise_for_status().json()["events_url"], headers=self.user)
        self.assertIn("event: done", stream.text)
        self.harness.classify.assert_awaited_once_with("Hello", [], include_locale=True)
