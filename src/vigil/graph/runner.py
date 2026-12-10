"""Execution under scale-to-zero (spec §13.4, ADR-006).

- Inline-after-ACK: the webhook handler kicks a drain task in-process. A kick that
  lands while the drain is finishing sets a flag the drain checks before it exits,
  so no queued alert waits for the next webhook (roadmap R33).
- One triage run is capped at TRIAGE_TIMEOUT_SECONDS. A timed-out run keeps its
  claim and resumes from its checkpoint on reclaim (roadmap R34).
- Claiming: SKIP LOCKED with stale-claim reclaim (ingest/queue.py).
- Resume: /internal/resume reclaims stranded work; a graph thread with an
  existing checkpoint is RESUMED (ainvoke(None, config)) — no duplicate LLM
  spend — then pending postmortems run, then prune() trims the database.
- A brief that could not be posted (NodeFailed) keeps its alert claimed, so the
  same reclaim retries the post once the claim goes stale.
- The postmortem waits for triage: it runs only once no alert of the incident is
  queued or claimed, under the same per-incident lock as triage, at most
  MAX_ATTEMPTS fresh runs per incident (roadmap R32).
- The brief is delivered at-least-once, deduplicated on the recorded `ts`: a resumed
  post_slack adopts a brief Slack already holds (SlackSender.prior_brief) before
  posting again. Webhook-only mode has no lookup and can post twice.
"""

import asyncio
import weakref
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from vigil.commits.rollback import propose_revert
from vigil.graph.action_items import MAX_ATTEMPTS, PENDING_SQL, file_action_items
from vigil.graph.deps import Deps
from vigil.graph.nodes_util import NodeFailed
from vigil.graph.postmortem import MAX_ATTEMPTS as PM_MAX_ATTEMPTS
from vigil.graph.postmortem import MAX_REPOSTS, build_postmortem_graph, post_postmortem_message
from vigil.graph.triage import build_triage_graph
from vigil.impact.anomaly import BASELINE_WINDOW, EXCLUDE_RECENT, METRICS, detect, synthesize_alert
from vigil.ingest.queue import claim_next, mark_alert
from vigil.ingest.webhook import ingest_alert

log = structlog.get_logger()

# Scheduled retention. On-demand deletion of a single incident lives in
# db/purge.py; the two must change together, because the checkpoint clauses below
# can only name a thread id by joining back to `incidents`.
PRUNE_SQL = [
    # 1. Checkpoints are the #1 growth vector: drop them 7 days post-resolution.
    """
    DELETE FROM checkpoints WHERE thread_id IN (
      SELECT 'triage:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days'
      UNION
      SELECT 'pm:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days')
    """,
    """
    DELETE FROM checkpoint_writes WHERE thread_id IN (
      SELECT 'triage:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days'
      UNION
      SELECT 'pm:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days')
    """,
    """
    DELETE FROM checkpoint_blobs WHERE thread_id IN (
      SELECT 'triage:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days'
      UNION
      SELECT 'pm:' || id::text FROM incidents
      WHERE status <> 'open' AND resolved_at < now() - interval '7 days')
    """,
    # 2. Raw webhook payloads: null after 30 days.
    "UPDATE alerts SET raw_payload = NULL WHERE received_at < now() - interval '30 days'"
    " AND raw_payload IS NOT NULL",
    # 3. Unranked candidates for old incidents.
    """
    DELETE FROM commit_candidates WHERE llm_rank IS NULL AND incident_id IN (
      SELECT id FROM incidents WHERE created_at < now() - interval '90 days')
    """,
    # 4. Deploy events: R6 writes these once per incident per service in the repo.
    "DELETE FROM deploy_events WHERE finished_at < now() - interval '90 days'",
    # 5. Metric points (R7): the detector reads at most the trailing ~3h.
    "DELETE FROM metric_points WHERE ts < now() - interval '24 hours'",
]

# Old enough that no kicked run still owns it, and triage has settled. Past the cap, an
# incident still qualifies while some attempt ended without a recorded failure: that run
# stalled at post_postmortem, and resuming it spends no model call.
PENDING_POSTMORTEM_SQL = """
SELECT i.id FROM incidents i
WHERE i.status = 'resolved'
  AND i.resolved_at < now() - make_interval(mins => %(stale_minutes)s)
  AND (i.postmortem_attempts < %(max_attempts)s
       OR i.postmortem_attempts > (SELECT count(*) FROM incident_events e
                                   WHERE e.incident_id = i.id AND e.event_type = 'postmortem_failed'))
  AND NOT EXISTS (SELECT 1 FROM alerts a WHERE a.incident_id = i.id
                  AND a.processing_status IN ('queued', 'claimed'))
"""

# Written postmortems whose Slack post failed and has not succeeded since.
UNPOSTED_POSTMORTEM_SQL = """
SELECT p.incident_id, p.markdown FROM postmortems p JOIN incidents i ON i.id = p.incident_id
WHERE i.status = 'postmortem_done'
  AND NOT EXISTS (SELECT 1 FROM incident_events e
                  WHERE e.incident_id = p.incident_id AND e.event_type = 'postmortem_posted')
  AND (SELECT count(*) FROM incident_events e
       WHERE e.incident_id = p.incident_id AND e.event_type = 'postmortem_post_failed')
      BETWEEN 1 AND %(max_reposts)s
"""


class Runner:
    def __init__(self, deps: Deps):
        self._deps = deps
        self._triage = None
        self._postmortem = None
        self._checkpointer = None
        self._cp_pool: AsyncConnectionPool | None = None
        self._drain_task: asyncio.Task | None = None
        self._rekick = False
        self._bg: set[asyncio.Task] = set()
        # The drain and the resume tick claim *different* alerts, so SKIP LOCKED cannot stop
        # both running one incident's triage thread at once in a storm. The postmortem takes
        # the same lock against a kicked run and a tick. In-process is enough at max-replicas 1
        # (ADR-014). A lock leaves the dict once nobody holds it.
        self._incident_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def setup(self) -> None:
        """Build the checkpointer (needs its own autocommit/dict_row pool) and graphs."""
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        self._cp_pool = AsyncConnectionPool(
            self._deps.settings.database_url,
            min_size=1,
            max_size=3,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        )
        await self._cp_pool.open(wait=True, timeout=15)
        self._checkpointer = AsyncPostgresSaver(self._cp_pool)
        await self._checkpointer.setup()
        self._triage = build_triage_graph(self._deps, self._checkpointer)
        self._postmortem = build_postmortem_graph(self._deps, self._checkpointer)

    async def shutdown(self) -> None:
        for task in (self._drain_task, *self._bg):
            if task and not task.done():
                task.cancel()
        if self._cp_pool:
            await self._cp_pool.close()

    # -- kicks (inline-after-ACK) --------------------------------------------

    def kick(self) -> None:
        self._rekick = True
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = self._spawn(self._drain(), "drain")

    def kick_postmortem(self, incident_id: str) -> None:
        self._spawn(self.run_postmortem(incident_id), f"postmortem:{incident_id}")

    def kick_revert(self, incident_id: str, response_url: str | None) -> None:
        # Slack wants its ack within 3 s; live mode's GitHub calls can outlast that.
        self._spawn(propose_revert(self._deps, incident_id, response_url), f"revert:{incident_id}")

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._bg.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("background_task_failed", task=task.get_name(), error=f"{type(exc).__name__}: {exc}")

    # -- work ------------------------------------------------------------------

    async def _drain(self) -> None:
        while True:
            self._rekick = False
            try:
                row = await claim_next(self._deps.pool, self._deps.settings.stale_claim_minutes)
                if row is None:
                    # No await between this check and the return: a kick in between would be lost.
                    if self._rekick:
                        continue
                    return
                await self._claim_and_triage(row)
            except Exception as exc:  # noqa: BLE001 - the next kick starts a fresh drain
                log.error("drain_failed", error=f"{type(exc).__name__}: {exc}")
                return

    async def _claim_and_triage(self, row: dict[str, Any]) -> None:
        """Triage one claimed alert and settle its claim. Shared by the drain and the tick."""
        timeout = self._deps.settings.triage_timeout_seconds
        try:
            await asyncio.wait_for(self.run_triage(row), timeout)
            await mark_alert(self._deps.pool, row["id"], "processed")
            await self._kick_deferred_postmortem(row)
        except NodeFailed as exc:
            # The claim stays, so the stale-claim reclaim resumes the run at that node.
            log.error("triage_stalled", alert_id=row["id"], error=str(exc))
        except TimeoutError:
            # Same as a stall: the claim stays and the checkpoint resumes the run on reclaim.
            log.error(
                "triage_timed_out", alert_id=row["id"], incident_id=row["incident_id"], timeout_s=timeout
            )
        except Exception as exc:  # noqa: BLE001
            log.error("triage_run_failed", alert_id=row["id"], error=str(exc))
            await mark_alert(self._deps.pool, row["id"], "failed")

    def _lock(self, incident_id: str) -> asyncio.Lock:
        lock = self._incident_locks.get(incident_id)
        if lock is None:
            lock = self._incident_locks[incident_id] = asyncio.Lock()
        return lock

    async def _kick_deferred_postmortem(self, alert_row: dict[str, Any]) -> None:
        """A resolve that landed mid-triage deferred its postmortem; start it now."""
        incident_id = alert_row["incident_id"]
        if not incident_id:
            return
        async with self._deps.pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM incidents WHERE id = %s", (incident_id,))
            row = await cur.fetchone()
        if row and row[0] == "resolved":
            self.kick_postmortem(incident_id)

    async def run_triage(self, alert_row: dict[str, Any]) -> dict[str, Any]:
        incident_id = alert_row["incident_id"]
        async with self._lock(incident_id):
            return await self._run_triage_locked(alert_row, incident_id)

    async def _run_triage_locked(self, alert_row: dict[str, Any], incident_id: str) -> dict[str, Any]:
        config = {"configurable": {"thread_id": f"triage:{incident_id}"}}
        snapshot = await self._triage.aget_state(config)
        if snapshot and snapshot.next:
            log.info("triage_resume", incident_id=incident_id, next=snapshot.next)
            return await self._triage.ainvoke(None, config)  # resume — no duplicate LLM spend
        if snapshot and snapshot.values and not snapshot.next:
            log.info("triage_already_complete", incident_id=incident_id)
            return snapshot.values
        initial = {
            "incident_id": incident_id,
            "alert_id": alert_row["id"],
            "alert": {
                "labels": alert_row["labels"],
                "annotations": alert_row["annotations"],
                "starts_at": alert_row["starts_at"].isoformat(),
            },
            "errors": {},
            "llm_calls_used": 0,
        }
        return await self._triage.ainvoke(initial, config)

    async def run_postmortem(self, incident_id: str) -> None:
        async with self._lock(incident_id):
            if not await self._run_postmortem_locked(incident_id):
                return
        await self._file_issues(incident_id)

    async def _run_postmortem_locked(self, incident_id: str) -> bool:
        """Run or resume the postmortem graph. False when there is nothing to file issues for."""
        async with self._deps.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT i.status, i.postmortem_attempts,
                       EXISTS (SELECT 1 FROM alerts a WHERE a.incident_id = i.id
                               AND a.processing_status IN ('queued', 'claimed'))
                FROM incidents i WHERE i.id = %s
                """,
                (incident_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return False
        status, attempts, unsettled = row
        if status == "postmortem_done":
            return True
        if status != "resolved":
            return False
        if unsettled:
            # Triage would post its brief after a postmortem written from an empty record.
            # The claim step kicks this again once the alert is processed.
            log.info("postmortem_deferred", incident_id=incident_id)
            return False
        config = {"configurable": {"thread_id": f"pm:{incident_id}"}}
        try:
            snapshot = await self._postmortem.aget_state(config)
            if snapshot and snapshot.next:
                await self._postmortem.ainvoke(None, config)  # resume — no duplicate LLM spend
                return True
            if attempts >= PM_MAX_ATTEMPTS:
                log.warning("postmortem_attempts_exhausted", incident_id=incident_id, attempts=attempts)
                return False
            async with self._deps.pool.connection() as conn:
                await conn.execute(
                    "UPDATE incidents SET postmortem_attempts = postmortem_attempts + 1 WHERE id = %s",
                    (incident_id,),
                )
            await self._postmortem.ainvoke({"incident_id": incident_id, "errors": {}}, config)
        except NodeFailed as exc:
            # post_postmortem stays pending; the tick resumes it with the checkpointed markdown.
            log.error("postmortem_stalled", incident_id=incident_id, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            log.error("postmortem_run_failed", incident_id=incident_id, error=str(exc))
        return True

    async def _file_issues(self, incident_id: str) -> None:
        try:
            await file_action_items(self._deps, incident_id)
        except Exception as exc:  # noqa: BLE001 — a database error here must not fail the tick
            log.error("action_items_failed", incident_id=incident_id, error=str(exc))

    # -- resume tick (spec §13.4) ----------------------------------------------

    async def resume_tick(self) -> dict[str, int]:
        """Detect anomalies, reclaim stranded work, run missing postmortems, prune. Idempotent."""
        # Before the drain, so this same tick triages what the detector queues.
        anomalies = await self._detect_anomalies()
        drained = 0
        while True:
            row = await claim_next(self._deps.pool, self._deps.settings.stale_claim_minutes)
            if row is None:
                break
            drained += 1
            await self._claim_and_triage(row)

        async with self._deps.pool.connection() as conn:
            cur = await conn.execute(
                PENDING_POSTMORTEM_SQL,
                {"stale_minutes": self._deps.settings.stale_claim_minutes, "max_attempts": PM_MAX_ATTEMPTS},
            )
            pending_pm = [str(r[0]) for r in await cur.fetchall()]
        for incident_id in pending_pm:
            await self.run_postmortem(incident_id)
        reposted = await self._resume_postmortem_posts()

        reverts = await self._resume_reverts()
        issues = await self._resume_issues()
        pruned = await self.prune()
        return {
            "anomalies_detected": anomalies,
            "alerts_drained": drained,
            "postmortems_run": len(pending_pm),
            "postmortems_reposted": reposted,
            "reverts_resumed": reverts,
            "issues_resumed": issues,
            "rows_pruned": pruned,
        }

    async def _resume_postmortem_posts(self) -> int:
        """Re-post written postmortems whose Slack post failed (roadmap R35)."""
        async with self._deps.pool.connection() as conn:
            cur = await conn.execute(UNPOSTED_POSTMORTEM_SQL, {"max_reposts": MAX_REPOSTS})
            pending = [str(r[0]) for r in await cur.fetchall()]
        reposted = 0
        for incident_id in pending:
            async with self._lock(incident_id):
                # Re-read under the lock: a concurrent tick may have posted it already.
                async with self._deps.pool.connection() as conn:
                    cur = await conn.execute(
                        UNPOSTED_POSTMORTEM_SQL + " AND p.incident_id = %(id)s",
                        {"max_reposts": MAX_REPOSTS, "id": incident_id},
                    )
                    row = await cur.fetchone()
                if row is None:
                    continue
                if await post_postmortem_message(self._deps, incident_id, row[1]):
                    reposted += 1
        return reposted

    async def _detect_anomalies(self) -> int:
        """Queue one AnomalyDetected alert per anomalous service (R7).

        At most one per service per tick (storm guard). The alert's startsAt is the run's first
        point, so a later tick over the same spike hits the (fingerprint, starts_at) dedup.
        """
        settings = self._deps.settings
        if settings.anomaly_detection != "on":
            return 0
        queued = 0
        lookback = BASELINE_WINDOW + EXCLUDE_RECENT
        try:
            for service in sorted(self._deps.catalog.services):
                for metric in METRICS:
                    async with self._deps.pool.connection() as conn:
                        cur = await conn.execute(
                            """
                            SELECT ts, value FROM metric_points
                            WHERE service = %s AND metric = %s
                              AND ts >= (SELECT max(ts) FROM metric_points
                                         WHERE service = %s AND metric = %s) - %s
                              AND ts > now() - %s
                            ORDER BY ts
                            """,
                            (service, metric, service, metric, lookback, lookback),
                        )
                        points = [(r[0], r[1]) for r in await cur.fetchall()]
                    if not points or points[-1][0] < datetime.now(UTC) - timedelta(
                        minutes=settings.stale_claim_minutes
                    ):
                        continue  # stale series: a demo spike from hours ago must not page
                    detection = detect(points)
                    if detection is None:
                        continue
                    alert = synthesize_alert(service, metric, detection)
                    if await ingest_alert(self._deps.pool, alert, settings.incident_grouping_minutes):
                        queued += 1
                        log.info("anomaly_detected", service=service, metric=metric, z=round(detection.z, 2))
                    break
        except Exception as exc:  # noqa: BLE001 - detection must never fail the tick
            log.error("anomaly_detection_failed", error=str(exc))
        return queued

    async def _resume_reverts(self) -> int:
        """Finish revert PRs stranded in `requested` by a killed container.

        The stale window keeps this from racing a click still running in-process. Slack's
        response_url is long expired by now, so the outcome lands as events only.
        """
        async with self._deps.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT i.id FROM incidents i
                WHERE i.revert_pr_state = 'requested'
                  AND (SELECT max(e.created_at) FROM incident_events e
                       WHERE e.incident_id = i.id AND e.event_type = 'revert_pr_requested')
                      < now() - make_interval(mins => %s)
                """,
                (self._deps.settings.stale_claim_minutes,),
            )
            stranded = [str(r[0]) for r in await cur.fetchall()]
        for incident_id in stranded:
            await propose_revert(self._deps, incident_id, None)
        return len(stranded)

    async def _resume_issues(self) -> int:
        """File action items a killed container or a failed run left unfiled."""
        async with self._deps.pool.connection() as conn:
            cur = await conn.execute(
                PENDING_SQL,
                {"max_attempts": MAX_ATTEMPTS, "stale_minutes": self._deps.settings.stale_claim_minutes},
            )
            pending = [str(r[0]) for r in await cur.fetchall()]
        for incident_id in pending:
            await self._file_issues(incident_id)
        return len(pending)

    async def prune(self) -> int:
        total = 0
        for sql in PRUNE_SQL:
            try:
                async with self._deps.pool.connection() as conn:
                    cur = await conn.execute(sql)
                    total += cur.rowcount or 0
            except Exception as exc:  # noqa: BLE001 - e.g. checkpoint tables not yet created
                log.warning("prune_step_skipped", error=str(exc))
        return total
