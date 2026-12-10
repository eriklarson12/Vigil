"""add_event's 8 KB cap must keep the scalars that later reads depend on (roadmap R35).

`prior_brief` reads `ts` back off the brief_posted event; losing it fabricates a
`webhook-…` id even in bot-token mode.
"""

import contextlib
import json
from typing import Any

from vigil.ingest.queue import EVENT_PAYLOAD_MAX, add_event


class _Pool:
    def __init__(self) -> None:
        self.rows: list[tuple[Any, ...]] = []

    @contextlib.asynccontextmanager
    async def connection(self):
        yield self

    async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self.rows.append(params)


async def test_a_9kb_slack_payload_is_dropped_and_ts_kept():
    pool = _Pool()
    payload = {"ts": "1720000000.000100", "adopted": True, "slack_payload": {"text": "x" * 9000}}
    await add_event(pool, "inc-1", "brief_posted", payload)  # type: ignore[arg-type]

    (_, event_type, body), = pool.rows
    assert event_type == "brief_posted"
    assert len(body) <= EVENT_PAYLOAD_MAX
    assert json.loads(body) == {"ts": "1720000000.000100", "adopted": True, "truncated": True}


async def test_the_largest_value_goes_first():
    pool = _Pool()
    payload = {"url": "u", "small": ["y" * 100], "big": {"text": "x" * 9000}}
    await add_event(pool, "inc-2", "issue_filed", payload)  # type: ignore[arg-type]

    assert json.loads(pool.rows[0][2]) == {"url": "u", "small": ["y" * 100], "truncated": True}


async def test_a_small_payload_is_untouched():
    pool = _Pool()
    await add_event(pool, "inc-3", "resolved", {"source": "api"})  # type: ignore[arg-type]

    assert json.loads(pool.rows[0][2]) == {"source": "api"}
