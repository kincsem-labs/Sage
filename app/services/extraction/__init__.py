from __future__ import annotations

import logging

from .base import (
    EXTRACTORS,
    ExtractionResult,
    ExtractedUnit,
    Extractor,
    LocationInfo,
    get_extractor,
    register,
    register_unavailable,
)  # noqa: F401

logger = logging.getLogger("app")


def _log_exc(logger, exc: BaseException, context: str) -> None:
    """Best-effort failure breadcrumb (audit item R-10). Never raises."""
    try:
        logger.warning("%s: %s: %r", context, type(exc).__name__, exc)
    except Exception:  # pragma: no cover - logging must never throw
        pass
try:
    from . import text  # noqa: F401
except Exception as _exc:
    _log_exc(logger, _exc, '__init__')

try:
    from . import markdown  # noqa: F401
except Exception as _exc:
    _log_exc(logger, _exc, '__init__')

try:
    from . import pdf  # noqa: F401
except Exception:  # noqa: BLE001
    register_unavailable("pdf", "pymupdf")

try:
    from . import tex  # noqa: F401
except Exception:  # noqa: BLE001
    register_unavailable("tex", "pylatexenc")

try:
    from . import docx  # noqa: F401
except Exception:  # noqa: BLE001
    register_unavailable("docx", "python-docx")

try:
    from . import pptx  # noqa: F401
except Exception:  # noqa: BLE001
    register_unavailable("pptx", "python-pptx")
