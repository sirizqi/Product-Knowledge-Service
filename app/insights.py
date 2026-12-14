from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel

from app.admin import require_admin

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
Role = Literal["user", "admin"]
Action = Literal[
    "login_success", "login_failed", "logout", "conversation_created", "conversation_deleted",
    "chat_sent", "chat_completed", "chat_failed", "turn_deleted", "turn_purged", "conversation_purged", "user_deleted",
]
ACTIVITY_FILTER = """WHERE ($1::text IS NULL OR e.actor_role = $1)
                        AND ($2::text IS NULL OR e.action = $2)
                        AND ($3::text IS NULL OR (e.actor_role = 'user' AND e.user_id = $3)
                             OR e.target_user_id = $3)"""


class ActivityEvent(BaseModel):
    id: int
    actor_role: Role
    user_id: str | None
    user_name: str | None
    target_user_id: str | None
    action: Action
    occurred_at: datetime
    conversation_id: UUID | None
    turn_id: UUID | None
    model: str | None
    failure_code: str | None
    latency_ms: int | None


class DailyActivity(BaseModel):
    day: date
    logins: int
    questions: int


class ModelUsage(BaseModel):
    model: str
    answers: int
    user_answers: int
    admin_answers: int


class Analytics(BaseModel):
    active_users: int
    logins: int
    admin_logins: int
    failed_logins: int
    conversations_started: int
    questions: int
    completed_answers: int
    failed_answers: int
    avg_response_ms: float | None
    recorded_since: datetime | None
    daily: list[DailyActivity]
    models: list[ModelUsage]


@router.get(
    "/activity",
    response_model=list[ActivityEvent],
    responses={200: {"headers": {
        "X-Total-Count": {"description": "Jumlah entri yang cocok dengan filter.", "schema": {"type": "integer"}},
    }}},
)
async def activity_log(
    request: Request,
    response: Response,
    role: Role | None = None,
    action: Action | None = None,
    user_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Aktivitas terbaru. Filter user_id mencakup aktivitas akun dan penghapusannya."""
    async with request.app.state.db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        total = await conn.fetchval(f"SELECT count(*) FROM activity_events e {ACTIVITY_FILTER}", role, action, user_id)
        rows = await conn.fetch(
            f"""SELECT e.*, u.name AS user_name FROM activity_events e
                LEFT JOIN app_users u ON u.user_id = e.user_id AND e.actor_role = 'user'
                {ACTIVITY_FILTER}
                ORDER BY e.occurred_at DESC, e.id DESC LIMIT $4 OFFSET $5""",
            role, action, user_id, limit, offset,
        )
    response.headers["X-Total-Count"] = str(total)
    return [dict(row) for row in rows]


@router.get("/analytics", response_model=Analytics)
async def analytics(request: Request, days: Annotated[int, Query(ge=1, le=90)] = 30):
    """Ringkasan penggunaan pengguna dengan rentang hari kalender UTC."""
    async with request.app.state.db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        today = await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
        totals = await conn.fetchrow(
            """WITH bounds AS (SELECT (($1::date - ($2::int - 1))::timestamp AT TIME ZONE 'UTC') AS since),
                    recent AS (SELECT e.* FROM activity_events e, bounds WHERE occurred_at >= since)
               SELECT
                 (SELECT count(*) FROM (
                     SELECT user_id FROM activity_presence, bounds
                     WHERE actor_role = 'user' AND last_active_at >= since
                     UNION SELECT user_id FROM recent
                     WHERE actor_role = 'user' AND action IN ('login_success', 'chat_sent')
                 ) active) AS active_users,
                 count(*) FILTER (WHERE actor_role = 'user' AND action = 'login_success') AS logins,
                 count(*) FILTER (WHERE actor_role = 'admin' AND action = 'login_success') AS admin_logins,
                 count(*) FILTER (WHERE action = 'login_failed') AS failed_logins,
                 count(*) FILTER (WHERE actor_role = 'user' AND action = 'conversation_created') AS conversations_started,
                 count(*) FILTER (WHERE actor_role = 'user' AND action = 'chat_sent') AS questions,
                 count(*) FILTER (WHERE actor_role = 'user' AND action = 'chat_completed') AS completed_answers,
                 count(*) FILTER (WHERE actor_role = 'user' AND action = 'chat_failed') AS failed_answers,
                 avg(latency_ms) FILTER (WHERE actor_role = 'user' AND action = 'chat_completed') AS avg_response_ms,
                 (SELECT min(occurred_at) FROM activity_events) AS recorded_since
               FROM recent""",
            today, days,
        )
        timeline = await conn.fetch(
            """WITH daily AS (
                   SELECT (occurred_at AT TIME ZONE 'UTC')::date AS day,
                          count(*) FILTER (WHERE action = 'login_success') AS logins,
                          count(*) FILTER (WHERE action = 'chat_sent') AS questions
                   FROM activity_events
                   WHERE actor_role = 'user' AND action IN ('login_success', 'chat_sent')
                     AND occurred_at >= (($1::date - ($2::int - 1))::timestamp AT TIME ZONE 'UTC')
                   GROUP BY day
               )
               SELECT $1::date - series.n AS day, COALESCE(daily.logins, 0) AS logins,
                      COALESCE(daily.questions, 0) AS questions
               FROM generate_series($2::int - 1, 0, -1) AS series(n)
               LEFT JOIN daily ON daily.day = $1::date - series.n ORDER BY day""",
            today, days,
        )
        models = await conn.fetch(
            """WITH bounds AS (SELECT (($1::date - ($2::int - 1))::timestamp AT TIME ZONE 'UTC') AS since),
               model_replies AS (
                   SELECT e.model, e.actor_role FROM activity_events e, bounds
                   WHERE e.action = 'chat_completed' AND e.model IS NOT NULL AND e.occurred_at >= since
                   UNION ALL
                   SELECT t.model, c.owner_role FROM turns t
                   JOIN conversations c ON c.id = t.conversation_id
                   CROSS JOIN bounds
                   WHERE t.status = 'completed' AND t.model IS NOT NULL AND t.finished_at >= since
                     AND NOT EXISTS (
                         SELECT 1 FROM activity_events e
                         WHERE e.conversation_id = t.conversation_id AND e.turn_id = t.id
                           AND e.action = 'chat_completed' AND e.model IS NOT NULL
                     )
               )
               SELECT model, count(*) AS answers,
                      count(*) FILTER (WHERE actor_role = 'user') AS user_answers,
                      count(*) FILTER (WHERE actor_role = 'admin') AS admin_answers
               FROM model_replies GROUP BY model ORDER BY answers DESC, model""",
            today, days,
        )
    return {**totals, "daily": [dict(row) for row in timeline], "models": [dict(row) for row in models]}
