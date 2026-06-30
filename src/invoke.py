"""Launch the durable agent.

This is a *dispatcher*: a Resonate client that creates the durable invocation on
the server and hands it to the agent group. It registers no functions of its own
— it just kicks `research_agent` off by name + target, then waits for the result
(or, with max_cycles=0, blocks while the agent runs forever — Ctrl-C to detach;
the agent keeps running in its own worker).

Because the invocation id is fixed ("research-agent"), launching twice does NOT
start a second agent — Resonate deduplicates on the id and you reattach to the
already-running one. That's the durability guarantee: one logical agent, exactly
once, regardless of how many times you (re)start workers or call invoke.

    uv run invoke                 # default: 3 cycles, then prints the summary
    uv run invoke --cycles 0      # run forever (production mode); Ctrl-C detaches
    uv run invoke --cycles 5
"""

from __future__ import annotations

import asyncio
import sys

from resonate.resonate import Resonate

from .shared import AGENT_GROUP, RESONATE_URL

AGENT_ID = "research-agent"  # stable id => one logical agent, deduplicated


def _parse_cycles(argv: list[str]) -> int:
    for i, arg in enumerate(argv):
        if arg == "--cycles" and i + 1 < len(argv):
            return int(argv[i + 1])
        if arg.startswith("--cycles="):
            return int(arg.split("=", 1)[1])
    return 3  # finite by default so the demo completes and prints a summary


async def _run() -> None:
    max_cycles = _parse_cycles(sys.argv[1:])
    dispatcher = Resonate(url=RESONATE_URL)  # default group; dispatches only

    print(f"[invoke] launching {AGENT_ID!r} on group {AGENT_GROUP!r} "
          f"(max_cycles={max_cycles or 'infinite'})")
    print(f"[invoke] inspect the live call graph any time with:  resonate tree {AGENT_ID}")

    try:
        # Dispatch by name + target to the agent group. Returns a handle once the
        # durable promise exists; .result() awaits the final outcome.
        handle = dispatcher.options(target=AGENT_GROUP).rpc(
            AGENT_ID, "research_agent", max_cycles
        )
        result = await handle.result()
        print("\n[invoke] agent finished:")
        print(f"  cycles completed: {result['cycles_completed']}")
        for line in result["summaries"]:
            print(f"  - {line}")
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n[invoke] detaching — the agent keeps running in its worker.")
    finally:
        await dispatcher.stop()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
