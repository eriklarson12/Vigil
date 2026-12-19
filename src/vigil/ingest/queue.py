"""Postgres-as-queue: claim/complete with FOR UPDATE SKIP LOCKED (spec §5).

The stale-claim clause is the crash-recovery hook: a container killed
mid-triage leaves a claimed row that the next tick reclaims; the LangGraph
checkpoint means the reclaim resumes rather than restarts.
"""

import json
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

CLAIM_SQL = """
UPDATE alerts SET processing_status = 'claimed', claimed_at = now()
WHERE id = (
  SELECT id FROM alerts
  WHERE processing_status = 'queued'
     OR (processing_status = 'claimed' AND claimed_at < now() - make_interval(mins => %s))
  ORDER BY received_at
  FOR UPDATE SKIP LOCKED
  LIMIT 1)
RETURNING id, fingerprint, alert_name, service, status, starts_at, labels, annotations, incident_id
"""


async def claim_next(pool: AsyncConnectionPool, stale_minutes: int = 10) -> dict[str, Any] | None:
    async with pool.connection() as conn:
        # row factory at CURSOR level only — pooled connections are reused, so
        # mutating conn.row_factory would leak dict rows into other call sites
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(CLAIM_SQL, (stale_minutes,))
            row = await cur.fetchone()
    if not row:
        return None
    row["id"] = str(row["id"])
    row["incident_id"] = str(row["incident_id"]) if row["incident_id"] else None
    return row


async def mark_alert(pool: AsyncConnectionPool, alert_id: str, status: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE alerts SET processing_status = %s WHERE id = %s", (status, alert_id)
        )


EVENT_PAYLOAD_MAX = 8192


def cap_payload(payload: dict[str, Any]) -> str:
    """JSON for an event row, at most EVENT_PAYLOAD_MAX characters (spec §11).

    Over the cap, the largest non-scalar values go first. Scalars such as `ts` stay:
    `prior_brief` reads the recorded ts back, and a lost one reads as a fabricated id.
    """
    body = json.dumps(payload)
    if len(body) <= EVENT_PAYLOAD_MAX:
        return body
    kept: dict[str, Any] = {**payload, "truncated": True}
    sizes = {k: len(json.dumps(v)) for k, v in payload.items() if isinstance(v, dict | list)}
    for key in sorted(sizes, key=sizes.__getitem__, reverse=True):
        del kept[key]
        body = json.dumps(kept)
        if len(body) <= EVENT_PAYLOAD_MAX:
            return body
    return json.dumps({"truncated": True, "head": body[:8000]})


async def add_event(
    pool: AsyncConnectionPool,
    incident_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    conn: AsyncConnection | None = None,
) -> None:
    """Append to the incident timeline; payloads capped at 8KB at write time (spec §11).

    With `conn`, the insert joins the caller's transaction and commits with it.
    """
    body = cap_payload(payload or {})
    sql = "INSERT INTO incident_events (incident_id, event_type, payload) VALUES (%s, %s, %s)"
    if conn is not None:
        await conn.execute(sql, (incident_id, event_type, body))
        return
    async with pool.connection() as own:
        await own.execute(sql, (incident_id, event_type, body))
