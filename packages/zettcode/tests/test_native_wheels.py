"""Tests for the native abi3 wheel builders in `.github/scripts`.

The scripts live outside the packages, so nothing else would run them. The part worth pinning is
the repack: a platform wheel must carry exactly one native module at the package's import path,
drop the crate source tree, rewrite ``WHEEL``'s purelib/tag lines, and write a ``RECORD`` whose
hashes and sizes match every entry. Everything here is synthetic: no cargo, no uv, no network.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import pathlib
import sys
import zipfile

import pytest

#: The repository root: this file is `packages/zettcode/tests/test_native_wheels.py`.
ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / ".github" / "scripts"

#: The native module path each package's wheel must ship on Unix-like and Windows platforms.
EXTENSION_PATHS = {
    "tui": {
        "unix": "zettcode/tui/render/_tui_core.abi3.so",
        "windows": "zettcode/tui/render/_tui_core.pyd",
        "source": "zettcode/tui/render/_rust_core/",
    },
    "engine": {
        "unix": "zettcode/engine/storage/_session_core.abi3.so",
        "windows": "zettcode/engine/storage/_session_core.pyd",
        "source": "zettcode/engine/storage/_session_core/",
    },
}


def _load(name: str):
    """Load a script by path, sharing one module object with the wrappers' sibling import."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def native():
    return _load("build_native_wheel")


def make_base_wheel(
    tmp_path: pathlib.Path,
    spec,
    *,
    version: str = "1.2.3",
    stale_extensions: tuple[str, ...] = (),
) -> pathlib.Path:
    """Write a synthetic pure ``py3-none-any`` wheel shaped like the one ``uv build`` makes."""
    dist_info = f"{spec.distribution}-{version}.dist-info"
    wheel_path = tmp_path / f"{spec.distribution}-{version}-py3-none-any.whl"
    entries: dict[str, bytes] = {
        f"{spec.extension_dir}/module.py": b"VALUE = 1\n",
        f"{spec.crate_source_prefix}Cargo.toml": b'[package]\nname = "crate"\n',
        f"{spec.crate_source_prefix}Cargo.lock": b"version = 4\n",
        f"{spec.crate_source_prefix}src/lib.rs": b"pub fn probe() {}\n",
        f"{spec.crate_source_prefix}target/release/libartifact.so": b"built artifact\n",
        f"{dist_info}/METADATA": b"Metadata-Version: 2.1\nName: synthetic\nVersion: 1.2.3\n",
        f"{dist_info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: hatchling 1.33.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{dist_info}/RECORD": f"{spec.extension_dir}/module.py,sha256=stale,1\n".encode(),
    }
    for arcname in stale_extensions:
        entries[arcname] = b"stale native module\n"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return wheel_path


def assert_record_matches(archive: zipfile.ZipFile, record_name: str) -> None:
    """Check every ``RECORD`` row has the file's SHA-256 digest and size, in archive order."""
    lines = archive.read(record_name).decode("utf-8").splitlines()
    assert lines, "RECORD must not be empty"
    assert lines[-1] == f"{record_name},,"
    names = [name for name in archive.namelist() if name != record_name]
    assert [line.rsplit(",", 2)[0] for line in lines[:-1]] == names
    for line in lines[:-1]:
        name, digest, size = line.rsplit(",", 2)
        data = archive.read(name)
        expected = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        assert digest == expected, name
        assert size == str(len(data)), name


@pytest.mark.parametrize("which", ["tui", "engine"])
def test_repack_embeds_the_extension_and_rewrites_wheel_metadata(tmp_path, native, which):
    spec = native.SPECS[which]
    expected = EXTENSION_PATHS[which]
    base = make_base_wheel(tmp_path, spec)
    library = tmp_path / "compiled.bin"
    library.write_bytes(b"\x7fELF synthetic native module")

    out = native.repack_wheel(
        spec,
        base,
        library,
        platform_tag="manylinux_2_17_x86_64",
        out_dir=tmp_path / "out",
    )

    assert out.name == f"{spec.distribution}-1.2.3-cp310-abi3-manylinux_2_17_x86_64.whl"
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        assert names.count(expected["unix"]) == 1
        assert archive.read(expected["unix"]) == library.read_bytes()
        assert (archive.getinfo(expected["unix"]).external_attr >> 16) & 0o777 == 0o755

        assert not any(name.startswith(expected["source"]) for name in names)
        assert expected["source"].rstrip("/") not in names
        assert f"{spec.extension_dir}/module.py" in names

        wheel = archive.read(f"{spec.distribution}-1.2.3.dist-info/WHEEL").decode("utf-8")
        assert "Root-Is-Purelib: false" in wheel
        assert "Tag: cp310-abi3-manylinux_2_17_x86_64" in wheel
        assert "py3-none-any" not in wheel
        assert wheel.count("Tag:") == 1
        assert wheel.endswith("\n")

        assert_record_matches(archive, f"{spec.distribution}-1.2.3.dist-info/RECORD")


@pytest.mark.parametrize("platform_tag", ["win_amd64", "win_arm64"])
@pytest.mark.parametrize("which", ["tui", "engine"])
def test_repack_uses_a_pyd_module_on_windows(tmp_path, native, which, platform_tag):
    spec = native.SPECS[which]
    expected = EXTENSION_PATHS[which]
    base = make_base_wheel(tmp_path, spec)
    library = tmp_path / "compiled.dll"
    library.write_bytes(b"MZ synthetic native module")

    out = native.repack_wheel(spec, base, library, platform_tag=platform_tag, out_dir=tmp_path / "out")

    assert out.name == f"{spec.distribution}-1.2.3-cp310-abi3-{platform_tag}.whl"
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        assert expected["windows"] in names
        assert not any(name.endswith(".abi3.so") for name in names)
        wheel = archive.read(f"{spec.distribution}-1.2.3.dist-info/WHEEL").decode("utf-8")
        assert "Root-Is-Purelib: false" in wheel
        assert f"Tag: cp310-abi3-{platform_tag}" in wheel
        assert_record_matches(archive, f"{spec.distribution}-1.2.3.dist-info/RECORD")


def test_repack_replaces_a_stale_native_module_in_the_base_wheel(tmp_path, native):
    spec = native.ENGINE
    stale = f"{spec.extension_dir}/{spec.extension}.abi3.so"
    base = make_base_wheel(tmp_path, spec, stale_extensions=(stale,))
    library = tmp_path / "fresh.so"
    library.write_bytes(b"fresh")

    out = native.repack_wheel(spec, base, library, platform_tag="macosx_11_0_arm64", out_dir=tmp_path / "out")

    with zipfile.ZipFile(out) as archive:
        assert archive.namelist().count(stale) == 1
        assert archive.read(stale) == b"fresh"
        assert_record_matches(archive, f"{spec.distribution}-1.2.3.dist-info/RECORD")


@pytest.mark.parametrize("which", ["tui", "engine"])
def test_compile_rust_uses_zigbuild_locked_and_finds_the_stripped_target_dir(tmp_path, monkeypatch, native, which):
    monkeypatch.setattr(native, "ROOT", tmp_path)
    spec = native.SPECS[which]
    calls: list[tuple[list[str], pathlib.Path, dict[str, str], bool]] = []

    def fake_run(cmd, *, cwd, env, check):
        calls.append((cmd, cwd, env, check))
        release = spec.crate_dir / "target" / "x86_64-unknown-linux-gnu" / "release"
        release.mkdir(parents=True)
        (release / f"lib{spec.extension}.so").write_bytes(b"native")

    monkeypatch.setattr(native.subprocess, "run", fake_run)

    library = native.compile_rust(
        spec,
        target="x86_64-unknown-linux-gnu.2.17",
        zigbuild=True,
        windows=False,
        offline=True,
    )

    assert library == spec.crate_dir / "target" / "x86_64-unknown-linux-gnu" / "release" / f"lib{spec.extension}.so"
    cmd, cwd, env, check = calls[0]
    assert cmd == [
        "cargo",
        "zigbuild",
        "--release",
        "--locked",
        "--target",
        "x86_64-unknown-linux-gnu.2.17",
        "--offline",
    ]
    assert cwd == spec.crate_dir
    assert env["PYO3_USE_ABI3_FORWARD_COMPATIBILITY"] == "1"
    assert check is True


def test_compile_rust_generates_the_import_lib_when_cross_compiling_windows(tmp_path, monkeypatch, native):
    monkeypatch.setattr(native, "ROOT", tmp_path)
    spec = native.ENGINE
    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd, env, check):
        calls.append(cmd)
        release = spec.crate_dir / "target" / "aarch64-pc-windows-msvc" / "release"
        release.mkdir(parents=True)
        (release / f"{spec.extension}.dll").write_bytes(b"native")

    monkeypatch.setattr(native.subprocess, "run", fake_run)

    library = native.compile_rust(
        spec,
        target="aarch64-pc-windows-msvc",
        zigbuild=False,
        windows=True,
        offline=False,
    )

    assert library.name == f"{spec.extension}.dll"
    cmd = calls[0]
    assert cmd[:3] == ["cargo", "build", "--release"]
    assert "--locked" in cmd
    assert "--target" in cmd and "aarch64-pc-windows-msvc" in cmd
    assert "--features" in cmd and "pyo3/generate-import-lib" in cmd
    assert "--offline" not in cmd


def test_compile_rust_reports_every_output_path_it_checked(tmp_path, monkeypatch, native):
    monkeypatch.setattr(native, "ROOT", tmp_path)
    spec = native.TUI

    monkeypatch.setattr(native.subprocess, "run", lambda *args, **kwargs: None)

    with pytest.raises(FileNotFoundError, match="lib_tui_core.so"):
        native.compile_rust(spec, target=None, zigbuild=False, windows=False, offline=False)


@pytest.mark.parametrize("which", ["tui", "engine"])
def test_build_base_wheel_calls_uv_build_and_finds_the_distributions_wheel(tmp_path, monkeypatch, native, which):
    spec = native.SPECS[which]
    calls: list[tuple[list[str], pathlib.Path, bool]] = []

    def fake_run(cmd, *, cwd, check):
        calls.append((cmd, cwd, check))
        (tmp_path / f"{spec.distribution}-1.2.3-py3-none-any.whl").write_bytes(b"wheel")

    monkeypatch.setattr(native.subprocess, "run", fake_run)

    wheel = native.build_base_wheel(spec, tmp_path, offline=True)

    assert wheel == tmp_path / f"{spec.distribution}-1.2.3-py3-none-any.whl"
    assert calls == [
        (
            ["uv", "build", "--wheel", str(spec.package_dir), "--out-dir", str(tmp_path), "--offline"],
            native.ROOT,
            True,
        )
    ]


@pytest.mark.parametrize("which", ["tui", "engine"])
def test_build_wheel_install_local_copies_the_extension_beside_the_python_sources(tmp_path, monkeypatch, native, which):
    monkeypatch.setattr(native, "ROOT", tmp_path)
    spec = native.SPECS[which]
    spec.local_dir.mkdir(parents=True)
    base = make_base_wheel(tmp_path, spec)
    library = tmp_path / "compiled.so"
    library.write_bytes(b"native")
    monkeypatch.setattr(native, "build_base_wheel", lambda spec, tmp_dir, *, offline=False: base)

    native.build_wheel(
        spec,
        platform_tag="manylinux_2_17_x86_64",
        out_dir=tmp_path / "out",
        prebuilt=library,
        install_local=True,
    )

    assert (spec.local_dir / f"{spec.extension}.abi3.so").read_bytes() == b"native"
    assert not (spec.local_dir / f"{spec.extension}.pyd").exists()


def test_build_wheel_install_local_uses_the_pyd_name_on_windows(tmp_path, monkeypatch, native):
    monkeypatch.setattr(native, "ROOT", tmp_path)
    spec = native.ENGINE
    spec.local_dir.mkdir(parents=True)
    base = make_base_wheel(tmp_path, spec)
    library = tmp_path / "compiled.dll"
    library.write_bytes(b"native")
    monkeypatch.setattr(native, "build_base_wheel", lambda spec, tmp_dir, *, offline=False: base)

    native.build_wheel(
        spec,
        platform_tag="win_amd64",
        out_dir=tmp_path / "out",
        prebuilt=library,
        install_local=True,
    )

    assert (spec.local_dir / "_session_core.pyd").read_bytes() == b"native"
    assert not (spec.local_dir / "_session_core.abi3.so").exists()


def test_build_wheel_refuses_a_missing_prebuilt_library(tmp_path, native):
    with pytest.raises(FileNotFoundError, match="prebuilt native library not found"):
        native.build_wheel(
            native.ENGINE,
            platform_tag="manylinux_2_17_x86_64",
            out_dir=tmp_path,
            prebuilt=tmp_path / "missing.so",
        )


@pytest.mark.parametrize(
    ("module_name", "which", "extension", "distribution"),
    [
        ("build_tui_wheel", "tui", "_tui_core", "zettcode_tui"),
        ("build_engine_wheel", "engine", "_session_core", "zettcode_engine"),
    ],
)
def test_package_wrappers_keep_their_cli_and_package_a_prebuilt_library(
    tmp_path, monkeypatch, native, module_name, which, extension, distribution
):
    wrapper = _load(module_name)
    spec = native.SPECS[which]
    base = make_base_wheel(tmp_path, spec)
    library = tmp_path / "prebuilt.bin"
    library.write_bytes(b"native")
    monkeypatch.setattr(native, "build_base_wheel", lambda spec, tmp_dir, *, offline=False: base)

    assert wrapper.PACKAGE_DIR == ROOT / "packages" / spec.package
    assert wrapper.EXTENSION_DIR == spec.extension_dir
    assert wrapper._cargo_target_name("x86_64-unknown-linux-gnu.2.17") == "x86_64-unknown-linux-gnu"

    out_dir = tmp_path / "out"
    assert (
        wrapper.main(
            [
                "--platform-tag",
                "manylinux_2_17_x86_64",
                "--prebuilt",
                str(library),
                "--out-dir",
                str(out_dir),
            ]
        )
        == 0
    )

    wheel = out_dir / f"{distribution}-1.2.3-cp310-abi3-manylinux_2_17_x86_64.whl"
    assert wheel.is_file()
    with zipfile.ZipFile(wheel) as archive:
        assert EXTENSION_PATHS[which]["unix"] in archive.namelist()
        assert f"{spec.extension_dir}/module.py" in archive.namelist()


def test_specs_describe_both_optional_rust_extensions(native):
    tui = native.SPECS["tui"]
    engine = native.SPECS["engine"]

    assert tui.extension_arcname("manylinux_2_17_aarch64") == EXTENSION_PATHS["tui"]["unix"]
    assert tui.extension_arcname("win_arm64") == EXTENSION_PATHS["tui"]["windows"]
    assert engine.extension_arcname("manylinux_2_17_x86_64") == EXTENSION_PATHS["engine"]["unix"]
    assert engine.extension_arcname("win_amd64") == EXTENSION_PATHS["engine"]["windows"]
    assert tui.crate_source_prefix == EXTENSION_PATHS["tui"]["source"]
    assert engine.crate_source_prefix == EXTENSION_PATHS["engine"]["source"]
    for spec in (tui, engine):
        assert (spec.crate_dir / "Cargo.toml").is_file(), spec.crate_dir
        assert (spec.crate_dir / "Cargo.lock").is_file(), spec.crate_dir
        assert (spec.crate_dir / ".cargo" / "config.toml").is_file(), spec.crate_dir
        assert spec.local_dir.is_dir(), spec.local_dir


@pytest.mark.parametrize("which", ["tui", "engine"])
def test_rust_extensions_ship_complete_pyi_type_stubs(tmp_path, native, which):
    """Every PyO3 #[pymodule] symbol in each Rust crate has a matching stub in its sibling .pyi file."""
    import ast
    import re

    spec = native.SPECS[which]
    stub_path = spec.local_dir / f"{spec.extension}.pyi"
    assert stub_path.is_file(), f"missing type stub: {stub_path}"

    tree = ast.parse(stub_path.read_text(encoding="utf-8"), filename=str(stub_path))
    stub_names = {
        node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }

    lib_rs = (spec.crate_dir / "src" / "lib.rs").read_text(encoding="utf-8")
    mod_match = re.search(rf"#\[pymodule\]\s*fn\s+{re.escape(spec.extension)}\b.*?\n\}}", lib_rs, re.S)
    assert mod_match is not None, f"#[pymodule] {spec.extension} not found in {spec.crate_dir}"
    mod_body = mod_match.group(0)
    exported_fns = set(re.findall(r"wrap_pyfunction!\(\s*(?:[a-zA-Z0-9_]+::)*([a-zA-Z0-9_]+)", mod_body))
    exported_classes = set(re.findall(r"add_class::<\s*(?:[a-zA-Z0-9_]+::)*([a-zA-Z0-9_]+)\s*>", mod_body))
    exported = exported_fns | exported_classes
    assert exported, f"no PyO3 exports parsed from {spec.crate_dir}"
    missing = exported - stub_names
    assert not missing, f"{stub_path.name} is missing PyO3 exports: {sorted(missing)}"

    # Verify top-level #[pyfunction] parameter names match the .pyi stub (PyO3 accepts keyword args by Rust name).
    stub_fns = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    rust_sources = "\n".join(p.read_text(encoding="utf-8") for p in sorted((spec.crate_dir / "src").glob("*.rs")))
    pyfn_re = re.compile(
        r"#\[pyfunction(?:\([^)]*\))?\]\s*(?:#\[[^\]]+\]\s*)*(?:pub(?:\([^)]*\))?\s+)?fn\s+([a-zA-Z0-9_]+)\s*\(([^)]*)\)",
        re.S,
    )
    for fn_name, raw_params in pyfn_re.findall(rust_sources):
        if fn_name not in exported_fns:
            continue
        rust_params: list[str] = []
        for part in raw_params.split(","):
            part = part.strip()
            if not part or ":" not in part:
                continue
            pname = part.split(":", 1)[0].strip().removeprefix("mut ").lstrip("_")
            ptype = part.split(":", 1)[1].strip()
            if ptype.startswith("Python<") or ptype == "Python":
                continue
            rust_params.append(pname)
        stub_node = stub_fns[fn_name]
        stub_params = [a.arg for a in (*stub_node.args.posonlyargs, *stub_node.args.args, *stub_node.args.kwonlyargs)]
        assert stub_params == rust_params, f"{stub_path.name}:{fn_name} params {stub_params} != Rust {rust_params}"

    # Confirm the sibling .pyi survives repack_wheel (not stripped by crate_source_prefix).
    base = make_base_wheel(tmp_path, spec)
    stub_arcname = f"{spec.extension_dir}/{spec.extension}.pyi"
    with zipfile.ZipFile(base, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(stub_arcname, stub_path.read_bytes())
    library = tmp_path / "compiled.bin"
    library.write_bytes(b"native")
    out = native.repack_wheel(spec, base, library, platform_tag="manylinux_2_17_x86_64", out_dir=tmp_path / "out")
    with zipfile.ZipFile(out) as archive:
        assert stub_arcname in archive.namelist()
