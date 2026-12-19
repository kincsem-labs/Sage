from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Request
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_KEY = "replace-with-your-local-key"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    api_url: str = Field(default="https://ollama.com/v1", validation_alias="API_URL")
    api_key: str = Field(default="", validation_alias="API_KEY")
    model: str = Field(default="", validation_alias="MODEL")
    searxng_url: str = Field(default="", validation_alias="SEARXNG_URL")
    sage_password: str = Field(default="", validation_alias="SAGE_PASSWORD")
    sage_allow_no_auth: bool = Field(
        default=False,
        validation_alias="SAGE_ALLOW_NO_AUTH",
        description=(
            "Development-only escape hatch: boot without any password gate when "
            "SAGE_PASSWORD is empty. Logs a loud warning. Never set on a host "
            "reachable from a network."
        ),
    )
    ollama_num_ctx: int = Field(default=16384, validation_alias="OLLAMA_NUM_CTX")
    ollama_keep_alive: int = Field(default=-1, validation_alias="OLLAMA_KEEP_ALIVE")
    ollama_thinking: bool = Field(default=True, validation_alias="OLLAMA_THINKING")
    ollama_temperature: float = Field(
        default=0.67, gt=0.0, le=2.0, validation_alias="OLLAMA_TEMPERATURE"
    )
    ollama_top_p: float = Field(
        default=0.9, gt=0.0, le=1.0, validation_alias="OLLAMA_TOP_P"
    )
    ollama_top_k: int = Field(default=64, gt=0, le=512, validation_alias="OLLAMA_TOP_K")
    ollama_repeat_penalty: float = Field(
        default=1.1, ge=0.0, le=2.0, validation_alias="OLLAMA_REPEAT_PENALTY"
    )
    lightweight: bool = Field(
        default=False,
        validation_alias="SAGE_LIGHTWEIGHT",
        description=(
            "True = use the slim small-model system prompt and trimmed tool schemas so "
            "a <=8B model fits in a modest context window and follows instructions. "
            "Off (default) keeps the full tutoring prompt for the cloud model."
        ),
    )
    streaming: bool = Field(
        default=True,
        validation_alias="SAGE_STREAMING",
        description=(
            "True = stream deltas to the UI as they arrive. False (default) = "
            "buffer the full reply server-side, then emit it as one simulated "
            "word-by-word animation. Buffered mode guarantees tool calls are "
            "caught cleanly before any text reaches the UI."
        ),
    )

    empty_response_max_retries: int = Field(
        default=6,
        ge=0,
        validation_alias="SAGE_EMPTY_RESPONSE_MAX_RETRIES",
        description=(
            "Dedicated attempt budget for TRANSIENT empty completions: a "
            "provider stream that finishes with zero content/thinking/tool "
            "calls (limit-suite run 21 measured this class as recurring "
            "external flakiness -- run 20 clean on the identical tree). A "
            "legitimate grading turn must not die on one flake, so this "
            "budget sits ABOVE the transport default (3) and paces with the "
            "existing exponential backoff. 0 = follow max_retries (legacy "
            "shared-budget semantics)."
        ),
    )

    stream_idle_timeout: float = Field(
        default=120.0,
        ge=0,
        validation_alias="SAGE_STREAM_IDLE_TIMEOUT",
        description=(
            "App-side stream idle watchdog, in seconds: if the model stream "
            "produces no item for this long mid-turn, the turn ends cleanly "
            "with a timeout error event. 0 disables the app-side watchdog "
            "(the LLM client keeps its own per-read timeout)."
        ),
    )

    artifact_timeout_seconds: float = Field(
        default=360.0,
        ge=0,
        validation_alias="SAGE_ARTIFACT_TIMEOUT",
        description=(
            "Server-side wall-clock budget, in seconds, for one structured "
            "artifact generation (POST /api/sessions/{id}/outputs): the "
            "request_output loop -- attempts plus repair rounds -- is bounded "
            "from the moment generation starts, mirroring the turn-path F7 "
            "wall-clock precedent. Default 360 s leaves headroom over idle-box "
            "measurements of typical figure generation (up to ~230 s at 66de498) "
            "for provider contention; the #91 stall-bound invariant is unchanged "
            "-- only the threshold moved. On overrun the request ends with a "
            "retryable model_output error carrying issue_code "
            "generation_timeout. 0 disables the bound."
        ),
    )

    host: str = "0.0.0.0"
    port: int = 8000

    data_dir: Path = Path.home() / ".local" / "share" / "sage"

    max_upload_mb: int = 30
    max_total_mb: int = 500
    chunk_chars: int = 1500
    chunk_overlap: int = 200
    context_chunk_budget: int = 8

    watch_dirs: list[str] = Field(
        default_factory=list, validation_alias="SAGE_WATCH_DIRS"
    )
    watch_scan_seconds: int = Field(
        default=300, validation_alias="SAGE_WATCH_SCAN_SECONDS"
    )

    @model_validator(mode="after")
    def _normalize_urls(self):
        raw = (self.api_url or "").strip()
        if raw:
            parsed = urlparse(raw)
            host = (parsed.hostname or "").lower()
            path = parsed.path or ""
            stripped = path.rstrip("/")
            if host == "ollama.com" and stripped == "":
                base = raw.rstrip("/")
                if not base.lower().endswith("/v1"):
                    self.api_url = base + "/v1"
                else:
                    self.api_url = base
            else:
                if raw.endswith("/") and not raw.rstrip("/").lower().endswith("/v1"):
                    self.api_url = raw.rstrip("/")
                elif raw.endswith("/") and raw.rstrip("/").lower().endswith("/v1"):
                    self.api_url = raw.rstrip("/")
                else:
                    self.api_url = raw
        if self.searxng_url:
            self.searxng_url = self.searxng_url.strip().rstrip("/")
        # strip the password so a trailing newline or space in the env var
        # (common when set through a docker ui) can't break login.
        if self.sage_password:
            self.sage_password = self.sage_password.strip()
        return self

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sage.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def validation_problems(settings: Settings) -> list[str]:
    problems: list[str] = []

    key = (settings.api_key or "").strip()
    if not key:
        msg = "API_KEY is not set. Copy .env.example to .env and fill it in."
        parsed = urlparse(settings.api_url.strip())
        if (parsed.hostname or "").lower() == "ollama.com":
            msg += " Get a key at https://ollama.com/settings/keys."
        problems.append(msg)
    elif key == PLACEHOLDER_KEY:
        problems.append(
            "API_KEY still has the placeholder value; replace it with "
            "your key from https://ollama.com/settings/keys."
        )

    url = settings.api_url.strip()
    parsed = urlparse(url)
    if not url:
        problems.append("API_URL is empty.")
    elif parsed.scheme not in ("http", "https") or not parsed.netloc:
        problems.append(f"API_URL is not a valid http(s) URL: {url!r}")

    # an empty MODEL reaches the ollama client as model="", which its pydantic
    # ChatRequest rejects with an inscrutable ValidationError on every chat
    if not (getattr(settings, "model", "") or "").strip():
        problems.append("MODEL is empty. Set it in .env (e.g. MODEL=llama3.1:8b).")

    return problems