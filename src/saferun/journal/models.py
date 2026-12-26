"""Journal entries. Every action has a kind, a step, and a reversibility flag."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

Kind = Literal["file", "network", "db"]


@dataclass
class FileAction:
    path: str
    op: Literal["create", "modify", "delete", "mkdir", "rmdir"]
    before_hash: str | None = None
    after_hash: str | None = None
    kind: str = field(default="file", init=False)

    def summary(self) -> str:
        return f"{self.op} {self.path}"


@dataclass
class NetworkAction:
    method: str
    host: str
    path: str
    request_hash: str
    status: int | None
    service: str | None = None
    kind: str = field(default="network", init=False)

    def summary(self) -> str:
        where = f"{self.service}:" if self.service else ""
        return f"{self.method} {where}{self.host}{self.path} -> {self.status}"


@dataclass
class DbAction:
    database: str
    statement: str
    params: list[Any] | dict[str, Any] | None
    op: str
    table: str | None
    rows_affected: int
    compensation: list[dict[str, Any]]
    """Statements that undo this one, applied in list order ({"sql", "params"})."""
    kind: str = field(default="db", init=False)

    def summary(self) -> str:
        head = " ".join(self.statement.split())
        if len(head) > 70:
            head = head[:67] + "..."
        return f"{self.database}: {head}"


Action = FileAction | NetworkAction | DbAction


@dataclass
class Entry:
    """A recorded action with its journal metadata."""

    id: int
    run_id: str
    step: int
    seq: int
    ts: str
    reversible: bool
    reason: str
    action: Action
    undone_at: str | None = None

    @property
    def kind(self) -> str:
        return self.action.kind


def action_to_dict(action: Action) -> dict[str, Any]:
    data = asdict(action)
    data["kind"] = action.kind
    return data


def action_from_dict(data: dict[str, Any]) -> Action:
    data = dict(data)
    kind = data.pop("kind")
    if kind == "file":
        return FileAction(**data)
    if kind == "network":
        return NetworkAction(**data)
    if kind == "db":
        return DbAction(**data)
    raise ValueError(f"unknown action kind {kind!r}")
