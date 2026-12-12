"""An LLM node calls the model once, degrades at once, and counts the call (roadmap R36).

No database: the triage graph runs against a pool that answers every query with no rows,
and the fetch, scoring, retrieval and event writes are stubbed on the triage module.
"""

import contextlib
import pathlib
import types
from datetime import UTC, datetime
from typing import Any

import pytest

from vigil.config import Settings
from vigil.graph import nodes_util
from vigil.graph import triage as triage_mod
from vigil.graph.deps import Deps
from vigil.graph.triage import build_triage_graph
from vigil.llm.budget import BudgetExhausted
from vigil.llm.client import FakeLLMClient, LLMUnavailable

FIXTURES = pathlib.Path(__file__).parent.parent / "fixtures" / "llm"
SHA = "71cd87314d4ab16755b3b8f721372a5b1e1fdab1"
STARTS_AT = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)


class _Cursor:
    async def execute(self, *args: Any, **kwargs: Any) -> "_Cursor":
        return self

    async def executemany(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def fetchone(self) -> None:
        return None

    async def fetchall(self) -> list[Any]:
        return []

    async def __aenter__(self) -> "_Cursor":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _Conn:
    async def execute(self, *args: Any, **kwargs: Any) -> _Cursor:
        return _Cursor()

    def cursor(self, *args: Any, **kwargs: Any) -> _Cursor:
        return _Cursor()


class _EmptyPool:
    @contextlib.asynccontextmanager
    async def connection(self):
        yield _Conn()


class _Slack:
    async def prior_brief(self, incident_id: str, payload: dict[str, Any]) -> None:
        return None

    async def post_brief(self, incident_id: str, payload: dict[str, Any]) -> str:
        return "1700000000.000100"


class _FailingLLM:
    def __init__(self, fail: dict[str, Exception]):
        self._inner = FakeLLMClient(FIXTURES)
        self._fail = fail
        self.calls: list[str] = []

    async def generate_structured(
        self, system: str, user: str, schema: Any, call_type: str, fixture_key: str | None = None
    ) -> Any:
        self.calls.append(call_type)
        if call_type in self._fail:
            raise self._fail[call_type]
        return await self._inner.generate_structured(
            system, user, schema, call_type, fixture_key=fixture_key
        )


@pytest.fixture
def run_triage(monkeypatch, catalog):
    """Run the triage graph for bad_deploy with one scored candidate; return its finalize event."""
    events: dict[str, dict[str, Any]] = {}

    async def add_event(pool, incident_id: str, event_type: str, payload: dict[str, Any]) -> None:
        events[event_type] = payload

    async def fetch_deployments(**kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def fetch_candidates(**kwargs: Any) -> list[dict[str, Any]]:
        return [{"sha": SHA, "message": "pay: drop state check", "author": "dev",
                 "committed_at": STARTS_AT,
                 "files": [{"path": "services/checkout/pay.py", "additions": 3, "deletions": 9}]}]

    def score_commits(commits: list[dict[str, Any]], **kwargs: Any) -> list[dict[str, Any]]:
        return [{"sha": SHA, "score": 0.9, "feature_scores": {}}]

    async def hybrid_search(pool, embedder, alert) -> list[dict[str, Any]]:
        return []

    async def no_retry_sleep(seconds: float) -> None:
        raise AssertionError(f"a node retried after sleeping {seconds}s")

    monkeypatch.setattr(triage_mod, "add_event", add_event)
    monkeypatch.setattr(triage_mod, "fetch_deployments", fetch_deployments)
    monkeypatch.setattr(triage_mod, "fetch_candidates", fetch_candidates)
    monkeypatch.setattr(triage_mod, "score_commits", score_commits)
    monkeypatch.setattr(triage_mod, "hybrid_search", hybrid_search)
    monkeypatch.setattr(nodes_util, "asyncio", types.SimpleNamespace(sleep=no_retry_sleep))

    async def run(llm: _FailingLLM) -> dict[str, Any]:
        deps = Deps(
            settings=Settings(_env_file=None),
            pool=_EmptyPool(),  # type: ignore[arg-type]
            catalog=catalog,
            llm=llm,
            embedder=None,  # type: ignore[arg-type]
            slack=_Slack(),  # type: ignore[arg-type]
        )
        state = await build_triage_graph(deps).ainvoke({
            "incident_id": "inc-1",
            "alert_id": "alert-1",
            "alert": {
                "labels": {"alertname": "HighErrorRate", "service": "checkout",
                           "severity": "critical", "scenario": "bad_deploy"},
                "annotations": {"summary": "checkout 5xx ratio above 5%"},
                "starts_at": STARTS_AT.isoformat(),
            },
            "errors": {},
            "llm_calls_used": 0,
        })
        return {"state": state, "finalized": events["triage_finalized"]}

    return run


async def test_a_failed_ranking_is_called_once_and_still_counted(run_triage):
    llm = _FailingLLM({"commit_ranking": LLMUnavailable("primary and fallback down")})

    out = await run_triage(llm)

    assert llm.calls.count("commit_ranking") == 1
    assert "rank_commits_llm" in out["finalized"]["errors"]
    assert out["finalized"]["llm_calls"] == 2


def test_an_exhausted_budget_is_an_outage():
    assert issubclass(BudgetExhausted, LLMUnavailable)


async def test_an_exhausted_budget_degrades_the_brief_without_a_retry(run_triage):
    llm = _FailingLLM({"brief_composition": BudgetExhausted("LLM daily budget exhausted: 41/40")})

    out = await run_triage(llm)

    assert llm.calls.count("brief_composition") == 1
    assert out["state"]["brief_text"] is None
    assert "budget exhausted" in out["finalized"]["errors"]["compose_brief"]
    assert out["finalized"]["llm_calls"] == 2
