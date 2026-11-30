"""A culprit deployed long after it was written reaches the brief (roadmap R19).

`release_train`'s culprit was committed 96 hours before the alert and deployed 12 minutes
before it, with fresher undeployed commits on main. Runs the whole triage graph through
the webhook and checks what Postgres recorded.

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import asyncio
import json
import pathlib
from datetime import UTC, datetime

import pytest

from tests.conftest import load_commit_fixture, planted_culprit

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).parent.parent.parent
SCENARIO = json.loads((ROOT / "simulator" / "scenarios" / "release_train.json").read_text())
TOKEN = {"Authorization": "Bearer dev-token"}


async def _wait(check, timeout=60.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if result := await check():
            return result
        await asyncio.sleep(0.5)
    raise AssertionError("condition not met in time")


async def test_release_train_brief_blames_the_deployed_commit(client):
    c, deps = client
    alert = SCENARIO["alert"]
    now = datetime.now(UTC)
    payload = {"version": "4", "status": "firing", "alerts": [{
        "status": "firing", "labels": alert["labels"], "annotations": alert["annotations"],
        "startsAt": now.isoformat(), "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": alert["fingerprint"],
    }]}
    assert (await c.post("/webhooks/alertmanager", json=payload, headers=TOKEN)).status_code == 200

    async def briefed():
        incidents = (await c.get("/api/incidents")).json()
        inc = next((i for i in incidents if i["service"] == "checkout"), None)
        return inc if inc and inc.get("slack_message_ts") else None

    incident = await _wait(briefed)
    detail = (await c.get(f"/api/incidents/{incident['id']}")).json()
    candidates = detail["commit_candidates"]

    culprit = planted_culprit("release_train")
    assert [cc["sha"] for cc in candidates if cc["llm_rank"] == 1] == [culprit]
    assert {cc["feature_scores"]["anchor"] for cc in candidates} == {"deploy"}
    shipped = SCENARIO["deploys"][0]["commit_shas"]
    assert sorted(cc["sha"] for cc in candidates) == sorted(shipped)
    fresh = {cm["sha"] for cm in load_commit_fixture("release_train")["commits"][:3]}
    assert not fresh & {cc["sha"] for cc in candidates}

    async with deps.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT commit_shas FROM deploy_events WHERE service = 'checkout'"
        )
        rows = [r[0] for r in await cur.fetchall()]
    assert shipped in rows, "the deployment's whole range MUST be recorded for f_deploy"
