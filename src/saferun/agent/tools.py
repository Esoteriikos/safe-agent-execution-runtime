"""Tools the agent can call. Every one of them goes through the journal."""

from __future__ import annotations

import json
from typing import Any

from saferun.runtime import RunContext


def tool_schemas() -> list[dict[str, Any]]:
    def fn(
        name: str, description: str, props: dict[str, Any], required: list[str]
    ) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": props, "required": required},
            },
        }

    s = {"type": "string"}
    return [
        fn("list_files", "List every file in the workspace.", {}, []),
        fn("read_file", "Read a text file.", {"path": s}, ["path"]),
        fn(
            "write_file",
            "Create or overwrite a file.",
            {"path": s, "content": s},
            ["path", "content"],
        ),
        fn("append_file", "Append to a file.", {"path": s, "content": s}, ["path", "content"]),
        fn("delete_file", "Delete a file or empty directory.", {"path": s}, ["path"]),
        fn("make_dir", "Create a directory.", {"path": s}, ["path"]),
        fn("move_file", "Move or rename a file.", {"src": s, "dst": s}, ["src", "dst"]),
        fn("run_command", "Run a shell command in the workspace.", {"command": s}, ["command"]),
        fn(
            "db_execute",
            "Run one SQL statement on the run's database.",
            {"sql": s, "params": {"type": "array", "items": {}}},
            ["sql"],
        ),
        fn(
            "send_request",
            "Call a named external service; the credential is attached outside the sandbox.",
            {"service": s, "method": s, "path": s, "body": s},
            ["service", "method", "path"],
        ),
        fn(
            "finish",
            "Stop. Say whether the task succeeded.",
            {"success": {"type": "boolean"}, "summary": s},
            ["success", "summary"],
        ),
    ]


class ToolError(Exception):
    pass


def dispatch(ctx: RunContext, name: str, args: dict[str, Any]) -> str:
    assert ctx.files is not None and ctx.sandbox is not None
    f = ctx.files
    try:
        if name == "list_files":
            return "\n".join(f.list_files()) or "(empty)"
        if name == "read_file":
            return f.read_file(args["path"])
        if name == "write_file":
            return f.write_file(args["path"], args.get("content", ""))
        if name == "append_file":
            return f.append_file(args["path"], args.get("content", ""))
        if name == "delete_file":
            return f.delete_file(args["path"])
        if name == "make_dir":
            return f.make_dir(args["path"])
        if name == "move_file":
            return f.move_file(args["src"], args["dst"])
        if name == "run_command":
            return ctx.run_command(args["command"])
        if name == "db_execute":
            if ctx.db is None:
                raise ToolError("this run has no database; start it with --db")
            cur = ctx.db.execute(args["sql"], args.get("params") or [])
            rows = cur.fetchall() if cur.description else []
            ctx.db.commit()
            return json.dumps({"rows": rows, "rowcount": cur.rowcount})
        if name == "send_request":
            if ctx.broker is None:
                raise ToolError("no secret broker configured")
            resp = ctx.broker.send(args["service"], args["method"], args["path"], args.get("body"))
            return json.dumps({"status": resp.status, "body": resp.body[:4000]})
        if name == "finish":
            return "finished"
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001 - the model gets the error as text
        return ctx.redact(f"error: {type(exc).__name__}: {exc}")
    raise ToolError(f"unknown tool {name}")
