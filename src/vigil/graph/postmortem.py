"""Postmortem graph (spec §10):
START → gather_timeline → generate_postmortem_llm → post_postmortem → END

gather_timeline is pure Postgres reads; one LLM call total. On LLM failure no
row is written: the incident stays 'resolved', a `postmortem_failed` event records
the error, and the resume tick retries up to MAX_ATTEMPTS fresh runs (roadmap R32).

post_postmortem raises past its retries, so a database failure after the LLM call
leaves the node pending in the checkpoint and a resume reuses the markdown. It
commits the row before posting to Slack; a failed post becomes a
`postmortem_post_failed` event that the resume tick re-posts (roadmap R35).
"""

import json
from typing import Any

import structlog
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row

from vigil.graph.deps import Deps
from vigil.graph.nodes_util import degrading
from vigil.graph.state import PostmortemState
from vigil.ingest.queue import add_event
from vigil.llm.errors import LLMUnavailable
from vigil.llm.prompts import SCENARIO_LABEL, build_postmortem_prompt
from vigil.llm.schemas import Postmortem
from vigil.logging_utils import scrub
from vigil.slack.blocks import build_postmortem_message

log = structlog.get_logger()

MAX_ATTEMPTS = 3
MAX_REPOSTS = 3


def event_error(detail: str) -> str:
    # Event payloads are public through /api/incidents; a Slack error can carry the webhook URL.
    return scrub(detail)[:300]


async def post_postmortem_message(deps: Deps, incident_id: str, markdown: str) -> bool:
    """Thread the postmortem under the brief. A failure is recorded, never raised."""
    async with deps.pool.connection() as conn:
        cur = await conn.execute("SELECT slack_message_ts FROM incidents WHERE id = %s", (incident_id,))
        row = await cur.fetchone()
    try:
        payload = build_postmortem_message(markdown, incident_id)
        await deps.slack.post_thread(incident_id, (row and row[0]) or "", payload)
        return True
    except Exception as exc:  # noqa: BLE001 - the resume tick re-posts from the event
        error = event_error(f"{type(exc).__name__}: {exc}")
        log.warning("postmortem_slack_post_failed", incident_id=incident_id, error=error)
        await add_event(deps.pool, incident_id, "postmortem_post_failed", {"error": error})
        return False


def render_markdown(pm: Postmortem, incident: dict[str, Any]) -> str:
    lines = [
        f"# Postmortem: {incident.get('title', 'incident')}",
        "",
        f"**Severity:** {incident.get('severity')} · **Service:** {incident.get('service')}"
        f" · **Resolved via:** {incident.get('resolution_source')}",
        "",
        "## Summary",
        pm.summary,
        "",
        "## Timeline",
        "| Time | Event |",
        "|---|---|",
        *[f"| {t.time} | {t.event} |" for t in pm.timeline],
        "",
        "## Root cause",
        pm.root_cause,
        "",
        "## Contributing factors",
        *([f"- {f}" for f in pm.contributing_factors] or ["- none identified"]),
        "",
        "## Impact",
        pm.impact,
        "",
        "## Resolution",
        pm.resolution,
        "",
        "## What went well",
        *([f"- {w}" for w in pm.went_well] or ["- n/a"]),
        "",
        "## What went poorly",
        *([f"- {w}" for w in pm.went_poorly] or ["- n/a"]),
        "",
        "## Action items",
        *[f"- **{a.priority}** {a.description} _(owner: {a.owner})_" for a in pm.action_items],
    ]
    return "\n".join(lines)


def build_postmortem_graph(deps: Deps, checkpointer: Any = None):
    @degrading("gather_timeline", retries=2, backoff=0.5)
    async def gather_timeline(state: PostmortemState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        async with deps.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT * FROM incidents WHERE id = %s", (incident_id,))
                incident = await cur.fetchone()
                await cur.execute(
                    "SELECT event_type, payload, created_at FROM incident_events"
                    " WHERE incident_id = %s ORDER BY created_at",
                    (incident_id,),
                )
                events = await cur.fetchall()
                await cur.execute(
                    "SELECT sha, message, author, committed_at, heuristic_score, feature_scores,"
                    " llm_rank, llm_confidence, llm_rationale FROM commit_candidates"
                    " WHERE incident_id = %s ORDER BY heuristic_score DESC",
                    (incident_id,),
                )
                candidates = await cur.fetchall()
                await cur.execute(
                    "SELECT alert_name, labels, annotations, starts_at, ends_at FROM alerts"
                    " WHERE incident_id = %s ORDER BY starts_at",
                    (incident_id,),
                )
                alerts = await cur.fetchall()

        if not incident:
            raise RuntimeError(f"incident {incident_id} not found")

        service = deps.catalog.get(incident["service"])
        first_start = min((a["starts_at"] for a in alerts), default=incident["created_at"])
        resolved_at = incident["resolved_at"]
        duration_min = (
            max(1, int((resolved_at - first_start).total_seconds() // 60)) if resolved_at else None
        )
        brief_event = next((e for e in events if e["event_type"] == "brief_posted"), None)
        record = {
            "incident": {k: str(v) if v is not None else None for k, v in incident.items()},
            "alerts": [
                {
                    "alert_name": a["alert_name"],
                    "labels": {k: v for k, v in a["labels"].items() if k != SCENARIO_LABEL},
                    "annotations": a["annotations"],
                    "starts_at": str(a["starts_at"]),
                    "ends_at": str(a["ends_at"]) if a["ends_at"] else None,
                }
                for a in alerts
            ],
            "timeline_events": [
                {"time": str(e["created_at"]), "event_type": e["event_type"], "payload": e["payload"]}
                for e in events
            ],
            "commit_candidates": [
                {k: (str(v) if v is not None else None) for k, v in c.items()} for c in candidates
            ],
            "durations": {
                "started_at": str(first_start),
                "brief_posted_at": str(brief_event["created_at"]) if brief_event else None,
                "resolved_at": str(resolved_at) if resolved_at else None,
                "minutes_open": duration_min,
                "detection_to_brief_seconds": (
                    int((brief_event["created_at"] - first_start).total_seconds())
                    if brief_event
                    else None
                ),
            },
            "actual_impact": {
                "baseline_rpm": (service or {}).get("baseline_rpm"),
                "est_requests_affected": (
                    (service or {}).get("baseline_rpm", 0) * duration_min
                    if service and service.get("baseline_rpm") and duration_min
                    else None
                ),
            },
            "owner": (service or {}).get("owner", "on-call"),
        }
        fixture_key = next(
            (a["labels"][SCENARIO_LABEL] for a in alerts if SCENARIO_LABEL in a["labels"]), None
        )
        return {"record": record, "fixture_key": fixture_key, "errors": {}}

    @degrading("generate_postmortem_llm", retries=1, backoff=10.0)
    async def generate_postmortem_llm(state: PostmortemState) -> dict[str, Any]:
        record = state.get("record")
        if not record:
            raise RuntimeError("gather_timeline produced no record")
        system, user = build_postmortem_prompt(record)
        try:
            pm = await deps.llm.generate_structured(
                system, user, Postmortem, "postmortem", fixture_key=state.get("fixture_key")
            )
        except LLMUnavailable as exc:
            # The client already ran its model ladder; a node retry would pay for it twice.
            return {"errors": {"generate_postmortem_llm": f"{type(exc).__name__}: {exc}"[:300]}}
        incident = record["incident"]
        return {"postmortem": pm.model_dump(), "markdown": render_markdown(pm, incident)}

    # raises=True: degrading here would finish the run with no row, and the next tick would
    # pay for a second postmortem call. Failing leaves this node pending in the checkpoint.
    @degrading("post_postmortem", retries=2, backoff=1.0, raises=True)
    async def post_postmortem(state: PostmortemState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        markdown = state.get("markdown")
        if not markdown:
            errors = state.get("errors") or {}
            error = errors.get("generate_postmortem_llm") or errors.get("gather_timeline") or "no markdown"
            log.warning("postmortem_failed", incident_id=incident_id, error=error)
            await add_event(deps.pool, incident_id, "postmortem_failed", {"error": event_error(error)})
            return {}
        async with deps.pool.connection() as conn:
            async with conn.transaction():
                action_items = (state.get("postmortem") or {}).get("action_items") or []
                cur = await conn.execute(
                    "INSERT INTO postmortems (incident_id, markdown, model_used, action_items)"
                    " VALUES (%s, %s, %s, %s)"
                    " ON CONFLICT (incident_id) DO NOTHING RETURNING id",
                    (incident_id, markdown, deps.settings.gemini_model, json.dumps(action_items)),
                )
                inserted = await cur.fetchone()
                await conn.execute(
                    "UPDATE incidents SET status = 'postmortem_done' WHERE id = %s AND status = 'resolved'",
                    (incident_id,),
                )
        # Outside the transaction: a failed commit must not roll back a post Slack accepted.
        if inserted:  # exactly-once posting: only the inserting run posts to Slack
            await post_postmortem_message(deps, incident_id, markdown)
        return {}

    graph = StateGraph(PostmortemState)
    graph.add_node("gather_timeline", gather_timeline)
    graph.add_node("generate_postmortem_llm", generate_postmortem_llm)
    graph.add_node("post_postmortem", post_postmortem)
    graph.add_edge(START, "gather_timeline")
    graph.add_edge("gather_timeline", "generate_postmortem_llm")
    graph.add_edge("generate_postmortem_llm", "post_postmortem")
    graph.add_edge("post_postmortem", END)
    return graph.compile(checkpointer=checkpointer)
