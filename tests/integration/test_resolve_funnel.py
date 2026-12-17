"""Webhook batches are all-or-nothing, and resolve serialises with attach (roadmap R38).

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import asyncio
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from vigil.ingest.resolve import resolve_alert_by_fingerprint
from vigil.ingest.webhook import ingest_alert

pytestmark = pytest.mark.integration

TOKEN = {"Authorization": "Bearer dev-token"}
SERVICE = "checkout"
RACE_ITERATIONS = 20


def _alert(fingerprint: str, starts_at: datetime, status: str = "firing", **overrides: Any) -> dict:
    alert = {
        "status": status,
        "labels": {"alertname": f"Alert-{fingerprint}", "service": SERVICE},
        "annotations": {},
        "startsAt": starts_at.isoformat(),
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": fingerprint,
    }
    return alert | overrides


async def _post(c, *alerts: dict):
    payload = {"version": "4", "alerts": list(alerts)}
    return await c.post("/webhooks/alertmanager", json=payload, headers=TOKEN)


async def _scalar(deps, sql: str, *params) -> Any:
    async with deps.pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return (await cur.fetchone())[0]


@pytest.fixture()
def quiet_runner(client, monkeypatch):
    """No triage drain and no postmortem: the funnel's rows are what is under test."""
    _, deps = client
    kicks: list[str] = []
    monkeypatch.setattr(deps.runner, "kick", lambda: kicks.append("drain"))
    monkeypatch.setattr(deps.runner, "kick_postmortem", kicks.append)
    return kicks


async def test_a_batch_with_one_bad_alert_writes_nothing(client, quiet_runner):
    c, deps = client
    now = datetime.now(UTC)
    bad = _alert("bad", now)
    del bad["startsAt"]

    resp = await _post(c, _alert("good", now), bad)

    assert resp.status_code == 422
    assert resp.json()["detail"]["invalid"] == [{"index": 1, "error": "missing startsAt"}]
    assert await _scalar(deps, "SELECT count(*) FROM alerts") == 0
    assert quiet_runner == []


async def test_a_resolved_alert_with_a_garbage_ends_at_is_a_422(client, quiet_runner):
    c, deps = client
    resp = await _post(c, _alert("fp", datetime.now(UTC), status="resolved", endsAt="garbage"))

    assert resp.status_code == 422
    assert resp.json()["detail"]["invalid"] == [{"index": 0, "error": "unparseable endsAt"}]
    assert await _scalar(deps, "SELECT count(*) FROM alerts") == 0


async def test_the_incident_resolves_only_when_its_last_alert_does(client, quiet_runner):
    c, deps = client
    now = datetime.now(UTC)
    first, second = _alert("two-a", now), _alert("two-b", now)
    assert (await _post(c, first, second)).json()["queued"] == 2
    assert await _scalar(deps, "SELECT count(*) FROM incidents") == 1

    assert (await _post(c, first | {"status": "resolved", "endsAt": now.isoformat()})).status_code == 200
    assert await _scalar(deps, "SELECT status FROM incidents") == "open"

    assert (await _post(c, second | {"status": "resolved", "endsAt": now.isoformat()})).status_code == 200
    assert await _scalar(deps, "SELECT status FROM incidents") == "resolved"
    incident_id = str(await _scalar(deps, "SELECT id FROM incidents"))
    assert quiet_runner == ["drain", incident_id]


async def test_resolve_racing_a_new_alert_never_strands_a_firing_alert(client, quiet_runner):
    """Without the incident row lock, the firing count can run before the new alert
    commits its attach, and the UPDATE then resolves an incident that owns it."""
    _, deps = client
    app = types.SimpleNamespace(state=types.SimpleNamespace(deps=deps))
    grouping = deps.settings.incident_grouping_minutes
    base = datetime.now(UTC)

    for i in range(RACE_ITERATIONS):
        async with deps.pool.connection() as conn:
            await conn.execute("UPDATE incidents SET status = 'postmortem_done' WHERE status = 'open'")
        starts_at = base + timedelta(seconds=i)
        assert await ingest_alert(deps.pool, _alert(f"last-{i}", starts_at), grouping)

        await asyncio.gather(
            resolve_alert_by_fingerprint(app, f"last-{i}", starts_at),
            ingest_alert(deps.pool, _alert(f"new-{i}", starts_at), grouping),
        )

        stranded = await _scalar(
            deps,
            "SELECT count(*) FROM alerts a JOIN incidents i ON i.id = a.incident_id"
            " WHERE a.status = 'firing' AND i.status <> 'open' AND a.fingerprint = ANY(%s)",
            [f"last-{i}", f"new-{i}"],
        )
        assert stranded == 0, f"iteration {i}: a firing alert sits on a resolved incident"
        assert await _scalar(
            deps, "SELECT incident_id IS NOT NULL FROM alerts WHERE fingerprint = %s", f"new-{i}"
        )

    async with deps.pool.connection() as conn:
        await conn.execute("UPDATE incidents SET status = 'postmortem_done' WHERE status = 'open'")
