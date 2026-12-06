"""agent.py — the closed remediation loop, hand-rolled.

This is the ONLY module that translates named actions into fleet's `apply()`
schema, and one of the two loops that gate actions through
`guardrails.evaluate` (graph_agent.py is the same loop as a LangGraph graph).
Every action passes through the policy before it can touch the world;
translation to the world schema happens only after a decision permits it.

A "brain" is anything with:
    decide(view: dict) -> dict
returning a named action:
    {"action": <str>, "value": <any>, "diagnosis": <str>, "reason": <str>}
The brain sees only the device's observable view (telemetry) — never the hidden
fault.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from edgeops import guardrails

# Optional metrics. Imported guarded so the core stays runnable and
# dependency-free even if metrics.py / prometheus_client are unavailable.
try:
    from edgeops import metrics as _metrics
except Exception:  # pragma: no cover - defensive
    _metrics = None


def _emit_result(result: str) -> None:
    if _metrics is not None:
        _metrics.record_remediation(result)


def _emit_approval_hold() -> None:
    if _metrics is not None:
        _metrics.record_approval_hold()


# --------------------------------------------------------------------------- #
# Named action -> fleet apply() schema
# --------------------------------------------------------------------------- #
#
# Translation lives ONLY here, and is only ever reached after the policy permits
# the action.

_SET_PARAM = {
    "set_power_mode": "power_mode",
    "set_batch_size": "batch_size",
    "scale_workers": "worker_count",
}


def translate(action: str, value: Any) -> Dict[str, Any]:
    """Translate a named action into the world's apply() schema."""
    if action in _SET_PARAM:
        return {"type": "set_param", "param": _SET_PARAM[action], "value": value}
    if action == "restart_worker":
        return {"type": "restart_worker"}
    raise ValueError(f"no world translation for action {action!r}")


# --------------------------------------------------------------------------- #
# The closed loop
# --------------------------------------------------------------------------- #


def remediate(device, brain, audit, interactive: bool = False) -> Dict[str, Any]:
    """Run one decide -> gate -> act -> verify -> (rollback) cycle on a device.

    Calls the brain exactly once for its proposed action, then runs the rest of
    the cycle on that single decision via `remediate_with_decision`.
    """
    started = time.perf_counter()
    decision = brain.decide(device.view())
    if _metrics is not None:
        _metrics.observe_decision_latency(time.perf_counter() - started)
    return remediate_with_decision(device, decision, audit, interactive=interactive)


def remediate_with_decision(
    device, decision: Dict[str, Any], audit, interactive: bool = False
) -> Dict[str, Any]:
    """Run gate -> act -> verify -> (rollback) on a PRE-SUPPLIED decision.

    The brain is never consulted here, so a caller (e.g. the eval harness) can
    score the same single decision and still drive the real machinery.

    Returns a trace dict describing what happened. Records every phase to the
    audit log. The world is only ever changed through a policy-permitted action,
    and is restored from the snapshot if remediation fails to restore health.
    """
    snapshot = device.snapshot()
    trace: Dict[str, Any] = {
        "device_id": device.id,
        "healthy_before": device.is_healthy(),
    }

    proposed = decision
    action, value = proposed["action"], proposed["value"]
    trace["proposed"] = proposed
    audit.record(phase="proposed", device_id=device.id, **proposed)

    # Brain had nothing to propose — a distinct outcome from a policy DENY.
    # Never send a noop to the policy gate.
    if action == "noop":
        trace["applied"] = False
        trace["result"] = "no_diagnosis"
        audit.record(phase="result", device_id=device.id, result="no_diagnosis")
        _emit_result("no_diagnosis")
        return trace

    # 3. Gate the action through policy — always.
    decision = guardrails.evaluate(action, value)
    trace["verdict"] = {"status": decision.status, "reason": decision.reason}
    audit.record(
        phase="verdict",
        device_id=device.id,
        action=action,
        value=value,
        status=decision.status,
        reason=decision.reason,
    )

    if decision.status == guardrails.DENY:
        trace["approved"] = None
        trace["applied"] = False
        trace["result"] = "denied"
        audit.record(phase="result", device_id=device.id, result="denied")
        _emit_result("denied")
        return trace

    if decision.status == guardrails.NEEDS_APPROVAL:
        _emit_approval_hold()
        approved = guardrails.approver(action, value, interactive=interactive)
        trace["approved"] = approved
        audit.record(phase="approval", device_id=device.id, action=action, approved=approved)
        if not approved:
            trace["applied"] = False
            trace["result"] = "declined"
            audit.record(phase="result", device_id=device.id, result="declined")
            _emit_result("declined")
            return trace
    else:  # ALLOW
        trace["approved"] = None

    # 4. Translate to the world schema and apply.
    world_action = translate(action, value)
    device.apply(world_action)
    trace["applied"] = True
    audit.record(phase="applied", device_id=device.id, world_action=world_action)

    # 5. Verify; roll back if not healthy.
    if device.is_healthy():
        trace["healthy_after"] = True
        trace["result"] = "success"
        audit.record(phase="result", device_id=device.id, result="success")
        _emit_result("success")
    else:
        device.restore(snapshot)
        trace["healthy_after"] = False
        trace["result"] = "rolled_back"
        audit.record(phase="result", device_id=device.id, result="rolled_back")
        _emit_result("rolled_back")

    return trace


def sweep(fleet, brain, audit, interactive: bool = False) -> List[Dict[str, Any]]:
    """Remediate every currently-unhealthy device in the fleet."""
    traces = []
    for device_id in fleet.unhealthy():
        traces.append(remediate(fleet.get(device_id), brain, audit, interactive=interactive))
    return traces


# --------------------------------------------------------------------------- #
# Demo
# --------------------------------------------------------------------------- #


def _demo(backend: str = "mock", model: str = "qwen3:14b") -> None:
    from edgeops.brains import build_brain
    from edgeops.fleet import default_fleet
    from edgeops.guardrails import AuditLog

    fleet = default_fleet()
    fleet.get("edge-01").inject_fault("thermal")
    fleet.get("edge-03").inject_fault("latency")
    fleet.get("edge-04").inject_fault("error")

    print("unhealthy before:", fleet.unhealthy())

    audit = AuditLog()
    brain = build_brain(backend, model)
    for trace in sweep(fleet, brain, audit, interactive=False):
        print(
            f"{trace['device_id']}: diagnosed={trace['proposed']['diagnosis']} "
            f"action={trace['proposed']['action']} verdict={trace['verdict']['status']} "
            f"result={trace['result']}"
        )

    print("unhealthy after: ", fleet.unhealthy())


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the remediation loop demo.")
    parser.add_argument("--backend", choices=("mock", "ollama"), default="mock")
    parser.add_argument("--model", default="qwen3:14b")
    args = parser.parse_args()
    _demo(backend=args.backend, model=args.model)
