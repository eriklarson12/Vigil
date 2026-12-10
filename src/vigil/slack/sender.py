"""Slack delivery (spec §9, §15).

SLACK_MODE=mock    -> console only; fabricates a ts so threading logic is exercised.
SLACK_MODE=webhook -> Incoming Webhook. NOTE: incoming webhooks return no message
                      ts, so the postmortem posts as a separate message. Provide
                      SLACK_BOT_TOKEN to use chat.postMessage instead, which
                      returns ts and enables real threaded postmortems.

Every mode records the Block Kit payload on the incident_events row so the
dashboard's brief panel renders identically in all three. Oversized payloads are
truncated by add_event's 8 KB cap (spec §11).

Delivery is at-least-once, deduplicated on the recorded ts (roadmap R23). A kill after
Slack accepts the brief and before Postgres records it leaves no ts behind. `prior_brief`
closes that window: a `brief_posted` event proves the post, and in bot-token mode the
brief carries message metadata naming its incident, so `conversations.history` finds it.
Webhook mode has no lookup and can post the brief twice.
"""

from datetime import datetime
from typing import Any

import httpx
import structlog
from psycopg_pool import AsyncConnectionPool

from vigil.config import Settings
from vigil.ingest.queue import add_event

log = structlog.get_logger()

BRIEF_EVENT_TYPE = "vigil_brief"
# Slack rejects these for the metadata alone. The brief MUST still post, so it re-posts bare.
METADATA_ERRORS = {
    "invalid_metadata_format",
    "invalid_metadata_schema",
    "metadata_too_large",
    "metadata_must_be_sent_from_app",
}
# Slack rejects the payload for its blocks alone. Nothing MUST wedge a post, so it re-posts as text.
BLOCK_ERRORS = {"invalid_blocks", "invalid_attachments"}
LOOKUP_PAGES = 5
# Slack's clock and Postgres's clock disagree a little.
CLOCK_SKEW_S = 60

PRIOR_SQL = """
SELECT event_type, payload, created_at FROM incident_events
 WHERE incident_id = %s AND event_type IN ('brief_post_started', 'brief_posted')
 ORDER BY created_at
"""


class SlackSender:
    def __init__(
        self,
        settings: Settings,
        pool: AsyncConnectionPool,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings
        self._pool = pool
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=10.0, transport=self._transport)

    async def prior_brief(self, incident_id: str, payload: dict[str, Any]) -> str | None:
        """The ts of a brief an earlier attempt posted, else None.

        The first attempt records `brief_post_started`, so a later one knows to look.
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(PRIOR_SQL, (incident_id,))
            rows = await cur.fetchall()
        posted = next((p for t, p, _ in rows if t == "brief_posted"), None)
        if posted is not None:
            return posted.get("ts") or self._fabricated_ts(incident_id)
        started = next((at for t, _, at in rows if t == "brief_post_started"), None)
        if started is None:
            await add_event(self._pool, incident_id, "brief_post_started")
            return None
        if self._settings.slack_mode == "mock" or not self._settings.slack_bot_token:
            return None
        found = await self._find_api(incident_id, started)
        if found is None:
            return None
        ts = found
        await add_event(
            self._pool, incident_id, "brief_posted",
            {"ts": ts, "slack_payload": payload, "adopted": True},
        )
        log.info("slack_brief_adopted", incident_id=incident_id, ts=ts)
        return ts

    def _text_only(self, incident_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        link = f"{self._settings.dashboard_url}/incidents/{incident_id}"
        return {"text": f"{payload.get('text', '')}\n{link}"}

    def _fabricated_ts(self, incident_id: str) -> str:
        if self._settings.slack_mode == "mock":
            return f"mock-{incident_id}"
        return f"webhook-{incident_id}"

    async def post_brief(self, incident_id: str, payload: dict[str, Any]) -> str:
        """Post the brief; return a message ts (fabricated in mock/webhook modes)."""
        mode = self._settings.slack_mode
        if mode == "mock":
            await add_event(self._pool, incident_id, "brief_posted", {"slack_payload": payload})
            log.info("slack_mock_brief", incident_id=incident_id, text=payload.get("text"))
            return f"mock-{incident_id}"
        if self._settings.slack_bot_token:
            metadata = {"event_type": BRIEF_EVENT_TYPE, "event_payload": {"incident_id": incident_id}}
            ts = await self._post_api(
                payload, metadata=metadata, fallback=self._text_only(incident_id, payload)
            )
            await add_event(
                self._pool, incident_id, "brief_posted", {"ts": ts, "slack_payload": payload}
            )
            return ts
        await self._post_webhook(payload, fallback=self._text_only(incident_id, payload))
        await add_event(
            self._pool, incident_id, "brief_posted", {"via": "webhook", "slack_payload": payload}
        )
        return f"webhook-{incident_id}"

    async def post_thread(self, incident_id: str, thread_ts: str, payload: dict[str, Any]) -> None:
        mode = self._settings.slack_mode
        if mode == "mock":
            await add_event(self._pool, incident_id, "postmortem_posted", {"slack_payload": payload})
            log.info("slack_mock_thread", incident_id=incident_id)
            return
        fallback = self._text_only(incident_id, payload)
        if self._settings.slack_bot_token and not thread_ts.startswith(("mock-", "webhook-")):
            await self._post_api(payload, thread_ts=thread_ts, fallback=fallback)
        else:
            await self._post_webhook(payload, fallback=fallback)  # no threading without a bot token
        await add_event(self._pool, incident_id, "postmortem_posted", {"slack_payload": payload})

    async def post_response(
        self, incident_id: str, response_url: str | None, payload: dict[str, Any]
    ) -> None:
        """Answer a button click through its response_url.

        Works for webhook-posted briefs too, so it needs no bot token. A missing url
        (a resume-tick run, long after Slack's 30-minute window) records the event only.
        """
        if self._settings.slack_mode != "mock" and response_url:
            async with self._client() as client:
                resp = await client.post(response_url, json=payload)
                resp.raise_for_status()
        await add_event(self._pool, incident_id, "slack_response_posted", {"slack_payload": payload})

    async def _post_webhook(self, payload: dict[str, Any], fallback: dict[str, Any] | None = None) -> None:
        async with self._client() as client:
            resp = await client.post(self._settings.slack_webhook_url, json=payload)
            if fallback and resp.status_code == 400 and resp.text.strip() in BLOCK_ERRORS:
                log.warning("slack_blocks_rejected", error=resp.text.strip())
                resp = await client.post(self._settings.slack_webhook_url, json=fallback)
            resp.raise_for_status()

    async def _post_api(
        self,
        payload: dict[str, Any],
        thread_ts: str | None = None,
        metadata: dict[str, Any] | None = None,
        fallback: dict[str, Any] | None = None,
    ) -> str:
        body = {"channel": self._settings.slack_channel, **payload}
        if thread_ts:
            body["thread_ts"] = thread_ts
        if metadata:
            body["metadata"] = metadata
        data = await self._call("chat.postMessage", body)
        if metadata and data.get("error") in METADATA_ERRORS:
            log.warning("slack_metadata_rejected", error=data.get("error"))
            return await self._post_api(payload, thread_ts=thread_ts, fallback=fallback)
        if fallback and data.get("error") in BLOCK_ERRORS:
            log.warning("slack_blocks_rejected", error=data.get("error"))
            return await self._post_api(fallback, thread_ts=thread_ts, metadata=metadata)
        if not data.get("ok"):
            raise RuntimeError(f"slack api error: {data.get('error')}")
        return data["ts"]

    async def _find_api(
        self, incident_id: str, since: datetime
    ) -> str | None:
        """The ts of the brief for `incident_id` posted since `since`.

        Any failure reads as "not found": the brief MUST post, so a duplicate beats none.
        """
        channel = self._settings.slack_channel
        if channel.startswith("#"):
            log.warning("slack_brief_lookup_skipped", reason="SLACK_CHANNEL is a name, not an id")
            return None
        params: dict[str, Any] = {
            "channel": channel,
            "oldest": f"{since.timestamp() - CLOCK_SKEW_S:.6f}",
            "include_all_metadata": "true",
            "limit": 200,
        }
        try:
            for _ in range(LOOKUP_PAGES):
                data = await self._call("conversations.history", params=params)
                if not data.get("ok"):
                    log.warning("slack_brief_lookup_failed", error=data.get("error"))
                    return None
                for m in data.get("messages", []):
                    meta = m.get("metadata") or {}
                    if (
                        meta.get("event_type") == BRIEF_EVENT_TYPE
                        and (meta.get("event_payload") or {}).get("incident_id") == incident_id
                    ):
                        return m["ts"]
                cursor = (data.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    return None
                params["cursor"] = cursor
        except httpx.HTTPError as exc:
            log.warning("slack_brief_lookup_failed", error=type(exc).__name__)
        return None

    async def _call(
        self, method: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._settings.slack_bot_token}"}
        async with self._client() as client:
            if body is None:
                resp = await client.get(
                    f"https://slack.com/api/{method}", params=params, headers=headers
                )
            else:
                resp = await client.post(f"https://slack.com/api/{method}", json=body, headers=headers)
            resp.raise_for_status()
            return resp.json()
