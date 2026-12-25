"""Build a platform-specific abi3 wheel for ``zettcode-engine`` containing the Rust session core.

The pure-Python ``py3-none-any`` wheel and sdist are still produced by ``uv build`` so any
platform without a prebuilt binary automatically falls back to the pure-Python implementation.
This script compiles ``_session_core`` for a target platform and repacks the base wheel into a
``cp310-abi3-<platform_tag>`` wheel with the native ``_session_core`` module embedded under
``zettcode/engine/storage/``.

The implementation is shared with the TUI's render core in ``build_native_wheel.py``; this module
keeps the CLI and the helpers the engine workflow and tests call.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_native_wheel as _native  # noqa: E402

ROOT = _native.ROOT
_SPEC = _native.ENGINE
PACKAGE_DIR = _SPEC.package_dir
RUST_DIR = _SPEC.crate_dir
EXTENSION_DIR = _SPEC.extension_dir

_sha256_b64 = _native.sha256_b64
_cargo_target_name = _native.cargo_target_name


def _artifact_candidates(target: str | None) -> list[Path]:
    """Return the possible Cargo output paths for ``_session_core``."""
    return _SPEC.artifact_candidates(target)


def compile_rust(*, target: str | None, zigbuild: bool, windows: bool, offline: bool) -> Path:
    """Compile ``_session_core`` in release mode and return the resulting shared library path."""
    return _native.compile_rust(_SPEC, target=target, zigbuild=zigbuild, windows=windows, offline=offline)


def build_base_wheel(tmp_dir: Path, *, offline: bool = False) -> Path:
    """Build the pure-Python base wheel via ``uv build`` and return its path."""
    return _native.build_base_wheel(_SPEC, tmp_dir, offline=offline)


def repack_wheel(base_wheel: Path, library: Path, *, platform_tag: str, out_dir: Path) -> Path:
    """Embed ``library`` into ``base_wheel`` and write a ``cp310-abi3-<platform_tag>`` wheel."""
    return _native.repack_wheel(_SPEC, base_wheel, library, platform_tag=platform_tag, out_dir=out_dir)


def main(argv: list[str] | None = None) -> int:
    """Run the engine native-wheel builder CLI."""
    return _native.main(argv, spec=_SPEC)


if __name__ == "__main__":
    sys.exit(main())
