UV ?= uv

.PHONY: test lint typecheck

test:
	$(UV) run --no-sync pytest

lint:
	$(UV) run --no-sync ruff format --check src tests
	$(UV) run --no-sync ruff check src tests

typecheck:
	@cd ../.. && $(UV) run --no-sync mypy packages/zettcode-harness-claude/src
