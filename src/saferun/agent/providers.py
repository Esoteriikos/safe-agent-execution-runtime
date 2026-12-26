"""Model providers: any OpenAI-compatible chat API, and a scripted one for tests."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ModelReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def as_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in self.tool_calls
            ]
        return msg


class Provider(Protocol):
    name: str

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelReply: ...


class OpenAICompatibleProvider:
    """Chat completions with tool calling. Works with any server speaking the OpenAI API."""

    name = "openai"

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_s: float = 120,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("SAFERUN_API_BASE", "http://localhost:11434/v1")
        ).rstrip("/")
        self.model = model or os.environ.get("SAFERUN_MODEL", "qwen2.5-coder:7b")
        self.api_key = api_key or os.environ.get("SAFERUN_API_KEY", "none")
        self.timeout_s = timeout_s

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelReply:
        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"model API {exc.code}: {exc.read().decode(errors='replace')}"
            ) from exc
        return parse_openai_message(body["choices"][0]["message"])


def parse_openai_message(message: dict[str, Any]) -> ModelReply:
    calls: list[ToolCall] = []
    for raw in message.get("tool_calls") or []:
        fn = raw.get("function", {})
        args = fn.get("arguments") or "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"_raw": args}
        calls.append(
            ToolCall(raw.get("id") or f"call_{uuid.uuid4().hex[:8]}", fn.get("name", ""), args)
        )
    return ModelReply(content=message.get("content"), tool_calls=calls)


class ScriptedProvider:
    """Replays fixed steps. Each step is {"tool": name, "args": {...}} or {"say": text}."""

    name = "scripted"

    def __init__(self, steps: list[dict[str, Any]]) -> None:
        self.steps = list(steps)
        self.cursor = 0
        self.seen: list[dict[str, Any]] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelReply:
        self.seen.append(messages[-1])
        if self.cursor >= len(self.steps):
            return ModelReply(content="done")
        step = self.steps[self.cursor]
        self.cursor += 1
        if "say" in step:
            return ModelReply(content=str(step["say"]))
        return ModelReply(
            content=step.get("note"),
            tool_calls=[ToolCall(f"call_{self.cursor}", step["tool"], dict(step.get("args", {})))],
        )


def load_script(path: Path) -> tuple[str, list[dict[str, Any]]]:
    data = json.loads(Path(path).read_text())
    if isinstance(data, list):
        return "", data
    return str(data.get("task", "")), list(data["steps"])
