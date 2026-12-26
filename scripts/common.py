"""Shared bits for the measurement scripts: environment record and result writing."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).resolve().parent.parent / "results"


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, check=False
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def environment(backend: str) -> dict[str, Any]:
    env: dict[str, Any] = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "saferun_commit": _run(["git", "rev-parse", "--short", "HEAD"]),
        "backend": backend,
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if backend == "docker":
        env["docker_server"] = _run(["docker", "version", "--format", "{{.Server.Version}}"])
        env["docker_os"] = _run(
            ["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]
        )
    if backend == "firecracker":
        fc = os.environ.get("SAFERUN_FC_BIN", "firecracker")
        env["firecracker"] = _run([fc, "--version"]).splitlines()[:1]
        env["kernel"] = os.environ.get("SAFERUN_FC_KERNEL")
    return env


def write_result(name: str, payload: dict[str, Any]) -> Path:
    """Write results/<backend>/<name>.json. SAFERUN_RESULTS_DIR picks another
    folder name, e.g. docker-windows for a Docker Desktop run on this laptop."""
    backend = str(payload.get("environment", {}).get("backend", "unknown"))
    folder = RESULTS / os.environ.get("SAFERUN_RESULTS_DIR", backend)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path
