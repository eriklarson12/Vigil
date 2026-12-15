"""The single idempotent resolution funnel (spec §9).

Three entry points converge here: Alertmanager `resolved` webhooks,
the Slack button, and POST /api/incidents/{id}/resolve.
"""

from datetime import datetime
from typing import Any

import structlog
from psycopg import AsyncConnection

from vigil.ingest.queue import add_event

log = structlog.get_logger()


async def _mark_resolved(conn: AsyncConnection, incident_id: str, source: str) -> bool:
    """Resolve an open incident inside the caller's transaction. False if it was not open."""
    cur = await conn.execute(
        """
        UPDATE incidents
        SET status = 'resolved', resolved_at = now(), resolution_source = %s
        WHERE id = %s AND status = 'open'
        RETURNING id
        """,
        (source, incident_id),
    )
    return await cur.fetchone() is not None


async def _after_resolve(app: Any, incident_id: str, source: str) -> None:
    """Call only after the resolving transaction commits."""
    await add_event(app.state.deps.pool, incident_id, "resolved", {"source": source})
    log.info("incident_resolved", incident_id=incident_id, source=source)
    app.state.deps.runner.kick_postmortem(incident_id)


async def resolve_incident(app: Any, incident_id: str, source: str) -> bool:
    """Mark resolved and kick the postmortem graph. No-op if already resolved."""
    async with app.state.deps.pool.connection() as conn:
        resolved = await _mark_resolved(conn, incident_id, source)
    if resolved:
        await _after_resolve(app, incident_id, source)
    return resolved


async def resolve_alert_by_fingerprint(app: Any, fingerprint: str, ends_at: datetime | None) -> bool:
    """Alertmanager `resolved` path: mark the alert; resolve the incident once
    ALL of its alerts are resolved."""
    pool = app.state.deps.pool
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            UPDATE alerts SET status = 'resolved', ends_at = COALESCE(%s, now())
            WHERE fingerprint = %s AND status = 'firing'
            RETURNING incident_id
            """,
            (ends_at, fingerprint),
        )
        rows = await cur.fetchall()
    incident_ids = {str(r[0]) for r in rows if r[0]}
    resolved_any = False
    for incident_id in incident_ids:
        async with pool.connection() as conn:
            # attach_incident locks the same row, so an alert it attaches either commits
            # before this lock is granted (and the count sees it) or finds the incident
            # resolved and opens a new one. READ COMMITTED gives the count a fresh snapshot.
            await conn.execute("SELECT 1 FROM incidents WHERE id = %s FOR UPDATE", (incident_id,))
            cur = await conn.execute(
                "SELECT count(*) FROM alerts WHERE incident_id = %s AND status = 'firing'",
                (incident_id,),
            )
            (firing,) = await cur.fetchone()
            resolved = firing == 0 and await _mark_resolved(conn, incident_id, "alertmanager")
        if resolved:
            await _after_resolve(app, incident_id, "alertmanager")
            resolved_any = True
    return resolved_any or bool(rows)
