PY ?= python3
export PYTHONPATH := src:.

.PHONY: test test-offline smoke secrets hooks

test:            ## unit + integration tests against local fakes
	$(PY) -m pytest

test-offline:    ## same, inside a network namespace with only loopback (Linux)
	unshare -rn sh -c 'ip link set lo up && $(PY) -m pytest'

smoke:           ## one-command fake end-to-end run
	$(PY) -m baseten_bench.smoke results/smoke

secrets:         ## scan working tree and full history
	$(PY) scripts/check_secrets.py --tree && $(PY) scripts/check_secrets.py --history

hooks:           ## block commits containing key-like strings
	git config core.hooksPath .githooks
