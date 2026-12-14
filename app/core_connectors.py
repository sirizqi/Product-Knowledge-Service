import base64
import hashlib
import json
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException


def core_platform(name: str) -> str | None:
    if name == "outline" or name.startswith("outline_"):
        return "outline"
    if name.startswith("azure_devops_"):
        return "azure_devops"
    return None


def decrypt_config(state, encrypted):
    try:
        return json.loads(state.settings_cipher.decrypt(encrypted))
    except InvalidToken as exc:
        raise HTTPException(503, "Connection settings cannot be decrypted") from exc


async def store_credential(state, conn, platform: str, token: str):
    value = token.encode()
    identity = value
    if platform == "azure_devops":
        try:
            identity = base64.b64decode(value, validate=True).partition(b":")[2] or value
        except ValueError:
            pass
    return await conn.fetchval(
        """INSERT INTO core_mcp_credentials (id, platform, fingerprint, encrypted_token)
           VALUES ($1, $2, $3, $4)
           ON CONFLICT (platform, fingerprint) DO UPDATE SET fingerprint = excluded.fingerprint
           RETURNING id""",
        uuid4(), platform, hashlib.sha256(identity).digest(), state.settings_cipher.encrypt(value),
    )


async def migrate_core_credentials(state, conn):
    rows = await conn.fetch(
        "SELECT name, encrypted_config FROM core_mcp_overrides WHERE credential_id IS NULL FOR UPDATE",
    )
    for row in rows:
        if not (platform := core_platform(row["name"])):
            continue
        data = decrypt_config(state, row["encrypted_config"])
        if not (token := data.pop("token", None)):
            continue
        credential_id = await store_credential(state, conn, platform, token)
        await conn.execute(
            "UPDATE core_mcp_overrides SET encrypted_config = $2, credential_id = $3 WHERE name = $1",
            row["name"], state.settings_cipher.encrypt(json.dumps(data).encode()), credential_id,
        )


async def core_overrides(state):
    rows = await state.db.fetch(
        """SELECT name, encrypted_config FROM core_mcp_overrides
           WHERE credential_id IS NOT NULL""",
    )
    return {row["name"]: decrypt_config(state, row["encrypted_config"]) for row in rows}


def core_runtime_servers(names: list[str]) -> dict:
    return {
        name: {
            "type": "local", "codemode": False,
            "command": ["node", "/opt/knowledge-mcp/core-mcp.mjs", name],
        }
        for name in names if core_platform(name)
    }


async def clear_unused_credentials(conn):
    await conn.execute(
        """DELETE FROM core_mcp_credentials c
           WHERE NOT EXISTS (SELECT 1 FROM core_mcp_overrides r WHERE r.credential_id = c.id)""",
    )
