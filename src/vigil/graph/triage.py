"""Triage graph (spec §13.2):

START → load_context ─┬→ fetch_commits → score_commits → rank_commits_llm ─┐
                      ├→ retrieve_runbooks ────────────────────────────────┤
                      └→ estimate_impact ──────────────────────────────────┤
                                                     compose_brief (join) ←┘
                                                     → post_slack → finalize → END
"""

from datetime import datetime
from typing import Any

import structlog
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row
from psycopg.types.json import Json

from vigil.commits.candidates import deployed_shas
from vigil.commits.github import fetch_candidates, fetch_deployments
from vigil.commits.schemas import CommitAnalysis
from vigil.commits.scoring import score_commits
from vigil.graph.deps import Deps
from vigil.graph.nodes_util import degrading
from vigil.graph.state import TriageState
from vigil.impact.severity import classify
from vigil.ingest.queue import add_event
from vigil.llm.errors import LLMUnavailable
from vigil.llm.prompts import (
    SCENARIO_LABEL,
    SHORT_SHA,
    build_brief_prompt,
    build_commit_ranking_prompt,
)
from vigil.llm.schemas import BriefContent
from vigil.rag.retrieve import hybrid_search
from vigil.slack.blocks import build_brief

log = structlog.get_logger()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def apply_sha_guards(
    analysis: CommitAnalysis, top: list[dict[str, Any]], confidence_floor: float
) -> CommitAnalysis:
    """Anti-hallucination guards (spec §6.3): drop invented shas, apply the floor.

    `build_commit_ranking_prompt` shows the model `sha[:SHORT_SHA]`, so a verdict names a
    prefix while the candidates carry full 40-character shas. Comparing the two for equality
    drops every verdict as invented and reports no culprit — silently, because that is
    indistinguishable from an honest "none found". Resolving by prefix keeps the guard
    honest: a sha the model made up still matches no candidate.
    """
    by_prefix = {s["sha"][:SHORT_SHA]: s["sha"] for s in top}

    def resolve(sha: str | None) -> str | None:
        return by_prefix.get((sha or "")[:SHORT_SHA])

    verdicts = [
        v.model_copy(update={"sha": full}) for v in analysis.verdicts if (full := resolve(v.sha))
    ]
    culprit = resolve(analysis.likely_culprit_sha)
    if culprit:
        best = max((v.confidence for v in verdicts if v.sha == culprit), default=0.0)
        if best < confidence_floor:
            culprit = None
    return CommitAnalysis(
        verdicts=verdicts,
        likely_culprit_sha=culprit,
        no_culprit_reason=analysis.no_culprit_reason if culprit is None else None,
    )


def no_culprit_reason(scores: list[dict[str, Any]], lookback_hours: int, floor: float) -> str:
    """Why no candidate reached the ranker, naming the set the candidates came from.

    A deployed range has no hour window (R19), so `feature_scores.anchor` picks the wording.
    """
    anchored = any((s.get("feature_scores") or {}).get("anchor") == "deploy" for s in scores)
    where = "in the deployed range" if anchored else f"in the last {lookback_hours}h"
    return f"No commit {where} scored above {floor} for this service"


def build_triage_graph(deps: Deps, checkpointer: Any = None):
    settings = deps.settings

    def _fixture_key(state: TriageState) -> str | None:
        return state["alert"].get("labels", {}).get(SCENARIO_LABEL)

    @degrading("load_context", retries=2, backoff=0.5)
    async def load_context(state: TriageState) -> dict[str, Any]:
        service_name = state["alert"].get("labels", {}).get("service")
        service = deps.catalog.get(service_name)
        async with deps.pool.connection() as conn:  # also warms Neon on cold start
            await conn.execute("SELECT 1")
        return {"service": service, "errors": {}, "llm_calls_used": 0}

    async def _record_deployments(
        *, repo: str, deployments: list[dict[str, Any]], commits: list[dict[str, Any]]
    ) -> int:
        """Repo-level deployments -> one deploy_events row per (service in repo, deployment).

        A deployment with a resolved range ships every commit in it; one without ships
        its head sha alone (candidates.deployed_shas).

        Two invariants a future edit could break silently:

        1. `finished_at` derives from the alert's `starts_at`, never `now()`. That
           determinism plus the 002 natural key is what makes a resumed run a no-op
           instead of a second set of rows — LangGraph replays this node when the
           checkpoint predates it (tests/integration/test_kill_resume.py).
        2. The fan-out is safe because in every scenario the planted deploy's service
           equals the alert's service, and the 46 fixture shas are disjoint across
           scenarios — so a row written for a non-alerting service can never raise
           f_deploy in the incident that wrote it, nor in the next one.
        """
        names = deps.catalog.services_for_repo(repo)
        if not deployments or not names:
            return 0
        rows = [
            (name, deployed_shas(commits, d), d["finished_at"])
            for d in deployments
            for name in names
        ]
        async with deps.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO deploy_events (service, commit_shas, finished_at)"
                    " VALUES (%s, %s, %s)"
                    " ON CONFLICT (service, commit_shas, finished_at) DO NOTHING",
                    rows,
                )
        return len(rows)

    @degrading("fetch_commits", retries=2, backoff=2.0)
    async def fetch_commits(state: TriageState) -> dict[str, Any]:
        service = state.get("service")
        if not service or not service.get("repo"):
            return {"commits": [], "errors": {"fetch_commits": "unknown service or no repo configured"}}
        starts_at = _parse(state["alert"]["starts_at"])
        scenario_hint = state["alert"].get("labels", {}).get("scenario")
        errors: dict[str, str] = {}
        # Degrade separately from the commit fetch: @degrading returns errors with no
        # `commits` key at all, so letting a deployments failure reach it would discard
        # a good commit list and render the brief as "commit analysis unavailable".
        # Without deployments the candidates fall back to the commit-time window.
        try:
            deployments = await fetch_deployments(
                repo=service["repo"], settings=settings, starts_at=starts_at,
                scenario_hint=scenario_hint,
            )
        except Exception as exc:  # noqa: BLE001 - see above; commits still ship
            deployments = []
            errors["fetch_deployments"] = f"{type(exc).__name__}: {exc}"[:300]
        commits = await fetch_candidates(
            repo=service["repo"],
            settings=settings,
            starts_at=starts_at,
            scenario_hint=scenario_hint,
            deployments=deployments,
        )
        try:
            recorded = await _record_deployments(
                repo=service["repo"], deployments=deployments, commits=commits
            )
            log.info("deployments_recorded", rows=recorded, repo=service["repo"])
        except Exception as exc:  # noqa: BLE001 - same contract as the fetch above
            errors["fetch_deployments"] = f"{type(exc).__name__}: {exc}"[:300]
        for c in commits:
            c["committed_at"] = _iso(c["committed_at"])
            if c.get("deployed_at"):
                c["deployed_at"] = _iso(c["deployed_at"])
        out: dict[str, Any] = {"commits": commits}
        if errors:
            out["errors"] = errors
        return out

    @degrading("score_commits")
    async def score_commits_node(state: TriageState) -> dict[str, Any]:
        service = state.get("service")
        commits = state.get("commits") or []
        if not service or not commits:
            return {"commit_scores": []}
        async with deps.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT service, commit_shas, finished_at FROM deploy_events WHERE service = %s",
                    (service["name"],),
                )
                deploys = await cur.fetchall()
        parsed = [
            dict(
                c,
                committed_at=_parse(c["committed_at"]),
                **({"deployed_at": _parse(c["deployed_at"])} if c.get("deployed_at") else {}),
            )
            for c in commits
        ]
        scores = score_commits(
            parsed,
            service=service["name"],
            path_globs=service.get("path_globs", []),
            shared_globs=deps.catalog.shared_globs,
            deploys=deploys,
            starts_at=_parse(state["alert"]["starts_at"]),
        )
        return {"commit_scores": scores}

    @degrading("rank_commits_llm", retries=1, backoff=10.0)
    async def rank_commits_llm(state: TriageState) -> dict[str, Any]:
        scores = state.get("commit_scores") or []
        by_sha = {c["sha"]: c for c in state.get("commits") or []}
        top = [s for s in scores if s["score"] >= settings.commit_score_floor][: settings.commit_top_k]
        if not top:
            # Skip the LLM entirely — quota saved, honest "none" (spec §6.3).
            return {
                "commit_analysis": CommitAnalysis(
                    verdicts=[],
                    likely_culprit_sha=None,
                    no_culprit_reason=no_culprit_reason(
                        scores, settings.commit_lookback_hours, settings.commit_score_floor
                    ),
                ).model_dump()
            }
        candidates = [{"score": s["score"], "commit": by_sha[s["sha"]]} for s in top]
        system, user = build_commit_ranking_prompt(state["alert"], state.get("service"), candidates)
        try:
            analysis = await deps.llm.generate_structured(
                system, user, CommitAnalysis, "commit_ranking", fixture_key=_fixture_key(state)
            )
        except LLMUnavailable as exc:
            # The client already ran its model ladder; a node retry would pay for it twice.
            detail = f"{type(exc).__name__}: {exc}"[:300]
            return {"errors": {"rank_commits_llm": detail}, "llm_calls_used": 1}

        result = apply_sha_guards(analysis, top, settings.confidence_floor)
        return {"commit_analysis": result.model_dump(), "llm_calls_used": 1}

    @degrading("retrieve_runbooks", retries=2, backoff=1.0)
    async def retrieve_runbooks(state: TriageState) -> dict[str, Any]:
        chunks = await hybrid_search(deps.pool, deps.embedder, state["alert"])
        return {"runbook_chunks": chunks}

    @degrading("estimate_impact")
    async def estimate_impact(state: TriageState) -> dict[str, Any]:
        labels = state["alert"].get("labels", {})
        impact = classify(
            catalog=deps.catalog,
            service_name=labels.get("service"),
            alert_severity_label=labels.get("severity"),
            starts_at=_parse(state["alert"]["starts_at"]),
        )
        return {"impact": impact}

    @degrading("compose_brief", retries=1, backoff=10.0)
    async def compose_brief(state: TriageState) -> dict[str, Any]:
        system, user = build_brief_prompt(
            state["alert"],
            state.get("impact"),
            state.get("commit_analysis"),
            state.get("errors", {}).get("rank_commits_llm") or state.get("errors", {}).get("fetch_commits"),
            state.get("runbook_chunks") or [],
        )
        try:
            brief = await deps.llm.generate_structured(
                system, user, BriefContent, "brief_composition", fixture_key=_fixture_key(state)
            )
            return {"brief_text": brief.model_dump(), "llm_calls_used": 1}
        except LLMUnavailable as exc:
            # Deterministic fallback brief takes over in post_slack (ADR-007). The call
            # still counts: consume_call spent the quota before the model failed.
            return {
                "brief_text": None,
                "errors": {"compose_brief": str(exc)[:300]},
                "llm_calls_used": 1,
            }

    # raises=True: degrading here would finish the run with no brief, and a finished
    # run is never resumed. Failing instead leaves post_slack pending for the next claim.
    @degrading("post_slack", retries=3, backoff=2.0, raises=True)
    async def post_slack(state: TriageState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        async with deps.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT slack_message_ts FROM incidents WHERE id = %s", (incident_id,)
            )
            row = await cur.fetchone()
        if row and row[0]:
            return {"slack_ts": row[0]}  # a resumed run that already recorded its post
        payload = build_brief(
            incident={"id": incident_id},
            alert=state["alert"],
            impact=state.get("impact"),
            commit_analysis=state.get("commit_analysis"),
            commit_scores=state.get("commit_scores") or [],
            runbook_chunks=state.get("runbook_chunks") or [],
            brief_text=state.get("brief_text"),
            errors=state.get("errors", {}),
            repo=(state.get("service") or {}).get("repo"),
            dashboard_url=settings.dashboard_url,
            confidence_floor=settings.confidence_floor,
        )
        # A kill between Slack's accept and the UPDATE below leaves no ts: adopt that post.
        ts = await deps.slack.prior_brief(incident_id, payload)
        if ts is None:
            ts = await deps.slack.post_brief(incident_id, payload)
        async with deps.pool.connection() as conn:
            await conn.execute(
                "UPDATE incidents SET slack_message_ts = %s, severity = %s WHERE id = %s",
                (ts, (state.get("impact") or {}).get("severity", "SEV4"), incident_id),
            )
        return {"slack_ts": ts}

    @degrading("persist_commit_candidates", retries=2, backoff=1.0)
    async def persist_commit_candidates(state: TriageState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        by_sha = {c["sha"]: c for c in state.get("commits") or []}
        analysis = state.get("commit_analysis") or {}
        verdict_by_sha = {v["sha"]: v for v in analysis.get("verdicts", [])}
        async with deps.pool.connection() as conn:
            for s in state.get("commit_scores") or []:
                commit = by_sha.get(s["sha"], {})
                verdict = verdict_by_sha.get(s["sha"])
                await conn.execute(
                    """
                    INSERT INTO commit_candidates
                        (incident_id, sha, message, author, committed_at, files,
                        heuristic_score, feature_scores, llm_rank, llm_confidence, llm_rationale,
                        llm_suggested_action)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (incident_id, sha) DO UPDATE SET
                        heuristic_score = EXCLUDED.heuristic_score,
                        feature_scores = EXCLUDED.feature_scores,
                        llm_rank = EXCLUDED.llm_rank,
                        llm_confidence = EXCLUDED.llm_confidence,
                        llm_rationale = EXCLUDED.llm_rationale,
                        llm_suggested_action = EXCLUDED.llm_suggested_action
                    """,
                    (
                        incident_id,
                        s["sha"],
                        commit.get("message"),
                        commit.get("author"),
                        commit.get("committed_at"),
                        Json(commit.get("files", [])),
                        s["score"],
                        Json(s["feature_scores"]),
                        verdict["rank"] if verdict else None,
                        verdict["confidence"] if verdict else None,
                        verdict["rationale"] if verdict else None,
                        verdict["suggested_action"] if verdict else None,
                    ),
                )
        return {}


    @degrading("finalize", retries=2, backoff=1.0)
    async def finalize(state: TriageState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        analysis = state.get("commit_analysis") or {}
        await add_event(
            deps.pool,
            incident_id,
            "triage_finalized",
            {
                "scored": len(state.get("commit_scores") or []),
                "culprit": analysis.get("likely_culprit_sha"),
                "chunks": len(state.get("runbook_chunks") or []),
                "severity": (state.get("impact") or {}).get("severity"),
                "llm_calls": state.get("llm_calls_used", 0),
                "errors": state.get("errors", {}),
            },
        )
        return {}

    graph = StateGraph(TriageState)
    graph.add_node("load_context", load_context)
    graph.add_node("fetch_commits", fetch_commits)
    graph.add_node("score_commits", score_commits_node)
    graph.add_node("rank_commits_llm", rank_commits_llm)
    graph.add_node("retrieve_runbooks", retrieve_runbooks)
    graph.add_node("estimate_impact", estimate_impact)
    graph.add_node("persist_commit_candidates", persist_commit_candidates)
    graph.add_node("compose_brief", compose_brief)
    graph.add_node("post_slack", post_slack)
    graph.add_node("finalize", finalize)

    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "fetch_commits")
    graph.add_edge("load_context", "retrieve_runbooks")
    graph.add_edge("load_context", "estimate_impact")
    graph.add_edge("fetch_commits", "score_commits")
    graph.add_edge("score_commits", "rank_commits_llm")
    # list-form edge = barrier join: compose_brief waits for ALL three branches
    # (separate add_edge calls would re-trigger it per branch at different supersteps)
    graph.add_edge(["rank_commits_llm", "retrieve_runbooks", "estimate_impact"], "persist_commit_candidates")
    graph.add_edge("persist_commit_candidates", "compose_brief")
    graph.add_edge("compose_brief", "post_slack")
    graph.add_edge("post_slack", "finalize")
    graph.add_edge("finalize", END)

    return graph.compile(checkpointer=checkpointer)
