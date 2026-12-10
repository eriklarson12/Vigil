"""Every Gemini client carries an explicit timeout (roadmap R34, docs/conventions.md)."""

from typing import Any

import pytest
from google import genai

from vigil.config import Settings
from vigil.llm.client import GeminiClient
from vigil.rag.embed import GeminiEmbedder


@pytest.fixture
def captured(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_client(**kwargs: Any) -> object:
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(genai, "Client", fake_client)
    return calls


def _settings() -> Settings:
    return Settings(_env_file=None, gemini_api_key="test-key", llm_timeout_seconds=12.5)


def test_the_generation_client_has_a_timeout(captured):
    GeminiClient(_settings(), pool=None)  # type: ignore[arg-type]
    (kwargs,) = captured
    assert kwargs["http_options"].timeout == 12_500


def test_the_embedding_client_has_a_timeout(captured):
    GeminiEmbedder(_settings())
    (kwargs,) = captured
    assert kwargs["http_options"].timeout == 12_500
