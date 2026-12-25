"""Build platform-specific abi3 wheels for the optional Rust extensions.

Both ``zettcode-tui`` (the ``_tui_core`` render core) and ``zettcode-engine`` (the ``_session_core``
session core) ship an optional PyO3 extension. The pure-Python ``py3-none-any`` wheel and the sdist
``uv build`` produces stay the fallback on every platform; this module compiles the crate for a
target platform and repacks the base wheel into a ``cp310-abi3-<platform_tag>`` wheel carrying the
native module.

The per-package entry points (``build_tui_wheel.py`` and ``build_engine_wheel.py``) pass their
:class:`NativeWheelSpec` in and keep the command line their workflows call.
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
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class NativeWheelSpec:
    """Everything that differs between the two optional Rust extensions."""

    #: Directory name under ``packages/``, e.g. ``zettcode-tui``.
    package: str
    #: Distribution prefix of the wheel filename, e.g. ``zettcode_tui``.
    distribution: str
    #: Native module name (and last component of the import path), e.g. ``_tui_core``.
    extension: str
    #: Package directory inside the wheel that holds the extension, e.g. ``zettcode/tui/render``.
    extension_dir: str
    #: The crate directory below ``extension_dir``; its source is omitted from the binary wheel.
    crate_source_dir: str
    #: Prefix for the temporary directory the base wheel is built in.
    temp_prefix: str

    @property
    def package_dir(self) -> Path:
        """The distribution directory under ``packages/``."""
        return ROOT / "packages" / self.package

    @property
    def local_dir(self) -> Path:
        """The Python source directory a local build (``--install-local``) copies the extension into."""
        return self.package_dir / "src" / self.extension_dir

    @property
    def crate_dir(self) -> Path:
        """The Rust crate directory (``Cargo.toml``, ``Cargo.lock`` and ``src/``)."""
        return self.local_dir / self.crate_source_dir

    @property
    def crate_source_prefix(self) -> str:
        """Zip prefix of the crate source tree that must not appear in a binary wheel."""
        return f"{self.extension_dir}/{self.crate_source_dir}/"

    def extension_filename(self, platform_tag: str) -> str:
        """The compiled module's filename on the platform the tag describes."""
        return f"{self.extension}.pyd" if platform_tag.startswith("win") else f"{self.extension}.abi3.so"

    def extension_arcname(self, platform_tag: str) -> str:
        """The path the compiled module takes inside the wheel."""
        return f"{self.extension_dir}/{self.extension_filename(platform_tag)}"

    def artifact_candidates(self, target: str | None) -> list[Path]:
        """Possible Cargo output paths for the cdylib, in the order they are checked."""
        base = self.crate_dir / "target"
        release = base / target / "release" if target else base / "release"
        return [
            release / f"lib{self.extension}.so",
            release / f"lib{self.extension}.dylib",
            release / f"{self.extension}.dll",
        ]

    def wheel_glob(self) -> str:
        """Glob matching the distribution's base wheel in a build directory."""
        return f"{self.distribution}-*.whl"


#: The optional TUI render core (``zettcode/tui/render/_tui_core``).
TUI = NativeWheelSpec(
    package="zettcode-tui",
    distribution="zettcode_tui",
    extension="_tui_core",
    extension_dir="zettcode/tui/render",
    crate_source_dir="_rust_core",
    temp_prefix="zettcode-tui-wheel-",
)

#: The optional engine session core (``zettcode/engine/storage/_session_core``).
ENGINE = NativeWheelSpec(
    package="zettcode-engine",
    distribution="zettcode_engine",
    extension="_session_core",
    extension_dir="zettcode/engine/storage",
    crate_source_dir="_session_core",
    temp_prefix="zettcode-engine-wheel-",
)

SPECS = {"tui": TUI, "engine": ENGINE}


def sha256_b64(data: bytes) -> str:
    """Return the URL-safe base64 SHA-256 digest wheel ``RECORD`` files carry."""
    digest = hashlib.sha256(data).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def cargo_target_name(target: str | None) -> str | None:
    """Strip a ``.2.17`` glibc suffix used by ``cargo-zigbuild`` to locate the output dir."""
    if target is None:
        return None
    if "." in target:
        return target.split(".", 1)[0]
    return target


def compile_rust(spec: NativeWheelSpec, *, target: str | None, zigbuild: bool, windows: bool, offline: bool) -> Path:
    """Compile ``spec.extension`` in release mode and return the resulting shared library path."""
    cmd = ["cargo", "zigbuild" if zigbuild else "build", "--release", "--locked"]
    if target:
        cmd.extend(["--target", target])
    if windows:
        # PyO3 generates python3.dll's import library for a Windows target instead of looking for a target Python.
        cmd.extend(["--features", "pyo3/generate-import-lib"])
    if offline:
        cmd.append("--offline")

    env = os.environ.copy()
    env.setdefault("PYO3_USE_ABI3_FORWARD_COMPATIBILITY", "1")
    subprocess.run(cmd, cwd=spec.crate_dir, env=env, check=True)

    artifact_target = cargo_target_name(target)
    for candidate in spec.artifact_candidates(artifact_target):
        if candidate.is_file():
            return candidate
    checked = ", ".join(str(p) for p in spec.artifact_candidates(artifact_target))
    raise FileNotFoundError(f"compiled Rust library for {spec.extension} not found; checked: {checked}")


def build_base_wheel(spec: NativeWheelSpec, tmp_dir: Path, *, offline: bool = False) -> Path:
    """Build the pure-Python base wheel via ``uv build`` and return its path."""
    cmd = ["uv", "build", "--wheel", str(spec.package_dir), "--out-dir", str(tmp_dir)]
    if offline:
        cmd.append("--offline")
    subprocess.run(cmd, cwd=ROOT, check=True)
    wheels = sorted(tmp_dir.glob(spec.wheel_glob()))
    if len(wheels) != 1:
        raise RuntimeError(f"expected 1 base wheel for {spec.package} in {tmp_dir}, found {wheels}")
    return wheels[0]


def repack_wheel(spec: NativeWheelSpec, base_wheel: Path, library: Path, *, platform_tag: str, out_dir: Path) -> Path:
    """Embed ``library`` into ``base_wheel`` and write a ``cp310-abi3-<platform_tag>`` wheel."""
    if not library.is_file():
        raise FileNotFoundError(f"native library not found: {library}")

    ext_arcname = spec.extension_arcname(platform_tag)
    # Drop a stale native module if a caller handed in a base wheel that already carried one.
    stale_extensions = {
        f"{spec.extension_dir}/{spec.extension}.pyd",
        f"{spec.extension_dir}/{spec.extension}.abi3.so",
    }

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
            # Omit the crate source tree (it remains in the sdist) and any module this build replaces.
            if name.startswith(spec.crate_source_prefix) or name == spec.crate_source_prefix.rstrip("/"):
                continue
            if name in stale_extensions:
                continue
            if name.endswith(".dist-info/RECORD"):
                record_arcname = name
                continue
            data = zin.read(name)
            if name.endswith(".dist-info/WHEEL"):
                lines: list[str] = []
                tag_written = False
                for line in data.decode("utf-8").splitlines():
                    if line.startswith("Root-Is-Purelib:"):
                        lines.append("Root-Is-Purelib: false")
                    elif line.startswith("Tag:"):
                        if not tag_written:
                            lines.append(f"Tag: {tag}")
                            tag_written = True
                    else:
                        lines.append(line)
                if not tag_written:
                    lines.append(f"Tag: {tag}")
                data = ("\n".join(lines) + "\n").encode("utf-8")
            zout.writestr(info, data)
            records.append((name, f"sha256={sha256_b64(data)}", str(len(data))))

        lib_data = library.read_bytes()
        lib_info = zipfile.ZipInfo(ext_arcname)
        lib_info.compress_type = zipfile.ZIP_DEFLATED
        lib_info.external_attr = 0o755 << 16
        zout.writestr(lib_info, lib_data)
        records.append((ext_arcname, f"sha256={sha256_b64(lib_data)}", str(len(lib_data))))

        if record_arcname is None:
            raise RuntimeError("base wheel is missing .dist-info/RECORD")
        records.append((record_arcname, "", ""))
        record_bytes = ("\n".join(f"{p},{h},{s}" for p, h, s in records) + "\n").encode("utf-8")
        zout.writestr(record_arcname, record_bytes)

    return out_path


def build_wheel(
    spec: NativeWheelSpec,
    *,
    platform_tag: str,
    out_dir: Path,
    target: str | None = None,
    zigbuild: bool = False,
    offline: bool = False,
    prebuilt: Path | None = None,
    install_local: bool = False,
) -> Path:
    """Compile (or take a prebuilt) extension, build the base wheel and repack it."""
    is_windows = platform_tag.startswith("win")
    if prebuilt is not None:
        library = Path(prebuilt)
        if not library.is_file():
            raise FileNotFoundError(f"prebuilt native library not found: {library}")
    else:
        library = compile_rust(spec, target=target, zigbuild=zigbuild, windows=is_windows, offline=offline)

    if install_local:
        shutil.copy2(library, spec.local_dir / spec.extension_filename(platform_tag))

    with tempfile.TemporaryDirectory(prefix=spec.temp_prefix) as tmp:
        base_wheel = build_base_wheel(spec, Path(tmp), offline=offline)
        return repack_wheel(spec, base_wheel, library, platform_tag=platform_tag, out_dir=out_dir)


def make_parser(spec: NativeWheelSpec, description: str | None = None) -> argparse.ArgumentParser:
    """Return the command line parser shared by the per-package entry points."""
    parser = argparse.ArgumentParser(description=description or f"Build a native abi3 wheel for {spec.package}.")
    parser.add_argument("--platform-tag", required=True, help="Wheel platform tag (e.g. manylinux_2_17_x86_64).")
    parser.add_argument("--target", default=None, help="Rust target triple (optional; defaults to host).")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory to write the wheel into.")
    parser.add_argument("--zigbuild", action="store_true", help="Use cargo-zigbuild for manylinux glibc targets.")
    parser.add_argument("--offline", action="store_true", help="Pass --offline to cargo.")
    parser.add_argument("--prebuilt", type=Path, default=None, help="Skip cargo and package this library file.")
    parser.add_argument(
        "--install-local",
        action="store_true",
        help=f"Also copy the compiled library into src/{spec.extension_dir}/ for local tests.",
    )
    return parser


def main(argv: list[str] | None = None, *, spec: NativeWheelSpec) -> int:
    """Parse ``argv`` for ``spec``, build the wheel and print its path."""
    args = make_parser(spec).parse_args(argv)
    wheel = build_wheel(
        spec,
        platform_tag=args.platform_tag,
        out_dir=args.out_dir,
        target=args.target,
        zigbuild=args.zigbuild,
        offline=args.offline,
        prebuilt=args.prebuilt,
        install_local=args.install_local,
    )
    print(wheel)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--package", choices=sorted(SPECS), default=None)
    known, rest = parser.parse_known_args()
    if known.package is None:
        parser.error("--package is required; use build_tui_wheel.py or build_engine_wheel.py, or pass --package")
    sys.exit(main(rest, spec=SPECS[known.package]))
