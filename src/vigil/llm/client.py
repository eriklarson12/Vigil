"""The LLM seam (spec §16). ALL generation goes through LLMClient — direct
google-genai usage anywhere else in the codebase is a defect.

GeminiClient: budget check -> primary model -> 10s backoff -> fallback model.
FakeLLMClient: replays recorded fixtures validated through the REAL Pydantic
schemas, so schema drift breaks tests loudly. Also used at runtime when no
GEMINI_API_KEY is configured (offline demos).

`fixture_key` selects the fake's fixture. It travels beside the prompt, never in
it: a real model MUST NOT see which scenario it is being asked about.
"""

import asyncio
import json
import pathlib
import re
from typing import Protocol, TypeVar

import structlog
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from vigil.config import Settings
from vigil.llm.budget import consume_call
from vigil.llm.errors import LLMUnavailable

__all__ = ["FakeLLMClient", "GeminiClient", "LLMClient", "LLMUnavailable", "get_llm_client"]

log = structlog.get_logger()

T = TypeVar("T", bound=BaseModel)

RETRY_BACKOFF_SECONDS = 10.0


class LLMClient(Protocol):
    async def generate_structured(
        self, system: str, user: str, schema: type[T], call_type: str, fixture_key: str | None = None
    ) -> T: ...


class GeminiClient:
    def __init__(self, settings: Settings, pool: AsyncConnectionPool):
        from google import genai
        from google.genai import types

        self._client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options=types.HttpOptions(timeout=int(settings.llm_timeout_seconds * 1000)),
        )
        self._settings = settings
        self._pool = pool

    async def generate_structured(
        self, system: str, user: str, schema: type[T], call_type: str, fixture_key: str | None = None
    ) -> T:
        from google.genai import errors as genai_errors
        from google.genai import types

        await consume_call(self._pool, self._settings.llm_daily_budget)
        models = [self._settings.gemini_model, self._settings.gemini_fallback_model]
        last_error: Exception | None = None
        for attempt, model in enumerate(models):
            try:
                resp = await self._client.aio.models.generate_content(
                    model=model,
                    contents=user,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.2,
                    ),
                )
                result = schema.model_validate_json(resp.text)
                log.info("llm_call", call_type=call_type, model=model, attempt=attempt)
                return result
            except genai_errors.APIError as exc:
                last_error = exc
                log.warning("llm_error", call_type=call_type, model=model, code=exc.code, msg=str(exc))
                if exc.code in (429, 500, 503) and attempt < len(models) - 1:
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS)
                    continue
                break
            except Exception as exc:  # noqa: BLE001 - schema validation, transport
                last_error = exc
                log.warning("llm_error", call_type=call_type, model=model, msg=str(exc))
                break
        raise LLMUnavailable(str(last_error)) from last_error


class FakeLLMClient:
    """Fixture replay keyed {call_type}.{fixture_key}.json -> {call_type}.default.json.

    Callers pass the simulator alert's `scenario` label as `fixture_key`.
    Demo/test mode only — documented in README.
    """

    def __init__(self, fixtures_dir: str | pathlib.Path):
        self._dir = pathlib.Path(fixtures_dir)

    async def generate_structured(
        self, system: str, user: str, schema: type[T], call_type: str, fixture_key: str | None = None
    ) -> T:
        path = self._dir / f"{call_type}.{fixture_key}.json"
        # The name check keeps a hostile label from walking out of the fixtures directory.
        if not fixture_key or not re.fullmatch(r"\w+", fixture_key) or not path.exists():
            path = self._dir / f"{call_type}.default.json"
        if not path.exists():
            raise LLMUnavailable(f"no LLM fixture for call_type={call_type}")
        data = json.loads(path.read_text(encoding="utf-8"))
        log.info("llm_call_fake", call_type=call_type, fixture=path.name)
        return schema.model_validate(data)


def get_llm_client(settings: Settings, pool: AsyncConnectionPool) -> LLMClient:
    mode = settings.llm_mode
    if mode == "auto":
        mode = "gemini" if settings.gemini_api_key else "fake"
    if mode == "gemini":
        return GeminiClient(settings, pool)
    log.info("llm_fake_mode", fixtures=settings.llm_fixtures_dir)
    return FakeLLMClient(settings.llm_fixtures_dir)
