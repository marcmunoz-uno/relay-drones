"""Agent Memory Bus client for relay-drones.

Thin stdlib-only wrapper around the local Agent Memory Server coordination
endpoints (127.0.0.1:8100) — the same bus the OpenClaw / Hermes / Claude /
Codex handoff workers use. Lets relay-drones register, heartbeat, send and
receive messages, and delegate or receive structured handoffs.

Config (env, see config.py):
    RELAY_DRONES_BUS_MEM              bus base URL
    RELAY_DRONES_BUS_AGENT_ID         agent id on the bus
    RELAY_DRONES_BUS_AGENT_TYPE       agent type registered under
    RELAY_DRONES_BUS_TARGET_AGENT     handoff target name (bus convention)

Every call raises AgentBusError on transport/HTTP errors so callers can
degrade gracefully instead of crashing the loop.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Optional

from relay_drones.config import (
    BUS_AGENT_ID,
    BUS_AGENT_TYPE,
    BUS_MEM,
)


class AgentBusError(RuntimeError):
    """Raised on transport / HTTP errors from the Agent Memory Server."""


def _http(method: str, path: str, body: Optional[dict] = None, timeout: int = 20) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BUS_MEM + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8")[:400]
        except Exception:
            pass
        raise AgentBusError(f"HTTP {e.code} from agent bus {path}: {detail}") from e
    except urllib.error.URLError as e:
        raise AgentBusError(f"agent bus unreachable ({BUS_MEM}): {e}") from e


def register(
    agent_id: str = BUS_AGENT_ID,
    agent_type: str = BUS_AGENT_TYPE,
    current_task: str = "",
) -> dict:
    """Register or refresh this agent's row in the shared registry."""
    return _http("POST", "/agents/register", {
        "agent_id": agent_id,
        "agent_type": agent_type,
        "status": "active",
        "current_task": current_task,
    })


def heartbeat(agent_id: str = BUS_AGENT_ID) -> dict:
    """Keep the registry row alive (rows expire after ~10 minutes)."""
    return _http("POST", f"/agents/{agent_id}/heartbeat")


def deregister(agent_id: str = BUS_AGENT_ID) -> dict:
    """Mark the agent offline in the shared registry."""
    return _http("POST", f"/agents/{agent_id}/deregister")


def list_agents() -> dict:
    """Snapshot of the shared registry."""
    return _http("GET", "/agents")


def send_message(
    from_agent: str,
    to_agent: str,
    message: str,
    priority: str = "normal",
) -> dict:
    """Queue a cross-agent message on the bus."""
    return _http("POST", "/messages/send", {
        "from_agent": from_agent,
        "to_agent": to_agent,
        "message": message[:2000],
        "priority": priority,
    })


def get_messages(agent_id: str = BUS_AGENT_ID) -> dict:
    """Fetch pending messages for an agent (server marks them read)."""
    return _http("GET", f"/messages/{agent_id}")


def create_handoff(
    source_agent: str,
    target_agent: str,
    title: str,
    context_summary: str,
    priority: str = "normal",
    suggested_approach: str = "",
    relevant_files: Optional[list] = None,
) -> dict:
    """Delegate a structured handoff to another agent on the bus."""
    return _http("POST", "/handoffs", {
        "source_agent": source_agent,
        "target_agent": target_agent,
        "title": title[:200],
        "context_summary": context_summary[:8000],
        "priority": priority,
        "suggested_approach": suggested_approach[:2000],
        "relevant_files": relevant_files or [],
    })


def complete_handoff(handoff_id: str, result_summary: str) -> dict:
    """Mark a handoff completed with a result summary."""
    return _http("POST", f"/handoffs/{handoff_id}/complete", {
        "result_summary": result_summary[:3000],
    })


def get_pending_handoffs(target: Optional[str] = None) -> list:
    """List pending handoffs, optionally filtered by target agent."""
    path = "/handoffs" + (f"?target={target}" if target else "")
    resp = _http("GET", path)
    if isinstance(resp, list):
        hs = resp
    else:
        hs = resp.get("handoffs") or resp.get("result") or []
    return [h for h in hs if isinstance(h, dict)
            and h.get("status") in (None, "pending")]
