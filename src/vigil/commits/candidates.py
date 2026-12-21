"""Deploy-anchored candidates (spec §6.2, roadmap R19). Pure functions: no I/O, no clock.

A change causes an incident when it is deployed, not when it is committed. When a
deployment in the lookback window names the deployment before it (`base_sha`), the
candidates are the commits it shipped, `base_sha...sha`, each stamped with the time it
went live. `f_time` then decays from that time. A commit written four days ago and
deployed ten minutes ago is a candidate; a fresh commit nobody has deployed is not.

With no range to compare, candidates fall back to the commits in the lookback window
and `f_time` decays from commit time, as before.
"""

from datetime import datetime, timedelta
from typing import Any


def commits_in_range(
    commits: list[dict[str, Any]], base_sha: str, head_sha: str
) -> list[dict[str, Any]] | None:
    """The fixture stand-in for GitHub's `compare/{base}...{head}` on a linear history.

    Returns the commits after `base_sha` up to and including `head_sha`, newest first,
    or None when either end is not among `commits`.
    """
    ordered = sorted(commits, key=lambda c: c["committed_at"])
    shas = [c["sha"] for c in ordered]
    if base_sha not in shas or head_sha not in shas:
        return None
    lo, hi = shas.index(base_sha), shas.index(head_sha)
    return list(reversed(ordered[lo + 1 : hi + 1]))


def anchor_on_deploys(
    ranges: list[tuple[dict[str, Any], list[dict[str, Any]]]], cap: int
) -> list[dict[str, Any]]:
    """The union of deployed ranges, each commit stamped `deployed_at` and `deploy_sha`.

    `ranges` pairs a deployment (`sha`, `finished_at`) with the commits it shipped. A
    commit shipped twice, as after a rollback and a roll-forward, keeps the newest deploy:
    that is when it last went live. Newest deploy first, then newest commit; at most `cap`.
    """
    stamped: dict[str, dict[str, Any]] = {}
    for deployment, commits in ranges:
        for c in commits:
            prior = stamped.get(c["sha"])
            if prior is None or deployment["finished_at"] > prior["deployed_at"]:
                stamped[c["sha"]] = dict(
                    c, deployed_at=deployment["finished_at"], deploy_sha=deployment["sha"]
                )
    ordered = sorted(
        stamped.values(), key=lambda c: (c["deployed_at"], c["committed_at"]), reverse=True
    )
    return ordered[:cap]


def deployed_shas(commits: list[dict[str, Any]], deployment: dict[str, Any]) -> list[str]:
    """What `deployment` shipped among the anchored candidates; just its head without a range.

    The result is one `deploy_events.commit_shas` value: the whole deployed range in one row,
    not one row per sha as migration 002's comment says. It stays inside 002's btree key,
    about 66 shas, because `commits` holds at most `commit_candidate_cap` (at most 60).
    """
    return [c["sha"] for c in commits if c.get("deploy_sha") == deployment["sha"]] or [
        deployment["sha"]
    ]


def select_candidates(
    commits: list[dict[str, Any]],
    deployments: list[dict[str, Any]],
    starts_at: datetime,
    lookback_hours: int,
    cap: int,
) -> list[dict[str, Any]]:
    """Deployed ranges resolved over `commits` if any resolve, else the lookback window.

    Either set holds at most `cap` commits, the newest.

    The fixture path, and every script and test that scores a scenario, goes through
    this one function so none can pick a different candidate set than triage does.
    """
    ranges = []
    for d in deployments:
        shipped = commits_in_range(commits, d["base_sha"], d["sha"]) if d.get("base_sha") else None
        if shipped:
            ranges.append((d, shipped))
    anchored = anchor_on_deploys(ranges, cap)
    if anchored:
        return anchored
    window_start = starts_at - timedelta(hours=lookback_hours)
    window = [c for c in commits if window_start <= c["committed_at"] <= starts_at]
    # The newest `cap`, as live mode's one /commits page holds; listing order is kept.
    newest = {c["sha"] for c in sorted(window, key=lambda c: c["committed_at"], reverse=True)[:cap]}
    return [c for c in window if c["sha"] in newest]
