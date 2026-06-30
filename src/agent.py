"""The AGENT worker — the long-running agent loop, made durable by Resonate.

Run this in its own terminal. It joins the "agent" group and registers three
functions that together form a durable agent:

  research_agent  — the OUTER LOOP. Runs cycle after cycle forever, sleeping
                    durably between them. This is the "long-running agent": kill
                    the worker mid-run and restart it, and it resumes on the
                    exact cycle it was on, with no lost or repeated work.

  research_cycle  — ONE reason-and-act session. A durable agentic loop: ask
                    Claude what to do, execute the tools it asks for, feed the
                    results back, repeat until Claude is done. Each step is a
                    durable promise, so a crash mid-cycle resumes mid-cycle.

  call_claude     — a LEAF that calls the Anthropic API once. Isolated as its
                    own durable step so (a) it's retried on transient API errors
                    and (b) its result is checkpointed: on replay we never pay
                    for the same Claude call twice.

WHY THE STRUCTURE MATTERS. A Resonate workflow (research_agent / research_cycle)
re-executes from the top each time it awaits a not-yet-settled promise. That's
how it survives restarts — but it means side effects must live in LEAVES
(call_claude, and the tool RPCs), which settle exactly once and are never
re-run. The orchestrators only sequence durable promises; they hold no
un-checkpointed state.

    resonate dev            # terminal 1: the server
    uv run tools-worker     # terminal 2: the computer
    uv run agent-worker     # terminal 3: this worker
    uv run invoke           # terminal 4: launch the durable agent
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from anthropic import AsyncAnthropic
from resonate.resonate import Resonate

from .shared import (
    AGENT_GROUP,
    CYCLE_INTERVAL_SECONDS,
    MAX_TOOL_TURNS,
    MODEL,
    RESONATE_URL,
    SYSTEM_PROMPT,
    TOOLS,
    TOOLS_GROUP,
)

if TYPE_CHECKING:
    from resonate.context import Context

# .env is loaded by `shared` at import time (so its constants pick up overrides).


# The three durable functions are defined at module level as plain async
# functions. The `Resonate` client is created — and they are registered — inside
# `_run`, because the SDK requires construction within a running event loop.


# ===========================================================================
# Leaf: one call to Claude.
# ===========================================================================
#
# Pure leaf — it does a side effect (the API call) and returns a JSON-able dict.
# No ctx.run / ctx.rpc here, so Resonate treats a failure as retryable and
# re-runs ONLY this function, not the whole cycle. Its return value is persisted
# as a durable promise: on replay of the cycle, this returns the cached result
# instantly instead of calling (and paying for) Claude again.


async def call_claude(ctx: "Context", messages: list[dict], tools: list[dict]) -> dict[str, Any]:
    # Use the ASYNC Anthropic client and await it. The sync client would block
    # Resonate's event loop for the whole API round-trip (several seconds),
    # stalling heartbeats and task delivery on this worker.
    client: AsyncAnthropic = ctx.get_dependency(AsyncAnthropic)

    resp = await client.messages.create(
        model=MODEL,
        max_tokens=8192,
        system=SYSTEM_PROMPT,
        tools=tools,
        messages=messages,
    )

    # Serialize the response content blocks to plain dicts so they can (a) cross
    # the Resonate durability boundary and (b) be appended back into `messages`
    # as the assistant turn on the next iteration. The Anthropic SDK's own
    # model_dump produces API-valid content-block shapes.
    content = [block.model_dump(mode="json", exclude_none=True) for block in resp.content]

    # Log the model's decision in the leaf (settles once, never re-printed).
    for block in content:
        if block["type"] == "text" and block.get("text", "").strip():
            print(f"  [agent] {block['text'].strip()[:200]}")
        elif block["type"] == "tool_use":
            print(f"  [agent] -> calls {block['name']}({json.dumps(block['input'])[:160]})")

    return {"stop_reason": resp.stop_reason, "content": content}


# ===========================================================================
# Orchestrator: one research cycle (a durable agentic tool-use loop).
# ===========================================================================


async def research_cycle(ctx: "Context", cycle: int) -> str:
    # Start each cycle by reading the current knowledge base. This is a durable
    # RPC to the TOOLS group: the agent doesn't import the tool, it dispatches
    # by name + target across the durability boundary.
    kb_index = await ctx.options(target=TOOLS_GROUP).rpc("list_profiles")

    messages: list[dict] = [
        {
            "role": "user",
            "content": (
                f"Research cycle #{cycle}.\n\n"
                f"Current knowledge base ({len(kb_index)} organizations):\n"
                f"{json.dumps(kb_index, indent=2)}\n\n"
                "Make concrete progress this cycle, then summarize what you did."
            ),
        }
    ]

    final_text = "(no summary)"

    for _turn in range(MAX_TOOL_TURNS):
        # Durable LLM step. On replay this returns the checkpointed result.
        reply = await ctx.run(call_claude, messages, TOOLS)
        messages.append({"role": "assistant", "content": reply["content"]})

        if reply["stop_reason"] != "tool_use":
            if reply["stop_reason"] == "max_tokens":
                # The response was truncated mid-thought. We still end the cycle,
                # but flag it so a truncated answer isn't mistaken for a finished
                # one. (Raise here instead if you'd rather Resonate retry it.)
                print(f"  [agent] WARNING: hit max_tokens on turn {_turn}; response truncated")
            # Claude is done for this cycle. Keep its final prose as the summary.
            texts = [b["text"] for b in reply["content"] if b["type"] == "text"]
            final_text = "\n".join(t for t in texts if t.strip()) or final_text
            break

        # Execute every tool Claude requested. Each is a durable RPC to the
        # TOOLS group — i.e. every "tool call" is mechanically an RPC. We do
        # them sequentially for deterministic replay; they could be gathered.
        tool_results = []
        for block in reply["content"]:
            if block["type"] != "tool_use":
                continue
            result = await ctx.options(target=TOOLS_GROUP).rpc(block["name"], **block["input"])
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block["id"],
                    "content": json.dumps(result),
                }
            )

        messages.append({"role": "user", "content": tool_results})
    else:
        final_text = f"(reached the {MAX_TOOL_TURNS}-tool-turn limit for this cycle)"

    return final_text


# ===========================================================================
# Orchestrator: the long-running agent (the OUTER LOOP).
# ===========================================================================
#
# This is the "long-running agent" the example is about. It simply loops:
# run a cycle, sleep durably, repeat. Because Resonate has no event-history
# limit, you do NOT need Temporal-style continue-as-new — an unbounded loop is
# fine. The worker holds NO state while sleeping; kill it and restart it and the
# loop resumes exactly where it left off.


async def research_agent(ctx: "Context", max_cycles: int = 0) -> dict[str, Any]:
    # Local variables below (cycle, summaries) are pure Python, rebuilt from
    # settled promise results on each replay — no side effects happen outside
    # the durable leaves, so rebuilding them is always faithful.
    cycle = 1
    summaries: list[str] = []

    while True:
        summary = await ctx.run(research_cycle, cycle)
        summaries.append(f"cycle {cycle}: {summary}")

        if max_cycles and cycle >= max_cycles:
            break

        # Durable sleep: the server holds a timer, the worker suspends. This is
        # what lets the agent "always keep working" cheaply over days.
        await ctx.sleep(timedelta(seconds=CYCLE_INTERVAL_SECONDS))
        cycle += 1

    return {"cycles_completed": cycle, "summaries": summaries}


# ===========================================================================
# Worker bootstrap.
# ===========================================================================


async def _run() -> None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("ANTHROPIC_API_KEY is required (set it in .env)")

    # Construct the client inside the running loop. Inject the async Anthropic
    # client as a typed dependency (fetched in call_claude via
    # ctx.get_dependency), set before serving, then register the durable funcs.
    resonate = Resonate(url=RESONATE_URL, group=AGENT_GROUP)
    resonate.with_dependency(AsyncAnthropic(api_key=api_key))
    resonate.register(research_agent)
    resonate.register(research_cycle)
    resonate.register(call_claude)

    print(f"[agent] online. model = {MODEL}")
    print(f"[agent] joined group {AGENT_GROUP!r}; dispatching tools to {TOOLS_GROUP!r}")
    print("[agent] registered: research_agent, research_cycle, call_claude")
    print("[agent] waiting for an invocation (run `uv run invoke`)...")
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n[agent] shutting down...")
    finally:
        await resonate.stop()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
