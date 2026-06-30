# Why a new session never repeats completed steps

> The problem: *"When a new session comes alive, it repeats steps it already
> did."* This is the single thing Resonate is built to make impossible. This
> guide shows **why** the problem happens, **how** Resonate eliminates it, and a
> **runnable proof** you can execute in 20 seconds — no API keys, no cost.

---

## The problem, in one picture

A normal worker keeps its progress in memory: a loop counter, a `messages`
list, "which steps are done." When the process dies — crash, deploy, OOM, spot
eviction — that memory is gone. A new worker starts with nothing, so it does the
only thing it can: **start over from the top and redo everything.**

```
naive worker:
  session 1:  step1 ✓  step2 ✓  step3 ✗ CRASH
  session 2:  step1 ✓  step2 ✓  step3 ✓  step4 ✓
              └── repeated! ──┘
```

Steps 1 and 2 run **twice**. If they sent an email, charged a card, or called a
paid LLM, you just did it twice.

## How Resonate eliminates it

Resonate replaces in-memory progress with **durable promises**. Every
`await ctx.run(...)` / `ctx.rpc(...)` is a checkpoint whose result is persisted
on the server the instant it completes.

When a new worker picks up the workflow, it **re-executes the function from the
top** — but each checkpoint it reaches is already settled, so `ctx.run` returns
the *stored* result immediately instead of running the body again. The function
fast-forwards through everything that finished and resumes at the first
unfinished step.

```
resonate worker:
  session 1:  step1 ✓  step2 ✓  [crash]
  session 2:  step1 (cached, body skipped)  step2 (cached, body skipped)  step3 ✓  step4 ✓
              └────── not re-executed ──────┘
```

Two ingredients make this work, and both are visible in the demo:

1. **A stable workflow id, shared across the two sessions.** Session 2 calls
   `run(...)` with the *same id* session 1 used, so it reattaches to the existing
   durable workflow instead of starting a fresh one. (The demo mints one id per
   attempt and stores it in the state dir, so `rm -rf recovery-demo-state` starts
   a clean attempt — re-running a *completed* id would just return its cached
   result, which is dedup, not recovery.)
2. **Side effects live in leaves.** Each step's real work is in a leaf that
   settles exactly once. Orchestrators replay freely because they only *sequence*
   durable promises — they hold no state of their own to lose.

## The proof (run it yourself)

The script is [`demos/recovery_demo.py`](../demos/recovery_demo.py). It runs a
4-step pipeline and hard-kills the worker (`os._exit`, i.e. SIGKILL-style) after
step 2. Each step appends one line to a log **only when its body actually
runs** — so a repeated step would show up as a duplicate line.

```bash
# a Resonate server must be running:  resonate dev
rm -rf recovery-demo-state
uv run python demos/recovery_demo.py    # session 1: runs steps 1-2, then DIES
uv run python demos/recovery_demo.py    # session 2: a NEW process, resumes
```

Actual output from a real run:

```
########## SESSION 1 (expect: step1, step2, then hard crash) ##########
=== session pid 26077 (FRESH start) ===
  [pid 26077] executed step 1
  [pid 26077] executed step 2
  [pid 26077] crash_once: SIMULATING WORKER DEATH (os._exit) <<<<<<
session 1 exit code: 1

########## SESSION 2 (new PID — expect: resume, ONLY step3 & step4) ##########
=== session pid 26193 (RESUMING after crash) ===
  [pid 26193] crash_once: marker present -> continuing (no crash)
  [pid 26193] executed step 3
  [pid 26193] executed step 4
=== pipeline COMPLETE: {'steps': [1, 2, 3, 4]} ===
session 2 exit code: 0
```

And the evidence log — one line per real body execution:

```
pid=26077 step1     ← session 1
pid=26077 step2     ← session 1
pid=26193 step3     ← session 2  (different PID = different OS process)
pid=26193 step4     ← session 2
```

`step1` and `step2` appear **once each**, tagged with session 1's PID. Session 2
(a different PID) never re-ran them — it loaded them from the durable promise
store and only executed steps 3 and 4. **Each step executed exactly once across
two separate processes.** That's the guarantee, demonstrated.

## How this maps to the real agent

The demo's structure is the agent's structure. In
[`src/agent.py`](../src/agent.py), `research_cycle` is the orchestrator and the
expensive steps are leaves:

```python
reply  = await ctx.run(call_claude, messages, TOOLS)              # paid LLM call — a durable checkpoint
result = await ctx.options(target="tools").rpc(name, **input)     # tool call    — a durable checkpoint
```

If the agent worker dies after three tool calls and a Claude call, a new worker
resumes the **same** cycle and **does not** re-issue that Claude call or those
tool calls — it replays them from cache and continues. You don't pay for the
same Opus call twice, and you don't send the same outreach twice. The outer
`research_agent` loop is durable the same way: kill it mid-cycle, restart, and it
picks up on the exact cycle it was on (`resonate tree research-agent` shows the
live state).

## The one nuance to be honest about

The guarantee is precise: a **completed (settled)** step is never re-executed.
The step that was **in flight at the instant of the crash** is *at-least-once* —
if the worker died after the side effect happened but before the result was
persisted, the new session re-runs that one step.

So the rule for leaves that touch the outside world is: **make the in-flight
step safe to retry.** Examples in this app:

- `run_bash` — prefer idempotent commands (`mkdir -p`, whole-file writes) over
  `>> append` / `rm`.
- `record_outreach` — key the send on a stable id (`f"{org_id}:{cycle}"`) and
  dedupe before actually sending, so a retry of the in-flight send is a no-op.

This is the difference between "don't repeat *completed* work" (Resonate gives
you this for free) and "don't double a side effect on the *one* interrupted
step" (you make that step idempotent). Together they give exactly-once *effects*.

## TL;DR for the team

- New session comes alive → it replays the workflow, **skips every settled step**
  (returns the stored result), and resumes at the first unfinished one.
- Requires only: a **stable workflow id** + **side effects in leaves**. Both are
  already how this agent is built.
- Completed steps: never repeated. The single in-flight step: at-least-once —
  make those leaves idempotent.
- Proof: `demos/recovery_demo.py`, ~20 seconds, no keys, no cost.
