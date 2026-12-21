"""All configuration. Nothing else in the codebase reads os.environ."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://vigil:vigil@localhost:5433/vigil"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.6-flash"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    llm_mode: str = "auto"  # auto | gemini | fake
    llm_daily_budget: int = 20  # gemini-3.6-flash free tier: 20 RPD per project (429, 2026-11-24)
    embedding_model: str = "gemini-embedding-001"
    embedding_dims: int = 768
    embeddings_mode: str = "auto"  # auto | gemini | fake
    llm_timeout_seconds: float = 30.0  # per Gemini request, generation and embedding alike

    github_mode: str = "fixture"  # live | fixture
    github_token: str = ""
    github_fixtures_dir: str = "tests/fixtures/github"
    github_deploy_environment: str = "production"  # "" = every environment
    llm_fixtures_dir: str = "tests/fixtures/llm"

    rollback_mode: str = "mock"  # mock | live
    github_write_token: str = ""  # separate from github_token: Contents, PRs, Issues read-write
    demo_repo_default_branch: str = "main"
    issues_mode: str = "mock"  # mock | live
    issues_repo: str = ""  # "" = the incident service's repo from services.yaml

    slack_mode: str = "mock"  # mock | webhook
    slack_webhook_url: str = ""
    slack_bot_token: str = ""
    slack_channel: str = "#incidents"
    slack_signing_secret: str = ""

    alertmanager_webhook_token: str = "dev-token"
    resume_token: str = "dev-token"

    dashboard_url: str = "http://localhost:5173"
    services_file: str = "services.yaml"
    commit_lookback_hours: int = 48
    # Bounds deploy_events.commit_shas, whose 002 btree key holds about 66 shas.
    commit_candidate_cap: int = Field(default=50, ge=1, le=60)
    commit_top_k: int = 3
    commit_score_floor: float = 0.15
    confidence_floor: float = 0.4
    stale_claim_minutes: int = 10
    triage_timeout_seconds: int = 240  # under ACA's 300 s cooldown, so a run ends before scale-in
    incident_grouping_minutes: int = 60
    rate_limit_per_min: int = 60  # per authenticated sender, webhook + Slack routes
    anomaly_detection: str = "off"  # on | off


@lru_cache
def get_settings() -> Settings:
    return Settings()
