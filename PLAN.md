# Plan: safe-agent-execution-runtime

From the roadmap in `Github_Updates/github-roadmap.md`. Standards in `Github_Updates/projects/STANDARDS.md`.

### System B: `safe-agent-execution-runtime`

**Question:** can an agent try something, fail, and leave no damage behind?

**Parts:** microVM sandbox manager, action journal, undo engine, secret broker, review web app.

| Level | Features |
|---|---|
| 1 Works | Start, pause and fork a sandbox; journal of file, network and database actions |
| 2 Measured | Undo a whole run or one step; secrets injected outside the sandbox; time and memory per fork |
| 3 Hard part | Safe forking (fresh identity and random state); preview of changes before they apply; run several forks and keep the best |
| 4 Proven | Rules for allowed sites and commands; replay a failed run in the browser; escape and leak tests; warnings for actions that cannot be undone |

- **Hard problem:** undoing changes across systems that have no shared transaction.
- **Baseline:** containers for isolation, started fresh for each attempt.
- **Done when:** a test suite of failing runs is fully reverted, or each exception is listed, and no secret is readable inside the sandbox.
- **Needs:** Linux with KVM. No GPU.
