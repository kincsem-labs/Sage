from __future__ import annotations

import importlib
from fastapi import APIRouter, Depends

from app.config import Settings, get_app_settings, validation_problems
from app.llm.client import LLMClient, get_llm_client
from app.models import HealthReport
from app.util import utc_now
import logging

logger = logging.getLogger("app")


def _log_exc(logger, exc: BaseException, context: str) -> None:
    """Best-effort failure breadcrumb (audit item R-10). Never raises."""
    try:
        logger.warning("%s: %s: %r", context, type(exc).__name__, exc)
    except Exception:  # pragma: no cover - logging must never throw
        pass
router = APIRouter(prefix="/api")

AUDIT_LIBS = {"pymupdf": "pymupdf", "docx": "python-docx", "pptx": "python-pptx"}


def audit_dependencies() -> list[str]:
    errors: list[str] = []
    for module_name, label in AUDIT_LIBS.items():
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - report anything that fails
            if module_name == "pymupdf":
                try:
                    importlib.import_module("fitz")
                    continue
                except Exception as _exc:
                    _log_exc(logger, _exc, 'system')
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
    return errors


@router.get("/health", response_model=HealthReport)
async def health(
    llm: LLMClient = Depends(get_llm_client),
    settings: Settings = Depends(get_app_settings),
) -> HealthReport:
    problems = validation_problems(settings)

    endpoint_reachable: bool | None = None
    if not problems:
        try:
            endpoint_reachable, _ = await llm.quick_probe()
        except Exception:  # noqa: BLE001 - reachability is best-effort
            endpoint_reachable = False

    dependency_errors = audit_dependencies()
    model_configured = not problems

    # QA-L3a: surface semantic-retrieval degradation without flipping status.
    # Probe ONLY once retrieval itself has tried and failed (the shared
    # EmbedFallback breaker latch): a deployment that never exercised
    # embeddings must not get a warning it did not earn. The probe runs after
    # quick_probe and off-loop; its result never mutates retrieval behavior.
    warnings: list[str] = []
    embed_warning = await _embed_degradation_warning(settings)
    if embed_warning:
        warnings.append(embed_warning)

    if problems:
        status = "error"
    elif endpoint_reachable is False or dependency_errors:
        status = "degraded"
    else:
        status = "ok"

    return HealthReport(
        status=status,
        model_configured=model_configured,
        endpoint_reachable=endpoint_reachable,
        dependency_errors=dependency_errors,
        problems=problems,
        warnings=warnings,
        checked_at=utc_now(),
    )


async def _embed_degradation_warning(settings: Settings) -> str:
    """Operator-facing line when the embedding rescue pass is down.

    Returns "" unless the process-wide EmbedFallback breaker already latched
    OFF from a real retrieval attempt -- so no probe spam on deployments that
    never use semantic retrieval -- in which case an active probe classifies
    the failure (404 vs unreachable). Never raises: health must stay alive.
    """
    try:
        from app.services.embed_retrieval import get_embed_fallback

        fallback = get_embed_fallback(settings)
        if fallback._available is not False:
            return ""
        ok, detail = await fallback.probe()
        return detail if not ok else ""
    except Exception:  # noqa: BLE001 - observability must never break health
        logging.getLogger(__name__).debug("embed probe failed", exc_info=True)
        return ""
