.PHONY: help install test demo agent eval export serve obs-up obs-down clean

VENV ?= .venv
PY = $(VENV)/bin/python

# Brain selection for agent / eval / export / serve, e.g.
#   make eval BACKEND=ollama MODEL=qwen3:8b
BACKEND ?= mock
MODEL ?= qwen3:14b

help:                   ## list the targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

install:                ## create the venv and install the package with dev + metrics extras
	python3 -m venv $(VENV)
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev,metrics]"

test:                   ## run the test suite
	$(PY) -m pytest

demo:                   ## fleet simulator demo: inject a fault, apply the fix, watch health restore
	$(PY) -m edgeops.fleet

agent:                  ## run the remediation loop over a faulted fleet
	$(PY) -m edgeops.agent --backend $(BACKEND) --model $(MODEL)

eval:                   ## score a brain against the evaluation scenarios
	$(PY) -m edgeops.eval.evaluate --backend $(BACKEND) --model $(MODEL)

export:                 ## record a run to run.json for the dashboard
	$(PY) -m scripts.export_run --backend $(BACKEND) --model $(MODEL)

serve:                  ## serve live Prometheus metrics on :8000
	$(PY) -m scripts.serve_live --backend $(BACKEND) --model $(MODEL)

obs-up:                 ## start Prometheus (:9090) + Grafana (:3000)
	docker compose up

obs-down:               ## stop and remove the observability containers
	docker compose down

clean:                  ## remove the venv and caches
	rm -rf $(VENV) .pytest_cache *.egg-info build dist
