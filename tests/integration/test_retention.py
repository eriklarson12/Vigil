"""prune() drops expired checkpoints and reports a broken step (roadmap R39).

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

from typing import Any

import pytest

from vigil.db.ownership import CHECKPOINT_TABLES, thread_ids
from vigil.graph import runner as runner_module

pytestmark = pytest.mark.integration


async def _incident(pool, status: str, resolved_days_ago: int | None) -> str:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO incidents (service, title, status, resolved_at)"
            " VALUES ('checkout', 'HighErrorRate on checkout', %s,"
            " now() - make_interval(days => %s)) RETURNING id",
            (status, resolved_days_ago),
        )
        incident_id = str((await cur.fetchone())[0])
        for thread in thread_ids(incident_id):
            await conn.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) VALUES (%s, 'ck-1', '{}')",
                (thread,),
            )
            await conn.execute(
                "INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx, channel, blob)"
                " VALUES (%s, 'ck-1', 'task-1', 0, 'messages', '\\x00')",
                (thread,),
            )
            await conn.execute(
                "INSERT INTO checkpoint_blobs (thread_id, channel, version, type)"
                " VALUES (%s, 'messages', '1', 'msgpack')",
                (thread,),
            )
    return incident_id


async def _checkpoint_rows(pool, incident_id: str) -> dict[str, int]:
    counts = {}
    async with pool.connection() as conn:
        for table in CHECKPOINT_TABLES:
            cur = await conn.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = ANY(%s)", (thread_ids(incident_id),)
            )
            (counts[table],) = await cur.fetchone()
    return counts


async def _scalar(pool, sql: str) -> Any:
    async with pool.connection() as conn:
        cur = await conn.execute(sql)
        return (await cur.fetchone())[0]


async def test_prune_drops_only_checkpoints_resolved_over_7_days_ago(client):
    _, deps = client
    expired = await _incident(deps.pool, "postmortem_done", 8)
    recent = await _incident(deps.pool, "resolved", 1)
    still_open = await _incident(deps.pool, "open", None)

    result = await deps.runner.prune()

    assert result["prune_errors"] == 0
    assert await _checkpoint_rows(deps.pool, expired) == dict.fromkeys(CHECKPOINT_TABLES, 0)
    for incident_id in (recent, still_open):
        assert await _checkpoint_rows(deps.pool, incident_id) == dict.fromkeys(CHECKPOINT_TABLES, 2)


async def test_a_broken_step_is_counted_and_later_steps_still_run(client, monkeypatch):
    _, deps = client
    async with deps.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO metric_points (service, metric, ts, value)"
            " VALUES ('checkout', 'rpm', now() - interval '2 days', 1.0)"
        )
    steps = list(runner_module.PRUNE_SQL)
    steps[0] = "DELETE FROM no_such_table"  # a missing table is skipped, not an error
    steps[1] = "UPDATE alerts SET no_such_column = NULL"
    monkeypatch.setattr(runner_module, "PRUNE_SQL", steps)

    result = await deps.runner.resume_tick()

    assert result["prune_errors"] == 1
    assert await _scalar(deps.pool, "SELECT count(*) FROM metric_points") == 0
