"""CLI for the relay-drones Agent Memory Bus integration.

    relay-drones bus status                          # registry + pending handoffs
    relay-drones bus register                        # join the shared registry
    relay-drones bus deregister                      # mark offline
    relay-drones bus handoff <target> <title> <ctx>  # delegate work to another agent
    relay-drones bus drain                           # process our handoffs + mailbox once
"""
from __future__ import annotations

import argparse
import json
import sys

from relay_drones.config import BUS_AGENT_ID, BUS_TARGET_AGENT
from relay_drones.lib import agent_bus


def cmd_status(_args) -> int:
    try:
        reg = agent_bus.list_agents()
    except agent_bus.AgentBusError as e:
        print(f"bus unreachable: {e}", file=sys.stderr)
        return 1
    me = next((a for a in reg.get("agents", []) if a.get("agent_id") == BUS_AGENT_ID), None)
    try:
        pending = agent_bus.get_pending_handoffs(target=BUS_TARGET_AGENT)
    except agent_bus.AgentBusError as e:
        pending = []
        print(f"handoff poll failed: {e}", file=sys.stderr)
    print(f"# {BUS_AGENT_ID} on agent memory bus")
    print(f"  registered: {'yes' if me else 'no'}")
    if me:
        print(f"  status: {me.get('status')} — {me.get('current_task', '')}")
        print(f"  last_seen: {me.get('last_seen')}")
    print(f"  pending handoffs for {BUS_TARGET_AGENT}: {len(pending)}")
    print("  active agents: " + ", ".join(
        f"{a['agent_id']}({a['status']})" for a in reg.get("agents", [])
        if a.get("status") != "offline"
    ))
    return 0


def cmd_register(_args) -> int:
    try:
        resp = agent_bus.register(current_task="cli registration")
    except agent_bus.AgentBusError as e:
        print(f"register failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(resp, indent=2))
    return 0


def cmd_deregister(_args) -> int:
    try:
        resp = agent_bus.deregister()
    except agent_bus.AgentBusError as e:
        print(f"deregister failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(resp, indent=2))
    return 0


def cmd_handoff(args) -> int:
    try:
        resp = agent_bus.create_handoff(
            source_agent=BUS_AGENT_ID,
            target_agent=args.target,
            title=args.title,
            context_summary=args.context,
            priority=args.priority,
            suggested_approach=args.approach or "",
        )
    except agent_bus.AgentBusError as e:
        print(f"handoff failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(resp, indent=2))
    return 0


def cmd_drain(_args) -> int:
    from relay_drones import bus_worker

    return bus_worker.main(["--once"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="relay-drones bus")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="registry + pending handoff snapshot").set_defaults(func=cmd_status)
    sub.add_parser("register", help="join the shared agent registry").set_defaults(func=cmd_register)
    sub.add_parser("deregister", help="mark offline in the registry").set_defaults(func=cmd_deregister)
    sub.add_parser("drain", help="process our handoffs + mailbox once").set_defaults(func=cmd_drain)

    h = sub.add_parser("handoff", help="delegate work to another bus agent")
    h.add_argument("target", help="target agent id, e.g. claude_code, openclaw, hermes")
    h.add_argument("title")
    h.add_argument("context")
    h.add_argument("--priority", default="normal",
                   choices=("low", "normal", "high", "critical"))
    h.add_argument("--approach", default="", help="suggested approach for the target")
    h.set_defaults(func=cmd_handoff)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
