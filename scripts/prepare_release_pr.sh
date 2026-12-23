#!/usr/bin/env bash
# Runs on the exact landing SHA. No push or GitHub publication during version calculation.
set -euo pipefail
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
git switch -C main "$GITHUB_SHA"
version() { python -c 'import sys,tomllib; print(tomllib.loads(sys.stdin.read())["project"]["version"])'; }
current=$(version < pyproject.toml)
previous=$(git show HEAD^:pyproject.toml | version)
[[ "$current" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
psr=(env -u GITHUB_OUTPUT -u GH_TOKEN uvx --from python-semantic-release==9.21.1 semantic-release version)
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
refuse() {
    echo "::error::$1"
    exit 1
}
if [[ "$next" = "$current" ]]; then
    # Recover a stranded version: its release PR merged, but that run did not publish it.
    # The peeled ^{} line, listed last, gives the commit of an annotated tag.
    remote=$(git ls-remote origin "refs/tags/$tag" "refs/tags/$tag^{}" | tail -n1 | cut -f1)
    # A tag on this very commit means a full rerun: resume instead of reporting nothing to release.
    if [[ "$remote" != "$GITHUB_SHA" ]] && { [[ -n "$remote" ]] || git show-ref --verify --quiet "refs/tags/$tag"; }; then
        echo 'released=false' >> "$GITHUB_OUTPUT"
        exit 0
    fi
    # A docs or npm push skips these jobs yet passes ci-required; do not publish untested code.
    if [[ "${CODE_TESTED:-}" != "true" ]]; then
        echo "::notice::$tag is still stranded until a push that runs the code tests."
        echo 'released=false' >> "$GITHUB_OUTPUT"
        exit 0
    fi
    # Titles can be typed by hand, so require the merged automation/release PR for the bump commit.
    sha=$(git log -1 --format=%H -S"version = \"$current\"" -- pyproject.toml)
    gh api "repos/$GITHUB_REPOSITORY/commits/$sha/pulls" | python -c 'import json,os,sys
sha, repo = sys.argv[1], os.environ["GITHUB_REPOSITORY"]
sys.exit(not any(p["merged_at"] and p["merge_commit_sha"] == sha and (p["head"]["repo"] or {}).get("full_name") == repo
    and p["head"]["ref"] == "automation/release" and p["base"]["ref"] == "main" for p in json.load(sys.stdin)))' "$sha" ||
        refuse "untagged $tag: no merged release PR found for $sha (rerun if the GitHub API failed). To clear, revert that version change in a PR (its run fails once); the next push prepares a new release PR."
    # Also on a full rerun: rebuilt files must never be mixed with files already uploaded.
    status=$(curl --silent --show-error --max-time 30 --output /dev/null --write-out '%{http_code}' "https://pypi.org/pypi/tensor-grep/$current/json") ||
        status="nothing (curl exit $?)"
    advice="use Re-run failed jobs on the original run (push a missing $tag on the published commit first)"
    # With the tag already here this is the original run, and its failed job is this one.
    [[ "$remote" != "$GITHUB_SHA" ]] ||
        advice="verify the uploaded files, then publish the draft GitHub release by hand, or ship the next version"
    [[ "$status" = 404 ]] ||
        refuse "$tag: PyPI answered $status, not 404. If 200, files are already uploaded: $advice. Otherwise rerun this job."
    release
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
