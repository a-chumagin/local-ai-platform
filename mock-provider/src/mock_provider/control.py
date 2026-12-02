"""Failure injection per deployment (spec.md §3, control API).

State lives in memory: a container restart is a reset.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from mock_provider.answers import models

DEPLOYMENTS = ("primary", "backup")
Mode = Literal["ok", "latency", "error", "rate_limit", "timeout", "malformed"]

# Content of `malformed` mode (intent d15-more-failures, Smf-3): a plain sentence, not
# JSON, in an otherwise valid completion; a model that broke its output format.
MALFORMED_CONTENT = "Извините, я не могу ответить в нужном формате."

# Default hold of the timeout mode: longer than the gateway's 5 s upstream
# timeout (spec.md §6.4) so the gateway, not the mock, ends the call.
DEFAULT_TIMEOUT_HOLD_MS = 30_000


class ModeConfig(BaseModel):
    """Body of PUT /control/{deployment}."""

    model_config = {"extra": "forbid"}

    mode: Mode = "ok"
    latency_ms: int | None = Field(default=None, ge=0, le=600_000)
    status: Literal[500, 503] = 500
    fail_first_n: int | None = Field(default=None, ge=1)
    model: str | None = None

    @model_validator(mode="after")
    def _check(self) -> ModeConfig:
        if self.mode == "latency" and self.latency_ms is None:
            raise ValueError("mode 'latency' needs latency_ms")
        if self.model is not None and self.model not in models():
            raise ValueError(f"unknown model {self.model!r}; known: {models()}")
        return self

    @property
    def hold_ms(self) -> int:
        """Delay of latency mode or hold of timeout mode, in milliseconds."""
        if self.mode == "timeout" and self.latency_ms is None:
            return DEFAULT_TIMEOUT_HOLD_MS
        return self.latency_ms or 0


@dataclass
class DeploymentState:
    config: ModeConfig = field(default_factory=ModeConfig)
    remaining: int | None = None
    requests: int = 0
    injected: int = 0

    def view(self) -> dict[str, object]:
        return {
            **self.config.model_dump(),
            "remaining": self.remaining,
            "requests": self.requests,
            "injected": self.injected,
        }


class Controller:
    def __init__(self) -> None:
        self.state = {d: DeploymentState() for d in DEPLOYMENTS}

    def reset(self) -> None:
        """POST /control/reset: every deployment to ok, counters to zero."""
        self.state = {d: DeploymentState() for d in DEPLOYMENTS}

    def set_mode(self, deployment: str, config: ModeConfig) -> None:
        """Replace the mode of one deployment; its counters are kept."""
        state = self.state[deployment]
        state.config = config
        state.remaining = config.fail_first_n if config.mode != "ok" else None

    def count(self, deployment: str) -> None:
        """Every chat completion request that reached the deployment."""
        self.state[deployment].requests += 1

    def decide(self, deployment: str, model: str) -> ModeConfig | None:
        """The mode applied to this request, or None for a normal answer.

        A mode limited to a model leaves other models alone; with
        fail_first_n the mode covers the next N matching requests and the
        deployment then returns to ok.
        """
        state = self.state[deployment]
        config = state.config
        if config.mode == "ok" or (config.model is not None and config.model != model):
            return None
        state.injected += 1
        if state.remaining is not None:
            state.remaining -= 1
            if state.remaining == 0:
                state.config, state.remaining = ModeConfig(), None
        return config

    def view(self) -> dict[str, object]:
        return {"deployments": {d: s.view() for d, s in self.state.items()}}
