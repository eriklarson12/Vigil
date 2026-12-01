"""Kill the run after Slack accepts the brief and before Postgres records it (roadmap R23).

test_kill_resume.py kills inside the ranking call, where nothing has left the process. This
kills inside post_slack at two points: inside the HTTP call after the fake Slack stored the
message ("in_flight"), and after post_brief returned but before the UPDATE ("recorded").
Either way the resumed run finds no `slack_message_ts`. Delivery is at-least-once,
deduplicated on the recorded ts: bot-token mode finds the earlier message by its metadata;
webhook mode has no lookup, so only its in-flight kill posts twice.

Needs Postgres:  docker compose up -d db && uv run pytest -m integration
"""

import asyncio
import json
import pathlib
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from vigil.ingest.queue import claim_next
from vigil.slack.sender import SlackSender

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).parent.parent.parent
SCENARIO = json.loads((ROOT / "simulator" / "scenarios" / "bad_deploy.json").read_text())
TOKEN = {"Authorization": "Bearer dev-token"}
WEBHOOK = "https://hooks.slack.test/services/T0/B0/x"


class FakeSlack:
    """chat.postMessage, conversations.history, and an incoming webhook, in memory.

    With `park_in_flight` set, the first post is stored and then parks before Slack's
    response leaves: the message exists, and the caller never learns its ts.
    """

    def __init__(self, park_in_flight: bool):
        self.messages: list[dict[str, Any]] = []
        self._park = park_in_flight
        self.parked = asyncio.Event()

    def _store(self, body: dict[str, Any]) -> str:
        ts = f"{time.time():.6f}"
        if self.messages and ts <= self.messages[-1]["ts"]:
            ts = f"{float(self.messages[-1]['ts']) + 0.000001:.6f}"
        self.messages.append({"ts": ts, "text": body.get("text"), "metadata": body.get("metadata")})
        return ts

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/conversations.history":
            q = request.url.params
            if q["channel"] != "C0TEST":
                return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
            meta = q.get("include_all_metadata") == "true"
            found = [
                {k: v for k, v in m.items() if k != "metadata" or meta}
                for m in reversed(self.messages)
                if float(m["ts"]) > float(q.get("oldest", "0"))
            ]
            return httpx.Response(200, json={"ok": True, "messages": found, "has_more": False})
        ts = self._store(json.loads(request.content))
        if self._park:
            self._park = False
            self.parked.set()
            await asyncio.Event().wait()  # killed here
        if str(request.url) == WEBHOOK:
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json={"ok": True, "ts": ts, "channel": "C0TEST"})


def _payload(fingerprint: str) -> dict:
    alert = SCENARIO["alert"]
    return {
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


@pytest.mark.parametrize(
    ("mode", "kill", "posts"),
    [
        ("bot", "in_flight", 1),
        ("bot", "recorded", 1),
        ("webhook", "recorded", 1),
        ("webhook", "in_flight", 2),  # no lookup without a bot token: the documented duplicate
    ],
)
async def test_a_kill_after_slack_accepts_the_brief(client, mode, kill, posts):
    c, deps = client
    runner = deps.runner
    runner.kick = lambda: None  # the test owns the drain

    update: dict[str, Any] = {"slack_mode": "webhook", "slack_webhook_url": WEBHOOK}
    if mode == "bot":
        update |= {"slack_bot_token": "xoxb-test", "slack_channel": "C0TEST"}
    fake = FakeSlack(park_in_flight=kill == "in_flight")
    sender = SlackSender(
        deps.settings.model_copy(update=update), deps.pool, transport=httpx.MockTransport(fake.handle)
    )
    if kill == "recorded":
        real_post = sender.post_brief

        async def parks_after_post(incident_id: str, payload: dict[str, Any]) -> str:
            ts = await real_post(incident_id, payload)
            sender.post_brief = real_post
            fake.parked.set()
            await asyncio.Event().wait()  # killed here
            return ts

        sender.post_brief = parks_after_post
    deps.slack = sender

    resp = await c.post("/webhooks/alertmanager", json=_payload(f"dedup-{mode}-{kill}"), headers=TOKEN)
    assert resp.json()["queued"] == 1
    row = await claim_next(deps.pool, deps.settings.stale_claim_minutes)
    assert row is not None
    incident_id = row["incident_id"]
    task = asyncio.create_task(runner.run_triage(row))

    # -- kill: Slack holds the message, Postgres holds no ts ---------------------
    await asyncio.wait_for(fake.parked.wait(), timeout=60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    config = {"configurable": {"thread_id": f"triage:{incident_id}"}}
    assert (await runner._triage.aget_state(config)).next == ("post_slack",)
    assert len(fake.messages) == 1

    # -- restart: the stale claim is reclaimed and post_slack runs again ---------
    async with deps.pool.connection() as conn:
        await conn.execute(
            "UPDATE alerts SET claimed_at = now() - make_interval(mins => %s) WHERE id = %s",
            (deps.settings.stale_claim_minutes + 1, row["id"]),
        )
    assert (await runner.resume_tick())["alerts_drained"] == 1

    assert len(fake.messages) == posts
    detail = (await c.get(f"/api/incidents/{incident_id}")).json()
    briefs = [e for e in detail["events"] if e["event_type"] == "brief_posted"]
    assert len(briefs) == 1 and briefs[0]["payload"]["slack_payload"]["attachments"]
    if mode == "bot":
        assert detail["incident"]["slack_message_ts"] == fake.messages[0]["ts"]
        assert briefs[0]["payload"].get("adopted", False) == (kill == "in_flight")
    else:
        assert detail["incident"]["slack_message_ts"] == f"webhook-{incident_id}"

    async with deps.pool.connection() as conn:  # hygiene, as in test_kill_resume.py
        await conn.execute(
            "UPDATE incidents SET status = 'postmortem_done' WHERE id = %s", (incident_id,)
        )
