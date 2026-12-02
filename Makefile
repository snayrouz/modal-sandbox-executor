PY ?= python3
export PYTHONPATH := src:.

.PHONY: test test-offline smoke secrets hooks
test:          ## unit and integration tests on the local backend
	$(PY) -m pytest
test-offline:  ## same, with only loopback networking (Linux)
	scripts/offline.sh $(PY) -m pytest
smoke:         ## hostile suite + fairness demo on the local backend, no spend
	$(PY) -m sandbox_executor.cli hostile --backend local && $(PY) -m sandbox_executor.cli fairness --backend local
secrets:
	$(PY) scripts/check_secrets.py --tree && $(PY) scripts/check_secrets.py --history
hooks:
	git config core.hooksPath .githooks
