"""Builds an ``AiOrchestrator`` over the test database for the T-011 DB tests.

Synthetic catalog, fake provider, a placeholder key. The chat provider id is ``gemini`` because the
configuration can give a credential and a billing mode only for its two known provider ids; the
model name stays synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai_platform import (
    AiPlatformConfig,
    AiTaskRegistry,
    FakeAiProvider,
    OutputSchemaRegistry,
    ScriptedResponse,
)
from app.ai_platform.budget_coordinator import BudgetCoordinator
from app.ai_platform.catalog import ModelCatalog
from app.ai_platform.circuit_breaker import CircuitBreakerRegistry
from app.ai_platform.orchestrator import AiOrchestrator
from app.core import FakeClock
from tests.helpers.ai_request_db_env import AiDbEnv
from tests.helpers.char_estimator import CharCountEstimator
from tests.helpers.synthetic_catalog import catalog_dict, chat_entry

SYNTHETIC_KEY = "synthetic-test-key-not-real"  # a placeholder, never a real credential
CHAT_PROVIDER = "gemini"
VALID_OUTPUT_JSON = '{"value": "ok"}'


class OutputForTests(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = ""


def build_orchestrator(
    env: AiDbEnv,
    clock: FakeClock,
    *,
    entries: tuple[dict[str, Any], ...] | None = None,
    key: str | None = SYNTHETIC_KEY,
    budget_usd: str = "25",
    schemas_ready: bool = True,
    script: Iterable[ScriptedResponse] = (),
    coordinator_factory: Callable[..., BudgetCoordinator] = BudgetCoordinator,
    provider: FakeAiProvider | None = None,
    breaker_factory: Callable[..., CircuitBreakerRegistry] = CircuitBreakerRegistry,
    config_values: dict[str, Any] | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    tasks: AiTaskRegistry | None = None,
    heartbeat_poll_seconds: float | None = None,
) -> tuple[AiOrchestrator, FakeAiProvider]:
    """``sessions`` replaces the environment's session factory for the orchestrator and its budget
    coordinator (step 8 gives them their own engine with a recognizable ``application_name``).
    ``heartbeat_poll_seconds`` (T-029, decision D-G) sets how often the heartbeat loop looks at the
    clock; ``None`` keeps the orchestrator's default."""
    own_sessions = sessions if sessions is not None else env.sessions
    values: dict[str, Any] = {"workspace_monthly_budget_usd": budget_usd, **(config_values or {})}
    if key is not None:
        values["gemini_api_key"] = key
    config = AiPlatformConfig(_env_file=None, **values)
    catalog = ModelCatalog.from_dict(
        catalog_dict(*(entries or (chat_entry(provider=CHAT_PROVIDER),)))
    )
    schemas = OutputSchemaRegistry()
    for task in AiTaskRegistry().list() if schemas_ready else ():
        if task.output_schema_name is not None:
            schemas.register(task.output_schema_name, 1, OutputForTests)
    provider = provider if provider is not None else FakeAiProvider(script)
    poll: dict[str, Any] = (
        {} if heartbeat_poll_seconds is None else {"heartbeat_poll_seconds": heartbeat_poll_seconds}
    )
    orchestrator = AiOrchestrator(
        own_sessions,
        config,
        catalog,
        clock,
        breaker_factory(clock, config),
        coordinator_factory(own_sessions, clock, config),
        provider,
        CharCountEstimator(),
        tasks=tasks,
        schemas=schemas,
        **poll,
    )
    return orchestrator, provider


def build_reaper(env: AiDbEnv, clock: FakeClock, queue: Any, *, budget_usd: str = "25") -> Any:
    """The T-029 reaper (spec 8.2) over the test database. ``queue`` needs only ``enqueue(job)``."""
    from app.ai_platform.reaper import AiReaper

    config = AiPlatformConfig(_env_file=None, workspace_monthly_budget_usd=budget_usd)
    budgets = BudgetCoordinator(env.sessions, clock, config)
    return AiReaper(env.sessions, config, clock, budgets, queue)
