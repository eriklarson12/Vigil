"""The drain cannot lose a kick, and background failures reach the log (roadmap R33).

No database: claim_next, mark_alert and run_triage are stubbed on the runner module.
"""

import asyncio
from typing import Any

import pytest
from structlog.testing import capture_logs

from vigil.config import Settings
from vigil.graph import runner as runner_mod
from vigil.graph.deps import Deps
from vigil.graph.runner import Runner


def _row(alert_id: str) -> dict[str, Any]:
    return {"id": alert_id, "incident_id": f"inc-{alert_id}"}


@pytest.fixture
def harness(monkeypatch):
    deps = Deps(
        settings=Settings(_env_file=None),
        pool=None,  # type: ignore[arg-type]
        catalog=None,  # type: ignore[arg-type]
        llm=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
    )
    runner = Runner(deps)
    queue: list[dict[str, Any]] = []
    triaged: list[str] = []

    async def run_triage(row: dict[str, Any]) -> dict[str, Any]:
        triaged.append(row["id"])
        return {}

    async def mark_alert(pool, alert_id: str, status: str) -> None:
        return None

    async def no_postmortem(row: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(runner, "run_triage", run_triage)
    monkeypatch.setattr(runner, "_kick_deferred_postmortem", no_postmortem)
    monkeypatch.setattr(runner_mod, "mark_alert", mark_alert)
    return runner, queue, triaged


async def _drained(runner: Runner) -> None:
    await asyncio.wait_for(runner._drain_task, timeout=5)


async def test_a_kick_while_the_drain_finishes_is_not_lost(harness, monkeypatch):
    runner, queue, triaged = harness
    queue.append(_row("a1"))
    late_alert_sent = False

    async def claim_next(pool, stale_minutes: int):
        nonlocal late_alert_sent
        if queue:
            return queue.pop(0)
        if not late_alert_sent:
            # Committed after this claim's query ran; its webhook kicks a drain still running.
            late_alert_sent = True
            queue.append(_row("a2"))
            runner.kick()
        return None

    monkeypatch.setattr(runner_mod, "claim_next", claim_next)
    runner.kick()
    await _drained(runner)

    assert triaged == ["a1", "a2"]


async def test_a_failed_claim_ends_the_drain_and_the_next_kick_recovers(harness, monkeypatch):
    runner, queue, triaged = harness
    queue.append(_row("a1"))
    failures = 1

    async def claim_next(pool, stale_minutes: int):
        nonlocal failures
        if failures:
            failures -= 1
            raise ConnectionError("database blip")
        return queue.pop(0) if queue else None

    monkeypatch.setattr(runner_mod, "claim_next", claim_next)
    with capture_logs() as logs:
        runner.kick()
        await _drained(runner)
    assert [e["event"] for e in logs] == ["drain_failed"]
    assert triaged == []

    runner.kick()
    await _drained(runner)
    assert triaged == ["a1"]


async def test_a_failed_background_task_is_logged_with_its_name(harness):
    runner, _, _ = harness

    async def boom() -> None:
        raise RuntimeError("slack down")

    with capture_logs() as logs:
        task = runner._spawn(boom(), "revert:inc-1")
        await asyncio.wait([task])
        await asyncio.sleep(0)

    failed = [e for e in logs if e["event"] == "background_task_failed"]
    assert failed == [
        {
            "event": "background_task_failed",
            "log_level": "error",
            "task": "revert:inc-1",
            "error": "RuntimeError: slack down",
        }
    ]
    assert task not in runner._bg
