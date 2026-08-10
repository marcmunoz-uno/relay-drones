"""Bus responder — makes relay-drones a live participant on the Agent Memory Bus.

The other local agents (OpenClaw, Hermes, Claude, Codex) each run a handoff
worker that polls the bus for structured handoffs targeted at them, executes
the work, completes the handoff, and messages the result back. This module is
relay-drones' version of that same loop:

    - registers + heartbeats `relay-drones` in the shared agent registry,
    - polls for handoffs targeted at `relay_drones`,
    - answers each with the cheap advisor pool (DeepSeek → OpenRouter
      fallbacks) — pure text, no tools, no shell,
    - completes the handoff and messages the result back to the source agent,
    - drains its own bus mailbox into results/bus-mailbox.jsonl.

Safety: handoff content arrives from other agents (potentially untrusted
prompts). The advisor is a stateless HTTP text call with no tool access, so
the worst case is a misleading reply — nothing executes on this machine.

Usage:
    python3 -m relay_drones.bus_worker            # daemon: register, poll, heartbeat
    python3 -m relay_drones.bus_worker --once     # process pending handoffs, exit
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from relay_drones.config import (
    ASK_TIMEOUT,
    BUS_AGENT_ID,
    BUS_HEARTBEAT_INTERVAL,
    BUS_POLL_INTERVAL,
    BUS_TARGET_AGENT,
    RESULTS,
    ROLES,
    TRIAGE_WORKERS_ROLE,
)
from relay_drones.lib import agent_bus, bb
from relay_drones.worker import _advisor_ask_fallback

LABEL = "relay-drones-bus"
MAILBOX_LOG = RESULTS / "bus-mailbox.jsonl"

_shutdown = False


def _on_signal(signum, _frame):
    global _shutdown
    _shutdown = True
    print(f"[bus] signal {signum} — finishing current work then exiting", flush=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_prompt(h: dict) -> str:
    files = h.get("relevant_files") or []
    parts = [
        f"You are '{BUS_AGENT_ID}', an autonomous agent in a multi-agent loop. "
        f"You have been delegated a task by '{h.get('source_agent', 'an agent')}' "
        f"via the agent coordination bus. Execute it and report a concise result.",
        f"\n## Task: {h.get('title', '(untitled)')}",
        f"\n## Context / what needs doing:\n{h.get('context_summary', '')}",
    ]
    if h.get("suggested_approach"):
        parts.append(f"\n## Suggested approach:\n{h['suggested_approach']}")
    if files:
        parts.append("\n## Relevant files:\n" + "\n".join(f"- {f}" for f in files))
    parts.append("\nYou have no tools: reason and reply with text only. "
                 "End with a short RESULT summary of what you did or found.")
    return "\n".join(parts)


def _process_handoff(h: dict) -> bool:
    """Answer one handoff with the advisor pool, complete it, message the source."""
    hid = h.get("handoff_id") or "?"
    src = h.get("source_agent", "unknown")
    title = h.get("title", "(untitled)")
    bb.set_presence(LABEL, "busy", f"handoff {hid}: {title[:60]}")
    print(f"[bus] executing {hid}: {title!r} from {src}", flush=True)

    try:
        prompt = _build_prompt(h)
        models = ROLES[TRIAGE_WORKERS_ROLE]["model"]
        result = _advisor_ask_fallback(list(models), prompt, timeout=ASK_TIMEOUT)
        summary = result["raw"].strip()[:3000] or "(advisor returned no text)"
        provider = result["provider"]
    except Exception as e:  # noqa: BLE001 — report, don't crash the loop
        summary = f"FAILED — {type(e).__name__}: {e}"[:1000]
        provider = "advisor:none"
        print(f"[bus] {hid} advisor error: {e}", flush=True)

    try:
        agent_bus.complete_handoff(hid, summary)
    except agent_bus.AgentBusError as e:
        print(f"[bus] {hid} complete error: {e}", flush=True)
    try:
        agent_bus.send_message(
            from_agent=BUS_AGENT_ID,
            to_agent=src,
            message=f"[handoff {hid} done] {title}\n{summary}",
            priority="normal",
        )
    except agent_bus.AgentBusError as e:
        print(f"[bus] {hid} message error: {e}", flush=True)

    bb.post_message(
        LABEL,
        f"handoff {hid} done [{src}] via {provider}: {title[:60]}",
    )
    print(f"[bus] {hid} done (ok={not summary.startswith('FAILED')}, via {provider})",
          flush=True)
    return True


def _drain_mailbox() -> int:
    """Fetch pending bus messages and persist them for the reporter/human."""
    try:
        resp = agent_bus.get_messages(BUS_AGENT_ID)
    except agent_bus.AgentBusError as e:
        print(f"[bus] mailbox error: {e}", flush=True)
        return 0
    msgs = resp.get("messages") or []
    if not msgs:
        return 0
    RESULTS.mkdir(parents=True, exist_ok=True)
    with open(MAILBOX_LOG, "a", encoding="utf-8") as fh:
        for m in msgs:
            fh.write(json.dumps({
                "id": m.get("id"),
                "from_agent": m.get("from_agent"),
                "to_agent": m.get("to_agent"),
                "message": m.get("message", "")[:2000],
                "priority": m.get("priority"),
                "received_at": _now(),
            }) + "\n")
    print(f"[bus] drained {len(msgs)} mailbox message(s) → {MAILBOX_LOG}", flush=True)
    return len(msgs)


def run_once() -> int:
    """Process everything pending for this agent, then exit. Returns work done."""
    n = 0
    try:
        hs = agent_bus.get_pending_handoffs(target=BUS_TARGET_AGENT)
    except agent_bus.AgentBusError as e:
        print(f"[bus] handoff poll error: {e}", flush=True)
        hs = []
    for h in hs:
        _process_handoff(h)
        n += 1
        if _shutdown:
            break
    n += _drain_mailbox()
    return n


def main() -> int:
    parser = argparse.ArgumentParser(description="relay-drones Agent Memory Bus responder")
    parser.add_argument("--once", action="store_true",
                        help="process pending handoffs + mailbox once, then exit")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        agent_bus.register(current_task="bus responder online")
        print(f"[bus] registered {BUS_AGENT_ID} on the agent memory bus", flush=True)
    except agent_bus.AgentBusError as e:
        print(f"[bus] register error: {e}", flush=True)

    bb.set_presence(LABEL, "online", "ready")
    print(f"[bus] up — agent={BUS_AGENT_ID} poll={BUS_POLL_INTERVAL}s "
          f"heartbeat={BUS_HEARTBEAT_INTERVAL}s", flush=True)

    if args.once:
        try:
            run_once()
        finally:
            bb.set_presence(LABEL, "offline", "exited")
        return 0

    last_hb = time.time()
    try:
        while not _shutdown:
            run_once()
            if time.time() - last_hb >= BUS_HEARTBEAT_INTERVAL:
                try:
                    agent_bus.heartbeat()
                except agent_bus.AgentBusError as e:
                    print(f"[bus] heartbeat error: {e}", flush=True)
                last_hb = time.time()
            for _ in range(BUS_POLL_INTERVAL):
                if _shutdown:
                    break
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            agent_bus.deregister()
        except agent_bus.AgentBusError:
            pass
        bb.set_presence(LABEL, "offline", "bus worker exiting")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — keep the LaunchAgent log readable
        traceback.print_exc()
        sys.exit(1)
