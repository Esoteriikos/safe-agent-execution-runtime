"""Rules for what an agent may do.

A policy says which commands may run, which services and hosts may be
called, and what happens when an action cannot be undone: let it through,
let it through with a warning in the tool result and the journal, or
refuse it. A refused action is journaled as a `denied:<tool>` step so the
review shows what the agent tried.

Policies load from JSON or TOML. Every field is optional; the default
policy allows any command but a short list of destructive ones, any service
and host, and warns on irreversible actions.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

IRREVERSIBLE_MODES = ("allow", "warn", "block")

# Commands no agent task needs and no undo covers: wiping the root, making
# filesystems, writing block devices, piping downloads into a shell,
# halting the machine.
DEFAULT_BLOCKED_COMMANDS = [
    r"\brm\s+(?:-\w*[rR]\w*\s+)+(?:-\w+\s+)*/+(?:\s|$|\*)",
    r"\bmkfs(?:\.\w+)?\b",
    r"\bdd\b.*\bof=/dev/",
    r">\s*/dev/(?:sd|nvme|vd|hd)",
    r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
    r"\b(?:shutdown|reboot|halt|poweroff)\b",
]


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    warning: str = ""

    @property
    def text(self) -> str:
        return self.reason or self.warning


@dataclass
class Policy:
    allowed_commands: list[str] | None = None
    """Regular expressions; a command must match one of them. None allows any."""
    blocked_commands: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_COMMANDS))
    """Regular expressions; a command matching any of them is refused."""
    allowed_services: list[str] | None = None
    """Broker service names the agent may call. None allows every configured service."""
    allowed_hosts: list[str] | None = None
    """Host patterns (fnmatch, e.g. "*.github.com") for services and the proxy. None allows any."""
    irreversible: str = "warn"
    """What to do with an action that cannot be undone: allow, warn or block."""

    def __post_init__(self) -> None:
        if self.irreversible not in IRREVERSIBLE_MODES:
            raise ValueError(f"irreversible must be one of {IRREVERSIBLE_MODES}")
        for pattern in [*(self.allowed_commands or []), *self.blocked_commands]:
            re.compile(pattern)

    # ----- loading ----------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Policy:
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown policy keys: {unknown}; known: {sorted(known)}")
        return cls(**data)

    @classmethod
    def load(cls, path: str | Path) -> Policy:
        p = Path(path)
        raw = p.read_bytes()
        data = tomllib.loads(raw.decode()) if p.suffix == ".toml" else json.loads(raw)
        return cls.from_dict(data)

    @classmethod
    def from_env(cls) -> Policy:
        """The policy named by SAFERUN_POLICY, else the default."""
        path = os.environ.get("SAFERUN_POLICY")
        return cls.load(path) if path else cls()

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    # ----- checks -----------------------------------------------------
    def check_command(self, command: str | list[str]) -> Decision:
        text = command if isinstance(command, str) else " ".join(command)
        for pattern in self.blocked_commands:
            if re.search(pattern, text):
                return Decision(False, f"command matches blocked pattern {pattern!r}")
        if self.allowed_commands is not None and not any(
            re.search(p, text) for p in self.allowed_commands
        ):
            return Decision(False, "command matches no allowed pattern")
        return Decision(True)

    def check_host(self, host: str) -> Decision:
        if self.allowed_hosts is None:
            return Decision(True)
        bare = host.split(":", 1)[0].lower()
        if any(fnmatch(bare, p.lower()) for p in self.allowed_hosts):
            return Decision(True)
        return Decision(False, f"host {bare} is not in allowed_hosts")

    def check_service(self, service: str, host: str | None = None) -> Decision:
        if self.allowed_services is not None and service not in self.allowed_services:
            return Decision(False, f"service {service} is not in allowed_services")
        return self.check_host(host) if host else Decision(True)

    def check_irreversible(self, what: str, reason: str | None) -> Decision:
        """`reason` is None when the action can be undone."""
        if not reason or self.irreversible == "allow":
            return Decision(True)
        text = f"{what} cannot be undone: {reason}"
        if self.irreversible == "block":
            return Decision(False, f"refused, {text}")
        return Decision(True, warning=f"warning: {text}")


def host_allowed(host: str, patterns: set[str] | list[str] | None) -> bool:
    if patterns is None:
        return True
    bare = host.split(":", 1)[0].lower()
    return any(fnmatch(bare, p.lower()) for p in patterns)
