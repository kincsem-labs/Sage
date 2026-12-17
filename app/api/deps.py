from __future__ import annotations


from app.config import Settings, validation_problems
from app.errors import ConfigError


def require_configured(settings: Settings) -> None:
    problems = validation_problems(settings)
    if problems:
        raise ConfigError(problems)


