"""Block Kit builders (spec §9), including the deterministic fallback brief.

THE BRIEF ALWAYS POSTS: build_brief handles every degraded combination —
missing commit analysis, empty retrieval, absent impact, and a failed
brief-composition LLM call (brief_text=None -> deterministic wording).
"""

from datetime import datetime
from typing import Any

from vigil.impact.catalog import ServiceCatalog

SEV_STYLE = {
    "SEV1": ("\U0001f534", "#E01E5A"),  # red circle
    "SEV2": ("\U0001f7e0", "#F2A33C"),  # orange circle
    "SEV3": ("\U0001f7e1", "#ECB22E"),  # yellow circle
    "SEV4": ("⚪", "#CCCCCC"),      # white circle
}


# Slack rejects the whole message when one block is over its limit (roadmap R35).
SECTION_TEXT_MAX = 3000
HEADER_TEXT_MAX = 150
POSTMORTEM_SECTIONS_MAX = 45
TRUNCATED = "_[truncated]_"

REVERT_CONFIDENCE_GATE = 0.65
# ADR-012: rollback_deploy counts too. Both actions mean "undo this commit", and
# the flagship bad_deploy verdict is rollback_deploy.
REVERT_ACTIONS = frozenset({"revert", "rollback_deploy"})


def revert_gate(confidence: float | None, suggested_action: str | None) -> bool:
    """Whether a culprit verdict earns the "Propose revert PR" button (roadmap R5)."""
    return (
        confidence is not None
        and float(confidence) >= REVERT_CONFIDENCE_GATE
        and suggested_action in REVERT_ACTIONS
    )


def _culprit_verdict(commit_analysis: dict[str, Any] | None) -> dict[str, Any] | None:
    sha = (commit_analysis or {}).get("likely_culprit_sha")
    if not sha:
        return None
    return next((v for v in commit_analysis["verdicts"] if v["sha"] == sha), None)


def confidence_bar(confidence: float) -> str:
    filled = round(confidence * 5)
    return "▓" * filled + "░" * (5 - filled) + f" {round(confidence * 100)}%"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": _clip(text, SECTION_TEXT_MAX)}}


def _header(text: str) -> dict[str, Any]:
    return {"type": "header", "text": {"type": "plain_text", "text": _clip(text, HEADER_TEXT_MAX)}}


def _cause_text(
    commit_analysis: dict[str, Any] | None,
    commit_scores: list[dict[str, Any]],
    errors: dict[str, str],
    repo: str | None,
    confidence_floor: float,
) -> str:
    for node in ("fetch_commits", "rank_commits_llm", "load_context"):
        if commit_analysis is None and node in errors:
            return f"*Likely cause:* commit analysis unavailable ({errors[node]})"
    if commit_analysis is None:
        return "*Likely cause:* commit analysis unavailable"
    sha = commit_analysis.get("likely_culprit_sha")
    if not sha:
        reason = commit_analysis.get("no_culprit_reason") or "no candidate commit matches"
        return f"*Likely cause:* no likely commit identified — {reason}"
    verdict = next((v for v in commit_analysis["verdicts"] if v["sha"] == sha), None)
    conf = verdict["confidence"] if verdict else 0.0
    qualifier = "Likely culprit" if conf >= 0.65 else "Possible culprit"
    owner_repo = ServiceCatalog.normalize_repo(repo or "")
    link = f"<https://github.com/{owner_repo}/commit/{sha}|`{sha[:10]}`>" if owner_repo else f"`{sha[:10]}`"
    lines = [f"*{qualifier}:* {link}  {confidence_bar(conf)}"]
    if verdict:
        lines.append(f"_{verdict['rationale']}_")
        lines.append(f"*Suggested action:* {verdict['suggested_action'].replace('_', ' ')}")
    return "\n".join(lines)


def build_brief(
    *,
    incident: dict[str, Any],
    alert: dict[str, Any],
    impact: dict[str, Any] | None,
    commit_analysis: dict[str, Any] | None,
    commit_scores: list[dict[str, Any]],
    runbook_chunks: list[dict[str, Any]],
    brief_text: dict[str, Any] | None,
    errors: dict[str, str],
    repo: str | None,
    dashboard_url: str,
    confidence_floor: float = 0.4,
) -> dict[str, Any]:
    labels = alert.get("labels", {})
    severity = (impact or {}).get("severity", "SEV4")
    emoji, color = SEV_STYLE.get(severity, SEV_STYLE["SEV4"])
    service = labels.get("service", "unknown")
    alertname = labels.get("alertname", "alert")

    blocks: list[dict[str, Any]] = [_header(f"{emoji} {severity} · {service} · {alertname}")]

    # Impact
    if brief_text and brief_text.get("impact_narrative"):
        impact_line = brief_text["impact_narrative"]
    elif impact and impact.get("est_requests_affected"):
        impact_line = (
            f"~{impact['est_requests_affected']:,} requests affected "
            f"({impact['baseline_rpm']}/min × {impact['minutes_open']} min open)."
        )
    else:
        impact_line = "Impact figures unavailable."
    blast = (impact or {}).get("blast_radius") or []
    if blast:
        impact_line += f"\n*Downstream user-facing:* {', '.join(blast)}"
    if (impact or {}).get("unknown_service"):
        impact_line += "\n:warning: unknown service — add it to services.yaml"
    blocks.append(_section(f"*Impact*\n{impact_line}"))

    # Cause
    cause = _cause_text(commit_analysis, commit_scores, errors, repo, confidence_floor)
    if brief_text and brief_text.get("cause_summary"):
        cause += f"\n{brief_text['cause_summary']}"
    blocks.append(_section(cause))

    # Runbook
    citation = (brief_text or {}).get("runbook_citation")
    if citation:
        blocks.append(
            _section(
                f"*Runbook:* `{citation['slug']}` → {citation['heading_path']}\n_{citation['why']}_"
            )
        )
    elif runbook_chunks:
        top = runbook_chunks[0]
        label = "linked by alert" if top.get("source") == "annotation" else "top match"
        blocks.append(
            _section(f"*Runbook ({label}):* `{top['runbook_slug']}` → {top['heading_path']}")
        )
    else:
        blocks.append(_section("*Runbook:* no matching runbook found"))

    # Next steps (LLM only — the deterministic fallback omits them)
    if brief_text and brief_text.get("next_steps"):
        steps = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(brief_text["next_steps"]))
        blocks.append(_section(f"*Next steps*\n{steps}"))

    if errors:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": "degraded: " + ", ".join(sorted(errors))}
                ],
            }
        )

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"incident `{incident['id']}` · started {alert.get('starts_at')}",
                }
            ],
        }
    )
    actions: list[dict[str, Any]] = [
        {
            "type": "button",
            "style": "primary",
            "text": {"type": "plain_text", "text": "Mark resolved"},
            "action_id": "resolve_incident",
            "value": str(incident["id"]),
        }
    ]
    culprit = _culprit_verdict(commit_analysis)
    if culprit and revert_gate(culprit["confidence"], culprit["suggested_action"]):
        actions.append(
            {
                "type": "button",
                "style": "danger",
                "text": {"type": "plain_text", "text": "Propose revert PR"},
                "action_id": "propose_revert",
                "value": str(incident["id"]),
                "confirm": {
                    "title": {"type": "plain_text", "text": "Propose a revert PR?"},
                    "text": {
                        "type": "mrkdwn",
                        "text": f"Vigil opens a PR reverting `{culprit['sha'][:10]}`. It never merges.",
                    },
                    "confirm": {"type": "plain_text", "text": "Propose"},
                    "deny": {"type": "plain_text", "text": "Cancel"},
                },
            }
        )
    actions.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Dashboard"},
            "url": f"{dashboard_url}/incidents/{incident['id']}",
        }
    )
    blocks.append({"type": "actions", "elements": actions})

    return {
        "text": f"{emoji} {severity} · {service} · {alertname}",
        "attachments": [{"color": color, "blocks": blocks}],
    }


def build_revert_result_message(sha: str, pr_url: str | None, error: str | None) -> dict[str, Any]:
    """Follow-up to the button click, posted to the interaction's response_url."""
    if pr_url:
        text = f":leftwards_arrow_with_hook: Revert PR for `{sha[:10]}` proposed: {pr_url}"
    else:
        text = f":warning: Could not propose a revert PR for `{sha[:10]}`: {error}"
    return {"response_type": "in_channel", "replace_original": False, "text": text}


def split_sections(text: str, limit: int = SECTION_TEXT_MAX) -> list[str]:
    """Pack lines into chunks of at most `limit` characters; a longer line is cut."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def build_postmortem_message(markdown: str, incident_id: str) -> dict[str, Any]:
    # Slack mrkdwn is not full markdown; keep the structure simple.
    chunks = split_sections(markdown)
    blocks = [_header("\U0001f4dd Postmortem"), *(_section(c) for c in chunks[:POSTMORTEM_SECTIONS_MAX])]
    if len(chunks) > POSTMORTEM_SECTIONS_MAX:
        blocks.append(_section(TRUNCATED))
    return {"text": f"Postmortem for incident {incident_id}", "blocks": blocks}


STATUS_LIMIT = 10
SLASH_HELP = (
    "*Usage*\n"
    "`/vigil status` lists open incidents (the default).\n"
    "`/vigil resolve <incident-id>` resolves one and starts its postmortem."
)


def _escape(text: str) -> str:
    # Slack mrkdwn reserves these three; a raw `>` or `|` in a title breaks the link.
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def age_label(created_at: datetime, now: datetime) -> str:
    seconds = max(0, int((now - created_at).total_seconds()))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def build_status_message(rows: list[dict[str, Any]], dashboard_url: str, now: datetime) -> dict[str, Any]:
    """`/vigil status` reply. `rows` may hold one past STATUS_LIMIT to signal the cap."""
    if not rows:
        return {"response_type": "ephemeral", "text": "No open incidents."}
    capped = len(rows) > STATUS_LIMIT
    rows = rows[:STATUS_LIMIT]
    header = f"*{len(rows)} newest open incidents*" if capped else (
        f"*{len(rows)} open incident{'s' if len(rows) != 1 else ''}*"
    )
    lines = []
    for r in rows:
        emoji, _ = SEV_STYLE.get(r["severity"], SEV_STYLE["SEV4"])
        link = f"<{dashboard_url}/incidents/{r['id']}|{_escape(r['title'])}>"
        lines.append(f"{emoji} *{r['severity'] or 'SEV?'}* {link} · {age_label(r['created_at'], now)}")
    text = header + "\n" + "\n".join(lines)
    return {"response_type": "ephemeral", "text": text, "blocks": [_section(text)]}
