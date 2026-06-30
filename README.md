# Deep-Research Outreach Agent — on Resonate

A **long-running AI agent** that continuously researches organizations serving
military veterans, builds and refines a contactable knowledge base of them, and
systematically reaches out to make contact — and never really stops improving.

It's a worked example of three things you'll want when you build a real agent on
the [Resonate Python SDK](https://github.com/resonatehq/resonate-sdk-py):

1. **A durable long-running agent loop** — the agent runs cycle after cycle
   forever, sleeping durably between them. Kill the process mid-run and restart
   it; it resumes on the exact step it was on, with no work lost or repeated.
2. **Durable bash on the agent's own computer** — the agent has shell access to
   the machine it runs on, wrapped as a durable, checkpointed operation.
3. **Tools as RPC calls** — every tool the model can call is, mechanically, a
   Resonate RPC dispatched across a durability boundary to a separate "computer"
   process. Tools become independently deployable, retryable, durable functions.

> Powered by Claude (`claude-opus-4-8` by default) for the agent's reasoning.

---

## Why Resonate for an agent?

An agent loop is a long-lived, stateful, failure-prone process: it calls an LLM,
runs side-effecting tools, waits, and loops — for hours or days. The hard parts
are all about **durability**: what happens when the worker crashes mid-cycle?
When an API call flakes? When you deploy a new version while the agent is
half-way through reasoning?

Resonate turns the whole thing into **durable promises**. Every step — each LLM
call, each tool call, each sleep — is checkpointed. A workflow re-executes from
the top on recovery, but every completed step returns its persisted result
instead of running again. So the agent is crash-proof *for free*, with ordinary
`async`/`await` code and no event-history limits (no Temporal-style
`continueAsNew`; an infinite loop is just an infinite loop).

---

## Architecture

Three processes, talking through the Resonate server:

```
                    ┌──────────────────────────────────────────────┐
                    │            Resonate Server (resonate dev)     │
                    │   durable promises • task routing • timers    │
                    └──────────────────────────────────────────────┘
                          ▲                 ▲                 ▲
       rpc("research_agent│,                 │  rpc(tool,      │  picks up tool
        target="agent")   │                 │  target="tools")│  tasks; settles
                          │                 │                 │  durable promise
        ┌─────────────────┴───┐   ┌─────────┴─────────┐   ┌───┴──────────────┐
        │   invoke.py         │   │  agent worker     │   │  tools worker    │
        │  (dispatcher)       │   │  group="agent"    │   │  group="tools"   │
        │                     │   │                   │   │  = THE COMPUTER  │
        │ kicks off the agent │   │ research_agent ───┼──▶│ run_bash         │
        └─────────────────────┘   │   research_cycle  │   │ web_search       │
                                  │     call_claude   │   │ save_profile     │
                                  │   (Claude API)    │   │ list_profiles    │
                                  └───────────────────┘   │ read_profile     │
                                                          │ record_outreach  │
                                                          └──────────────────┘
                                                                  │
                                                          agent-workspace/
                                                          ├── profiles/*.json
                                                          └── outreach.log
```

The **agent worker** and the **tools worker** are deliberately separate
processes in separate Resonate *groups*. The agent never imports a tool — it
dispatches each tool call **by name** to the `tools` group. That's what makes
"tools" durable RPCs: the computer could be a different process, container, or
machine, and you'd change nothing but the deployment.

### The three durable functions (in `src/agent.py`)

| Function | Role | Resonate concept it shows |
|---|---|---|
| `research_agent` | **Outer loop.** `run cycle → durable sleep → repeat`, forever. | A crash-proof long-running workflow; durable `ctx.sleep`; no history limit. |
| `research_cycle` | **One reason-and-act session.** Durable agentic tool-use loop. | Orchestration: `ctx.run` (local durable step) + `ctx.rpc` (remote durable tool). |
| `call_claude` | **Leaf.** One Anthropic API call. | A retryable, checkpointed leaf — the LLM result is persisted once. |

### The one rule that makes it work

A Resonate workflow **re-executes from the top** each time it awaits a
not-yet-settled promise. That's the mechanism behind crash recovery — but it
means **side effects must live in leaves**, not in orchestrators. So:

- `call_claude` (the API call) and the tool RPCs are leaves → they settle once
  and are never re-run. ✅
- `research_agent` / `research_cycle` only *sequence* durable promises; they
  hold no un-checkpointed state and do no I/O of their own. ✅

If you put a `print` or an API call directly in an orchestrator, it would repeat
on every replay. That's why every side effect here is in a leaf.

---

## Prerequisites

- Python ≥ 3.12
- The Resonate server + CLI: `brew install resonatehq/tap/resonate`
- An Anthropic API key
- [`uv`](https://docs.astral.sh/uv/) (or use `pip` + `python -m`)

## Setup

```bash
cd example-deep-research-outreach-agent-py
uv sync
cp .env.example .env
# edit .env and set ANTHROPIC_API_KEY
```

## Run it (four terminals)

```bash
# 1. The Resonate server
resonate dev

# 2. The computer (tools worker)
uv run tools-worker

# 3. The agent worker
uv run agent-worker

# 4. Launch the durable agent (3 cycles by default, then prints a summary)
uv run invoke
```

Watch the agent worker and tools worker logs: Claude decides what to do, the
tool calls land on the computer, profiles appear under `agent-workspace/`.

```bash
cat agent-workspace/profiles/*.json     # the knowledge base it built
cat agent-workspace/outreach.log        # who it reached out to
```

Run it as a true never-stopping agent:

```bash
uv run invoke --cycles 0     # run forever; Ctrl-C detaches, the agent keeps going
```

---

## Try the durability demos

These are the point of the example — see the resilience first-hand.

> **"A new session repeats steps it already did" — the thing Resonate kills.**
> For a self-contained, 20-second, no-cost proof that a brand-new worker process
> does **not** re-execute completed steps, run
> [`demos/recovery_demo.py`](demos/recovery_demo.py) and read the guide:
> [**docs/no-repeat-on-resume.md**](docs/no-repeat-on-resume.md). It crashes a
> worker mid-pipeline and shows each step ran exactly once across two PIDs.

**1. Crash the agent mid-cycle.** While `invoke --cycles 0` is running, kill the
**agent worker** (Ctrl-C in terminal 3) in the middle of a cycle, then restart
it (`uv run agent-worker`). It reattaches to the running invocation and resumes
on the exact step — completed Claude calls and tool calls are **not** repeated;
you won't be billed for them again.

**2. Crash the computer.** Kill the **tools worker** (terminal 2). The agent
suspends, waiting on the durable promise for its in-flight tool call. Restart
the tools worker and the pending tool call gets picked up and completes — the
agent carries on as if nothing happened.

**3. Inspect the live call graph.** Any time, in another terminal:

```bash
resonate tree research-agent
```

This visualizes the agent's entire execution as a tree of durable promises — the
outer loop, each cycle, each Claude call, each tool RPC.

**4. Relaunch is idempotent.** Run `uv run invoke` again while the agent is
running. It does **not** start a second agent — the invocation id
(`research-agent`) is stable, so Resonate deduplicates and you reattach to the
one logical agent. Exactly-once, regardless of restarts.

---

## How "tools as RPCs" works (the mechanics)

In `research_cycle`, when Claude returns a `tool_use` block, the agent does:

```python
result = await ctx.options(target=TOOLS_GROUP).rpc(block["name"], **block["input"])
```

That single line is the whole pattern:

- `block["name"]` is the tool name Claude chose (e.g. `"run_bash"`).
- `**block["input"]` are the arguments Claude produced, passed as keyword args.
- `.options(target="tools")` routes the call to the tools group's anycast
  address — a *different process* picks it up, runs it, and settles a durable
  promise with the result.
- The agent `await`s that promise. The round trip crosses the durability
  boundary, so the tool result is checkpointed and the call survives a crash on
  either side.

To add a tool: write the implementation in `toolbox.py`, register a durable
wrapper for it in `tools_worker.py`, and add its JSON schema to `TOOLS` in
`shared.py`. No change to the agent loop.

## Durable bash — and the idempotency caveat

`run_bash` (in `toolbox.py`) gives the agent a real shell on its computer,
wrapped as a durable RPC. Resonate guarantees the call's **result** is persisted
exactly once. But it can only make the *result* durable, not the command's
*side effects*: if the worker dies after the command runs but before the result
is persisted, Resonate re-runs the function on recovery — so the command may run
**again** (at-least-once delivery). Prefer idempotent commands (`mkdir -p`,
writing a whole file) over non-idempotent ones (`>> append`, `rm` without `-f`).
This is called out in the `run_bash` docstring.

The same caveat applies to **`record_outreach`** (and would apply to any real
email/form send): its log append is non-idempotent, so a crash-and-retry can
log — or send — a duplicate. For a real sender, key the send on a stable id and
dedupe. The `record_outreach` docstring spells this out.

> ⚠️ `run_bash` executes model-generated commands on the host. Run it inside a
> container / VM / restricted user in any setting you don't fully control.
> Setting the working directory to the workspace does **not** confine the shell
> — a command can still `cd /`, read absolute paths, or touch anything the
> worker's user can. The example does not sandbox the shell.

---

## File guide

| File | What's in it |
|---|---|
| `src/shared.py` | Config (model, groups, paths), the system prompt, the tool **schemas** Claude sees. |
| `src/toolbox.py` | The tool **implementations** — the agent's computer: bash, the file-backed knowledge base, outreach logging, web search (stubbed offline; pluggable). |
| `src/tools_worker.py` | Registers each tool as a durable function on the `tools` group and serves. |
| `src/agent.py` | `research_agent` (outer loop), `research_cycle` (agentic tool-use loop), `call_claude` (leaf), and the agent worker bootstrap. |
| `src/invoke.py` | Dispatcher that launches the durable agent by name + target. |

## Extending it

- **Real web search**: implement the provider call in `toolbox.web_search` and
  set `SEARCH_API_KEY`. Keep the `{results: [{title, url, snippet}]}` shape.
- **Real outreach**: in `toolbox.record_outreach`, actually send the email /
  submit the form. Consider a human-in-the-loop approval before sending: open a
  `ctx.promise()` in the cycle and resolve it from a reviewer UI (see the SDK's
  `human-in-the-loop` example).
- **Scale the computer out**: run several `tools-worker` processes — they all
  join the `tools` group and the server load-balances tool calls across them.
- **Schedule cycles instead of looping**: replace the outer loop with
  `resonate.schedule(...)` (cron) if you'd rather fire a cycle on a fixed
  cadence than sleep between them.
