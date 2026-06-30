"""The agent's computer.

Plain async helpers that actually do work on the local machine: run shell
commands, read/write the knowledge base, log outreach. They take no Resonate
``Context`` — ``tools_worker.py`` wraps each one in a thin durable function and
registers it. Keeping the I/O here (and the Resonate wiring there) makes the
durability boundary easy to see.

Every helper returns a JSON-serializable value, because its result crosses the
Resonate durability boundary (it is persisted as a durable promise and shipped
back to the agent as a tool result).
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
from typing import Any

from .shared import OUTREACH_LOG, PROFILES_DIR, WORKSPACE


def ensure_workspace() -> None:
    """Create the workspace layout if it doesn't exist."""
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    OUTREACH_LOG.touch(exist_ok=True)


_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _safe_org_id(org_id: str) -> str:
    """Normalize an org_id to a filesystem-safe slug (defense in depth: this id
    becomes a filename, and it originates from model output)."""
    slug = _SLUG_RE.sub("-", org_id.strip().lower()).strip("-")
    if not slug:
        raise ValueError(f"invalid org_id: {org_id!r}")
    return slug


# --- run_bash --------------------------------------------------------------


async def run_bash(command: str, timeout_seconds: int = 60) -> dict[str, Any]:
    """Run a shell command in the workspace and capture its output.

    IDEMPOTENCY NOTE (important for durable execution): Resonate makes this call
    *durable* — its result is persisted exactly once and replayed on recovery.
    But the command's *side effects* are only as idempotent as the command
    itself. If the worker crashes after the command runs but before its result
    is persisted, Resonate re-executes the function on recovery, so the command
    runs again (at-least-once). Prefer idempotent commands (`mkdir -p`, writing
    a whole file) over non-idempotent ones (`>> append`, `rm` without `-f`).
    """
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(WORKSPACE),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "command": command,
            "exit_code": 124,
            "stdout": "",
            "stderr": f"timed out after {timeout_seconds}s",
        }

    out = stdout.decode("utf-8", "replace")
    err = stderr.decode("utf-8", "replace")
    print(f"  [computer] $ {command}  (exit {proc.returncode})")
    # Truncate so a runaway command can't blow up the agent's context window.
    return {
        "command": command,
        "exit_code": proc.returncode,
        "stdout": out[:8000],
        "stderr": err[:2000],
    }


# --- knowledge base (profiles) ---------------------------------------------


async def save_profile(
    org_id: str,
    name: str,
    category: str | None = None,
    website: str | None = None,
    emails: list[str] | None = None,
    phones: list[str] | None = None,
    notes: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Upsert an organization profile. Existing fields are preserved unless a
    new value is supplied — so the agent can enrich a profile across cycles."""
    ensure_workspace()
    slug = _safe_org_id(org_id)
    path = PROFILES_DIR / f"{slug}.json"

    profile: dict[str, Any] = {}
    if path.exists():
        profile = json.loads(path.read_text())

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    profile.setdefault("org_id", slug)
    profile.setdefault("first_seen", now)
    profile["name"] = name
    if category is not None:
        profile["category"] = category
    if website is not None:
        profile["website"] = website
    if emails is not None:
        profile["emails"] = emails
    if phones is not None:
        profile["phones"] = phones
    if notes is not None:
        profile["notes"] = notes
    profile["status"] = status or profile.get("status", "profiled")
    profile["updated_at"] = now

    path.write_text(json.dumps(profile, indent=2))
    print(f"  [computer] saved profile: {slug} ({profile['status']})")
    return {"ok": True, "org_id": slug, "status": profile["status"]}


async def list_profiles() -> list[dict[str, Any]]:
    """Return a compact index of every profile in the knowledge base."""
    ensure_workspace()
    index = []
    for path in sorted(PROFILES_DIR.glob("*.json")):
        try:
            p = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        index.append(
            {
                "org_id": p.get("org_id", path.stem),
                "name": p.get("name", ""),
                "category": p.get("category", ""),
                "status": p.get("status", ""),
            }
        )
    return index


async def read_profile(org_id: str) -> dict[str, Any]:
    """Return one full profile, or an error dict if it doesn't exist."""
    slug = _safe_org_id(org_id)
    path = PROFILES_DIR / f"{slug}.json"
    if not path.exists():
        return {"error": f"no profile for org_id {slug!r}"}
    return json.loads(path.read_text())


# --- outreach --------------------------------------------------------------


async def record_outreach(org_id: str, channel: str, message: str) -> dict[str, Any]:
    """Log an outreach attempt and flip the profile's status to 'contacted'.

    In a real deployment this is where you'd actually send the email / submit
    the contact form. Here we record the intent so the run is safe to demo.

    IDEMPOTENCY NOTE: like run_bash, this is at-least-once — and arguably worse,
    because the log append is non-idempotent and the two writes (log, then
    profile) aren't atomic. If the worker crashes after the append but before
    the promise settles, Resonate re-runs the function and the log gets a
    DUPLICATE entry (and in a real deployment, a duplicate email is sent). For a
    real sender, make it idempotent: key the send on a stable id (e.g.
    f"{org_id}:{cycle}") and dedupe before sending.
    """
    ensure_workspace()
    slug = _safe_org_id(org_id)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    entry = {"ts": now, "org_id": slug, "channel": channel, "message": message}
    with OUTREACH_LOG.open("a") as f:
        f.write(json.dumps(entry) + "\n")

    # Mark the profile contacted, if it exists.
    path = PROFILES_DIR / f"{slug}.json"
    if path.exists():
        p = json.loads(path.read_text())
        p["status"] = "contacted"
        p["last_outreach_at"] = now
        path.write_text(json.dumps(p, indent=2))

    print(f"  [computer] recorded outreach -> {slug} via {channel}")
    return {"ok": True, "org_id": slug, "channel": channel}


# --- web_search (stubbed; wire to a real API in production) -----------------

# A tiny offline seed set so the example runs with no external search key. Each
# entry is intentionally sparse — the agent must still profile and enrich them.
_SEED_RESULTS: list[dict[str, str]] = [
    {
        "title": "Wounded Warrior Project",
        "url": "https://www.woundedwarriorproject.org",
        "snippet": "National non-profit offering mental health, career, and "
        "community programs for post-9/11 veterans.",
    },
    {
        "title": "Disabled American Veterans (DAV)",
        "url": "https://www.dav.org",
        "snippet": "Helps veterans of all generations access benefits and "
        "claims assistance; large network of local chapters.",
    },
    {
        "title": "Team Rubicon",
        "url": "https://teamrubiconusa.org",
        "snippet": "Mobilizes veterans for disaster response, giving them "
        "renewed purpose and community.",
    },
    {
        "title": "Veterans of Foreign Wars (VFW)",
        "url": "https://www.vfw.org",
        "snippet": "Service organization with local posts nationwide; advocacy "
        "and camaraderie for combat veterans.",
    },
    {
        "title": "Operation Homefront",
        "url": "https://operationhomefront.org",
        "snippet": "Financial assistance and transitional housing for military "
        "families and veterans.",
    },
    {
        "title": "Hope For The Warriors",
        "url": "https://www.hopeforthewarriors.org",
        "snippet": "Clinical health and wellness, sports, and transition "
        "programs for service members and their families.",
    },
]


async def web_search(query: str) -> dict[str, Any]:
    """Search the web for veterans organizations.

    Stubbed by default so the example needs no external key. To make it real,
    set SEARCH_API_KEY and call your provider (Tavily / Brave / SerpAPI / Bing)
    here, returning the same {results: [{title, url, snippet}]} shape.
    """
    if os.environ.get("SEARCH_API_KEY"):
        # Replace this block with a real provider call. Left as a clearly-marked
        # extension point so the wiring is obvious.
        return {
            "query": query,
            "results": [],
            "note": "SEARCH_API_KEY is set but no provider is wired up; "
            "implement the real call in toolbox.web_search.",
        }

    # Offline mode: return the seed set, lightly filtered by query keywords so
    # different queries surface different candidates.
    q = query.lower()
    hits = [
        r
        for r in _SEED_RESULTS
        if any(tok in (r["title"] + " " + r["snippet"]).lower() for tok in q.split())
    ]
    results = hits or _SEED_RESULTS
    print(f"  [computer] web_search({query!r}) -> {len(results)} candidates (seed)")
    return {"query": query, "results": results, "source": "seed"}
