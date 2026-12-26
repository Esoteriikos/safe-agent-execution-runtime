"""Fresh identity for a forked sandbox.

A sandbox restored from a snapshot is a byte-for-byte copy of the original:
same hostname, same machine id, same clock, same random state in every
process that was running. Two forks of one snapshot would therefore make
the same "random" choices and present the same identity to anything they
talk to. `Identity` is the set of values a fork receives so that it is a
new machine, and `compare_forks` says which fields a group of forks still
share, which is what the tests and the measurement script check.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any

# Fields the guest `probe` op reports. `process_random` comes from the random
# state of the long-lived guest agent process, which a snapshot preserves.
PROBE_FIELDS = (
    "hostname",
    "machine_id",
    "boot_id",
    "process_random",
    "kernel_random",
    "uuid",
    "time",
)

# Fields that are the same in every fork of a snapshot when nothing is done.
# `boot_id` stays shared even after a refresh: the kernel sets it once at
# boot and does not allow it to change.
SHARED_WITHOUT_REFRESH = ("hostname", "machine_id", "process_random")
SHARED_AFTER_REFRESH = ("boot_id",)


@dataclass(frozen=True)
class Identity:
    sandbox_id: str
    hostname: str
    machine_id: str  # 32 hex digits, the format of /etc/machine-id
    seed: str  # 64 random bytes, hex; mixed into the guest's entropy pool
    time: float  # host wall clock at creation, applied to the guest clock

    @classmethod
    def fresh(cls, sandbox_id: str) -> Identity:
        return cls(
            sandbox_id=sandbox_id,
            hostname=f"saferun-{sandbox_id.split('-')[-1]}",
            machine_id=secrets.token_hex(16),
            seed=secrets.token_hex(64),
            time=time.time(),
        )

    def env(self) -> dict[str, str]:
        """Variables commands in the sandbox see, so they can tell forks apart."""
        return {
            "SAFERUN_SANDBOX_ID": self.sandbox_id,
            "SAFERUN_HOSTNAME": self.hostname,
            "SAFERUN_MACHINE_ID": self.machine_id,
        }

    def as_request(self) -> dict[str, Any]:
        """Fields of the guest agent's `identity` op."""
        return {
            "hostname": self.hostname,
            "machine_id": self.machine_id,
            "seed": self.seed,
            "time": self.time,
            "env": self.env(),
        }


def shared_fields(
    probes: list[dict[str, Any]], fields: tuple[str, ...] = PROBE_FIELDS
) -> list[str]:
    """Fields that hold the same value in every probe. `time` counts as shared
    when the probes agree to the second, which identical restored clocks do."""
    if len(probes) < 2:
        return []
    out: list[str] = []
    for name in fields:
        values = [p.get(name) for p in probes]
        if any(v is None for v in values):
            continue
        if name == "time":
            same = max(float(v) for v in values) - min(float(v) for v in values) < 1.0
        else:
            same = len({str(v) for v in values}) == 1
        if same:
            out.append(name)
    return out


def clock_drift(probes: list[dict[str, Any]], host_time: float) -> list[float]:
    """Seconds between each fork's clock and the host clock, as absolute values."""
    return [abs(float(p["time"]) - host_time) for p in probes if p.get("time") is not None]


def compare_forks(probes: list[dict[str, Any]], host_time: float) -> dict[str, Any]:
    return {
        "forks": len(probes),
        "shared": shared_fields(probes),
        "clock_drift_s": clock_drift(probes, host_time),
    }
