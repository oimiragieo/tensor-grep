from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path

import pytest


def _load_module():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_binary_artifacts.py"
    spec = importlib.util.spec_from_file_location("validate_release_binary_artifacts", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"binary")


def test_should_validate_expected_release_binary_matrix(tmp_path: Path):
    module = _load_module()
    _touch(tmp_path / "binary-Linux-cpu" / "tg-linux-amd64-cpu")
    _touch(tmp_path / "binary-Linux-arm64-cpu" / "tg-linux-arm64-cpu")
    _touch(tmp_path / "binary-Linux-nvidia" / "tg-linux-amd64-nvidia")
    _touch(tmp_path / "binary-macOS-cpu" / "tg-macos-amd64-cpu")
    _touch(tmp_path / "binary-macOS-arm64-cpu" / "tg-macos-arm64-cpu")
    _touch(tmp_path / "binary-Windows-cpu" / "tg-windows-amd64-cpu.exe")
    _touch(tmp_path / "binary-Windows-nvidia" / "tg-windows-amd64-nvidia.exe")

    errors = module.validate_artifacts(tmp_path)
    assert errors == []


def test_should_validate_native_frontdoor_release_binary_profile(tmp_path: Path):
    module = _load_module()
    _touch(tmp_path / "release-native-ubuntu-latest" / "tg-linux-amd64-cpu")
    _touch(tmp_path / "release-native-ubuntu-24.04-arm" / "tg-linux-arm64-cpu")
    _touch(tmp_path / "release-native-macos-15-intel" / "tg-macos-amd64-cpu")
    _touch(tmp_path / "release-native-macos-14" / "tg-macos-arm64-cpu")
    _touch(tmp_path / "release-native-windows-latest" / "tg-windows-amd64-cpu.exe")

    errors = module.validate_artifacts(tmp_path, expected_profile="native-frontdoor")
    assert errors == []


def test_should_validate_gpu_ready_native_frontdoor_release_binary_profile(tmp_path: Path):
    module = _load_module()
    assert "native-frontdoor-gpu" in module.EXPECTED_BINARY_PROFILES
    _touch(tmp_path / "release-native-ubuntu-latest-cpu" / "tg-linux-amd64-cpu")
    _touch(tmp_path / "release-native-ubuntu-24.04-arm-cpu" / "tg-linux-arm64-cpu")
    _touch(tmp_path / "release-native-ubuntu-latest-nvidia" / "tg-linux-amd64-nvidia")
    _touch(tmp_path / "release-native-macos-15-intel-cpu" / "tg-macos-amd64-cpu")
    _touch(tmp_path / "release-native-macos-14-cpu" / "tg-macos-arm64-cpu")
    _touch(tmp_path / "release-native-windows-latest-cpu" / "tg-windows-amd64-cpu.exe")
    _touch(tmp_path / "release-native-windows-latest-nvidia" / "tg-windows-amd64-nvidia.exe")

    errors = module.validate_artifacts(tmp_path, expected_profile="native-frontdoor-gpu")
    assert errors == []


def test_should_fail_when_binary_is_missing(tmp_path: Path):
    module = _load_module()
    _touch(tmp_path / "binary-Linux-cpu" / "tg-linux-amd64-cpu")

    errors = module.validate_artifacts(tmp_path)
    assert any("Missing expected release binaries" in err for err in errors)


def test_should_emit_checksum_manifest(tmp_path: Path):
    module = _load_module()
    _touch(tmp_path / "binary-Linux-cpu" / "tg-linux-amd64-cpu")
    _touch(tmp_path / "binary-Linux-nvidia" / "tg-linux-amd64-nvidia")
    _touch(tmp_path / "binary-macOS-cpu" / "tg-macos-amd64-cpu")
    _touch(tmp_path / "binary-Windows-cpu" / "tg-windows-amd64-cpu.exe")
    _touch(tmp_path / "binary-Windows-nvidia" / "tg-windows-amd64-nvidia.exe")
    out = tmp_path / "CHECKSUMS.txt"

    module.write_checksums(tmp_path, out)
    content = out.read_text(encoding="utf-8")

    assert "tg-linux-amd64-cpu" in content
    assert "tg-windows-amd64-cpu.exe" in content


def test_should_include_all_managed_extra_assets_in_checksum_manifest(tmp_path: Path):
    module = _load_module()
    _touch(tmp_path / "tg-linux-amd64-cpu")
    rust_sbom = tmp_path / "sbom-rust.json"
    python_sbom = tmp_path / "sbom-python.json"
    rust_sbom.write_text("rust", encoding="utf-8")
    python_sbom.write_text("python", encoding="utf-8")
    install_ps1 = tmp_path / "install.ps1"
    install_sh = tmp_path / "install.sh"
    install_ps1.write_bytes(b"ps1")
    install_sh.write_bytes(b"#!/bin/sh\n")
    out = tmp_path / "CHECKSUMS.txt"

    module.write_checksums(
        tmp_path,
        out,
        additional_assets=[rust_sbom, python_sbom, install_ps1, install_sh],
    )

    names = {line.split("  ", 1)[1] for line in out.read_text(encoding="utf-8").splitlines()}
    assert names == {
        "tg-linux-amd64-cpu",
        "sbom-rust.json",
        "sbom-python.json",
        "install.ps1",
        "install.sh",
    }
    digest = hashlib.sha256(b"#!/bin/sh\n").hexdigest()
    assert f"{digest}  install.sh\n" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "names",
    [
        ["sbom-rust.json"],
        ["sbom-rust.json", "other.json"],
        ["sbom-rust.json", "sbom-rust.json"],
        ["sbom-rust.json", "sbom-python.json"],
        ["sbom-rust.json", "sbom-python.json", "install.ps1"],
    ],
)
def test_should_reject_unmanaged_or_incomplete_checksum_assets(
    tmp_path: Path, names: list[str]
) -> None:
    module = _load_module()
    assets = []
    for index, name in enumerate(names):
        asset = tmp_path / str(index) / name
        _touch(asset)
        assets.append(asset)

    with pytest.raises(ValueError, match="SBOM files and install scripts"):
        module.write_checksums(tmp_path, tmp_path / "CHECKSUMS.txt", additional_assets=assets)


def test_should_reject_missing_managed_checksum_asset(tmp_path: Path) -> None:
    module = _load_module()
    rust_sbom = tmp_path / "sbom-rust.json"
    rust_sbom.write_text("rust", encoding="utf-8")
    _touch(tmp_path / "install.ps1")
    _touch(tmp_path / "install.sh")

    with pytest.raises(ValueError, match="Missing additional release checksum asset"):
        module.write_checksums(
            tmp_path,
            tmp_path / "CHECKSUMS.txt",
            additional_assets=[
                rust_sbom,
                tmp_path / "sbom-python.json",
                tmp_path / "install.ps1",
                tmp_path / "install.sh",
            ],
        )


@pytest.mark.parametrize("alias_kind", ["direct", "hardlink", "symlink"])
def test_should_reject_checksum_output_aliasing_sbom(tmp_path: Path, alias_kind: str) -> None:
    module = _load_module()
    rust_sbom = tmp_path / "sbom-rust.json"
    python_sbom = tmp_path / "sbom-python.json"
    rust_sbom.write_text("rust", encoding="utf-8")
    python_sbom.write_text("python", encoding="utf-8")
    _touch(tmp_path / "install.ps1")
    _touch(tmp_path / "install.sh")
    output = rust_sbom
    if alias_kind != "direct":
        output = tmp_path / f"CHECKSUMS-{alias_kind}.txt"
        try:
            if alias_kind == "hardlink":
                os.link(rust_sbom, output)
            else:
                output.symlink_to(rust_sbom)
        except OSError as exc:
            pytest.skip(f"{alias_kind} creation unavailable: {exc}")

    with pytest.raises(ValueError, match="must not overwrite release asset"):
        module.write_checksums(
            tmp_path,
            output,
            additional_assets=[
                rust_sbom,
                python_sbom,
                tmp_path / "install.ps1",
                tmp_path / "install.sh",
            ],
        )
    assert rust_sbom.read_text(encoding="utf-8") == "rust"


def test_should_reject_checksum_output_aliasing_native_binary(tmp_path: Path) -> None:
    module = _load_module()
    binary = tmp_path / "tg-linux-amd64-cpu"
    _touch(binary)

    with pytest.raises(ValueError, match="must not overwrite release asset"):
        module.write_checksums(tmp_path, binary)
    assert binary.read_bytes() == b"binary"


def test_main_refuses_checksum_output_aliasing_sbom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    for name in module.NATIVE_FRONTDOOR_EXPECTED_BINARIES:
        _touch(tmp_path / name)
    rust_sbom = tmp_path / "sbom-rust.json"
    python_sbom = tmp_path / "sbom-python.json"
    rust_sbom.write_text("rust", encoding="utf-8")
    python_sbom.write_text("python", encoding="utf-8")
    install_ps1 = tmp_path / "install.ps1"
    install_sh = tmp_path / "install.sh"
    _touch(install_ps1)
    _touch(install_sh)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_release_binary_artifacts.py",
            "--artifacts-dir",
            str(tmp_path),
            "--checksums-out",
            str(rust_sbom),
            "--expected-profile",
            "native-frontdoor",
            "--additional-checksum-asset",
            str(rust_sbom),
            "--additional-checksum-asset",
            str(python_sbom),
            "--additional-checksum-asset",
            str(install_ps1),
            "--additional-checksum-asset",
            str(install_sh),
        ],
    )

    assert module.main() == 1
    assert rust_sbom.read_text(encoding="utf-8") == "rust"


def test_main_wires_managed_sboms_into_checksum_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    for name in module.NATIVE_FRONTDOOR_EXPECTED_BINARIES:
        _touch(tmp_path / name)
    rust_sbom = tmp_path / "sbom-rust.json"
    python_sbom = tmp_path / "sbom-python.json"
    rust_sbom.write_text("rust", encoding="utf-8")
    python_sbom.write_text("python", encoding="utf-8")
    install_ps1 = tmp_path / "install.ps1"
    install_sh = tmp_path / "install.sh"
    _touch(install_ps1)
    _touch(install_sh)
    out = tmp_path / "CHECKSUMS.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_release_binary_artifacts.py",
            "--artifacts-dir",
            str(tmp_path),
            "--checksums-out",
            str(out),
            "--expected-profile",
            "native-frontdoor",
            "--additional-checksum-asset",
            str(rust_sbom),
            "--additional-checksum-asset",
            str(python_sbom),
            "--additional-checksum-asset",
            str(install_ps1),
            "--additional-checksum-asset",
            str(install_sh),
        ],
    )

    assert module.main() == 0
    assert "sbom-rust.json" in out.read_text(encoding="utf-8")
