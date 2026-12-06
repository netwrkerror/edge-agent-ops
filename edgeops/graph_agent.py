"""graph_agent.py — the remediation loop as a LangGraph graph.

The same closed loop as agent.py — decide -> gate -> (approval) -> apply ->
verify -> (rollback) — expressed as a state graph instead of straight-line
code. The world (fleet.py), the policy (guardrails.py), the brains, and the
action translation (agent.translate) are reused unchanged; only the
orchestration differs.

What the graph adds over the hand-rolled loop:

  * Human approval is a real pause. A NEEDS_APPROVAL verdict interrupts the
    graph; nothing is applied until someone resumes the thread with a yes or
    a no. (agent.py asks `guardrails.approver` inline, which auto-approves in
    batch mode.)
  * State is checkpointed after every node, so a paused remediation survives
    the process exiting and can be resumed later, by another process.

Invariants carried over from agent.py:

  * No action reaches the world without passing `guardrails.evaluate`: the
    only path into `apply` runs through `gate`.
  * The brain sees only the device's observable view, never the hidden fault.
  * The device is snapshotted before any action and restored if health is not
    recovered.
  * Five distinct outcomes: success / rolled_back / denied / declined /
    no_diagnosis.

State holds plain data only (ids, dicts, flags) so it can be checkpointed.
The live device, the brain, and the audit log are not state: they are bound
into the nodes when the graph is built.

Use one thread per remediation. A thread is the checkpointed history of a
single run; starting a second run on the same thread would inherit the first
run's state.

LangGraph is an optional dependency (the `graph` extra). Nothing else in the
package imports this module unless the graph loop is asked for.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from edgeops import guardrails
from edgeops.agent import translate

# Optional metrics, guarded exactly as in agent.py.
try:
    from edgeops import metrics as _metrics
except Exception:  # pragma: no cover - defensive
    _metrics = None


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


class RemediationState(TypedDict, total=False):
    """Checkpointed state of one remediation. Plain, serializable data only."""

    device_id: str
    view: Dict[str, Any]  # what the brain is shown (telemetry; no fault)
    snapshot: Dict[str, Any]  # pre-action device state: the rollback target
    healthy_before: bool
    proposed: Dict[str, Any]  # the brain's named action
    verdict: Dict[str, str]  # {"status", "reason"} from the policy gate
    approved: Optional[bool]  # None unless approval was required
    applied: bool
    healthy_after: bool
    result: str


# The keys agent.remediate() reports in its trace. `trace()` projects graph
# state onto them, so both loops describe a remediation identically.
TRACE_KEYS = (
    "device_id",
    "healthy_before",
    "proposed",
    "verdict",
    "approved",
    "applied",
    "healthy_after",
    "result",
)


def trace(state: Dict[str, Any]) -> Dict[str, Any]:
    """Project graph state onto the trace shape agent.remediate() returns."""
    return {key: state[key] for key in TRACE_KEYS if key in state}


# --------------------------------------------------------------------------- #
# The graph
# --------------------------------------------------------------------------- #


def build_graph(get_device: Callable[[str], Any], brain, audit, checkpointer=None):
    """Compile the remediation graph.

    get_device   : device_id -> Device. `fleet.get` for a fleet, or a lambda
                   returning one device.
    brain        : anything with decide(view) -> named action. May be None when
                   every run is started with a pre-supplied decision.
    audit        : the AuditLog every phase is recorded to.
    checkpointer : where state is persisted. Defaults to in-memory; pass a
                   SqliteSaver (or any durable saver) to survive restarts.
    """

    def observe(state: RemediationState) -> Dict[str, Any]:
        device = get_device(state["device_id"])
        return {
            "snapshot": device.snapshot(),
            "view": device.view(),
            "healthy_before": device.is_healthy(),
        }

    def decide(state: RemediationState) -> Dict[str, Any]:
        # A caller (the eval harness) may supply the decision; then the brain
        # is not consulted, mirroring agent.remediate_with_decision.
        proposed = state.get("proposed")
        if proposed is None:
            started = time.perf_counter()
            proposed = brain.decide(state["view"])
            if _metrics is not None:
                _metrics.observe_decision_latency(time.perf_counter() - started)
        audit.record(phase="proposed", device_id=state["device_id"], **proposed)

        # Nothing to propose is its own outcome, distinct from a policy DENY.
        # A noop is never sent to the policy gate.
        if proposed["action"] == "noop":
            return {"proposed": proposed, "applied": False, "result": "no_diagnosis"}
        return {"proposed": proposed}

    def gate(state: RemediationState) -> Dict[str, Any]:
        action, value = state["proposed"]["action"], state["proposed"]["value"]
        decision = guardrails.evaluate(action, value)
        audit.record(
            phase="verdict",
            device_id=state["device_id"],
            action=action,
            value=value,
            status=decision.status,
            reason=decision.reason,
        )
        update: Dict[str, Any] = {
            "verdict": {"status": decision.status, "reason": decision.reason}
        }
        if decision.status == guardrails.DENY:
            update.update(approved=None, applied=False, result="denied")
        elif decision.status == guardrails.NEEDS_APPROVAL:
            # Counted here, not in `approval`: that node re-runs from its top
            # when the thread is resumed, which would count the hold twice.
            if _metrics is not None:
                _metrics.record_approval_hold()
        else:  # ALLOW
            update["approved"] = None
        return update

    def approval(state: RemediationState) -> Dict[str, Any]:
        # interrupt() pauses the graph here and hands this payload to the
        # caller. On resume the node runs again from the top and interrupt()
        # returns the human's answer — so nothing with a side effect may come
        # before this call.
        answer = interrupt(
            {
                "device_id": state["device_id"],
                "action": state["proposed"]["action"],
                "value": state["proposed"]["value"],
                "diagnosis": state["proposed"].get("diagnosis"),
                "reason": state["verdict"]["reason"],
            }
        )
        approved = bool(answer)
        audit.record(
            phase="approval",
            device_id=state["device_id"],
            action=state["proposed"]["action"],
            approved=approved,
        )
        if not approved:
            return {"approved": False, "applied": False, "result": "declined"}
        return {"approved": True}

    def apply(state: RemediationState) -> Dict[str, Any]:
        device = get_device(state["device_id"])
        world_action = translate(state["proposed"]["action"], state["proposed"]["value"])
        device.apply(world_action)
        audit.record(phase="applied", device_id=state["device_id"], world_action=world_action)
        return {"applied": True}

    def verify(state: RemediationState) -> Dict[str, Any]:
        healthy = get_device(state["device_id"]).is_healthy()
        if healthy:
            return {"healthy_after": True, "result": "success"}
        return {"healthy_after": False}

    def rollback(state: RemediationState) -> Dict[str, Any]:
        get_device(state["device_id"]).restore(state["snapshot"])
        return {"result": "rolled_back"}

    def record(state: RemediationState) -> Dict[str, Any]:
        # Every path ends here: the one place an outcome is written down.
        audit.record(phase="result", device_id=state["device_id"], result=state["result"])
        if _metrics is not None:
            _metrics.record_remediation(state["result"])
        return {}

    # Routing reads only what the node before it just wrote.

    def after_decide(state: RemediationState) -> str:
        return "record" if state["proposed"]["action"] == "noop" else "gate"

    def after_gate(state: RemediationState) -> str:
        status = state["verdict"]["status"]
        if status == guardrails.DENY:
            return "record"
        if status == guardrails.NEEDS_APPROVAL:
            return "approval"
        return "apply"

    def after_approval(state: RemediationState) -> str:
        return "apply" if state["approved"] else "record"

    def after_verify(state: RemediationState) -> str:
        return "record" if state["healthy_after"] else "rollback"

    builder = StateGraph(RemediationState)
    builder.add_node("observe", observe)
    builder.add_node("decide", decide)
    builder.add_node("gate", gate)
    builder.add_node("approval", approval)
    builder.add_node("apply", apply)
    builder.add_node("verify", verify)
    builder.add_node("rollback", rollback)
    builder.add_node("record", record)

    builder.add_edge(START, "observe")
    builder.add_edge("observe", "decide")
    builder.add_conditional_edges("decide", after_decide, ["gate", "record"])
    builder.add_conditional_edges("gate", after_gate, ["approval", "apply", "record"])
    builder.add_conditional_edges("approval", after_approval, ["apply", "record"])
    builder.add_edge("apply", "verify")
    builder.add_conditional_edges("verify", after_verify, ["rollback", "record"])
    builder.add_edge("rollback", "record")
    builder.add_edge("record", END)

    return builder.compile(checkpointer=checkpointer or InMemorySaver())


# --------------------------------------------------------------------------- #
# Driving a run: start, then resume if it paused for approval
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Run:
    """Where a remediation stands after the graph stopped.

    pending is the approval request (the interrupt payload) when the graph is
    paused waiting for a human, and None when the run has finished.
    """

    thread_id: str
    state: Dict[str, Any]
    pending: Optional[Dict[str, Any]] = None

    @property
    def finished(self) -> bool:
        return self.pending is None

    @property
    def trace(self) -> Dict[str, Any]:
        return trace(self.state)


def _config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def _run(graph, graph_input, thread_id: str) -> Run:
    graph.invoke(graph_input, _config(thread_id))
    snapshot = graph.get_state(_config(thread_id))
    pending = snapshot.interrupts[0].value if snapshot.interrupts else None
    return Run(thread_id=thread_id, state=dict(snapshot.values), pending=pending)


def start(
    graph,
    device_id: str,
    *,
    decision: Optional[Dict[str, Any]] = None,
    thread_id: Optional[str] = None,
) -> Run:
    """Begin a remediation on a fresh thread. Runs until it finishes or pauses
    for approval. Pass `decision` to skip the brain and gate that decision."""
    thread_id = thread_id or f"{device_id}-{uuid.uuid4().hex[:8]}"
    graph_input: Dict[str, Any] = {"device_id": device_id}
    if decision is not None:
        graph_input["proposed"] = decision
    return _run(graph, graph_input, thread_id)


def resume(graph, thread_id: str, approved: bool) -> Run:
    """Answer a paused thread's approval request and run it to the end."""
    return _run(graph, Command(resume=bool(approved)), thread_id)


def pending_runs(graph) -> List[Run]:
    """Every thread in the graph's checkpointer that is paused for approval."""
    thread_ids: List[str] = []
    for checkpoint in graph.checkpointer.list(None):
        thread_id = checkpoint.config["configurable"]["thread_id"]
        if thread_id not in thread_ids:
            thread_ids.append(thread_id)
    runs = []
    for thread_id in thread_ids:
        snapshot = graph.get_state(_config(thread_id))
        if snapshot.interrupts:
            runs.append(
                Run(thread_id, dict(snapshot.values), snapshot.interrupts[0].value)
            )
    return runs


# --------------------------------------------------------------------------- #
# Drop-in equivalents of agent.remediate / remediate_with_decision / sweep
# --------------------------------------------------------------------------- #
#
# Same signatures and the same trace as agent.py, so the eval harness and the
# parity tests can run either loop. An approval pause is answered on the spot by
# `guardrails.approver` — the same call agent.py makes — so batch behaviour
# matches. To leave a run paused for a human instead, use start() / resume().


def _answer_approval(graph, run: Run, interactive: bool) -> Run:
    if run.finished:
        return run
    approved = guardrails.approver(
        run.pending["action"], run.pending["value"], interactive=interactive
    )
    return resume(graph, run.thread_id, approved)


def remediate(device, brain, audit, interactive: bool = False) -> Dict[str, Any]:
    """Run one full remediation on a device through the graph."""
    graph = build_graph(lambda _device_id: device, brain, audit)
    return _answer_approval(graph, start(graph, device.id), interactive).trace


def remediate_with_decision(
    device, decision: Dict[str, Any], audit, interactive: bool = False
) -> Dict[str, Any]:
    """Run gate -> act -> verify -> (rollback) on a PRE-SUPPLIED decision."""
    graph = build_graph(lambda _device_id: device, None, audit)
    run = start(graph, device.id, decision=decision)
    return _answer_approval(graph, run, interactive).trace


def sweep(fleet, brain, audit, interactive: bool = False) -> List[Dict[str, Any]]:
    """Remediate every currently-unhealthy device in the fleet, one thread each."""
    graph = build_graph(fleet.get, brain, audit)
    return [
        _answer_approval(graph, start(graph, device_id), interactive).trace
        for device_id in fleet.unhealthy()
    ]


# --------------------------------------------------------------------------- #
# Demo: a remediation that pauses for approval and is resumed by a later process
# --------------------------------------------------------------------------- #
#
#   python -m edgeops.graph_agent run            # sweep a faulted fleet; exits
#                                                # with one remediation paused
#   python -m edgeops.graph_agent pending        # what is waiting for approval
#   python -m edgeops.graph_agent approve edge-04   (or: decline edge-04)
#
# Checkpoints go to SQLite and the audit log to a JSONL file, both under
# --state-dir, so the approval really is answered by a different process than
# the one that asked.
#
# The fleet is a simulation held in memory, so it does not outlive the process
# the way a real device would. Before resuming, the demo puts the device back
# into the state recorded in the checkpoint's pre-action snapshot. That stands
# in for "the device is still out there, still faulted" — it is the demo
# playing the world, not something the graph does.

DEFAULT_STATE_DIR = ".edgeops"


def _open_state(state_dir: str):
    """Durable checkpointer + file-backed audit log under state_dir."""
    import os
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    os.makedirs(state_dir, exist_ok=True)
    conn = sqlite3.connect(
        os.path.join(state_dir, "checkpoints.sqlite"), check_same_thread=False
    )
    audit = guardrails.AuditLog(path=os.path.join(state_dir, "audit.jsonl"))
    return SqliteSaver(conn), audit


def _describe(run: Run) -> str:
    if run.finished:
        proposed = run.state["proposed"]
        verdict = run.state.get("verdict", {}).get("status", "-")
        return (
            f"{run.state['device_id']}: diagnosed={proposed['diagnosis']} "
            f"action={proposed['action']} verdict={verdict} result={run.state['result']}"
        )
    return (
        f"{run.pending['device_id']}: diagnosed={run.pending['diagnosis']} "
        f"action={run.pending['action']} verdict=NEEDS_APPROVAL "
        f"PAUSED for approval (thread {run.thread_id})"
    )


def _cmd_run(args) -> int:
    from edgeops.brains import build_brain
    from edgeops.fleet import default_fleet

    fleet = default_fleet()
    fleet.get("edge-01").inject_fault("thermal")
    fleet.get("edge-03").inject_fault("latency")
    fleet.get("edge-04").inject_fault("error")
    print("unhealthy before:", fleet.unhealthy())

    checkpointer, audit = _open_state(args.state_dir)
    graph = build_graph(
        fleet.get, build_brain(args.backend, args.model), audit, checkpointer
    )
    paused = 0
    for device_id in fleet.unhealthy():
        run = start(graph, device_id)
        paused += 0 if run.finished else 1
        print(_describe(run))

    print("unhealthy after: ", fleet.unhealthy())
    if paused:
        print(
            f"{paused} remediation(s) waiting for a human. This process can exit; "
            "answer with `approve <device>` or `decline <device>`."
        )
    return 0


def _cmd_pending(args) -> int:
    from edgeops.fleet import default_fleet

    checkpointer, audit = _open_state(args.state_dir)
    runs = pending_runs(build_graph(default_fleet().get, None, audit, checkpointer))
    if not runs:
        print("nothing is waiting for approval")
    for run in runs:
        print(_describe(run))
    return 0


def _cmd_answer(args) -> int:
    from edgeops.fleet import default_fleet

    fleet = default_fleet()
    checkpointer, audit = _open_state(args.state_dir)
    graph = build_graph(fleet.get, None, audit, checkpointer)

    matches = [
        run
        for run in pending_runs(graph)
        if args.target in (run.thread_id, run.state["device_id"])
    ]
    if not matches:
        print(f"nothing waiting for approval matches {args.target!r}")
        return 1
    if len(matches) > 1:
        print(f"{len(matches)} paused threads match {args.target!r}; name one thread:")
        for run in matches:
            print("  " + _describe(run))
        return 1

    paused = matches[0]
    device = fleet.get(paused.state["device_id"])
    device.restore(paused.state["snapshot"])  # the demo playing the world; see above

    run = resume(graph, paused.thread_id, approved=args.command == "approve")
    print(_describe(run))
    print(f"{device.id} healthy: {device.is_healthy()}")
    return 0


def _cmd_diagram(args) -> int:
    from edgeops.fleet import default_fleet

    graph = build_graph(default_fleet().get, None, guardrails.AuditLog())
    print(graph.get_graph().draw_mermaid())
    return 0


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="The remediation loop as a LangGraph graph.")
    parser.add_argument(
        "--state-dir",
        default=DEFAULT_STATE_DIR,
        help="where checkpoints and the audit log are kept (default: %(default)s)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="sweep a faulted fleet; high-risk fixes pause")
    run.add_argument("--backend", choices=("mock", "ollama"), default="mock")
    run.add_argument("--model", default="qwen3:14b")
    run.set_defaults(handler=_cmd_run)

    pending = commands.add_parser("pending", help="list remediations waiting for approval")
    pending.set_defaults(handler=_cmd_pending)

    for name in ("approve", "decline"):
        answer = commands.add_parser(name, help=f"{name} a paused remediation and resume it")
        answer.add_argument("target", help="device id or thread id")
        answer.set_defaults(handler=_cmd_answer)

    diagram = commands.add_parser("diagram", help="print the graph as Mermaid")
    diagram.set_defaults(handler=_cmd_diagram)

    args = parser.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(_main())
