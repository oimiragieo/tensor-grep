from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_DOC_PATHS = (
    "AGENTS.md",
    "README.md",
    "SKILL.md",
    "docs/CONTRACTS.md",
)
GPU_DOGFOOD_DOC_PATHS = (
    "README.md",
    "docs/benchmarks.md",
    "docs/gpu_crossover.md",
)
STAMPED_DOC_PATHS = tuple(dict.fromkeys((*RELEASE_DOC_PATHS, *GPU_DOGFOOD_DOC_PATHS)))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, content: str, *, force_lf: bool = False) -> None:
    newline = "\n"
    if not force_lf and path.exists() and b"\r\n" in path.read_bytes():
        newline = "\r\n"
    path.write_text(content, encoding="utf-8", newline=newline)


def _version_from_pyproject() -> str:
    data = tomllib.loads(_read(ROOT / "pyproject.toml"))
    return str(data["project"]["version"])


def _stamp_release_doc(content: str, *, version: str) -> str:
    tag = f"v{version}"
    replacements = [
        (
            r"(?m)^(release_docs_current_tag:\s*)v\d+\.\d+\.\d+\b",
            rf"\g<1>{tag}",
        ),
        (
            r"current `v\d+\.\d+\.\d+` (shell/version resolution|positioning|release line)",
            rf"current `{tag}` \1",
        ),
        (
            r"current tagged (version|release state) is `v\d+\.\d+\.\d+`",
            rf"current tagged \1 is `{tag}`",
        ),
        (
            r"current tagged state is `v\d+\.\d+\.\d+`",
            f"current tagged state is `{tag}`",
        ),
        (
            r"latest complete public PyPI/release-asset distribution is also `v\d+\.\d+\.\d+`",
            f"latest complete public PyPI/release-asset distribution is also `{tag}`",
        ),
        (
            r"released through `v\d+\.\d+\.\d+` GitHub assets and PyPI",
            f"released through `{tag}` GitHub assets and PyPI",
        ),
        (
            r"in the public `v\d+\.\d+\.\d+` GitHub asset and PyPI release line",
            f"in the public `{tag}` GitHub asset and PyPI release line",
        ),
        (
            r"Latest tagged GitHub release: \[`v\d+\.\d+\.\d+`\]\(https://github\.com/oimiragieo/tensor-grep/releases/tag/v\d+\.\d+\.\d+\)",
            f"Latest tagged GitHub release: [`{tag}`](https://github.com/oimiragieo/tensor-grep/releases/tag/{tag})",
        ),
        (
            r"Latest complete PyPI release: \[`v\d+\.\d+\.\d+`\]\(https://github\.com/oimiragieo/tensor-grep/releases/tag/v\d+\.\d+\.\d+\)",
            f"Latest complete PyPI release: [`{tag}`](https://github.com/oimiragieo/tensor-grep/releases/tag/{tag})",
        ),
        (
            r"(?m)^(- Latest tagged version:\s*)`v\d+\.\d+\.\d+`",
            rf"\g<1>`{tag}`",
        ),
        (
            r"(?m)^(- Latest complete PyPI version:\s*)`v\d+\.\d+\.\d+`",
            rf"\g<1>`{tag}`",
        ),
        (
            r"(?m)^(- Current release tag:\s*)`v\d+\.\d+\.\d+`",
            rf"\g<1>`{tag}`",
        ),
        (
            r"(?m)^(- GitHub release: <https://github\.com/oimiragieo/tensor-grep/releases/tag/)v\d+\.\d+\.\d+(>)",
            rf"\g<1>{tag}\2",
        ),
        (
            r"(?m)^(- PyPI pinned install: `uvx --refresh-package tensor-grep --from tensor-grep==)\d+\.\d+\.\d+( tg --version` reports `tensor-grep )\d+\.\d+\.\d+(`)",
            rf"\g<1>{version}\g<2>{version}\3",
        ),
        (
            r"(?m)^(- PyPI/public install proof: `uvx --refresh-package tensor-grep --from tensor-grep==)\d+\.\d+\.\d+( tg --version` reports `tensor-grep )\d+\.\d+\.\d+(`)",
            rf"\g<1>{version}\g<2>{version}\3",
        ),
        (
            r"(?m)^(- GitHub release assets: `)v\d+\.\d+\.\d+(` has uploaded)",
            rf"\g<1>{tag}\2",
        ),
        # The four patterns below replace one former unanchored `post-`vX`` sweep that rewrote
        # EVERY occurrence of the phrase on every release, including dated historical
        # entries in docs/gpu_crossover.md (e.g. "dogfood note
        # (2026-05-14):"), silently marching their frozen version forward release after release
        # (audit #71/#73). Each pattern below is anchored with `(?m)^` to one of the small number
        # of genuine "current state" live-pointer shapes (verified via `git log -L` to be
        # periodically hand-refreshed, not frozen) in docs/gpu_crossover.md and docs/benchmarks.md
        # -- the ones `scripts/agent_readiness.py`'s `gpu_fragments` check depends on. A dated note
        # such as `> post-`vX` ... note (YYYY-MM-DD): ...` never matches any of these anchors and is
        # left alone.
        (
            r"(?m)^(## Current post-)`v\d+\.\d+\.\d+`( GPU dogfood Read)",
            rf"\g<1>`{tag}`\2",
        ),
        (
            r"(?m)^(The post-)`v\d+\.\d+\.\d+`( )",
            rf"\g<1>`{tag}`\2",
        ),
        (
            r"(?m)^(- Latest post-)`v\d+\.\d+\.\d+`( )",
            rf"\g<1>`{tag}`\2",
        ),
        (
            r"(?m)^(`benchmarks/run_agent_workflow_benchmarks\.py` is the canonical workflow "
            r"benchmark for the post-)`v\d+\.\d+\.\d+`( dogfood wedge:)",
            rf"\g<1>`{tag}`\2",
        ),
    ]
    stamped = content
    for pattern, replacement in replacements:
        stamped = re.sub(pattern, replacement, stamped)
    return stamped


def _sub_required(
    content: str,
    pattern: str,
    replacement: str,
    *,
    label: str,
    errors: list[str],
) -> str:
    updated, count = re.subn(pattern, replacement, content, count=1)
    if count == 0:
        errors.append(f"Expected stamp pattern did not match in {label}")
    return updated


def _stamp_install_sh(content: str, *, version: str, errors: list[str]) -> str:
    stamped = _sub_required(
        content,
        r'(?m)^(PINNED_RELEASE_VERSION=)"[^"]+"(\s*)$',
        rf'\g<1>"{version}"\2',
        label="scripts/install.sh (PINNED_RELEASE_VERSION)",
        errors=errors,
    )
    stamped = _sub_required(
        stamped,
        r"(?m)^(\s*-v,\s*--version\s+<VER>\s+Install a specific version-pinned release \(e\.g\.\s+)\d+\.\d+\.\d+(\)\s*)$",
        rf"\g<1>{version}\2",
        label="scripts/install.sh (--version help example)",
        errors=errors,
    )
    return _sub_required(
        stamped,
        r'(?m)^(\s*echo "ERROR: --version requires a value \(e\.g\.\s+)\d+\.\d+\.\d+(\)" >&2\s*)$',
        rf"\g<1>{version}\2",
        label="scripts/install.sh (--version error example)",
        errors=errors,
    )


def _stamp_install_ps1(content: str, *, version: str, errors: list[str]) -> str:
    stamped = _sub_required(
        content,
        r'(?m)^(\$pinnedReleaseVersion\s*=\s*)"[^"]+"(\s*)$',
        rf'\g<1>"{version}"\2',
        label="scripts/install.ps1 ($pinnedReleaseVersion)",
        errors=errors,
    )
    return _sub_required(
        stamped,
        r"(?m)^(\s*-Version\s+<VER>\s+Install a specific version-pinned release \(e\.g\.\s+)\d+\.\d+\.\d+(\)\s*)$",
        rf"\g<1>{version}\2",
        label="scripts/install.ps1 (-Version help example)",
        errors=errors,
    )


def _stamp_security_md(content: str, *, version: str, errors: list[str]) -> str:
    parts = version.split(".", 2)
    if len(parts) < 2:
        errors.append(f"Invalid semantic version for SECURITY.md: {version}")
        return content
    major, minor = parts[0], parts[1]
    minor_line = f"{major}.{minor}.x"
    major_line = f"{major}.x"
    stamped = _sub_required(
        content,
        r"(?m)^(\|\s*`)\d+\.\d+\.x(`\s*\(current\s+`)\d+\.x(`\s+line\)\s*\|)",
        rf"\g<1>{minor_line}\g<2>{major_line}\3",
        label="SECURITY.md (supported minor line)",
        errors=errors,
    )
    return _sub_required(
        stamped,
        r"(?m)^(\|\s*`< )\d+\.0(`\s*\|\s*No \(EOL\)\s*\|\s*Upgrade to latest `)\d+\.x(` release\s*\|)",
        rf"\g<1>{major}.0\g<2>{major_line}\3",
        label="SECURITY.md (EOL threshold)",
        errors=errors,
    )


def stamp_assets(*, check_only: bool) -> int:
    version = _version_from_pyproject()
    errors: list[str] = []
    pending_writes: list[tuple[Path, str, bool]] = []
    changed = False

    brew_path = ROOT / "scripts" / "tensor-grep.rb"
    if not brew_path.exists():
        errors.append("Missing required stamped file: scripts/tensor-grep.rb")
    else:
        brew_before = _read(brew_path)
        if re.search(r'(?m)^\s*TENSOR_GREP_VERSION\s*=\s*"[^"]+"\s*$', brew_before):
            brew_after = _sub_required(
                brew_before,
                r'(?m)^(\s*TENSOR_GREP_VERSION\s*=\s*)"[^"]+"(\s*)$',
                rf'\g<1>"{version}"\2',
                label="scripts/tensor-grep.rb (TENSOR_GREP_VERSION)",
                errors=errors,
            )
        else:
            brew_after = _sub_required(
                brew_before,
                r'(?m)^(\s*version\s+)"[^"]+"(\s*)$',
                rf'\g<1>"{version}"\2',
                label="scripts/tensor-grep.rb (version)",
                errors=errors,
            )
        if brew_after != brew_before:
            changed = True
            pending_writes.append((brew_path, brew_after, False))

    winget_path = ROOT / "scripts" / "oimiragieo.tensor-grep.yaml"
    if not winget_path.exists():
        errors.append("Missing required stamped file: scripts/oimiragieo.tensor-grep.yaml")
    else:
        winget_before = _read(winget_path)
        winget_after = _sub_required(
            winget_before,
            r"(?m)^(\ufeff)?# Winget Manifest for tensor-grep v[^\s]+$",
            rf"\1# Winget Manifest for tensor-grep v{version}",
            label="scripts/oimiragieo.tensor-grep.yaml (header)",
            errors=errors,
        )
        winget_after = _sub_required(
            winget_after,
            r"(?m)^(PackageVersion:\s*).*$",
            rf"\g<1>{version}",
            label="scripts/oimiragieo.tensor-grep.yaml (PackageVersion)",
            errors=errors,
        )
        winget_after = _sub_required(
            winget_after,
            r"(?m)^\s*InstallerUrl:\s*https://github\.com/oimiragieo/tensor-grep/releases/download/v[^/]+/tg-windows-amd64-cpu\.exe\s*$",
            rf"    InstallerUrl: https://github.com/oimiragieo/tensor-grep/releases/download/v{version}/tg-windows-amd64-cpu.exe",
            label="scripts/oimiragieo.tensor-grep.yaml (InstallerUrl)",
            errors=errors,
        )
        if winget_after != winget_before:
            changed = True
            pending_writes.append((winget_path, winget_after, False))

    for relative in STAMPED_DOC_PATHS:
        doc_path = ROOT / relative
        if not doc_path.exists():
            continue
        before = _read(doc_path)
        after = _stamp_release_doc(before, version=version)
        if after != before:
            changed = True
            pending_writes.append((doc_path, after, False))

    npm_pkg_path = ROOT / "npm" / "package.json"
    if npm_pkg_path.exists():
        npm_before = _read(npm_pkg_path)
        npm_data = json.loads(npm_before)
        npm_data["version"] = version
        if isinstance(npm_data.get("optionalDependencies"), dict):
            for dep in list(npm_data["optionalDependencies"]):
                npm_data["optionalDependencies"][dep] = version
        npm_after = json.dumps(npm_data, indent=2) + "\n"
        if npm_after != npm_before:
            changed = True
            pending_writes.append((npm_pkg_path, npm_after, False))

    npm_lock_path = ROOT / "npm" / "package-lock.json"
    if npm_lock_path.exists():
        lock_before = _read(npm_lock_path)
        lock_data = json.loads(lock_before)
        lock_data["version"] = version
        root_pkg = (lock_data.get("packages") or {}).get("")
        if isinstance(root_pkg, dict):
            root_pkg["version"] = version
            if isinstance(root_pkg.get("optionalDependencies"), dict):
                for dep in list(root_pkg["optionalDependencies"]):
                    root_pkg["optionalDependencies"][dep] = version
        lock_after = json.dumps(lock_data, indent=2) + "\n"
        if lock_after != lock_before:
            changed = True
            pending_writes.append((npm_lock_path, lock_after, False))

    npm_packages_dir = ROOT / "npm" / "packages"
    if npm_packages_dir.exists():
        expected_subpkgs = (
            "cli-darwin-arm64",
            "cli-darwin-x64",
            "cli-linux-arm64",
            "cli-linux-x64",
            "cli-win32-x64",
        )
        for pkg_name in expected_subpkgs:
            subpkg_path = npm_packages_dir / pkg_name / "package.json"
            if not subpkg_path.exists():
                errors.append(
                    f"Missing required npm platform manifest: npm/packages/{pkg_name}/package.json"
                )
                continue
            sub_before = _read(subpkg_path)
            sub_data = json.loads(sub_before)
            sub_data["version"] = version
            sub_after = json.dumps(sub_data, indent=2) + "\n"
            if sub_after != sub_before:
                changed = True
                pending_writes.append((subpkg_path, sub_after, False))

    for relative, stamper, force_lf in (
        ("scripts/install.sh", _stamp_install_sh, True),
        ("scripts/install.ps1", _stamp_install_ps1, False),
        ("SECURITY.md", _stamp_security_md, True),
    ):
        asset_path = ROOT / relative
        if not asset_path.exists():
            errors.append(f"Missing required stamped file: {relative}")
            continue
        before = _read(asset_path)
        after = stamper(before, version=version, errors=errors)
        if after != before:
            changed = True
            pending_writes.append((asset_path, after, force_lf))

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if check_only and changed:
        print("Release assets are not stamped to current pyproject version.")
        print("Run: python scripts/stamp_release_assets.py")
        return 1

    if not check_only:
        for write_path, content, force_lf in pending_writes:
            _write(write_path, content, force_lf=force_lf)

    if changed:
        print(f"Stamped release assets to version {version}.")
    else:
        print(f"Release assets already stamped to version {version}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Stamp release asset versions.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only check whether release assets are stamped; do not modify files.",
    )
    args = parser.parse_args()
    return stamp_assets(check_only=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
