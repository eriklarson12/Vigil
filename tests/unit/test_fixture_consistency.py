"""Every sha named by a recorded LLM response must exist in the commit fixture (roadmap R2).

`rank_commits_llm` drops verdicts whose sha is not among the scored candidates
(graph/triage.py, the anti-hallucination guard from spec §6.3). That guard cannot tell a
hallucinated sha from a fixture set that drifted out of sync: both produce an empty verdict
list and `culprit=None`, which reads exactly like an honest "no culprit found". R2 rewrites
every sha in the repo when the demo repo's real 40-character shas replace the invented ones,
so the drift has to be loud.
"""

import json
import pathlib

import pytest

from tests.conftest import ALERT_TIME
from vigil.commits.candidates import commits_in_range
from vigil.commits.github import load_fixture_commits
from vigil.config import get_settings

ROOT = pathlib.Path(__file__).parent.parent.parent
GITHUB_DIR = ROOT / "tests" / "fixtures" / "github"
LLM_DIR = ROOT / "tests" / "fixtures" / "llm"
SCENARIOS_DIR = ROOT / "simulator" / "scenarios"

SCENARIOS = sorted(p.stem for p in GITHUB_DIR.glob("*.json"))


def _shas(scenario: str) -> set[str]:
    data = json.loads((GITHUB_DIR / f"{scenario}.json").read_text(encoding="utf-8"))
    return {c["sha"] for c in data["commits"]}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ranking_verdicts_name_only_real_commits(scenario):
    path = LLM_DIR / f"commit_ranking.{scenario}.json"
    if not path.exists():
        pytest.skip(f"{scenario} falls back to commit_ranking.default.json")
    ranking = json.loads(path.read_text(encoding="utf-8"))
    known = _shas(scenario)

    unknown = {v["sha"] for v in ranking["verdicts"]} - known
    assert not unknown, f"{scenario}: verdicts name shas absent from the commit fixture: {unknown}"

    culprit = ranking["likely_culprit_sha"]
    assert culprit is None or culprit in known, f"{scenario}: culprit {culprit} is not a real commit"


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_planted_deploys_ship_only_real_commits(scenario):
    """f_deploy matches deploy_events.commit_shas against candidate shas; a stale sha there
    silently zeroes the strongest signal the scorer has."""
    path = SCENARIOS_DIR / f"{scenario}.json"
    if not path.exists():
        pytest.skip(f"no simulator scenario for {scenario}")
    known = _shas(scenario)
    for deploy in json.loads(path.read_text(encoding="utf-8")).get("deploys", []):
        unknown = set(deploy["commit_shas"]) - known
        assert not unknown, f"{scenario}: deploy ships shas absent from the commit fixture: {unknown}"


def test_every_commit_fixture_has_a_simulator_scenario():
    assert SCENARIOS == sorted(p.stem for p in SCENARIOS_DIR.glob("*.json"))


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_deployments_ship_only_real_commits(scenario):
    """Same failure mode as the planted deploys above: f_deploy matches on the full
    40-character sha, so a stale one here scores 0 without saying anything."""
    data = json.loads((GITHUB_DIR / f"{scenario}.json").read_text(encoding="utf-8"))
    known = _shas(scenario)
    unknown = {d["sha"] for d in data.get("deployments", [])} - known
    assert not unknown, f"{scenario}: deployments name shas absent from the commit fixture: {unknown}"


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_deployments_mirror_the_simulator_deploys(scenario):
    """The fixture's `deployments` is the flattening of the scenario's `deploys[]`: one
    entry per sha, service dropped (roadmap R6).

    This is what pins "R6 did not move the golden scores". The scoring goldens are built
    from `simulator/scenarios/*.json`, the fixture replay path from `deployments`; forcing
    the two to agree by construction is what stops them drifting apart. A `deployments`
    key on a scenario with no deploys would also lift the 0.3x relevance gate and break
    the cert_expiry and ambiguous_latency floor tests.
    """
    scenario_path = SCENARIOS_DIR / f"{scenario}.json"
    if not scenario_path.exists():
        pytest.skip(f"no simulator scenario for {scenario}")
    deploys = json.loads(scenario_path.read_text(encoding="utf-8")).get("deploys", [])
    # A deploy with a base_sha is one deployment of its newest sha (roadmap R19).
    expected = sorted(
        [(d["commit_shas"][0], d["minutes_before_alert"], d["base_sha"])
         for d in deploys if d.get("base_sha")]
        + [(sha, d["minutes_before_alert"], None)
           for d in deploys if not d.get("base_sha") for sha in d["commit_shas"]]
    )

    data = json.loads((GITHUB_DIR / f"{scenario}.json").read_text(encoding="utf-8"))
    if not expected:
        assert "deployments" not in data, f"{scenario}: plants no deploy but ships `deployments`"
        return
    actual = sorted(
        (d["sha"], d["minutes_before_alert"], d.get("base_sha")) for d in data["deployments"]
    )
    assert actual == expected, f"{scenario}: fixture deployments drifted from the scenario"


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_ranged_deploy_ships_exactly_its_range(scenario):
    """The simulator plants `commit_shas` for f_deploy; triage derives the same list from
    base_sha...sha over the fixture history. The two MUST name the same commits, newest
    first, or f_deploy and the candidate set disagree about what went out."""
    scenario_path = SCENARIOS_DIR / f"{scenario}.json"
    if not scenario_path.exists():
        pytest.skip(f"no simulator scenario for {scenario}")
    commits = load_fixture_commits(get_settings(), scenario, ALERT_TIME)
    for d in json.loads(scenario_path.read_text(encoding="utf-8")).get("deploys", []):
        if d.get("base_sha"):
            shipped = commits_in_range(commits, d["base_sha"], d["commit_shas"][0])
            assert shipped is not None, f"{scenario}: base or head is not a fixture commit"
            assert [c["sha"] for c in shipped] == d["commit_shas"]
