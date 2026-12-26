"""A minimal tool-calling loop. Each tool call is one journal step."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from saferun.runtime import RunContext

from .providers import Provider
from .tools import ToolError, dispatch, tool_schemas

SYSTEM_PROMPT = (
    "You are an agent working inside a sandboxed workspace. Use the tools to do the task. "
    "Every action is journaled and can be undone. Call finish when done or when you are stuck."
)


@dataclass
class LoopResult:
    run_id: str
    status: str  # succeeded | failed | max_steps | error
    summary: str
    steps: int
    messages: list[dict[str, Any]] = field(default_factory=list)


class AgentLoop:
    def __init__(self, ctx: RunContext, provider: Provider, max_steps: int = 30) -> None:
        self.ctx = ctx
        self.provider = provider
        self.max_steps = max_steps

    def run(self, task: str) -> LoopResult:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": task},
        ]
        tools = tool_schemas()
        steps = 0
        status, summary = "max_steps", f"stopped after {self.max_steps} tool calls"
        try:
            while steps < self.max_steps:
                reply = self.provider.complete(messages, tools)
                messages.append(reply.as_message())
                if not reply.tool_calls:
                    status, summary = "succeeded", reply.content or ""
                    break
                finished = False
                for call in reply.tool_calls:
                    steps += 1
                    if call.name == "finish":
                        ok = bool(call.arguments.get("success", True))
                        status = "succeeded" if ok else "failed"
                        summary = str(call.arguments.get("summary", ""))
                        self.ctx.step("finish", summary[:120])
                        finished = True
                        result = "finished"
                    else:
                        try:
                            result = dispatch(self.ctx, call.name, call.arguments)
                        except ToolError as exc:
                            result = f"error: {exc}"
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                if finished:
                    break
        except Exception as exc:  # noqa: BLE001 - the run ends, the journal stays
            status, summary = "error", self.ctx.redact(f"{type(exc).__name__}: {exc}")
        self.ctx.journal.update_meta(self.ctx.run_id, summary=summary, provider=self.provider.name)
        return LoopResult(self.ctx.run_id, status, summary, steps, messages)
