"""The public API's shape is pinned to the dashboard's fixtures, and it serves no secrets
(roadmap R37).

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import json
import pathlib
from urllib.parse import urlencode

import pytest

from tests.integration.slack_signing import sign_slack_request
from tests.integration.test_revert import TOKEN, _fire, _wait

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).parent.parent.parent
FIXTURES = ROOT / "frontend" / "src" / "__fixtures__"
MIGRATION = ROOT / "src" / "vigil" / "db" / "migrations" / "009_scrub_response_url.sql"


def _fixture(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


async def test_bad_deploy_matches_the_dashboard_fixtures(client):
    """Keys only: a new column fails here until types.ts and the fixtures follow it."""
    c, deps = client
    incident_id = await _fire(c, deps, "bad_deploy")
    resp = await c.post(f"/api/incidents/{incident_id}/resolve", headers=TOKEN)
    assert resp.json() == {"resolved": True}

    async def postmortem():
        body = (await c.get(f"/api/incidents/{incident_id}")).json()
        return body if body["postmortem"] else None

    detail = await _wait(postmortem)
    fixture = _fixture("bad_deploy")

    assert set(detail) == set(fixture)
    assert set(detail["incident"]) == set(fixture["incident"])
    assert set(detail["commit_candidates"][0]) == set(fixture["commit_candidates"][0])
    assert set(detail["postmortem"]) == set(fixture["postmortem"])

    listed = (await c.get("/api/incidents")).json()
    assert set(listed[0]) == set(_fixture("incidents")[0])


async def test_a_malformed_incident_id_is_a_422(client):
    c, _ = client
    resp = await c.get("/api/incidents/not-a-uuid")
    assert resp.status_code == 422
    resp = await c.post("/api/incidents/not-a-uuid/resolve", headers=TOKEN)
    assert resp.status_code == 422


async def test_a_malformed_resolve_button_takes_no_action(client):
    c, _ = client
    body = urlencode({"payload": json.dumps({
        "type": "block_actions",
        "actions": [{"action_id": "resolve_incident", "value": "x"}],
    })})
    resp = await c.post("/slack/interactions", content=body, headers=sign_slack_request(body))
    assert resp.status_code == 200
    assert resp.json() == {"text": "No action taken."}


async def test_a_stored_response_url_is_scrubbed_and_never_served(client):
    c, deps = client
    url = "https://hooks.slack.com/actions/T000/1/abc"
    async with deps.pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO incidents (service, title) VALUES ('checkout', 't') RETURNING id::text"
        )
        (incident_id,) = await cur.fetchone()
        for event_type, payload in (
            ("revert_pr_requested", {"response_url": url}),
            ("slack_response_posted", {"slack_payload": {"blocks": [{"response_url": url}]}}),
        ):
            await conn.execute(
                "INSERT INTO incident_events (incident_id, event_type, payload) VALUES (%s, %s, %s)",
                (incident_id, event_type, json.dumps(payload)),
            )

    # The API strips the key at any depth, even before the data migration has run.
    resp = await c.get(f"/api/incidents/{incident_id}")
    assert "hooks.slack.com" not in resp.text

    async with deps.pool.connection() as conn:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        cur = await conn.execute(
            "SELECT payload FROM incident_events"
            " WHERE incident_id = %s AND event_type = 'revert_pr_requested'",
            (incident_id,),
        )
        (payload,) = await cur.fetchone()
    assert payload == {"via_slack": True}
