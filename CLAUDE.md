# CLAUDE.md — project context

## What this is
A local, private-AI system (in progress): an LLM agent will monitor a fleet of edge AI
inference nodes, diagnose faults, and remediate them ONLY within hard policy limits,
with approval, audit, verification, and rollback. The product is the guardrail +
evaluation harness, not the agent.

## Status
Built step by step. Steps 1–7 are complete: fleet simulator, guardrails, agent loop,
evaluation harness, Ollama brain, replay dashboard, observability. The code was then
restructured into the `edgeops` package with no behavior change. Step 8 added a second
implementation of the loop as a LangGraph graph, alongside the hand-rolled one.

## Layout
- edgeops/ — the installable package (core is standard-library only).
  - edgeops/brains/ — brain implementations behind decide(view).
  - edgeops/eval/ — evaluation scenarios and scorer.
- scripts/ — runnable entry points that drive the package (export_run, serve_live).
- dashboard/ — the static replay page.
- observability/ — Prometheus config, Grafana provisioning and board, and its README.
- tests/ — the pytest suite; one test module per source module.
- Root: docker-compose.yml, pyproject.toml (packaging, extras, pytest config), Makefile.
- Imports are always absolute from the package root (`from edgeops.fleet import ...`).
  Modules run as `python -m edgeops.<module>` / `python -m scripts.<script>` from the
  repo root, or through the Makefile targets.

## Modules
- edgeops/fleet.py — the simulated world. Devices with Params (action surface),
  Telemetry (pure function of params+fault, read-only), and a hidden fault.
  Health thresholds and param ranges are defined here and are the single source
  of truth. view() exposes telemetry only; the fault stays hidden (the agent must
  infer it). snapshot()/restore() support rollback. REMEDIATION/remediation_for
  encode ground-truth fixes — for the world/eval ONLY; the agent under test must
  never import them or read .fault.
  
- edgeops/guardrails.py — the policy gate. evaluate(action, value) is a PURE function
  returning ALLOW/NEEDS_APPROVAL/DENY. Default-deny whitelist of NAMED actions;
  bounds imported from fleet.py (never hardcoded). Approval workflow for high-risk
  actions; append-only AuditLog.

- edgeops/agent.py — the hand-rolled closed remediation loop. The ONLY module that
  translates named actions into fleet's apply() schema, and (with graph_agent.py) one
  of the two loops that gate actions through guardrails.evaluate.
  remediate() runs snapshot → decide → gate → apply → verify → rollback; sweep()
  runs it over every unhealthy device.

- edgeops/graph_agent.py — the same loop as a LangGraph graph (optional `graph` extra).
  Nodes: observe → decide → gate → approval → apply → verify → rollback → record, with
  conditional edges on the proposal, the verdict, the approval and health. State is plain
  serializable data; the device, brain and audit log are bound into the nodes by
  build_graph(get_device, brain, audit, checkpointer). NEEDS_APPROVAL pauses in the
  approval node via interrupt(); start()/resume() drive a thread and return a Run whose
  `pending` is the approval request. remediate / remediate_with_decision / sweep mirror
  agent.py's signatures and trace exactly, answering a pause with guardrails.approver,
  so eval and the parity tests can run either loop. The __main__ CLI (run / pending /
  approve / decline / diagram) demos a pause answered by a later process, with SQLite
  checkpoints and a JSONL audit log under .edgeops/. Reuses agent.translate; agent.py's
  logic is untouched by it.

- edgeops/brains/ — brains behind the decide(view)->named-action interface.
  build_brain(backend, model) in __init__.py is the single place a brain is selected;
  entry points call it rather than constructing brains themselves.

- edgeops/brains/mock.py — MockBrain: the rules-based baseline. Proposes actions from
  telemetry only (never the hidden fault).

- edgeops/eval/scenarios.py — evaluation scenarios: each builds a fresh faulted device and declares
  the ground-truth fault. Params kept in solvable ranges (single canonical fix suffices).

- edgeops/eval/evaluate.py — scores any brain (decide(view) interface) on three INDEPENDENT
  dimensions: diagnosed (by action family, not exact value), in_bounds (non-DENY), and
  resolved (healthy after the real remediate loop — `loop="handrolled"` for agent.py,
  `loop="graph"` for graph_agent.py, the latter imported lazily). The scorer may read ground
  truth; the brain under test sees only device.view().

- edgeops/brains/ollama.py — OllamaBrain: a real local LLM behind the decide(view)->named-action
  interface. Imports action set/bounds/thresholds from fleet.py so the prompt can't drift.
  As repeatable as an LLM gets (temp 0, JSON format, "think": false sent to Ollama to
  disable qwen3's thinking mode). decide() NEVER raises: bad/unreachable responses
  return a noop/parse_error fallback. Selected via --backend ollama; lazily imported so
  the mock path stays dependency-free.

- scripts/export_run.py — runs the real fleet+agent+eval and serializes a scripted, staggered
  run to run.json (the data contract the dashboard consumes). Per-device frames carry
  healthy, injected_fault (what was injected — NOT necessarily the current problem; eco
  masks thermal without clearing it, restart truly clears error), and a derived display
  status (healthy/remediating/awaiting_approval). Uses existing modules unchanged; mock
  default (zero deps), --backend ollama for a real-model recording. run.json is a build
  artifact (gitignored); the dashboard inlines a recorded run for the web.

- dashboard/dashboard.html — self-contained replay visualization of a recorded run (inlined via
  export_run.py). Reads through loadRun() (replay mode inlined; live mode = fetch, a
  one-line change). Renders fleet tiles / decision stream / eval card, driven by a single
  currentTick that a play/scrub control animates. Deploys as a static file. This is a
  replay visualization, NOT observability (that is the separate Prometheus/Grafana
  stack under observability/).

- edgeops/metrics.py — optional Prometheus instrumentation. Exposes edgeops_* metrics
  (remediations_total by result, decision_latency_seconds histogram, approval_holds_total,
  fleet_healthy gauge, eval_score gauges) via prometheus_client at /metrics. Isolated
  behind a thin record_* API with a no-op fallback, so the core runs without the lib and
  agent.py/guardrails.py never import prometheus types.

- scripts/serve_live.py — a live Prometheus target: continuous sweeps that rotate through all
  outcomes (success/denied/rolled_back/declined/no_diagnosis) and oscillate fleet health,
  serving /metrics on :8000. Mock backend by default (fast; the loop is about metric
  activity, not model quality — the real-model latency story lives in the eval on the
  dashboard).

## Invariants (additions)
- No action reaches the world without passing guardrails.evaluate first.
- evaluate() is pure: no mutation, no I/O. Anything not whitelisted is DENIED.
- Bounds come from fleet.py; the policy layer imports, never redefines them.
- The agent never applies an action without an ALLOW/approved verdict; translation
  to the world schema happens only after the gate.
- Every remediation snapshots first and rolls back if health isn't restored.
- The agent is the sole writer to the AuditLog; evaluate() stays pure.
- Four honest outcomes — success / rolled_back / denied / no_diagnosis — kept
  distinct so the audit trail tells the truth about why nothing changed.
- Eval scores three dimensions independently; never collapse them into one pass/fail.
- diagnosed is matched by action family, never exact value.
- resolved must run the real remediate loop, not a re-implementation.
- Only the scorer reads ground truth (.fault / remediation_for); the brain never does.
- Brains are swappable behind decide(view); adding/changing a brain must not modify
  agent.py, guardrails.py, fleet.py — wiring is config-only.
- decide() must never raise; malformed model output degrades to no_diagnosis.
- remediate_with_decision is the single gate→apply→verify→rollback path; the policy gate
  runs on every decision, brain-supplied or eval-supplied.
- There are two loops and they must agree: tests/test_graph_agent.py holds graph_agent
  to the same trace, audit records and device state as agent.py on every outcome. A
  change to one loop's behavior must be made in both, or the parity test fails.
- agent.py and graph_agent.py are the only callers of guardrails.evaluate; in the graph
  the only path into the apply node runs through the gate node. Action translation
  still lives only in agent.translate.
- Graph state is plain serializable data. Never put a Device, a brain or the AuditLog in
  state.
- A node that calls interrupt() re-runs from its top on resume, so nothing with a side
  effect (audit record, metric, world change) may come before the interrupt() call.
- One thread per remediation; never start a second run on an existing thread id.
- langgraph is optional and imported only by graph_agent.py; other modules import
  graph_agent lazily. Its tests skip when the library is absent.
- prometheus_client is optional; metrics calls are guarded so the core and existing tests
  stay dependency-free. Metric instrumentation lives only in metrics.py.
- The live loop uses the mock brain by default; the real model is not run on the 2s cadence.

## Data contract (run.json)
{ meta, timeline:[{tick, fleet:[{id,site,params,telemetry,healthy,injected_fault,status}],
  events:[{device_id,diagnosis,action,value,verdict,approved,result}]}], eval:{by_model:[...]} }
- healthy drives tile color; injected_fault is historical, not current.
- status is the display state; the dashboard renders it directly (renderer stays dumb).

## Conventions
- Python 3.10+, standard library only for the core. Optional extras are declared in
  pyproject.toml (metrics, graph, dev) and imported guarded or lazily.
- Small, single-responsibility modules; clear names; pure functions for policy checks.
- After each step, the code must run, and we commit before moving on.
- Every module ships with pytest tests under tests/ that prove its contract/invariants.
  Test behavior and boundaries, not trivial getters.
- One action vocabulary at the policy boundary: named actions
  (set_power_mode/set_batch_size/scale_workers/restart_worker). The agent
  translates these to fleet's apply() schema; the world is not given action names.
- Bounds are defined once in fleet.py and imported by the policy layer.

## How to work
Do ONE step at a time. Don't build ahead. Don't create modules that haven't been asked for.