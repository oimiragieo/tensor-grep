# Release Checklist

This checklist reflects the current enterprise release pipeline:

- `CI` on `main` runs formatting/linting, Python + Rust matrices, GPU hooks, benchmark regression, release/package-manager readiness checks.
- `Semantic Release` on green `main` creates the version/tag/release commit.
- PyPI publish is OIDC-based and runs only when the computed release version is not already on PyPI.
- Release asset/version consistency is enforced by `scripts/validate_release_assets.py`.

## 0. Enterprise-ready evidence

Before calling a release enterprise-ready, confirm the exact release commit has:

- green CI on the same commit that semantic-release tagged
- installer-critical GitHub release assets and `CHECKSUMS.txt` present on the GitHub release
- SBOMs, provenance, and signing metadata present when the release path produces them
- package-manager bundle validation complete
- public docs aligned:
  - `docs/SUPPORT_MATRIX.md`
  - `docs/CONTRACTS.md`
  - `docs/HOTFIX_PROCEDURE.md`
  - `docs/EXPERIMENTAL.md`
- operator runbooks aligned with the shipped behavior

## 1. Pre-merge requirements

1. Sync local branch:
   ```bash
   git checkout main
   git pull --rebase origin main
   ```
2. Confirm version-bearing files are aligned:
   - `pyproject.toml`
   - `rust_core/Cargo.toml`
   - `npm/package.json`
   - `scripts/tensor-grep.rb`
   - `scripts/oimiragieo.tensor-grep.yaml`
3. Run local release consistency guard:
   ```bash
   uv run python scripts/validate_release_assets.py
   ```
4. Run local quality gates:
   ```bash
   uv run ruff check .
   uv run ruff format --check --preview .
   uv run mypy src/tensor_grep
   uv run pytest tests -v --tb=short
   ```
5. Set the PR title to the intended semantic-release bump so squash merge can drive versioning:
   - `feat: ...` -> minor
   - `fix: ...` or `perf: ...` -> patch
   - `feat!: ...` / `fix!: ...` -> major
   - `docs: ...`, `test: ...`, `chore: ...`, `ci: ...`, `build: ...` -> no release
6. Merge release-bearing PRs with **Squash and merge** so the validated PR title becomes the commit subject on `main`.

## 2. CI gate requirements on `main`

1. Push to `main` only after local checks pass.
2. Ensure all required jobs are green:
   - `release-intent` on pull requests
   - `Formatting & Linting`
   - `release-readiness`
   - `package-manager-readiness`
   - `test-python` matrix
   - `test-rust-core` matrix
   - `test-gpu-nvidia`
   - `benchmark-regression`
3. Confirm no benchmark regression gate failure.

## 3. Release and publication flow

1. Do not manually bump tags when semantic-release is active.
2. A branch push or open PR starts PR CI only. It is not a release, not a released version, and not complete release state.
3. Release versioning starts only after a release-bearing PR is squash-merged to `main`, because semantic-release reads the final `main` commit subject.
4. Let the `Semantic Release` job infer the next version from the squash-merge commit title created from the PR title.
5. Let the `Semantic Release` job create:
   - release commit
   - Git tag `vX.Y.Z`
   - GitHub release metadata
   Main CI then uploads installer-critical GitHub release assets to that tag before `publish-pypi` is allowed to run.
6. Fetch the release commit before local final verification:
   ```bash
   git fetch origin main --tags
   git pull --ff-only origin main
   ```
   This matters because local `main` can otherwise remain on the pre-release fix commit while
   `origin/main` has already advanced to `chore(release): vX.Y.Z [skip ci]`.
7. If semantic-release reports `released=true`, confirm downstream jobs pass:
   - `build-release-native-assets`
   - `publish-github-release-assets`
   - release-native macOS amd64 asset is built on `macos-15-intel`, not `macos-latest`
8. If `publish_pypi=true`, confirm PyPI jobs pass:
   - `build-pypi-wheels`
   - `build-pypi-sdist`
   - `validate-pypi-artifacts`
   - `publish-pypi`
   - `publish-success-gate`
   - parity gate step `Verify release version parity across tag/assets/PyPI`
9. Confirm registry visibility with API evidence, not only local pip cache:
   ```bash
   python - << 'PY'
   import json, urllib.request
   data = json.load(urllib.request.urlopen("https://pypi.org/pypi/tensor-grep/json"))
   print(data["info"]["version"])
   PY
   ```
   `python -m pip index versions tensor-grep` can lag because of client/cache behavior.
10. If the installer or update path changed, verify public installer availability via HTTP `HEAD` against the repo tag URLs (`https://raw.githubusercontent.com/oimiragieo/tensor-grep/vX.Y.Z/scripts/install.ps1` and `install.sh`) and that the release's own `install.ps1` and `install.sh` are identical to them, also through the documented `https://github.com/oimiragieo/tensor-grep/releases/latest/download/` address, before sharing upgrade commands.
11. On main CI, confirm GitHub release asset verification passes before accepting the release:
   - `publish-github-release-assets`
   - step `Verify GitHub release native asset coverage`
   - `publish-success-gate` step `Verify GitHub release native assets for semantic-release version`
   - includes release-native CPU front doors (`tg-linux-amd64-cpu`, `tg-macos-amd64-cpu`, `tg-windows-amd64-cpu.exe`)
   - `tg-macos-amd64-cpu` was built on an Intel macOS runner label, currently `macos-15-intel`
   - includes required package-manager bundle assets (`tensor-grep.rb`, `oimiragieo.tensor-grep.yaml`, `PUBLISH_INSTRUCTIONS.md`)
   - includes `CHECKSUMS.txt` and `BUNDLE_CHECKSUMS.txt` parity validation
12. Confirm terminal publish gate is green:
   - normal semantic-release path: `publish-success-gate`
   - manual/backfill tag path: `release-success-gate` (parity + npm publish + docs deploy)
   - includes final registry parity re-checks before success confirmation
13. Verify published version parity:
   - GitHub tag version equals PyPI latest version
   - GitHub tag version equals `npm/package.json` version
   - npm registry `latest` equals `X.Y.Z` (verified by release workflow parity step)

## 4. Package-manager distribution finalization

Detailed operational steps live in `docs/package_manager_publish.md`.

1. Homebrew formula readiness:
   - CI runs `ruby -c scripts/tensor-grep.rb`.
   - Ensure formula URL points at `https://github.com/oimiragieo/tensor-grep/releases/download/v#{version}/...`.
2. Winget manifest readiness:
   - CI runs `winget validate` on Windows when available and falls back to Python validator only when validation is unavailable, or when hosted-runner `winget` reports only the known schema-header URL warning and the stricter Python release-asset validator also passes.
   - Ensure `PackageLocale`, `PackageVersion`, nested `Installers[0].InstallerUrl`, and `Installers[0].InstallerSha256` in `scripts/oimiragieo.tensor-grep.yaml` are schema-valid for the current release.
   - Release bundle generation stamps `Installers[0].InstallerSha256` from generated `artifacts/CHECKSUMS.txt` before upload.
   - CI also builds `artifacts/package-manager-bundle` and verifies `BUNDLE_CHECKSUMS.txt` parity in `package-manager-readiness`.
   - CI uploads `package-manager-bundle-<os>` artifacts for operator inspection/download from each green run.
   - Main CI preflights package-manager bundle generation/verification/smoke checks in `package-manager-readiness` before semantic-release starts.
3. Post-release operational publish:
   - Homebrew tap update: open/update PR in tap repo with new formula.
   - Winget submission: create/update manifest PR in winget-pkgs for new version.
4. Keep release artifacts canonical:
   - Build artifacts must map 1:1 to tag version and expected filenames.
   - Main CI builds release-native CPU front-door binaries from the semantic-release tag only when semantic-release reports `released == true`, smoke-runs `--version`/`--help`, and renames them to the installer URLs.
   - Non-release main pushes must not reuse the current package version to upload assets to the previous GitHub release.
   - `publish-github-release-assets` validates the expected native-front-door filename matrix and emits `CHECKSUMS.txt` (SHA256) before uploading GitHub release assets.
   - `publish-github-release-assets` also generates and publishes package-manager bundle assets (Homebrew formula + Winget manifest + instructions) for repeatable downstream submission.
   - `publish-github-release-assets` runs both bundle integrity and content smoke checks before publish:
     - `scripts/verify_package_manager_bundle_checksums.py --bundle-dir artifacts/package-manager-bundle`
     - `scripts/smoke_test_package_manager_bundle.py --bundle-dir artifacts/package-manager-bundle`

## 5. Rollback runbook

Use this when a bad release escaped:

1. Stop forward publishes:
   - Temporarily disable release workflow or merge a hotfix with `skip release` in commit message.
2. If PyPI publication is incorrect:
   - Publish a patch release with corrected contents (preferred).
   - Do not rely on deleting artifacts as a primary rollback mechanism.
3. If GitHub release assets are incorrect:
   - Rebuild artifacts for the correct tag.
   - Replace assets in GitHub release and rerun validators.
4. Package manager rollback:
   - Homebrew: revert formula in tap to previous known-good version.
   - Winget: submit manifest update pointing to previous known-good installer.
5. Incident close-out:
   - Add root cause + mitigation to `CHANGELOG.md` and the relevant public technical guide (if architecture-impacting).
   - Add/adjust CI assertion so the specific failure cannot recur.

## 6. Operator verification commands

```bash
# CI + release status
gh run list --limit 10

# Quick version parity checks
python - << 'PY'
import tomllib, json
from pathlib import Path
print("pyproject:", tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"])
print("cargo:", [l for l in Path("rust_core/Cargo.toml").read_text().splitlines() if l.startswith("version = ")][0])
print("npm:", json.loads(Path("npm/package.json").read_text())["version"])
PY

# Release asset consistency
uv run python scripts/validate_release_assets.py
python scripts/verify_github_release_assets.py --repo oimiragieo/tensor-grep --tag vX.Y.Z
```
