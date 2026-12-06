.PHONY: help install test demo agent eval export serve graph-run graph-pending graph-approve graph-decline obs-up obs-down clean

VENV ?= .venv
PY = $(VENV)/bin/python

# Brain selection for agent / eval / export / serve, e.g.
#   make eval BACKEND=ollama MODEL=qwen3:8b
BACKEND ?= mock
MODEL ?= qwen3:14b

# Which remediation loop the eval drives: handrolled (agent.py) or graph (LangGraph).
#   make eval LOOP=graph
LOOP ?= handrolled

# The paused remediation to answer, by device id or thread id.
#   make graph-approve DEVICE=edge-04
DEVICE ?= edge-04

help:                   ## list the targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install:                ## create the venv and install the package with all extras
	python3 -m venv $(VENV)
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev,metrics,graph]"

test:                   ## run the test suite
	$(PY) -m pytest

demo:                   ## fleet simulator demo: inject a fault, apply the fix, watch health restore
	$(PY) -m edgeops.fleet

agent:                  ## run the remediation loop over a faulted fleet
	$(PY) -m edgeops.agent --backend $(BACKEND) --model $(MODEL)

eval:                   ## score a brain against the evaluation scenarios
	$(PY) -m edgeops.eval.evaluate --backend $(BACKEND) --model $(MODEL) --loop $(LOOP)

export:                 ## record a run to run.json for the dashboard
	$(PY) -m scripts.export_run --backend $(BACKEND) --model $(MODEL)

serve:                  ## serve live Prometheus metrics on :8000
	$(PY) -m scripts.serve_live --backend $(BACKEND) --model $(MODEL)

graph-run:              ## LangGraph loop: sweep a faulted fleet; high-risk fixes pause for approval
	$(PY) -m edgeops.graph_agent run --backend $(BACKEND) --model $(MODEL)

graph-pending:          ## LangGraph loop: list remediations waiting for approval
	$(PY) -m edgeops.graph_agent pending

graph-approve:          ## LangGraph loop: approve and resume a paused remediation
	$(PY) -m edgeops.graph_agent approve $(DEVICE)

graph-decline:          ## LangGraph loop: decline a paused remediation
	$(PY) -m edgeops.graph_agent decline $(DEVICE)

obs-up:                 ## start Prometheus (:9090) + Grafana (:3000)
	docker compose up

obs-down:               ## stop and remove the observability containers
	docker compose down

clean:                  ## remove the venv and caches
	rm -rf $(VENV) .pytest_cache .edgeops *.egg-info build dist
