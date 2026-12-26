"""Run several candidates from one starting point and keep the best.

Every candidate gets its own fork of the same snapshot (or the same source
directory), its own staged run and its own journal entries. When all have
finished, each is scored: did the check command pass, did the agent report
success, how many irreversible actions and how many actions in all did it
take, how long did it run. The best run is kept as a staged run, ready to
preview with `diff` and land with `apply`; the others are marked discarded
and their snapshots and staged copies are deleted.

Nothing a losing candidate did reaches the source directory or the
database: candidates run staged, so losing is free.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from saferun.agent import AgentLoop
from saferun.agent.providers import Provider
from saferun.journal import Journal
from saferun.policy import Policy
from saferun.runtime import RunContext, RunOptions
from saferun.sandbox import SandboxConfig, SnapshotRef
from saferun.secrets import SecretBroker


@dataclass
class Candidate:
    name: str
    provider: Callable[[], Provider]
    """Called once per race to get a fresh provider; scripted providers keep state."""


@dataclass
class Outcome:
    name: str
    run_id: str
    status: str
    steps: int
    actions: int
    irreversible: int
    check_ok: bool | None
    duration_s: float
    summary: str = ""
    error: str | None = None

    @property
    def passed(self) -> bool:
        if self.check_ok is not None:
            return self.check_ok
        return self.status == "succeeded"

    def score(self) -> tuple[Any, ...]:
        """Higher is better: passed, reported success, fewer irreversible actions,
        fewer actions, less time."""
        return (
            self.passed,
            self.status == "succeeded",
            -self.irreversible,
            -self.actions,
            -self.duration_s,
        )


@dataclass
class RaceResult:
    task: str
    outcomes: list[Outcome]
    winner: Outcome | None
    wall_s: float
    extra: dict[str, Any] = field(default_factory=dict)

    def text(self) -> str:
        lines = [f"race: {len(self.outcomes)} candidates in {self.wall_s:.2f}s"]
        for o in sorted(self.outcomes, key=lambda o: o.score(), reverse=True):
            mark = "kept" if self.winner is o else "discarded"
            check = (
                "" if o.check_ok is None else (" check passed" if o.check_ok else " check failed")
            )
            lines.append(
                f"  {o.name:<16} {o.run_id}  {o.status:<9}{check}  {o.actions} actions,"
                f" {o.irreversible} irreversible, {o.duration_s:.2f}s  [{mark}]"
            )
        if self.winner is None:
            lines.append("no candidate passed; nothing kept")
        else:
            lines.append(
                f"kept {self.winner.run_id} ({self.winner.name}); preview with `saferun diff"
                f" {self.winner.run_id}`, land with `saferun apply {self.winner.run_id}`"
            )
        return "\n".join(lines)


def race(
    home: Path,
    config: SandboxConfig,
    candidates: list[Candidate],
    task: str,
    *,
    snapshot: SnapshotRef | None = None,
    source_dir: Path | None = None,
    db_path: Path | None = None,
    check: str | list[str] | None = None,
    parent_run: str | None = None,
    broker: Callable[[], SecretBroker | None] = SecretBroker,
    parallel: bool = True,
    max_steps: int = 30,
    policy: Policy | None = None,
) -> RaceResult:
    if not candidates:
        raise ValueError("a race needs at least one candidate")
    started = time.perf_counter()

    def attempt(cand: Candidate) -> tuple[Outcome, RunContext]:
        t0 = time.perf_counter()
        options = RunOptions(
            task=task,
            source_dir=source_dir,
            db_path=db_path,
            staged=True,
            parent_run=parent_run,
            snapshot=snapshot,
            meta={"race": task, "candidate": cand.name},
            policy=policy or Policy(),
        )
        ctx = RunContext(home, config, options, broker=broker()).open()
        error: str | None = None
        check_ok: bool | None = None
        try:
            result = AgentLoop(ctx, cand.provider(), max_steps=max_steps).run(task)
            status, summary, steps = result.status, result.summary, result.steps
            if check is not None and ctx.sandbox is not None:
                text = ctx.run_command(check)
                check_ok = text.startswith("exit code 0")
        except Exception as exc:  # noqa: BLE001 - one candidate failing must not end the race
            status, summary, steps = "error", "", 0
            error = f"{type(exc).__name__}: {exc}"
        finally:
            ctx.close(status)
        entries = ctx.journal.entries(ctx.run_id)
        outcome = Outcome(
            name=cand.name,
            run_id=ctx.run_id,
            status=status,
            steps=steps,
            actions=len(entries),
            irreversible=sum(1 for e in entries if not e.reversible),
            check_ok=check_ok,
            duration_s=time.perf_counter() - t0,
            summary=summary,
            error=error,
        )
        ctx.journal.update_meta(
            ctx.run_id,
            race_check=check_ok,
            race_passed=outcome.passed,
            race_duration_s=outcome.duration_s,
            race_error=error,
        )
        return outcome, ctx

    if parallel and len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
            finished = list(pool.map(attempt, candidates))
    else:
        finished = [attempt(c) for c in candidates]

    outcomes = [o for o, _ in finished]
    best = max(outcomes, key=lambda o: o.score())
    winner = best if best.passed else None
    journal = Journal(home)
    for outcome, ctx in finished:
        if outcome is winner:
            journal.update_meta(outcome.run_id, race_winner=True)
            continue
        discard(journal, ctx, outcome.run_id)
    return RaceResult(task, outcomes, winner, time.perf_counter() - started)


def discard(journal: Journal, ctx: RunContext, run_id: str) -> None:
    """A losing candidate keeps its journal (what it did is still worth
    reading) and loses its snapshot and staged database copy."""
    if ctx.sandbox is not None:
        ctx.sandbox.remove_snapshots()
    stage = journal.home / "stage" / run_id
    if stage.exists():
        import shutil

        shutil.rmtree(stage, ignore_errors=True)
    journal.set_status(run_id, "discarded")
    journal.update_meta(run_id, race_winner=False)
