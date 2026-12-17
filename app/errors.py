from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.logging_setup import mask_secret

PROVIDER_STATUS = {
    "auth": 401,
    "rate_limit": 429,
    "timeout": 504,
    "connection": 502,
    "bad_request": 400,
    "upstream": 502,
}

RETRYABLE_CODES = {"rate_limit", "timeout", "connection", "upstream"}


class SageError(Exception):
    status_code = 500
    code = "internal_error"
    retryable = False

    def __init__(self, message: str, *, detail: Any = None) -> None:
        self.message = message
        self.detail = detail
        super().__init__(message)


class ConfigError(SageError):
    status_code = 400
    code = "config_error"

    def __init__(self, problems: list[str] | str) -> None:
        if isinstance(problems, str):
            problems = [problems]
        super().__init__(
            "The model endpoint is not configured.",
            detail="; ".join(problems),
        )


class ProviderError(SageError):
    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        detail: Any = None,
    ) -> None:
        if code not in PROVIDER_STATUS:
            raise ValueError(f"unknown provider error code: {code}")
        self.code = code
        self.status_code = PROVIDER_STATUS[code]
        self.retryable = code in RETRYABLE_CODES
        message = message or f"The model endpoint reported an error ({code})."
        super().__init__(message, detail=detail)


class NotFoundError(SageError):
    status_code = 404
    code = "not_found"

    def __init__(self, resource: str, identifier: str | None = None) -> None:
        detail = f"{resource} not found"
        if identifier:
            detail += f": {identifier}"
        super().__init__(detail, detail=detail)


class ConflictError(SageError):
    status_code = 409
    code = "conflict"

    def __init__(self, message: str, *, detail: Any = None) -> None:
        super().__init__(message, detail=detail)


class ValidationError(SageError):
    """Raised where a route used to translate ValueError -> HTTPException(400).

    Wire-identical to the legacy handle_value_error path: the old chain produced
    HTTPException(status_code=400, detail=str(exc)) which on_http_error rewrote
    into _error_body("http_error", <message>, None, False). This subclass keeps
    code="http_error" so on_sage_error emits the SAME envelope for the same
    message -- pinned byte-for-byte in tests/test_error_wire_shape.py.

    Scope (R-04): API-layer translation only. Services still raise bare
    ValueError; unwrapped routes (notably the files SECURITY paths: symlink
    refusal, watched-root escape) therefore KEEP their current 500 via
    on_unhandled. Migrating those to typed errors is deliberately deferred --
    flipping them to 400 would change production error semantics.
    """

    status_code = 400
    code = "http_error"


class FileTooLargeError(SageError):
    status_code = 413
    code = "file_too_large"


class UnsupportedFormatError(SageError):
    status_code = 415
    code = "unsupported_format"


class ExtractionError(SageError):
    status_code = 422
    code = "extraction_failed"


class ModelOutputError(SageError):
    status_code = 422
    code = "model_output"


class StorageFullError(SageError):
    status_code = 507
    code = "storage_full"


class ContextTooLongError(SageError):
    status_code = 400
    code = "context_too_long"


class GenerationCancelled(SageError):
    status_code = 499
    code = "cancelled"
    retryable = True


class StreamIdleError(SageError):
    """Upstream went silent mid-turn past the app-side idle watchdog.

    Distinct from ProviderError("timeout"): the client's own read timeouts
    are retryable, but an item-arrival stall detected at the TURN level is
    surfaced once with retryable=False per the QA spec. Envelope keys are
    unchanged ({code, message, detail, retryable}); detail stays None.
    """

    status_code = 504
    code = "timeout"
    retryable = False


def _error_body(code: str, message: str, detail: Any, retryable: bool) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "detail": detail,
            "retryable": retryable,
        }
    }


def register_exception_handlers(app: FastAPI, secret: str = "") -> None:

    @app.exception_handler(SageError)
    async def on_sage_error(request: Request, exc: SageError) -> JSONResponse:
        body = _error_body(
            exc.code,
            mask_secret(exc.message, secret),
            mask_secret(str(exc.detail) if exc.detail is not None else None, secret),
            exc.retryable,
        )
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_body(
                "bad_request", "The request body is invalid.", str(exc.errors()), False
            ),
        )

    @app.exception_handler(HTTPException)
    async def on_http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(
                "http_error", mask_secret(str(exc.detail), secret), None, False
            ),
        )

    @app.exception_handler(Exception)
    async def on_unhandled(request: Request, exc: Exception) -> JSONResponse:
        logging.getLogger("app").exception("Unhandled error on %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content=_error_body(
                "internal_error", "An unexpected server error occurred.", None, True
            ),
        )
