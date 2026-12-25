# `zettcode-engine`, on its own: its suite, its sources and its types.
#
# The same work with the whole workspace in it is `make test`, `make lint` and `make typecheck` at the root; this file
# is for the days one distribution is all that changed.

UV ?= uv

.PHONY: test lint typecheck rust

# Build the optional Rust session core extension (_session_core.abi3.so, or _session_core.pyd on Windows).
rust:
	@cd src/zettcode/engine/storage/_session_core || exit 1; \
	extra=""; \
	if [ "$${OS:-}" = "Windows_NT" ]; then extra="--features pyo3/generate-import-lib"; fi; \
	PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 cargo build --release --locked $$extra && \
	if [ -f target/release/lib_session_core.dylib ]; then \
		rm -f ../_session_core.abi3.so && cp target/release/lib_session_core.dylib ../_session_core.abi3.so; \
	elif [ -f target/release/lib_session_core.so ]; then \
		rm -f ../_session_core.abi3.so && cp target/release/lib_session_core.so ../_session_core.abi3.so; \
	elif [ -f target/release/_session_core.dll ]; then \
		rm -f ../_session_core.pyd && cp target/release/_session_core.dll ../_session_core.pyd; \
	else \
		echo "no compiled _session_core library under target/release" >&2; exit 1; \
	fi

# This distribution's tests only, with the pytest configuration in this package's `pyproject.toml`.
test:
	@if [ -d tests ]; then $(UV) run --no-sync pytest; else echo "zettcode-engine: no tests in this distribution"; fi

# Ruff over this package, with the configuration at the workspace root. A distribution with no tests is one path.
lint:
	@if [ -d tests ]; then \
		$(UV) run --no-sync ruff format --check src tests; \
		$(UV) run --no-sync ruff check src tests; \
	else \
		$(UV) run --no-sync ruff format --check src; \
		$(UV) run --no-sync ruff check src; \
	fi

# mypy over this package's sources, with the root's settings and package bases. Run from the workspace root: from
# inside the package the same file resolves under two module names (`src.zettcode.<part>` and `zettcode.<part>`).
typecheck:
	@cd ../.. && $(UV) run --no-sync mypy packages/zettcode-engine/src
