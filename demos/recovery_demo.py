"""Crash-recovery demo: a new session does NOT repeat completed steps.

This is the exact concern Jacob hit ("steps repeat when a new session comes
alive"). Resonate's whole job is to make that impossible. This script proves it
with no Claude cost, using the same orchestrator/leaf shape as the real agent.

It runs a 4-step durable pipeline and deliberately kills the worker process in
the MIDDLE (after step 2, via `os._exit` — a hard crash, like SIGKILL). You run
the script twice:

    rm -rf recovery-demo-state          # start clean
    uv run python demos/recovery_demo.py   # session 1: runs step 1, 2, then DIES
    uv run python demos/recovery_demo.py   # session 2: RESUMES, runs step 3, 4

Each `step` leaf appends one line to `steps-actually-executed.log` every time
its body really runs. After the second session finishes, that file contains
each step EXACTLY ONCE — and the lines for steps 1-2 carry session 1's PID,
steps 3-4 carry session 2's PID. Completed work was loaded from the durable
promise store, not re-executed across the new session.

Why it works: every `await ctx.run(...)` is a durable promise. When session 2
re-executes `pipeline` from the top, the promises for steps 1 and 2 are already
settled, so `ctx.run` returns their cached results and the leaf bodies never
run. Only the unfinished tail runs in the new process.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from resonate.resonate import Resonate

if TYPE_CHECKING:
    from resonate.context import Context

URL = os.environ.get("RESONATE_URL", "http://localhost:8001")
GROUP = "recovery-demo"

STATE = Path("./recovery-demo-state").resolve()
EVIDENCE = STATE / "steps-actually-executed.log"   # one line per REAL body execution
CRASH_MARKER = STATE / "crash-happened.marker"     # makes the crash happen exactly once
ID_FILE = STATE / "workflow-id"                    # shares one id across the two sessions


def workflow_id() -> str:
    # Resumption requires session 2 to use the SAME id session 1 used — that's
    # how it reattaches instead of starting fresh. But a *new* demo attempt needs
    # a *new* id (a completed id would just return its cached result — exactly
    # what dedup is for). So we mint one id per attempt and persist it in the
    # state dir: `rm -rf recovery-demo-state` => fresh id => repeatable demo.
    if ID_FILE.exists():
        return ID_FILE.read_text().strip()
    new_id = f"recovery-demo-{uuid.uuid4().hex[:12]}"
    ID_FILE.write_text(new_id)
    return new_id


# --- Leaves (each settles once; its body runs once per durable promise) ------


async def step(ctx: "Context", n: int) -> int:
    # The observable side effect: a line is written ONLY when this body really
    # executes. On resume, a settled step returns its cached result and this
    # never runs again — so this file can never contain a duplicate of a
    # completed step.
    with EVIDENCE.open("a") as f:
        f.write(f"pid={os.getpid()} step{n}\n")
    print(f"  [pid {os.getpid()}] executed step {n}")
    return n


async def crash_once(ctx: "Context") -> str:
    # Simulate a worker dying mid-workflow — exactly once. First run: hard-exit
    # the process. Because this promise never settles, Resonate re-runs this
    # leaf when a new worker resumes; the marker now exists, so it returns
    # normally and the pipeline continues.
    if CRASH_MARKER.exists():
        print(f"  [pid {os.getpid()}] crash_once: marker present -> continuing (no crash)")
        return "resumed"
    CRASH_MARKER.write_text("crashed once\n")
    print(f"  [pid {os.getpid()}] crash_once: SIMULATING WORKER DEATH (os._exit) <<<<<<")
    sys.stdout.flush()
    os._exit(1)


# --- Orchestrator (replays from the top on resume; pure sequencing only) -----


async def pipeline(ctx: "Context") -> dict[str, Any]:
    a = await ctx.run(step, 1)
    b = await ctx.run(step, 2)
    await ctx.run(crash_once)        # <-- session 1 dies here
    c = await ctx.run(step, 3)       # <-- only these run in session 2
    d = await ctx.run(step, 4)
    return {"steps": [a, b, c, d]}


async def main() -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    resuming = CRASH_MARKER.exists()
    banner = "RESUMING after crash" if resuming else "FRESH start"
    wid = workflow_id()
    print(f"=== session pid {os.getpid()} ({banner}) — workflow id {wid} ===")

    resonate = Resonate(url=URL, group=GROUP)
    resonate.register(step)
    resonate.register(crash_once)
    resonate.register(pipeline)
    try:
        handle = resonate.run(wid, pipeline)
        result = await handle.result()
        print(f"=== pipeline COMPLETE: {result} ===")
    finally:
        await resonate.stop()


if __name__ == "__main__":
    asyncio.run(main())
