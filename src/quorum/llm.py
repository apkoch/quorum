"""Model clients. The orchestrator needs one call: messages in, text and token usage out."""

import json
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

Message = dict[str, str]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Reply:
    text: str
    usage: Usage


class Model(Protocol):
    name: str

    def complete(self, messages: list[Message], max_tokens: int) -> Reply: ...


class MalformedReply(Exception):
    pass


def estimate_tokens(text: str) -> int:
    """A deliberately high estimate (code runs nearer 3 characters a token than 4)."""
    return len(text) // 3 + 1


class OpenAICompatible:
    """Any OpenAI-compatible chat completions endpoint: Together.ai, OpenRouter, vLLM, ..."""

    def __init__(self, name: str, model_id: str, base_url: str, api_key: str, timeout: int = 600):
        self.name, self.model_id, self.timeout = name, model_id, timeout
        self.base_url, self.api_key = base_url.rstrip("/"), api_key

    def complete(self, messages: list[Message], max_tokens: int) -> Reply:
        body = {
            "model": self.model_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        usage = data.get("usage") or {}
        return Reply(
            data["choices"][0]["message"].get("content") or "",
            Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
        )


@dataclass
class Scripted:
    """Replays canned replies in order, for tests and the offline demo.

    Usage is estimated from the text, so costs in a scripted run are in the right proportions.
    """

    name: str
    replies: list[str]
    calls: list[list[Message]] = field(default_factory=list)

    def complete(self, messages: list[Message], max_tokens: int) -> Reply:
        self.calls.append(messages)
        if not self.replies:
            raise RuntimeError(f"{self.name}: no scripted reply left")
        text = self.replies.pop(0)
        sent = "".join(m["content"] for m in messages)
        return Reply(text, Usage(estimate_tokens(sent), estimate_tokens(text)))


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
