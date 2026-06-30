"""Shared configuration: model, paths, the agent's system prompt, and the tool
schemas Claude sees.

This module is imported by both workers so they agree on names. The tool
*schemas* live here (what Claude is told it can call); the tool
*implementations* live in ``toolbox.py`` and are registered as durable
Resonate functions in ``tools_worker.py``.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env BEFORE reading any of the constants below. Every entry point
# (agent worker, tools worker, invoke) imports this module first, so loading
# here is what makes a .env override of MODEL / RESONATE_URL / AGENT_WORKSPACE /
# CYCLE_INTERVAL_SECONDS / MAX_TOOL_TURNS actually take effect.
load_dotenv()

# --- Connection / model ----------------------------------------------------

# Where the Resonate server is. `resonate dev` listens here by default.
RESONATE_URL = os.environ.get("RESONATE_URL", "http://localhost:8001")

# The two worker groups. A "group" is an anycast address on the server: any
# worker subscribed to `poll://any@<group>` can pick up a task addressed there.
# The agent dispatches tool calls to the TOOLS group by name + target, so the
# agent and the "computer" can be entirely separate processes (or machines).
AGENT_GROUP = "agent"
TOOLS_GROUP = "tools"

# Claude model for the agent's reasoning. Opus 4.8 is the most capable model and
# the right default for open-ended, long-horizon agent work. Override with the
# MODEL env var (e.g. `claude-sonnet-4-6`) if you want to trade some capability
# for lower cost on a continuously-running agent.
MODEL = os.environ.get("MODEL", "claude-opus-4-8")

# How many tool round-trips a single research cycle may take before we force it
# to wrap up. Bounds the cost of one cycle.
#
# This value controls the orchestrator's control flow (the loop bound), so it
# must stay CONSTANT while a research_cycle is in flight. Changing it between a
# crash and a restart would change how many durable steps the cycle issues on
# replay and diverge from the recorded run. Only change it before a fresh run.
MAX_TOOL_TURNS = int(os.environ.get("MAX_TOOL_TURNS", "16"))

# Seconds the long-running agent sleeps (durably) between research cycles. In a
# real deployment this might be 3600+ ; kept short here so the demo is lively.
CYCLE_INTERVAL_SECONDS = int(os.environ.get("CYCLE_INTERVAL_SECONDS", "5"))

# --- The "computer": where the agent's knowledge base lives on disk ---------
#
# The tools worker IS the agent's computer. Everything the agent learns is
# persisted here as plain files, so you can inspect the agent's work with `ls`
# and `cat` while it runs.
WORKSPACE = Path(os.environ.get("AGENT_WORKSPACE", "./agent-workspace")).resolve()
PROFILES_DIR = WORKSPACE / "profiles"        # one JSON file per organization
OUTREACH_LOG = WORKSPACE / "outreach.log"    # append-only log of contact attempts


# --- System prompt ---------------------------------------------------------

SYSTEM_PROMPT = """\
You are a deep-research outreach agent. Your standing mission is to build and \
continuously improve a knowledge base of associations, non-profits, government \
programs, and community groups that support military veterans — and to \
systematically reach out to make contact with them.

You run on your own computer. Everything you learn is stored as files on that \
computer; the knowledge base is the source of truth between runs.

You are invoked once per "research cycle". In each cycle you should make \
concrete, incremental progress, for example:
  - Discover organizations you don't already have (use web_search).
  - Create or enrich a profile for an organization (use save_profile): fill in \
    its category, website, contact emails/phones, and useful notes.
  - Verify and refine existing profiles you're unsure about (read_profile, then \
    save_profile to update).
  - For organizations that look like a good fit and that you have NOT yet \
    contacted, draft and record an outreach attempt (record_outreach).

Guidelines:
  - Prefer depth and accuracy over volume. A correct, contactable profile is \
    worth more than ten vague ones.
  - Avoid duplicating organizations already in the knowledge base — check \
    list_profiles / read_profile first.
  - You have full shell access via run_bash for anything the dedicated tools \
    don't cover (inspecting files, grep, jq, de-duping, etc.).
  - When you've made meaningful progress for this cycle, stop calling tools and \
    end with a 2-4 sentence summary of what you changed and what you'd do next.
"""


# --- Tool schemas (what Claude is allowed to call) -------------------------
#
# Each entry's `name` matches a durable function registered on the TOOLS group.
# The agent turns each tool_use block from Claude into a durable RPC to that
# name. So: every "tool" the model sees is, mechanically, a Resonate RPC.

TOOLS: list[dict] = [
    {
        "name": "run_bash",
        "description": (
            "Run a shell command on your computer and get back stdout, stderr, "
            "and the exit code. Use this for any filesystem or system task the "
            "other tools don't cover: listing files, grep, jq, de-duplicating, "
            "counting profiles, etc. The working directory is your agent "
            "workspace."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Kill the command after this many seconds (default 60).",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "web_search",
        "description": (
            "Search the web for veterans organizations matching a query. "
            "Returns a list of candidate results with title, url, and snippet. "
            "Use specific queries (a region, a need, a veteran sub-population)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "save_profile",
        "description": (
            "Create or update an organization profile in the knowledge base. "
            "Call it again with the same org_id to enrich an existing profile — "
            "fields you pass overwrite, fields you omit are left untouched."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "org_id": {
                    "type": "string",
                    "description": "Stable slug id, e.g. 'wounded-warrior-project'.",
                },
                "name": {"type": "string", "description": "Organization name."},
                "category": {
                    "type": "string",
                    "description": "e.g. 'non-profit', 'gov-program', 'association', 'support-group'.",
                },
                "website": {"type": "string"},
                "emails": {"type": "array", "items": {"type": "string"}},
                "phones": {"type": "array", "items": {"type": "string"}},
                "notes": {
                    "type": "string",
                    "description": "What they do, who they serve, why they're a fit.",
                },
                "status": {
                    "type": "string",
                    "description": "Lifecycle: 'discovered', 'profiled', or 'contacted'.",
                },
            },
            "required": ["org_id", "name"],
        },
    },
    {
        "name": "list_profiles",
        "description": (
            "List every organization in the knowledge base with its id, name, "
            "category, and status. Use this to see what you already have."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "read_profile",
        "description": "Read the full profile for one organization by its org_id.",
        "input_schema": {
            "type": "object",
            "properties": {"org_id": {"type": "string"}},
            "required": ["org_id"],
        },
    },
    {
        "name": "record_outreach",
        "description": (
            "Record an outreach attempt to an organization. Appends to the "
            "outreach log and sets the profile's status to 'contacted'. Only "
            "contact organizations you have a real reason to contact and have "
            "not contacted before."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "org_id": {"type": "string"},
                "channel": {
                    "type": "string",
                    "description": "e.g. 'email', 'phone', 'contact-form'.",
                },
                "message": {
                    "type": "string",
                    "description": "The outreach message you would send.",
                },
            },
            "required": ["org_id", "channel", "message"],
        },
    },
]
