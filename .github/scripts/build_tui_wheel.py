"""Build a platform-specific abi3 wheel for ``zettcode-tui`` containing the Rust render core.

The pure-Python ``py3-none-any`` wheel and sdist are still produced by ``uv build`` so any
platform without a prebuilt binary automatically falls back to the pure-Python implementation.
This script compiles ``_rust_core`` for a target platform and repacks the base wheel into a
``cp310-abi3-<platform_tag>`` wheel with the native ``_tui_core`` module embedded.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = ROOT / "packages" / "zettcode-tui"
RUST_DIR = PACKAGE_DIR / "src" / "zettcode" / "tui" / "render" / "_rust_core"
EXTENSION_DIR = "zettcode/tui/render"


def _sha256_b64(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _artifact_candidates(target: str | None) -> list[Path]:
    base = RUST_DIR / "target"
    release = base / target / "release" if target else base / "release"
    return [
        release / "lib_tui_core.so",
        release / "lib_tui_core.dylib",
        release / "_tui_core.dll",
    ]


def _cargo_target_name(target: str | None) -> str | None:
    """Strip a ``.2.17`` glibc suffix used by ``cargo-zigbuild`` to locate the output dir."""
    if target is None:
        return None
    if "." in target:
        return target.split(".", 1)[0]
    return target


def compile_rust(
    *,
    target: str | None,
    zigbuild: bool,
    windows: bool,
    offline: bool,
) -> Path:
    """Compile ``_rust_core`` in release mode and return the resulting shared library path."""
    cmd = ["cargo", "zigbuild" if zigbuild else "build", "--release"]
    if target:
        cmd.extend(["--target", target])
    if windows:
        cmd.extend(["--features", "pyo3/generate-import-lib"])
    if offline:
        cmd.append("--offline")

    env = os.environ.copy()
    env.setdefault("PYO3_USE_ABI3_FORWARD_COMPATIBILITY", "1")
    subprocess.run(cmd, cwd=RUST_DIR, env=env, check=True)

    artifact_target = _cargo_target_name(target)
    for candidate in _artifact_candidates(artifact_target):
        if candidate.is_file():
            return candidate
    checked = ", ".join(str(p) for p in _artifact_candidates(artifact_target))
    raise FileNotFoundError(f"compiled Rust library not found; checked: {checked}")


def build_base_wheel(tmp_dir: Path, *, offline: bool = False) -> Path:
    """Build the pure-Python base wheel via ``uv build`` and return its path."""
    cmd = ["uv", "build", "--wheel", str(PACKAGE_DIR), "--out-dir", str(tmp_dir)]
    if offline:
        cmd.append("--offline")
    subprocess.run(cmd, cwd=ROOT, check=True)
    wheels = sorted(tmp_dir.glob("zettcode_tui-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"expected 1 base wheel in {tmp_dir}, found {wheels}")
    return wheels[0]


def repack_wheel(base_wheel: Path, library: Path, *, platform_tag: str, out_dir: Path) -> Path:
    """Embed ``library`` into ``base_wheel`` and write a ``cp310-abi3-<platform_tag>`` wheel."""
    is_windows = platform_tag.startswith("win")
    ext_name = "_tui_core.pyd" if is_windows else "_tui_core.abi3.so"
    ext_arcname = f"{EXTENSION_DIR}/{ext_name}"

    parts = base_wheel.stem.split("-")
    if len(parts) < 5:
        raise ValueError(f"unexpected wheel filename: {base_wheel.name}")
    dist_ver = "-".join(parts[:-3])
    tag = f"cp310-abi3-{platform_tag}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{dist_ver}-{tag}.whl"

    records: list[tuple[str, str, str]] = []
    record_arcname: str | None = None

    with (
        zipfile.ZipFile(base_wheel, "r") as zin,
        zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zout,
    ):
        for info in zin.infolist():
            name = info.filename
            # Omit Rust source tree from binary wheels (it remains in the sdist).
            if name.startswith(f"{EXTENSION_DIR}/_rust_core/"):
                continue
            if name.endswith(".dist-info/RECORD"):
                record_arcname = name
                continue
            data = zin.read(name)
            if name.endswith(".dist-info/WHEEL"):
                lines = []
                for line in data.decode("utf-8").splitlines():
                    if line.startswith("Root-Is-Purelib:"):
                        lines.append("Root-Is-Purelib: false")
                    elif line.startswith("Tag:"):
                        lines.append(f"Tag: {tag}")
                    else:
                        lines.append(line)
                data = ("\n".join(lines) + "\n").encode("utf-8")
            zout.writestr(info, data)
            records.append((name, f"sha256={_sha256_b64(data)}", str(len(data))))

        lib_data = library.read_bytes()
        lib_info = zipfile.ZipInfo(ext_arcname)
        lib_info.compress_type = zipfile.ZIP_DEFLATED
        lib_info.external_attr = 0o755 << 16
        zout.writestr(lib_info, lib_data)
        records.append((ext_arcname, f"sha256={_sha256_b64(lib_data)}", str(len(lib_data))))

        if record_arcname is None:
            raise RuntimeError("base wheel is missing .dist-info/RECORD")
        records.append((record_arcname, "", ""))
        record_bytes = ("\n".join(f"{p},{h},{s}" for p, h, s in records) + "\n").encode("utf-8")
        zout.writestr(record_arcname, record_bytes)

    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a native abi3 wheel for zettcode-tui.")
    parser.add_argument("--platform-tag", required=True, help="Wheel platform tag (e.g. manylinux_2_17_x86_64).")
    parser.add_argument("--target", default=None, help="Rust target triple (optional; defaults to host).")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory to write the wheel into.")
    parser.add_argument("--zigbuild", action="store_true", help="Use cargo-zigbuild for manylinux glibc targets.")
    parser.add_argument("--offline", action="store_true", help="Pass --offline to cargo.")
    parser.add_argument("--prebuilt", type=Path, default=None, help="Skip cargo and package this library file.")
    parser.add_argument(
        "--install-local",
        action="store_true",
        help="Also copy the compiled library into src/zettcode/tui/render/ for local tests.",
    )
    args = parser.parse_args(argv)

    is_windows = args.platform_tag.startswith("win")
    if args.prebuilt is not None:
        library = args.prebuilt
    else:
        library = compile_rust(
            target=args.target,
            zigbuild=args.zigbuild,
            windows=is_windows,
            offline=args.offline,
        )

    if args.install_local:
        ext_name = "_tui_core.pyd" if is_windows else "_tui_core.abi3.so"
        shutil.copy2(library, PACKAGE_DIR / "src" / "zettcode" / "tui" / "render" / ext_name)

    with tempfile.TemporaryDirectory(prefix="zettcode-tui-wheel-") as tmp:
        base_wheel = build_base_wheel(Path(tmp), offline=args.offline)
        wheel = repack_wheel(base_wheel, library, platform_tag=args.platform_tag, out_dir=args.out_dir)

    print(wheel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
