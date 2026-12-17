from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

MessageRole = Literal["system", "user", "assistant", "tool"]

FinishReason = Literal["stop", "tool_calls", "length", "error"]

TOOL_STATUS_ARGUMENT = "status"
TOOL_STATUS_PARAMETER = {
    "type": "string",
    "description": (
        "A concise natural user-facing description of what the assistant is doing before "
        "this tool runs. Write it in the assistant's current style without hidden reasoning."
    ),
}


def tool_parameters_with_status(parameters: dict[str, Any] | None) -> dict[str, Any]:
    result = dict(parameters or {"type": "object", "properties": {}})
    properties = result.get("properties")
    result["properties"] = dict(properties) if isinstance(properties, dict) else {}
    result["properties"][TOOL_STATUS_ARGUMENT] = dict(TOOL_STATUS_PARAMETER)
    required = result.get("required")
    required_values = list(required) if isinstance(required, list) else []
    if TOOL_STATUS_ARGUMENT not in required_values:
        required_values.append(TOOL_STATUS_ARGUMENT)
    result["required"] = required_values
    return result


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMMessage:
    role: MessageRole
    content: str = ""
    thinking: str = ""
    images: list[str] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None


@dataclass
class ToolSchema:
    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMUsage:
    model: str | None = None
    total_duration_ns: int | None = None
    load_duration_ns: int | None = None
    prompt_eval_count: int | None = None
    prompt_eval_duration_ns: int | None = None
    eval_count: int | None = None
    eval_duration_ns: int | None = None
    logprobs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def output_tokens_per_sec(self) -> float | None:
        if self.eval_count is None or not self.eval_duration_ns:
            return None
        return round(self.eval_count / (self.eval_duration_ns / 1_000_000_000), 2)

    @property
    def prompt_tokens_per_sec(self) -> float | None:
        if self.prompt_eval_count is None or not self.prompt_eval_duration_ns:
            return None
        return round(self.prompt_eval_count / (self.prompt_eval_duration_ns / 1_000_000_000), 2)


@dataclass
class StreamChunk:
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    done: bool = False
    reset: bool = False
    finish_reason: FinishReason | None = None
    usage: LLMUsage | None = None
    raw: dict[str, Any] | None = None


@dataclass
class LLMResponse:
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: FinishReason | None = None
    done: bool = True
    usage: LLMUsage | None = None


class LLMClient(ABC):
    @abstractmethod
    def chat_stream(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSchema] | None = None,
        model: str | None = None,
        images: list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        raise NotImplementedError

    @abstractmethod
    async def check_connection(self) -> bool:
        raise NotImplementedError

    async def close(self) -> None:
        return None

    @staticmethod
    def build_tool_schemas(tools: list[ToolSchema]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool_parameters_with_status(tool.parameters),
                },
            }
            for tool in tools
        ]

