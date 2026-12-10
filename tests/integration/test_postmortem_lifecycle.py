"""When the postmortem runs, how often it may run, and what happens when Slack refuses it
(roadmap R32, R35).

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import asyncio
import contextlib
import json
import pathlib
import types
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
import pytest

from vigil.graph import nodes_util
from vigil.llm.client import LLMUnavailable

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).parent.parent.parent
SCENARIO = json.loads((ROOT / "simulator" / "scenarios" / "bad_deploy.json").read_text())
TOKEN = {"Authorization": "Bearer dev-token"}


class _CountingLLM:
    def __init__(self, inner: Any, fail: frozenset[str] = frozenset()):
        self._inner = inner
        self._fail = fail
        self.calls: list[str] = []

    async def generate_structured(
        self, system: str, user: str, schema: Any, call_type: str, fixture_key: str | None = None
    ) -> Any:
        self.calls.append(call_type)
        if call_type in self._fail:
            raise LLMUnavailable("model down")
        return await self._inner.generate_structured(
            system, user, schema, call_type, fixture_key=fixture_key
        )


class _FailingInsertConn:
    def __init__(self, inner: Any):
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def execute(self, query: Any, params: Any = None, **kwargs: Any) -> Any:
        if "INSERT INTO postmortems" in str(query):
            raise psycopg.OperationalError("simulated outage")
        return await self._inner.execute(query, params, **kwargs)


class _FailingInsertPool:
    """The real pool, except that every postmortem INSERT fails."""

    def __init__(self, inner: Any):
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextlib.asynccontextmanager
    async def connection(self, *args: Any, **kwargs: Any):
        async with self._inner.connection(*args, **kwargs) as conn:
            yield _FailingInsertConn(conn)


async def _post_alert(c, fingerprint: str) -> None:
    alert = SCENARIO["alert"]
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": alert["labels"],
                "annotations": alert["annotations"],
                "startsAt": datetime.now(UTC).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": fingerprint,
            }
        ],
    }
    resp = await c.post("/webhooks/alertmanager", json=payload, headers=TOKEN)
    assert resp.json()["queued"] == 1


async def _scalar(deps, sql: str, *params) -> Any:
    async with deps.pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return (await cur.fetchone())[0]


async def _event_types(deps, incident_id: str) -> list[str]:
    async with deps.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT event_type FROM incident_events WHERE incident_id = %s ORDER BY id", (incident_id,)
        )
        return [r[0] for r in await cur.fetchall()]


async def _settle(runner) -> None:
    await asyncio.wait_for(asyncio.gather(*list(runner._bg)), timeout=60)


async def _resolved_incident(c, deps) -> str:
    """A triaged incident, resolved longer ago than the stale window, with no kick."""
    deps.runner.kick = lambda: None
    await _post_alert(c, "pm-lifecycle")
    async with deps.pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE alerts SET processing_status = 'processed' RETURNING incident_id::text"
        )
        (incident_id,) = await cur.fetchone()
        await conn.execute(
            "UPDATE incidents SET status = 'resolved', resolution_source = 'api',"
            " resolved_at = now() - make_interval(mins => %s) WHERE id = %s",
            (deps.settings.stale_claim_minutes + 1, incident_id),
        )
    return incident_id


@pytest.fixture
def no_backoff(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(nodes_util, "asyncio", types.SimpleNamespace(sleep=no_sleep))


async def test_a_resolve_during_triage_waits_for_the_brief(client):
    c, deps = client
    runner = deps.runner
    runner.kick = lambda: None  # the alert stays queued until the test drains it
    llm = _CountingLLM(deps.llm)
    deps.llm = llm

    await _post_alert(c, "pm-early")
    incident_id = await _scalar(deps, "SELECT incident_id::text FROM alerts")
    resp = await c.post(f"/api/incidents/{incident_id}/resolve", headers=TOKEN)
    assert resp.json()["resolved"] is True
    await _settle(runner)

    assert await _scalar(deps, "SELECT count(*) FROM postmortems") == 0
    assert "postmortem" not in llm.calls

    await runner._drain()
    await _settle(runner)

    events = await _event_types(deps, incident_id)
    assert events.index("brief_posted") < events.index("postmortem_posted")
    assert llm.calls.count("postmortem") == 1
    assert await _scalar(deps, "SELECT status FROM incidents WHERE id = %s", incident_id) == (
        "postmortem_done"
    )


async def test_a_kicked_run_and_a_tick_write_one_postmortem(client):
    c, deps = client
    runner = deps.runner
    incident_id = await _resolved_incident(c, deps)
    llm = _CountingLLM(deps.llm)
    deps.llm = llm

    await asyncio.gather(runner.run_postmortem(incident_id), runner.resume_tick())

    assert llm.calls.count("postmortem") == 1
    assert (await _event_types(deps, incident_id)).count("postmortem_posted") == 1
    assert await _scalar(
        deps, "SELECT postmortem_attempts FROM incidents WHERE id = %s", incident_id
    ) == 1


async def test_a_failing_model_is_retried_three_times_then_left(client, no_backoff):
    c, deps = client
    runner = deps.runner
    incident_id = await _resolved_incident(c, deps)
    llm = _CountingLLM(deps.llm, fail=frozenset({"postmortem"}))
    deps.llm = llm

    for _ in range(4):
        await runner.resume_tick()

    # Two calls per run: generate_postmortem_llm still retries LLMUnavailable (R36 removes that).
    assert llm.calls.count("postmortem") == 6
    assert await _scalar(
        deps, "SELECT postmortem_attempts FROM incidents WHERE id = %s", incident_id
    ) == 3
    assert (await _event_types(deps, incident_id)).count("postmortem_failed") == 3
    assert await _scalar(deps, "SELECT status FROM incidents WHERE id = %s", incident_id) == "resolved"


async def test_a_failed_insert_resumes_without_a_second_model_call(client, monkeypatch, no_backoff):
    c, deps = client
    runner = deps.runner
    incident_id = await _resolved_incident(c, deps)
    llm = _CountingLLM(deps.llm)
    deps.llm = llm
    real_pool = deps.pool

    monkeypatch.setattr(deps, "pool", _FailingInsertPool(real_pool))
    await runner.run_postmortem(incident_id)
    monkeypatch.setattr(deps, "pool", real_pool)

    assert await _scalar(deps, "SELECT count(*) FROM postmortems") == 0
    config = {"configurable": {"thread_id": f"pm:{incident_id}"}}
    assert (await runner._postmortem.aget_state(config)).next == ("post_postmortem",)

    await runner.resume_tick()

    assert llm.calls.count("postmortem") == 1
    assert await _scalar(deps, "SELECT count(*) FROM postmortems") == 1
    assert await _scalar(deps, "SELECT status FROM incidents WHERE id = %s", incident_id) == (
        "postmortem_done"
    )


async def test_a_failed_post_is_recorded_and_reposted_once(client, monkeypatch):
    c, deps = client
    runner = deps.runner
    incident_id = await _resolved_incident(c, deps)

    async def slack_down(*args: Any, **kwargs: Any) -> None:
        raise httpx.ConnectError("slack unreachable")

    monkeypatch.setattr(deps.slack, "post_thread", slack_down)
    await runner.run_postmortem(incident_id)
    monkeypatch.undo()

    events = await _event_types(deps, incident_id)
    assert events.count("postmortem_post_failed") == 1
    assert "postmortem_posted" not in events
    assert await _scalar(deps, "SELECT status FROM incidents WHERE id = %s", incident_id) == (
        "postmortem_done"
    )

    assert (await runner.resume_tick())["postmortems_reposted"] == 1
    assert (await runner.resume_tick())["postmortems_reposted"] == 0
    assert (await _event_types(deps, incident_id)).count("postmortem_posted") == 1
