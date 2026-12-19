"""The brief must render under every degradation combination (spec §13.2)."""

import json
import pathlib

import pytest

from vigil.graph.postmortem import render_markdown
from vigil.llm.schemas import Postmortem
from vigil.slack.blocks import build_brief, build_postmortem_message, confidence_bar

LLM_FIXTURES = pathlib.Path(__file__).parent.parent / "fixtures" / "llm"
INCIDENT = {
    "title": "HighErrorRate on checkout", "severity": "SEV1", "service": "checkout",
    "resolution_source": "api",
}

ALERT = {
    "labels": {"alertname": "HighErrorRate", "service": "checkout", "severity": "critical"},
    "annotations": {"summary": "errors up"},
    "starts_at": "2026-07-01T12:00:00+00:00",
}
IMPACT = {
    "severity": "SEV1", "est_requests_affected": 12000, "baseline_rpm": 1200,
    "minutes_open": 10, "blast_radius": ["orders"], "unknown_service": False,
}


def _texts(payload):
    return json.dumps(payload)


def test_full_brief_renders():
    payload = build_brief(
        incident={"id": "i-1"}, alert=ALERT, impact=IMPACT,
        commit_analysis={
            "verdicts": [{"sha": "a1b2c3d4e5", "rank": 1, "confidence": 0.86,
                          "rationale": "removed validation", "suggested_action": "rollback_deploy"}],
            "likely_culprit_sha": "a1b2c3d4e5", "no_culprit_reason": None,
        },
        commit_scores=[], runbook_chunks=[],
        brief_text={"impact_narrative": "n", "cause_summary": "c",
                    "runbook_citation": {"slug": "checkout-service", "heading_path": "A > B", "why": "w"},
                    "next_steps": ["s1"]},
        errors={}, repo="github.com/o/r", dashboard_url="http://d",
    )
    text = _texts(payload)
    assert "Likely culprit" in text
    assert "a1b2c3d4e5"[:10] in text
    assert "Mark resolved" in text
    assert payload["attachments"][0]["color"] == "#E01E5A"


def test_deterministic_fallback_when_llm_failed():
    payload = build_brief(
        incident={"id": "i-2"}, alert=ALERT, impact=IMPACT,
        commit_analysis=None, commit_scores=[], runbook_chunks=[],
        brief_text=None, errors={"compose_brief": "LLM down", "rank_commits_llm": "quota"},
        repo=None, dashboard_url="http://d",
    )
    text = _texts(payload)
    assert "commit analysis unavailable" in text
    assert "no matching runbook found" in text
    assert "12,000" in text  # deterministic impact numbers still render
    assert "degraded" in text


def test_no_culprit_wording():
    payload = build_brief(
        incident={"id": "i-3"}, alert=ALERT, impact=IMPACT,
        commit_analysis={"verdicts": [], "likely_culprit_sha": None,
                         "no_culprit_reason": "nothing scored above threshold"},
        commit_scores=[], runbook_chunks=[], brief_text=None, errors={},
        repo=None, dashboard_url="http://d",
    )
    assert "no likely commit identified" in _texts(payload)


def test_possible_culprit_hedged_wording():
    payload = build_brief(
        incident={"id": "i-4"}, alert=ALERT, impact=IMPACT,
        commit_analysis={
            "verdicts": [{"sha": "abc", "rank": 1, "confidence": 0.5,
                          "rationale": "maybe", "suggested_action": "investigate"}],
            "likely_culprit_sha": "abc", "no_culprit_reason": None,
        },
        commit_scores=[], runbook_chunks=[], brief_text=None, errors={},
        repo=None, dashboard_url="http://d",
    )
    text = _texts(payload)
    assert "Possible culprit" in text
    assert "Likely culprit" not in text


def test_confidence_bar():
    assert confidence_bar(0.78) == "▓▓▓▓░ 78%"
    assert confidence_bar(0.0) == "░░░░░ 0%"
    assert confidence_bar(1.0) == "▓▓▓▓▓ 100%"


def test_fallback_says_when_the_alert_linked_the_runbook():
    def runbook_line(source):
        chunk = {"runbook_slug": "tls-certificates", "heading_path": "Renew", "source": source}
        payload = build_brief(
            incident={"id": "i-9"}, alert=ALERT, impact=IMPACT, commit_analysis=None,
            commit_scores=[], runbook_chunks=[chunk], brief_text=None, errors={},
            repo=None, dashboard_url="http://d",
        )
        return _texts(payload)

    assert "Runbook (linked by alert)" in runbook_line("annotation")
    assert "Runbook (top match)" in runbook_line("retrieval")


def _blocks_within_slack_limits(payload) -> None:
    blocks = payload.get("blocks") or payload["attachments"][0]["blocks"]
    assert len(blocks) <= 50
    for block in blocks:
        if block["type"] == "section":
            assert 0 < len(block["text"]["text"]) <= 3000
        if block["type"] == "header":
            assert len(block["text"]["text"]) <= 150


@pytest.mark.parametrize(
    "fixture", sorted(p.name for p in LLM_FIXTURES.glob("postmortem.*.json"))
)
def test_postmortem_fixtures_fit_slack_limits(fixture):
    pm = Postmortem.model_validate_json((LLM_FIXTURES / fixture).read_text(encoding="utf-8"))
    markdown = render_markdown(pm, INCIDENT)
    payload = build_postmortem_message(markdown, "i-pm")
    _blocks_within_slack_limits(payload)
    sections = [b["text"]["text"] for b in payload["blocks"] if b["type"] == "section"]
    assert "\n".join(sections).replace("\n", "") == markdown.replace("\n", "")


def test_a_long_postmortem_is_split_not_dropped():
    pm = Postmortem.model_validate_json(
        (LLM_FIXTURES / "postmortem.bad_deploy.json").read_text(encoding="utf-8")
    ).model_copy(update={"root_cause": "x" * 12000})
    payload = build_postmortem_message(render_markdown(pm, INCIDENT), "i-long")
    _blocks_within_slack_limits(payload)
    assert sum(b["text"]["text"].count("x") for b in payload["blocks"] if b["type"] == "section") >= 12000


def test_an_endless_postmortem_is_capped_with_a_marker():
    payload = build_postmortem_message("\n".join(["y" * 2999] * 60), "i-huge")
    _blocks_within_slack_limits(payload)
    assert payload["blocks"][-1]["text"]["text"] == "_[truncated]_"


def test_a_long_alertname_cannot_break_the_brief_header():
    alert = {**ALERT, "labels": {**ALERT["labels"], "alertname": "A" * 400}}
    payload = build_brief(
        incident={"id": "i-hdr"}, alert=alert, impact=IMPACT, commit_analysis=None,
        commit_scores=[], runbook_chunks=[], brief_text=None, errors={},
        repo=None, dashboard_url="http://d",
    )
    _blocks_within_slack_limits(payload)


@pytest.mark.parametrize("repo", ["github.com/o/r", "https://GitHub.com/O/R.git"])
def test_commit_link_is_built_from_the_normalised_repo(repo):
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    payload = build_brief(
        incident={"id": "i-1"}, alert=ALERT, impact=IMPACT,
        commit_analysis={
            "verdicts": [{"sha": sha, "rank": 1, "confidence": 0.86,
                          "rationale": "r", "suggested_action": "revert"}],
            "likely_culprit_sha": sha, "no_culprit_reason": None,
        },
        commit_scores=[], runbook_chunks=[], brief_text=None, errors={},
        repo=repo, dashboard_url="http://d",
    )
    assert f"<https://github.com/o/r/commit/{sha}|" in _texts(payload)
