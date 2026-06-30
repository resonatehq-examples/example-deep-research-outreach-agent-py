"""The TOOLS worker — the agent's computer, exposed as durable RPCs.

Run this in its own terminal. It connects to the Resonate server, joins the
"tools" group, and registers one durable function per tool. It then waits for
work: when the agent dispatches `rpc("run_bash", ...)` with target="tools", the
server hands the task to this worker, it runs the command, and settles the
durable promise with the result.

Each function below is a thin durable wrapper over a helper in `toolbox.py`. The
wrapper takes a Resonate `Context` as its first argument (required for every
registered function) and is a *leaf*: it performs a side effect and does no
further `ctx.run`/`ctx.rpc`, so Resonate will transparently retry it on a
transient failure (e.g. a flaky command) without re-running anything else.

NOTE: the `Resonate` client is created INSIDE the async entry point. In the SDK
it must be constructed within a running event loop, so we register the functions
there too (rather than with module-level `@resonate.register` decorators).

    resonate dev                       # terminal 1: the server
    uv run tools-worker                # terminal 2: this worker
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from resonate.resonate import Resonate

from . import toolbox
from .shared import RESONATE_URL, TOOLS_GROUP, WORKSPACE

if TYPE_CHECKING:
    from resonate.context import Context


# --- The durable tool functions (registered by NAME on the tools group) -----
#
# The agent calls these by name (not by importing them), so they only need to
# exist on this worker. Each is a leaf: a side effect + a JSON-able result.


async def run_bash(ctx: "Context", command: str, timeout_seconds: int = 60) -> dict[str, Any]:
    return await toolbox.run_bash(command, timeout_seconds)


async def web_search(ctx: "Context", query: str) -> dict[str, Any]:
    return await toolbox.web_search(query)


async def save_profile(
    ctx: "Context",
    org_id: str,
    name: str,
    category: str | None = None,
    website: str | None = None,
    emails: list[str] | None = None,
    phones: list[str] | None = None,
    notes: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    return await toolbox.save_profile(
        org_id, name, category, website, emails, phones, notes, status
    )


async def list_profiles(ctx: "Context") -> list[dict[str, Any]]:
    return await toolbox.list_profiles()


async def read_profile(ctx: "Context", org_id: str) -> dict[str, Any]:
    return await toolbox.read_profile(org_id)


async def record_outreach(
    ctx: "Context", org_id: str, channel: str, message: str
) -> dict[str, Any]:
    return await toolbox.record_outreach(org_id, channel, message)


TOOL_FUNCTIONS = [
    run_bash,
    web_search,
    save_profile,
    list_profiles,
    read_profile,
    record_outreach,
]


async def _run() -> None:
    toolbox.ensure_workspace()

    # Construct the client inside the running loop, then register every tool.
    resonate = Resonate(url=RESONATE_URL, group=TOOLS_GROUP)
    for fn in TOOL_FUNCTIONS:
        resonate.register(fn)

    print(f"[tools] computer online. workspace = {WORKSPACE}")
    print(f"[tools] joined group {TOOLS_GROUP!r}; waiting for tool calls...")
    print("[tools] registered: " + ", ".join(fn.__name__ for fn in TOOL_FUNCTIONS))
    try:
        await asyncio.Event().wait()  # serve forever
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n[tools] shutting down...")
    finally:
        await resonate.stop()


def main() -> None:
    """Console-script entry point (sync wrapper around the async worker)."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
