"""HTTP API of the mock provider (spec.md §3).

Run in the container with `uvicorn --factory mock_provider.api:app_from_env`.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import time
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from mock_provider.answers import answer, models
from mock_provider.control import DEPLOYMENTS, MALFORMED_CONTENT, Controller, ModeConfig

KEY_ENV = "MOCK_PROVIDER_KEY"


def error(
    status: int,
    message: str,
    type_: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """An OpenAI-style error response."""
    body = {"error": {"message": message, "type": type_, "param": None, "code": code}}
    return JSONResponse(body, status_code=status, headers=headers)


def create_app(provider_key: str) -> FastAPI:
    if not provider_key:
        raise ValueError(f"{KEY_ENV} is empty: the mock refuses to run without a provider key")
    expected = f"Bearer {provider_key}".encode()
    controller = Controller()
    app = FastAPI(title="mock-provider", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.controller = controller

    def authorized(request: Request) -> bool:
        given = request.headers.get("authorization", "").encode()
        return hmac.compare_digest(given, expected)

    def unauthorized() -> JSONResponse:
        return error(401, "Invalid provider key.", "invalid_request_error", "invalid_api_key")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def list_models(request: Request):
        if not authorized(request):
            return unauthorized()
        data = [{"id": m, "object": "model", "created": 0, "owned_by": "mock"} for m in models()]
        return {"object": "list", "data": data}

    async def chat(deployment: str, request: Request):
        # Counts every chat request that reached a deployment, unauthorized ones
        # included (spec.md §3 refinements).
        controller.count(deployment)
        if not authorized(request):
            return unauthorized()
        try:
            body: Any = json.loads(await request.body())
        except ValueError:
            body = None
        model = body.get("model") if isinstance(body, dict) else None
        messages = body.get("messages") if isinstance(body, dict) else None
        if (
            not isinstance(model, str)
            or not isinstance(messages, list)
            or not messages
            or not all(isinstance(m, dict) for m in messages)
        ):
            return error(
                400, "Body needs 'model' and a list of 'messages'.", "invalid_request_error"
            )
        if model not in models():
            return error(
                404, f"Model {model!r} does not exist.", "invalid_request_error", "model_not_found"
            )

        injected = controller.decide(deployment, model)
        if injected is not None:
            if injected.mode == "error":
                return error(injected.status, "Injected provider failure.", "server_error")
            if injected.mode == "rate_limit":
                return error(
                    429,
                    "Injected rate limit.",
                    "rate_limit_error",
                    "rate_limit_exceeded",
                    headers={"Retry-After": "1"},
                )
            await asyncio.sleep(injected.hold_ms / 1000)
            if injected.mode == "timeout":
                return error(504, "Injected timeout: connection held.", "timeout")

        result = answer(model, messages)
        content = result.content
        if injected is not None and injected.mode == "malformed":
            # 200 and the usual envelope and usage; only the content is not JSON (Smf-3).
            content = MALFORMED_CONTENT
        return {
            # Identifiers and timestamps are not part of the deterministic
            # answer; a unique id keeps gateway spend log rows apart.
            "id": f"chatcmpl-mock-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.total_tokens,
            },
        }

    @app.post("/v1/chat/completions")
    async def chat_primary(request: Request):
        return await chat("primary", request)

    @app.post("/backup/v1/chat/completions")
    async def chat_backup(request: Request):
        return await chat("backup", request)

    @app.get("/control")
    async def get_control() -> dict[str, object]:
        return controller.view()

    @app.put("/control/{deployment}")
    async def put_control(deployment: str, config: ModeConfig) -> dict[str, object]:
        if deployment not in DEPLOYMENTS:
            raise HTTPException(404, f"unknown deployment {deployment!r}; known: {DEPLOYMENTS}")
        controller.set_mode(deployment, config)
        return controller.view()

    @app.post("/control/reset")
    async def reset_control() -> dict[str, object]:
        controller.reset()
        return controller.view()

    return app


def app_from_env() -> FastAPI:
    return create_app(os.environ.get(KEY_ENV, ""))
