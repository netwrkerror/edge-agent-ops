"""Tests for the LangGraph remediation loop (graph_agent.py).

Three things are proven here:
  * parity      — the graph produces the same trace, audit trail, and device
                  state as the hand-rolled loop in agent.py, on every path;
  * interrupt   — a NEEDS_APPROVAL verdict really pauses, touching nothing
                  until a human answers;
  * checkpoints — a paused run survives the process that started it.
"""

import sqlite3

import pytest

pytest.importorskip("langgraph")

from edgeops import agent, graph_agent, guardrails  # noqa: E402
from edgeops.brains import MockBrain  # noqa: E402
from edgeops.eval.evaluate import run_eval  # noqa: E402
from edgeops.fleet import Device, Fleet  # noqa: E402
from edgeops.guardrails import AuditLog  # noqa: E402


def make_device(fault=None) -> Device:
    d = Device(id="edge-test", site="plant-test")
    if fault:
        d.inject_fault(fault)
    return d


class StubBrain:
    """A brain that always proposes a fixed named action, and counts its calls."""

    def __init__(self, action, value=None, diagnosis="stub", reason="stub"):
        self._proposal = {
            "action": action,
            "value": value,
            "diagnosis": diagnosis,
            "reason": reason,
        }
        self.calls = 0

    def decide(self, view):
        self.calls += 1
        return dict(self._proposal)


def phases(audit):
    return [e["phase"] for e in audit.events]


def without_timestamps(audit):
    return [{k: v for k, v in e.items() if k != "ts"} for e in audit.events]


# --------------------------------------------------------------------------- #
# Parity with the hand-rolled loop
# --------------------------------------------------------------------------- #

# (fault, brain factory, approver answer, expected result) — one per outcome.
PATHS = [
    ("thermal", MockBrain, True, "success"),
    ("latency", MockBrain, True, "success"),
    ("error", MockBrain, True, "success"),  # via approval
    ("error", MockBrain, False, "declined"),
    ("thermal", lambda: StubBrain("scale_workers", 8), True, "rolled_back"),
    ("thermal", lambda: StubBrain("set_batch_size", 999), True, "denied"),
    ("thermal", lambda: StubBrain("reboot_everything"), True, "denied"),  # not whitelisted
    ("thermal", lambda: StubBrain("noop"), True, "no_diagnosis"),
]


@pytest.mark.parametrize("fault, make_brain, approve, expected", PATHS)
def test_graph_matches_handrolled_loop(monkeypatch, fault, make_brain, approve, expected):
    monkeypatch.setattr(guardrails, "approver", lambda *a, **k: approve)

    hand_device, graph_device = make_device(fault), make_device(fault)
    hand_audit, graph_audit = AuditLog(), AuditLog()

    hand_trace = agent.remediate(hand_device, make_brain(), hand_audit)
    graph_trace = graph_agent.remediate(graph_device, make_brain(), graph_audit)

    assert graph_trace["result"] == expected
    assert graph_trace == hand_trace  # same trace, key for key
    assert without_timestamps(graph_audit) == without_timestamps(hand_audit)
    assert graph_device.snapshot() == hand_device.snapshot()  # same world afterwards


def test_eval_scores_are_identical_on_both_loops():
    assert run_eval(MockBrain(), loop="graph") == run_eval(MockBrain(), loop="handrolled")


def test_eval_rejects_an_unknown_loop():
    with pytest.raises(ValueError):
        run_eval(MockBrain(), loop="nope")


def test_supplied_decision_never_consults_a_brain():
    d = make_device("thermal")
    decision = {"action": "set_power_mode", "value": "eco", "diagnosis": "thermal", "reason": "r"}
    # brain=None inside remediate_with_decision: any decide() call would raise.
    trace = graph_agent.remediate_with_decision(d, decision, AuditLog())
    assert trace["result"] == "success"
    assert d.is_healthy()


def test_sweep_only_touches_unhealthy_devices():
    healthy = Device(id="edge-ok", site="s")
    faulted = Device(id="edge-bad", site="s")
    faulted.inject_fault("thermal")
    fleet = Fleet([healthy, faulted])

    healthy_before = healthy.snapshot()
    traces = graph_agent.sweep(fleet, MockBrain(), AuditLog())

    assert [t["device_id"] for t in traces] == ["edge-bad"]
    assert healthy.snapshot() == healthy_before
    assert fleet.unhealthy() == []


# --------------------------------------------------------------------------- #
# Interrupt: approval is a real pause
# --------------------------------------------------------------------------- #


def paused_run(brain=None):
    """A graph stopped at the approval interrupt for an error-faulted device."""
    device = make_device("error")
    audit = AuditLog()
    graph = graph_agent.build_graph(lambda _id: device, brain or MockBrain(), audit)
    run = graph_agent.start(graph, device.id)
    return graph, run, device, audit


def test_needs_approval_pauses_before_touching_the_world():
    graph, run, device, audit = paused_run()
    before = make_device("error").snapshot()

    assert not run.finished
    assert run.pending["action"] == "restart_worker"
    assert run.pending["device_id"] == device.id
    assert "result" not in run.state
    assert device.snapshot() == before  # nothing applied while waiting
    assert phases(audit) == ["proposed", "verdict"]  # no approval, no result yet
    assert [r.thread_id for r in graph_agent.pending_runs(graph)] == [run.thread_id]


def test_approving_resumes_to_success():
    graph, run, device, audit = paused_run()
    done = graph_agent.resume(graph, run.thread_id, approved=True)

    assert done.finished
    assert done.trace["approved"] is True
    assert done.trace["result"] == "success"
    assert device.is_healthy()
    assert phases(audit) == ["proposed", "verdict", "approval", "applied", "result"]
    assert graph_agent.pending_runs(graph) == []


def test_declining_resumes_to_declined_and_changes_nothing():
    graph, run, device, audit = paused_run()
    before = device.snapshot()
    done = graph_agent.resume(graph, run.thread_id, approved=False)

    assert done.trace["approved"] is False
    assert done.trace["applied"] is False
    assert done.trace["result"] == "declined"
    assert device.snapshot() == before
    assert phases(audit) == ["proposed", "verdict", "approval", "result"]


def test_resume_does_not_repeat_work_done_before_the_pause():
    # Resuming re-runs the approval node from its top. The brain call, the
    # policy check, and their audit records all happened in earlier nodes and
    # must not happen again.
    brain = StubBrain("restart_worker", diagnosis="error")
    graph, run, device, audit = paused_run(brain)
    graph_agent.resume(graph, run.thread_id, approved=True)

    assert brain.calls == 1
    assert phases(audit).count("proposed") == 1
    assert phases(audit).count("verdict") == 1
    assert phases(audit).count("approval") == 1


def test_approval_hold_is_counted_once_across_pause_and_resume():
    prometheus_client = pytest.importorskip("prometheus_client")

    def holds():
        return prometheus_client.REGISTRY.get_sample_value("edgeops_approval_holds_total") or 0.0

    before = holds()
    graph, run, device, audit = paused_run()
    graph_agent.resume(graph, run.thread_id, approved=True)
    assert holds() == before + 1


def test_each_remediation_gets_its_own_thread():
    device = make_device("error")
    graph = graph_agent.build_graph(lambda _id: device, MockBrain(), AuditLog())
    first = graph_agent.start(graph, device.id)
    second = graph_agent.start(graph, device.id)
    assert first.thread_id != second.thread_id
    assert len(graph_agent.pending_runs(graph)) == 2


# --------------------------------------------------------------------------- #
# Checkpointing: a paused run outlives the process that started it
# --------------------------------------------------------------------------- #


def test_paused_run_resumes_from_sqlite_in_a_fresh_process(tmp_path):
    sqlite_saver = pytest.importorskip("langgraph.checkpoint.sqlite")
    db = str(tmp_path / "checkpoints.sqlite")

    # --- "process 1": start, pause for approval, then go away --------------
    conn = sqlite3.connect(db, check_same_thread=False)
    device = make_device("error")
    graph = graph_agent.build_graph(
        lambda _id: device, MockBrain(), AuditLog(), sqlite_saver.SqliteSaver(conn)
    )
    thread_id = graph_agent.start(graph, device.id).thread_id
    conn.close()
    del graph, device

    # --- "process 2": nothing shared but the database file -----------------
    conn = sqlite3.connect(db, check_same_thread=False)
    world = {}
    audit = AuditLog()
    # No brain: the decision was made, and checkpointed, before the pause.
    graph = graph_agent.build_graph(
        lambda device_id: world[device_id], None, audit, sqlite_saver.SqliteSaver(conn)
    )
    [paused] = graph_agent.pending_runs(graph)
    assert paused.thread_id == thread_id
    assert paused.pending["action"] == "restart_worker"

    # The simulated device does not outlive a process; put it back as the
    # checkpoint recorded it, the way a real device would simply still be there.
    device = Device(id="placeholder", site="placeholder")
    device.restore(paused.state["snapshot"])
    world[device.id] = device
    assert not device.is_healthy()

    done = graph_agent.resume(graph, thread_id, approved=True)
    conn.close()

    assert done.trace["result"] == "success"
    assert device.is_healthy()
    assert phases(audit) == ["approval", "applied", "result"]  # only the post-pause phases
