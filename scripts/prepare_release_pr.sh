#!/usr/bin/env bash
# Runs on the exact landing SHA. No push or GitHub publication during version calculation.
set -euo pipefail
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
git switch -C main "$GITHUB_SHA"
version() { python -c 'import sys,tomllib; print(tomllib.loads(sys.stdin.read())["project"]["version"])'; }
current=$(version < pyproject.toml)
previous=$(git show HEAD^:pyproject.toml | version)
[[ "$current" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
psr=(env -u GITHUB_OUTPUT uvx --from python-semantic-release==9.21.1 semantic-release version)
next=$("${psr[@]}" --print)
[[ "$next" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
if [[ "$current" != "$previous" ]]; then
    test "$current" = "$next"
    test "$RELEASE_PR" = "true"
    python scripts/stamp_release_assets.py --check
    python scripts/validate_release_version_parity.py --expected-version "$current"
    tag="v$current"
    if git show-ref --verify --quiet "refs/tags/$tag"; then
        test "$(git rev-parse "$tag^{commit}")" = "$GITHUB_SHA"
    else
        git tag "$tag" "$GITHUB_SHA"
        git push origin "refs/tags/$tag"
    fi
    printf 'released=true\nversion=%s\ntag=%s\n' "$current" "$tag" >> "$GITHUB_OUTPUT"
    exit 0
fi
echo 'released=false' >> "$GITHUB_OUTPUT"
if [[ "$next" = "$current" ]]; then
    exit 0
fi
"${psr[@]}" --no-commit --no-tag --no-push --no-vcs-release --skip-build
test "$(version < pyproject.toml)" = "$next"
python scripts/stamp_release_assets.py
cargo update --workspace --manifest-path rust_core/Cargo.toml
uv lock --upgrade-package tensor-grep
python scripts/validate_release_version_parity.py --expected-version "$next"
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
git commit -am "chore(release): v$next"
echo "candidate=$next" >> "$GITHUB_OUTPUT"
