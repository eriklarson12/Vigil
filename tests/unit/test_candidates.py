"""Deploy-anchored candidates (roadmap R19).

A change causes an incident when it is deployed. `release_train` is the case the old
commit-time window could not reach: its culprit was written 96 hours before the alert,
outside the 48-hour window, and deployed 12 minutes before it.
"""

import json
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from tests.conftest import ALERT_TIME, load_commit_fixture, load_scenario, planted_culprit
from vigil.commits import github
from vigil.commits.candidates import (
    anchor_on_deploys,
    commits_in_range,
    deployed_shas,
    select_candidates,
)
from vigil.commits.github import fixture_candidates, load_fixture_commits, load_fixture_deployments
from vigil.commits.scoring import score_commits
from vigil.config import Settings, get_settings

LOOKBACK = 48


def _c(sha, hours_before):
    return {"sha": sha, "message": sha, "committed_at": ALERT_TIME - timedelta(hours=hours_before),
            "files": [{"path": "services/checkout/a.py", "additions": 1, "deletions": 0}]}


def _d(sha, minutes_before, base=None):
    d = {"sha": sha, "finished_at": ALERT_TIME - timedelta(minutes=minutes_before)}
    return {**d, "base_sha": base} if base else d


HISTORY = [_c("a", 100), _c("b", 90), _c("c", 80), _c("d", 10), _c("e", 2)]


# --------------------------------------------------------------------------- range


def test_a_range_is_after_the_base_up_to_the_head_newest_first():
    assert [c["sha"] for c in commits_in_range(HISTORY, "a", "c")] == ["c", "b"]


def test_a_range_ignores_the_listing_order():
    assert [c["sha"] for c in commits_in_range(list(reversed(HISTORY)), "a", "c")] == ["c", "b"]


@pytest.mark.parametrize(("base", "head"), [("zz", "c"), ("a", "zz")])
def test_a_range_with_an_unknown_end_does_not_resolve(base, head):
    assert commits_in_range(HISTORY, base, head) is None


def test_a_redeploy_of_the_base_ships_nothing():
    assert commits_in_range(HISTORY, "c", "c") == []


# --------------------------------------------------------------------------- anchor


def test_anchored_commits_carry_their_deploy():
    [first, second] = anchor_on_deploys([(_d("c", 12), commits_in_range(HISTORY, "a", "c"))], 50)
    assert (first["sha"], first["deploy_sha"]) == ("c", "c")
    assert first["deployed_at"] == second["deployed_at"] == ALERT_TIME - timedelta(minutes=12)


def test_a_commit_shipped_twice_keeps_the_newer_deploy():
    old, new = _d("c", 600), _d("d", 20)
    out = anchor_on_deploys(
        [(old, commits_in_range(HISTORY, "a", "c")), (new, commits_in_range(HISTORY, "a", "d"))], 50
    )
    assert {c["sha"]: c["deploy_sha"] for c in out} == {"b": "d", "c": "d", "d": "d"}


def test_anchored_order_is_newest_deploy_then_newest_commit_and_capped():
    out = anchor_on_deploys(
        [(_d("b", 600), commits_in_range(HISTORY, "a", "b")),
         (_d("d", 20), commits_in_range(HISTORY, "b", "d"))],
        cap=2,
    )
    assert [c["sha"] for c in out] == ["d", "c"]


def test_deployed_shas_is_the_range_or_the_head_alone():
    anchored = anchor_on_deploys([(_d("c", 12), commits_in_range(HISTORY, "a", "c"))], 50)
    assert deployed_shas(anchored, _d("c", 12)) == ["c", "b"]
    assert deployed_shas(anchored, _d("e", 5)) == ["e"]


# --------------------------------------------------------------------------- select


def test_without_a_range_candidates_are_the_window():
    out = select_candidates(HISTORY, [_d("d", 5)], ALERT_TIME, LOOKBACK, 50)
    assert [c["sha"] for c in out] == ["d", "e"]
    assert not any("deployed_at" in c for c in out)


def test_with_a_range_undeployed_commits_are_not_candidates():
    out = select_candidates(HISTORY, [_d("c", 12, base="a")], ALERT_TIME, LOOKBACK, 50)
    assert [c["sha"] for c in out] == ["c", "b"]


def test_a_range_that_does_not_resolve_falls_back_to_the_window():
    out = select_candidates(HISTORY, [_d("c", 12, base="gone")], ALERT_TIME, LOOKBACK, 50)
    assert [c["sha"] for c in out] == ["d", "e"]


def test_f_time_decays_from_the_deploy_and_says_so():
    [anchored] = score_commits(
        [dict(_c("x", 96), deployed_at=ALERT_TIME - timedelta(minutes=12))],
        service="checkout", path_globs=["services/checkout/**"], shared_globs=[], deploys=[],
        starts_at=ALERT_TIME,
    )
    [plain] = score_commits(
        [_c("x", 96)], service="checkout", path_globs=["services/checkout/**"], shared_globs=[],
        deploys=[], starts_at=ALERT_TIME,
    )
    assert anchored["feature_scores"]["f_time"] == pytest.approx(0.967216, abs=1e-6)  # exp(-0.2/6)
    assert anchored["feature_scores"]["anchor"] == "deploy"
    assert plain["feature_scores"]["f_time"] == pytest.approx(0.0, abs=1e-6)
    assert plain["feature_scores"]["anchor"] == "commit"


# --------------------------------------------------------------------------- release_train


def _score(commits, catalog):
    cfg = catalog.get("checkout")
    deploys = [
        {"service": d["service"], "commit_shas": d["commit_shas"],
         "finished_at": ALERT_TIME - timedelta(minutes=d["minutes_before_alert"])}
        for d in load_scenario("release_train")["deploys"]
    ]
    return score_commits(
        commits, service="checkout", path_globs=cfg["path_globs"],
        shared_globs=catalog.shared_globs, deploys=deploys, starts_at=ALERT_TIME,
    )


def test_release_train_culprit_ranks_first_from_its_deploy(catalog):
    settings = get_settings()
    deployments = load_fixture_deployments(settings, "release_train", ALERT_TIME)
    scores = _score(fixture_candidates(settings, "release_train", ALERT_TIME, deployments), catalog)
    assert scores[0]["sha"] == planted_culprit("release_train")
    assert {s["feature_scores"]["anchor"] for s in scores} == {"deploy"}
    # Hand-computed: f_time exp(-0.2/6), f_path 1, f_size log10(11)/3, f_deploy 1 (12 min)
    # raw = .30*.967216 + .25 + .10*.347131 + .10 = 0.674878
    assert scores[0]["score"] == pytest.approx(0.674878, abs=1e-5)
    fresh = [c["sha"] for c in load_fixture_commits(settings, "release_train", ALERT_TIME)[:3]]
    assert not set(fresh) & {s["sha"] for s in scores}, "undeployed commits are candidates"


def test_the_commit_time_window_never_sees_the_release_train_culprit(catalog):
    """What the scorer did before R19: the culprit is outside the window, so the freshest
    path-matching fix takes rank 1 with nothing deployed behind it."""
    scores = _score(fixture_candidates(get_settings(), "release_train", ALERT_TIME, []), catalog)
    assert planted_culprit("release_train") not in {s["sha"] for s in scores}
    assert scores[0]["feature_scores"]["anchor"] == "commit"
    top = next(c for c in load_commit_fixture("release_train")["commits"] if c["sha"] == scores[0]["sha"])
    assert (top["hours_before_alert"], top["message"].split(":")[0]) == (6.0, "fix(checkout)")


# --------------------------------------------------------------------------- live compare


def _item(sha, hours_before):
    stamp = (ALERT_TIME - timedelta(hours=hours_before)).isoformat().replace("+00:00", "Z")
    return {"sha": sha, "commit": {"message": f"msg {sha}", "author": {"name": "dev"},
                                   "committer": {"date": stamp}}}


async def _live(monkeypatch, routes, deployments, repo="github.com/o/r"):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        status, body = routes.get(request.url.path, (404, {}))
        return httpx.Response(status, json=body)

    def client(_settings):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com")

    monkeypatch.setattr(github, "_client", client)
    settings = get_settings().model_copy(update={"github_token": "t"})
    out = await github._fetch_live(repo, settings, ALERT_TIME, deployments)
    return out, seen


DETAILS = {f"/repos/o/r/commits/{s}": (200, {"files": [{"filename": "a.py", "additions": 1}]})
           for s in ("b1", "c1", "w1")}


async def test_live_candidates_come_from_compare_oldest_first_reversed(monkeypatch):
    routes = {"/repos/o/r/compare/a1...c1": (200, {"commits": [_item("b1", 90), _item("c1", 80)]}),
              **DETAILS}
    out, seen = await _live(monkeypatch, routes, [_d("c1", 12, base="a1")])
    assert [c["sha"] for c in out] == ["c1", "b1"]
    assert all(c["deployed_at"] == ALERT_TIME - timedelta(minutes=12) for c in out)
    assert out[0]["files"] == [{"path": "a.py", "additions": 1, "deletions": 0}]
    assert "/repos/o/r/commits" not in seen


async def test_a_failed_compare_falls_back_to_the_commit_window(monkeypatch):
    routes = {"/repos/o/r/commits": (200, [_item("w1", 3)]), **DETAILS}
    out, seen = await _live(monkeypatch, routes, [_d("c1", 12, base="gone")])
    assert [c["sha"] for c in out] == ["w1"]
    assert "deployed_at" not in out[0]
    assert seen[0] == "/repos/o/r/compare/gone...c1"


async def test_a_url_shaped_repo_is_normalised_before_the_request(monkeypatch):
    routes = {"/repos/o/r/commits": (200, [_item("w1", 3)]), **DETAILS}
    out, seen = await _live(monkeypatch, routes, [], repo="https://GitHub.com/O/R.git")
    assert seen == ["/repos/o/r/commits", "/repos/o/r/commits/w1"]
    assert [c["sha"] for c in out] == ["w1"]


# --------------------------------------------------------------------------- cap


async def test_the_candidate_cap_bounds_fetch_candidates(tmp_path):
    commits = [{"sha": f"s{i}", "message": "m", "hours_before_alert": i + 1} for i in range(8)]
    (tmp_path / "wide.json").write_text(json.dumps({"commits": commits}), encoding="utf-8")
    base = get_settings().model_copy(update={"github_fixtures_dir": str(tmp_path)})

    async def fetch(settings):
        return await github.fetch_candidates(
            repo="github.com/o/r", settings=settings, starts_at=ALERT_TIME, scenario_hint="wide"
        )

    assert len(await fetch(base)) == 8
    capped = await fetch(base.model_copy(update={"commit_candidate_cap": 5}))
    assert [c["sha"] for c in capped] == ["s0", "s1", "s2", "s3", "s4"]


@pytest.mark.parametrize("cap", [0, 61, 100])
def test_a_cap_outside_1_to_60_is_rejected(cap):
    with pytest.raises(ValidationError):
        Settings(commit_candidate_cap=cap)
