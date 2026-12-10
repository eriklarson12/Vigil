"""A hung model call times out one triage instead of stalling the drain (roadmap R34).

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import asyncio
import json
import pathlib
from datetime import UTC, datetime
from typing import Any

import pytest
from structlog.testing import capture_logs

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).parent.parent.parent
TOKEN = {"Authorization": "Bearer dev-token"}


class _HangingLLM:
    """The first commit_ranking never returns. Its cancellation runs `on_cancel`."""

    def __init__(self, inner: Any, on_cancel):
        self._inner = inner
        self._on_cancel = on_cancel
        self._hung = False

    async def generate_structured(
        self, system: str, user: str, schema: Any, call_type: str, fixture_key: str | None = None
    ) -> Any:
        if call_type == "commit_ranking" and not self._hung:
            self._hung = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self._on_cancel()
                raise
        return await self._inner.generate_structured(
            system, user, schema, call_type, fixture_key=fixture_key
        )


async def _post_alert(c, scenario_name: str) -> None:
    scenario = json.loads((ROOT / "simulator" / "scenarios" / f"{scenario_name}.json").read_text())
    alert = scenario["alert"]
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
                "fingerprint": f"timeout-{scenario_name}",
            }
        ],
    }
    resp = await c.post("/webhooks/alertmanager", json=payload, headers=TOKEN)
    assert resp.json()["queued"] == 1


async def _row(deps, sql: str, *params) -> tuple:
    async with deps.pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


async def test_a_hung_ranking_call_times_out_and_the_next_alert_still_briefs(client, monkeypatch):
    c, deps = client
    monkeypatch.setattr(deps.settings, "triage_timeout_seconds", 1)

    def relax_timeout() -> None:
        # Only the hung run should race the 1 s budget, not the healthy one after it.
        deps.settings.triage_timeout_seconds = 240

    deps.llm = _HangingLLM(deps.llm, relax_timeout)

    with capture_logs() as logs:
        await _post_alert(c, "bad_deploy")  # checkout: hangs in commit_ranking
        await _post_alert(c, "db_migration_lock")  # orders: a separate incident

        deadline = asyncio.get_event_loop().time() + 60
        while not await _row(
            deps, "SELECT 1 FROM incidents WHERE service = 'orders' AND slack_message_ts IS NOT NULL"
        ):
            assert asyncio.get_event_loop().time() < deadline, "the second brief never posted"
            await asyncio.sleep(0.2)

    assert await _row(
        deps, "SELECT processing_status FROM alerts WHERE service = 'checkout'"
    ) == ("claimed",)
    assert await _row(
        deps, "SELECT slack_message_ts FROM incidents WHERE service = 'checkout'"
    ) == (None,)
    timed_out = [e for e in logs if e["event"] == "triage_timed_out"]
    assert len(timed_out) == 1 and timed_out[0]["timeout_s"] == 1

    # Hygiene: a claimed alert and open incidents would be picked up by a later local demo.
    async with deps.pool.connection() as conn:
        await conn.execute("UPDATE alerts SET processing_status = 'processed'")
        await conn.execute("UPDATE incidents SET status = 'postmortem_done' WHERE status = 'open'")
