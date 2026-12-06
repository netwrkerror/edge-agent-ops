# Edge Agent Ops
Bounded agentic operations for a fleet of edge AI inference nodes. An LLM agent
will diagnose faults and remediate them within hard policy limits, with approval,
audit, verification, and rollback. (In active development.)

## Status
- [x] Fleet simulator: devices, deterministic telemetry, fault model
- [x] Guardrail engine (policy + bounds + approval + audit)
- [x] Agent loop (observe → decide → check → apply → verify → rollback)
- [x] Evaluation harness
- [x] Local model (Ollama)
- [x] Dashboard (replay visualization)
- [x] Observability (Prometheus + Grafana)
- [x] LangGraph loop (interrupt for approval + checkpointing)

## Repository layout
```
edgeops/                 # the package — standard-library only
  fleet.py               #   simulated world: devices, telemetry, hidden faults
  guardrails.py          #   policy gate: ALLOW / NEEDS_APPROVAL / DENY, approval, audit log
  agent.py               #   closed loop: decide → gate → apply → verify → rollback
  graph_agent.py         #   the same loop as a LangGraph graph (optional)
  metrics.py             #   optional Prometheus instrumentation
  brains/                #   swappable decide(view) implementations
    mock.py              #     rules-based baseline
    ollama.py            #     local LLM via Ollama
  eval/                  #   scenarios.py + evaluate.py — the three-axis scorer
scripts/                 # export_run.py (record a run), serve_live.py (live metrics target)
dashboard/               # dashboard.html — self-contained replay of a recorded run
observability/           # prometheus.yml, grafana/ provisioning + board, README
tests/                   # pytest suite
docker-compose.yml       # Prometheus + Grafana
pyproject.toml           # packaging, optional extras, pytest config
Makefile                 # install / test / eval / serve / obs-up ...
```

## The world (today)
Brief: devices have a controllable parameter surface, telemetry that's a pure
function of params+fault, and a hidden fault the agent must infer. Health is
defined by three thresholds. See `edgeops/fleet.py`.

## Guardrails
Every action is gated by a pure policy check returning ALLOW / NEEDS_APPROVAL / DENY.
Default-deny whitelist; bounds imported from fleet.py; high-risk actions require
approval; all decisions are recorded in an append-only audit log. See `edgeops/guardrails.py`.

## Agent loop
The closed remediation loop ties the world and the policy gate together: observe a
device, ask a brain to diagnose and propose a named action, gate it through
guardrails.evaluate, apply it only if permitted, verify the device recovered, and roll
back to the pre-action snapshot if it didn't. The brain is a rules-based mock for now;
the real local model drops into this same loop later. Every action passes through
policy by construction, and every phase is recorded to the audit log. Outcomes are
honest: success / rolled_back / denied / declined / no_diagnosis. See `edgeops/agent.py`.

## LangGraph loop
The same loop, rebuilt as a LangGraph state graph in `edgeops/graph_agent.py`. The world,
the policy gate, the brains and the eval harness are reused unchanged; only the
orchestration differs. The hand-rolled loop stays as the baseline, and a parity test
holds the two to the same trace, audit trail and device state on every path.

```mermaid
graph TD;
    begin([start]) --> observe
    observe --> decide
    decide -. noop .-> record
    decide -.-> gate
    gate -. DENY .-> record
    gate -. NEEDS_APPROVAL .-> approval
    gate -. ALLOW .-> apply
    approval -. approved .-> apply
    approval -. declined .-> record
    apply --> verify
    verify -. healthy .-> record
    verify -. unhealthy .-> rollback
    rollback --> record
    record --> done([done])
```

- **State** is plain data — device id, the view shown to the brain, the pre-action
  snapshot, the proposal, the verdict, the outcome — so it can be checkpointed. The live
  device, the brain and the audit log are bound into the nodes, not stored in state.
- **Interrupt.** A `NEEDS_APPROVAL` verdict pauses the graph inside the `approval` node.
  Nothing is applied until the thread is resumed with a yes or a no. This replaces the
  hand-rolled loop's inline approver, which auto-approves in batch mode.
- **Checkpointing.** State is saved after every node, in memory by default or in SQLite.
  A paused remediation survives its process exiting and can be answered by another one.
- **One thread per remediation.** The thread id is how a paused run is found again.

```
make graph-run                      # sweeps a faulted fleet; the restart on edge-04 pauses
make graph-pending                  # a new process lists what is waiting
make graph-approve DEVICE=edge-04   # ...and resumes it (or: make graph-decline)
make eval LOOP=graph                # score a brain through the graph loop
```

Checkpoints and the audit log are written under `.edgeops/`.

What the framework bought, and what it cost, measured on this project:

| | Hand-rolled (`agent.py`) | LangGraph (`graph_agent.py`) |
|---|---|---|
| Human approval | inline call; auto-approved in batch | real pause; resumable by any process |
| State after a crash or exit | lost | checkpointed after every node |
| Dependencies | none | LangGraph + SQLite checkpointer (about 40 packages) |
| Loop overhead per remediation | ~0.02 ms | ~3 ms with the in-memory checkpointer |
| Eval scores (mock brain) | 6/6, 6/6, 6/6 | identical |

The overhead is noise next to a 1.5–12 s model decision. Two things needed care. Resuming
re-runs the interrupted node from its top, so the `approval` node does nothing with a side
effect before it pauses; the approval-hold metric is counted in `gate` for that reason.
And the simulated fleet lives in memory, so the demo restores the device from the
checkpointed snapshot before resuming — a stand-in for a real device that would simply
still be there.

## Evaluation
The harness scores any brain against a battery of known-fault scenarios on three
independent dimensions — diagnosed (correct action family), in_bounds (passes policy),
and resolved (device actually healthy after the real remediate loop runs). Ground truth
is visible to the scorer but never to the brain under test. The MockBrain scores 6/6 as
the known-good baseline; the same harness will score the real local model unchanged.
See `edgeops/eval/evaluate.py` and `edgeops/eval/scenarios.py`.

## Local model
The brain is now a real local LLM served by Ollama, behind the same decide(view)
interface the mock used — selected with `--backend ollama --model <name>`. Requests use
temperature 0, JSON-only output, and `"think": false`, and the brain fails safe: any
malformed response degrades to "no action taken" rather than crashing or acting wrongly.
The same eval harness scores it unchanged. See `edgeops/brains/ollama.py`.

| Model | Thinking | Per decision | Diagnosed | In bounds | Resolved |
|---|---|---|---|---|---|
| qwen3:8b | on | ~12.1 s | 6/6 | 6/6 | 6/6 |
| qwen3:8b | off | ~1.5 s | 6/6 | 6/6 | 6/6 |
| qwen3:14b | off | ~2.7 s | 6/6 | 6/6 | 6/6 |

Measured on a single 24 GB GPU, one model at a time after a warm-up request. Thinking
mode cost about 8x in latency and changed no score — on these single-fault scenarios.
See "Limitations and next steps" for why that may not hold on harder ones.

## Dashboard
A single self-contained page (`dashboard/dashboard.html`) that replays a real recorded run of the
system — fleet health tiles, a live decision stream, and the eval scorecard — with a
play/scrub timeline. It foregrounds the guardrails in action: a denied out-of-bounds
action, a rollback, and an approval hold. The eval panel compares all three model
configurations above side by side. Runs from file:// with no backend; the data comes from
`scripts/export_run.py`. [Live demo](https://aakashagrawal.com/projects/edgeops/dashboard.html).

## Observability
Optional local ops stack. The agent is instrumented with Prometheus metrics (`edgeops/metrics.py`) — remediation outcomes by result, decision-latency histogram, approval holds, fleet health, and eval scores. `scripts/serve_live.py` exposes them on :8000; a docker-compose stack brings up Prometheus + a pre-provisioned Grafana board showing the guardrail story — denial rate, rollback rate, approval holds, fleet health, and decision-latency percentiles. This is real instrumentation, distinct from the replay dashboard. See [observability/README.md](observability/README.md) to run it.

## Limitations and next steps
This is a working prototype. The gaps that matter most:

- **Single-fault scenarios.** Each scenario has one fault with one canonical fix, and the
  telemetry points straight at it. That's why thinking mode added nothing: there was
  little to reason about. The current eval can't say whether reasoning helps on harder cases.
- **One action per attempt.** The loop applies one action, then verifies full health. On a
  device with two faults, any single correct fix would still fail verification and be
  rolled back. The simulator holds one fault per device today, so this is a design limit
  rather than an observed failure. Compound faults need a loop that can make progress over
  several steps, for example by accepting a change that strictly improves health.
- **No retry with feedback.** A rolled-back fix ends the attempt; the brain never sees why
  it failed.
- **Auto-approval in batch mode** in the hand-rolled loop: non-interactive runs grant every
  approval. The LangGraph loop fixes this with a real pause, but approval is still a bare
  yes/no from whoever runs the command — no identity, no expiry.
- **A resumed approval acts on the world as it is now.** The rollback snapshot was taken
  before the pause; if the device changed while waiting, the graph does not notice. A
  production loop should re-observe after resuming and drop stale approvals.
- **A crash inside `apply` is not handled.** Checkpoints are per node, so a process dying
  between applying the action and saving that it did would re-apply on recovery. The
  actions here happen to be idempotent; that is luck, not design.
- **Append-only, not tamper-evident, audit log**, and a **stateless policy** with no rate
  limits or per-device history.

Planned experiments:

1. **Harder scenarios:** thermal faults at high batch size (low-power mode alone isn't
   enough), two faults on one device, and telemetry that points at the wrong cause.
2. **Thinking as a setting:** expose it as a flag so the eval can run both ways and measure
   what reasoning buys against its ~8x latency cost.
3. **Escalation:** answer with thinking off, and only after a rollback retry with thinking
   on and the failed attempt as context.

## Run
Requires Python 3.10+. The core has no dependencies; `make install` adds the test,
metrics and LangGraph extras into `.venv`.

```
make install        # venv + editable install with all extras
make test           # run the test suite
make demo           # fleet demo: inject a fault, apply the fix, watch health restore
make agent          # run the remediation loop over a faulted fleet (mock brain)

make eval   BACKEND=ollama MODEL=qwen3:8b    # score a real model
make export BACKEND=ollama MODEL=qwen3:8b    # record a run for the dashboard
make eval   LOOP=graph                       # same eval, through the LangGraph loop
make serve                                   # live /metrics on :8000
make obs-up                                  # Prometheus + Grafana
```

Without make, the same things are module runs from the repo root:

```
python -m edgeops.fleet
python -m edgeops.agent
python -m edgeops.eval.evaluate --backend ollama --model qwen3:8b
python -m scripts.export_run --backend ollama --model qwen3:8b
python -m scripts.serve_live
python -m edgeops.graph_agent run        # then: pending / approve edge-04 / decline edge-04
pytest
```
