from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

FULL_EXPECTED_BINARIES = {
    "tg-linux-amd64-cpu",
    "tg-linux-arm64-cpu",
    "tg-linux-amd64-nvidia",
    "tg-macos-amd64-cpu",
    "tg-macos-arm64-cpu",
    "tg-windows-amd64-cpu.exe",
    "tg-windows-amd64-nvidia.exe",
}

NATIVE_FRONTDOOR_EXPECTED_BINARIES = {
    "tg-linux-amd64-cpu",
    "tg-linux-arm64-cpu",
    "tg-macos-amd64-cpu",
    "tg-macos-arm64-cpu",
    "tg-windows-amd64-cpu.exe",
}

GPU_READY_NATIVE_FRONTDOOR_EXPECTED_BINARIES = {
    "tg-linux-amd64-cpu",
    "tg-linux-arm64-cpu",
    "tg-linux-amd64-nvidia",
    "tg-macos-amd64-cpu",
    "tg-macos-arm64-cpu",
    "tg-windows-amd64-cpu.exe",
    "tg-windows-amd64-nvidia.exe",
}

EXPECTED_BINARY_PROFILES = {
    "full": FULL_EXPECTED_BINARIES,
    "native-frontdoor": NATIVE_FRONTDOOR_EXPECTED_BINARIES,
    "native-frontdoor-gpu": GPU_READY_NATIVE_FRONTDOOR_EXPECTED_BINARIES,
}


def _iter_release_binaries(artifacts_dir: Path) -> list[Path]:
    return sorted(
        path for path in artifacts_dir.rglob("tg-*") if path.is_file() and path.name != "tg-*"
    )


def build_hash_matrix(artifacts_dir: Path) -> dict[str, str]:
    matrix: dict[str, str] = {}
    for artifact in _iter_release_binaries(artifacts_dir):
        matrix[artifact.name] = hashlib.sha256(artifact.read_bytes()).hexdigest()
    return matrix


def validate_artifacts(artifacts_dir: Path, *, expected_profile: str = "full") -> list[str]:
    errors: list[str] = []
    expected_binaries = EXPECTED_BINARY_PROFILES[expected_profile]
    found = {path.name for path in _iter_release_binaries(artifacts_dir)}
    if not found:
        return [f"No release binaries found under {artifacts_dir}"]

    missing = sorted(expected_binaries - found)
    unexpected = sorted(found - expected_binaries)
    if missing:
        errors.append(f"Missing expected release binaries: {', '.join(missing)}")
    if unexpected:
        errors.append(f"Unexpected release binaries present: {', '.join(unexpected)}")

    matrix = build_hash_matrix(artifacts_dir)
    for filename, digest in matrix.items():
        if len(digest) != 64:
            errors.append(f"Invalid SHA256 digest length for {filename}")

    return errors


def write_checksums(
    artifacts_dir: Path,
    output_path: Path,
    *,
    additional_assets: list[Path] | None = None,
) -> None:
    protected_assets = _iter_release_binaries(artifacts_dir)
    if additional_assets:
        allowed = {"sbom-rust.json", "sbom-python.json", "install.ps1", "install.sh"}
        names = [asset.name for asset in additional_assets]
        if set(names) != allowed or len(names) != len(allowed):
            raise ValueError(
                "Additional release checksum assets must be all managed SBOM files "
                "and install scripts"
            )
        for asset in additional_assets:
            if not asset.is_file():
                raise ValueError(f"Missing additional release checksum asset: {asset}")
            if any(asset.name == binary.name for binary in protected_assets):
                raise ValueError(f"Duplicate release checksum asset name: {asset.name}")
        protected_assets.extend(additional_assets)

    try:
        output_identity = output_path.resolve()
        collision = next(
            (
                asset
                for asset in protected_assets
                if asset.resolve() == output_identity
                or (output_path.exists() and output_path.samefile(asset))
            ),
            None,
        )
    except OSError as exc:
        raise ValueError(f"Unable to verify checksum output identity: {output_path}") from exc
    if collision is not None:
        raise ValueError(f"Checksum output must not overwrite release asset: {collision}")

    matrix = build_hash_matrix(artifacts_dir)
    if additional_assets:
        for asset in additional_assets:
            matrix[asset.name] = hashlib.sha256(asset.read_bytes()).hexdigest()
    lines = [f"{digest}  {name}" for name, digest in sorted(matrix.items())]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate GitHub release binary artifact matrix and emit checksums."
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("artifacts"),
        help="Directory containing downloaded build artifacts",
    )
    parser.add_argument(
        "--checksums-out",
        type=Path,
        default=Path("artifacts") / "CHECKSUMS.txt",
        help="Output path for SHA256 checksums",
    )
    parser.add_argument(
        "--expected-profile",
        choices=sorted(EXPECTED_BINARY_PROFILES),
        default="full",
        help="Expected release binary matrix profile.",
    )
    parser.add_argument(
        "--additional-checksum-asset",
        type=Path,
        action="append",
        default=[],
        help="Add a managed SBOM or install script to CHECKSUMS.txt (all four are required).",
    )
    args = parser.parse_args()

    errors = validate_artifacts(
        args.artifacts_dir,
        expected_profile=args.expected_profile,
    )
    if errors:
        for err in errors:
            print(f"ERROR: {err}")
        return 1

    try:
        write_checksums(
            args.artifacts_dir,
            args.checksums_out,
            additional_assets=args.additional_checksum_asset,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    print(f"Release binary artifact validation passed. Checksums written to {args.checksums_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
