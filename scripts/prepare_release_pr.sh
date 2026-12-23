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
release() {  # validate, tag this SHA as v$current, and emit the publish outputs
    python scripts/stamp_release_assets.py --check
    python scripts/validate_release_version_parity.py --expected-version "$current"
    if git show-ref --verify --quiet "refs/tags/$tag"; then
        test "$(git rev-parse "$tag^{commit}")" = "$GITHUB_SHA"
    else
        git tag "$tag" "$GITHUB_SHA"
        git push origin "refs/tags/$tag"
    fi
    printf 'released=true\nversion=%s\ntag=%s\n' "$current" "$tag" >> "$GITHUB_OUTPUT"
}
tag="v$current"
if [[ "$current" != "$previous" ]]; then
    test "$current" = "$next"
    test "$RELEASE_PR" = "true"
    release
    exit 0
fi
if [[ "$next" = "$current" ]]; then
    # Recover a stranded version: its release PR merged, but that run never created the tag.
    remote=$(git ls-remote origin "refs/tags/$tag")
    if [[ -z "$remote" ]] && ! git show-ref --verify --quiet "refs/tags/$tag"; then
        # A hand-edited version that failed the RELEASE_PR guard must not publish on the next push.
        subject=$(git log -1 --format=%s -S"version = \"$current\"" -- pyproject.toml)
        if [[ ! "$subject" =~ ^"chore(release): $tag"(\ \(#[0-9]+\))?$ ]]; then
            echo "::error::untagged $tag was not introduced by a release PR: $subject"
            exit 1
        fi
        release
    else
        echo 'released=false' >> "$GITHUB_OUTPUT"
    fi
    exit 0
fi
echo 'released=false' >> "$GITHUB_OUTPUT"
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
