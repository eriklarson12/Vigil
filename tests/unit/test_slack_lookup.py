"""The Slack API half of brief deduplication (roadmap R23).

The brief MUST post, so every lookup failure reads as "not found" and every metadata
rejection re-posts the brief without it. tests/integration/test_brief_dedup.py covers the
kill and resume around these calls.
"""

import json
from datetime import UTC, datetime
from typing import Any

import httpx

from vigil.config import Settings
from vigil.slack.sender import SlackSender

SINCE = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
META = {"event_type": "vigil_brief", "event_payload": {"incident_id": "inc-1"}}


def _sender(handler, **overrides: Any) -> SlackSender:
    # _env_file=None: the developer's .env holds a live bot token (see test_sender_events.py).
    settings = Settings(
        _env_file=None,
        **{"slack_mode": "webhook", "slack_bot_token": "xoxb-test", "slack_channel": "C0TEST",
           **overrides},
    )
    return SlackSender(settings, pool=None, transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def _history(pages: list[dict[str, Any]], seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[len(seen) - 1])

    return handler


async def test_the_lookup_matches_on_the_incident_id_and_reads_from_before_the_attempt():
    seen: list[httpx.Request] = []
    other = {"ts": "2.0", "metadata": {**META, "event_payload": {"incident_id": "inc-2"}}}
    page = {"ok": True, "messages": [other, {"ts": "1.0"}, {"ts": "3.0", "metadata": META}]}
    assert await _sender(_history([page], seen))._find_api("inc-1", SINCE) == "3.0"
    q = seen[0].url.params
    assert (q["channel"], q["include_all_metadata"]) == ("C0TEST", "true")
    assert float(q["oldest"]) == SINCE.timestamp() - 60


async def test_the_lookup_follows_the_cursor():
    seen: list[httpx.Request] = []
    pages = [
        {"ok": True, "messages": [{"ts": "1.0"}], "response_metadata": {"next_cursor": "c2"}},
        {"ok": True, "messages": [{"ts": "2.0", "metadata": META}]},
    ]
    assert await _sender(_history(pages, seen))._find_api("inc-1", SINCE) == "2.0"
    assert seen[1].url.params["cursor"] == "c2"


async def test_a_missing_scope_reads_as_not_found():
    seen: list[httpx.Request] = []
    page = {"ok": False, "error": "missing_scope"}
    assert await _sender(_history([page], seen))._find_api("inc-1", SINCE) is None


async def test_a_network_error_reads_as_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert await _sender(handler)._find_api("inc-1", SINCE) is None


async def test_a_channel_name_skips_the_lookup():
    seen: list[httpx.Request] = []
    sender = _sender(_history([], seen), slack_channel="#incidents")
    assert await sender._find_api("inc-1", SINCE) is None
    assert seen == []


async def test_a_rejected_metadata_reposts_the_brief_bare():
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "metadata" in body:
            return httpx.Response(200, json={"ok": False, "error": "invalid_metadata_schema"})
        return httpx.Response(200, json={"ok": True, "ts": "9.0"})

    assert await _sender(handler)._post_api({"text": "hi"}, metadata=META) == "9.0"
    assert [("metadata" in b) for b in bodies] == [True, False]
