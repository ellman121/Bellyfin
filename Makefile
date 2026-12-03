# Development tasks; CI (.github/workflows/test.yaml) runs the same targets.
#   make test    everything
#   make check   everything except the slow end-to-end runs
# Tools come from requirements-dev.txt; override them if needed, e.g.
#   make check PYTHON=python3.12

PYTHON ?= python3
RUFF ?= ruff
PYRIGHT ?= pyright

.DEFAULT_GOAL := help
.PHONY: help test check lint format types unit settings e2e

help:
	@echo "make test      lint, type check, unit tests, settings check, end-to-end tests"
	@echo "make check     the same without the end-to-end tests (fast)"
	@echo "make lint      ruff lint and format check"
	@echo "make format    fix import order and format the code"
	@echo "make types     pyright type check"
	@echo "make unit      unit tests (real-MKV tests run if MKVToolNix is installed)"
	@echo "make settings  settings consistent across config.yaml, translations, code"
	@echo "make e2e       end-to-end tests with real ffsubsync, ffmpeg and espeak-ng"

test: check e2e

check: lint types unit settings

lint:
	$(RUFF) check .
	$(RUFF) format --check .

format:
	$(RUFF) check --fix .
	$(RUFF) format .

# pyright skips folders whose names start with a dot, so .github/scripts is a
# project of its own.
types:
	$(PYRIGHT)
	$(PYRIGHT) -p .github/scripts

unit:
	$(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

settings:
	$(PYTHON) tests/check_config.py

e2e:
	$(PYTHON) tests/e2e.py --shift 3
	$(PYTHON) tests/e2e.py --shift -2
	$(PYTHON) tests/e2e.py --shift 0
	$(PYTHON) tests/e2e.py --shift 3 --messy
