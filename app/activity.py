async def record_activity(
    conn, role, user_id, action, *, conversation_id=None, turn_id=None,
    model=None, failure_code=None, latency_ms=None, target_user_id=None,
):
    await conn.execute(
        """INSERT INTO activity_events
               (actor_role, user_id, action, conversation_id, turn_id, model, failure_code, latency_ms, target_user_id)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
           ON CONFLICT (conversation_id, turn_id, action) DO NOTHING""",
        role, user_id, action, conversation_id, turn_id, model, failure_code, latency_ms, target_user_id,
    )


async def mark_active(conn, role, user_id):
    await conn.execute(
        """INSERT INTO activity_presence (actor_role, user_id, last_active_at)
           VALUES ($1, $2, statement_timestamp())
           ON CONFLICT (actor_role, user_id)
           DO UPDATE SET last_active_at = excluded.last_active_at
           WHERE activity_presence.last_active_at <= excluded.last_active_at - interval '1 minute'""",
        role, user_id,
    )
