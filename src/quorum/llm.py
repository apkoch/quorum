"""Model clients. The orchestrator needs one call: messages and tools in; text or tool calls,
and token usage, out."""

import json
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]
    id: str = ""


@dataclass(frozen=True)
class Reply:
    text: str
    usage: Usage
    tool_calls: tuple[ToolCall, ...] = ()


class Model(Protocol):
    name: str

    def complete(
        self, messages: list[Message], max_tokens: int, tools: list[dict] | None = None
    ) -> Reply: ...


class MalformedReply(Exception):
    pass


def estimate_tokens(text: str) -> int:
    """A deliberately high estimate (code runs nearer 3 characters a token than 4)."""
    return len(text) // 3 + 1


def assistant_turn(reply: Reply) -> Message:
    """The reply as it goes back into the conversation, tool calls included."""
    return {
        "role": "assistant",
        "content": reply.text or None,
        "tool_calls": [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
            }
            for c in reply.tool_calls
        ],
    }


class OpenAICompatible:
    """Any OpenAI-compatible chat completions endpoint: Together.ai, OpenRouter, vLLM, ..."""

    def __init__(self, name: str, model_id: str, base_url: str, api_key: str, timeout: int = 600):
        self.name, self.model_id, self.timeout = name, model_id, timeout
        self.base_url, self.api_key = base_url.rstrip("/"), api_key

    def complete(
        self, messages: list[Message], max_tokens: int, tools: list[dict] | None = None
    ) -> Reply:
        body: dict[str, Any] = {
            "model": self.model_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        if tools:
            body["tools"] = tools
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        message, usage = data["choices"][0]["message"], data.get("usage") or {}
        calls = []
        for raw in message.get("tool_calls") or []:
            try:
                arguments = json.loads(raw["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {}
            calls.append(ToolCall(raw["function"]["name"], arguments, raw.get("id", "")))
        return Reply(
            message.get("content") or "",
            Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
            tuple(calls),
        )


Step = str | tuple[ToolCall, ...]  # a final answer, or one turn of tool calls


@dataclass
class Scripted:
    """Replays canned replies in order, for tests and the offline demo.

    Usage is estimated from the text, so costs in a scripted run are in the right proportions.
    """

    name: str
    replies: list[Step]
    calls: list[list[Message]] = field(default_factory=list)

    def complete(
        self, messages: list[Message], max_tokens: int, tools: list[dict] | None = None
    ) -> Reply:
        self.calls.append(list(messages))
        if not self.replies:
            raise RuntimeError(f"{self.name}: no scripted reply left")
        step = self.replies.pop(0)
        if isinstance(step, tuple) and not tools:
            raise RuntimeError(f"{self.name}: scripted a tool call where no tools were offered")
        sent = json.dumps(messages)
        if isinstance(step, str):
            return Reply(step, Usage(estimate_tokens(sent), estimate_tokens(step)))
        calls = tuple(
            ToolCall(c.name, c.arguments, f"{self.name}-{len(self.calls)}-{i}")
            for i, c in enumerate(step)
        )
        out = estimate_tokens(json.dumps([c.arguments for c in calls]))
        return Reply("", Usage(estimate_tokens(sent), out), calls)


FENCE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.S)


def extract_json(text: str) -> dict:
    """The JSON object in a reply, fenced or bare."""
    candidates = FENCE.findall(text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise MalformedReply("no JSON object in the reply")
