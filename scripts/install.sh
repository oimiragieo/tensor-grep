#!/usr/bin/env bash

set -e

ORIGINAL_DIR="$(pwd)"
PINNED_RELEASE_VERSION="2.1.12"
INSTALL_CHANNEL="${TENSOR_GREP_CHANNEL:-stable}"
REQUESTED_VERSION="${TENSOR_GREP_VERSION:-}"
VERIFY_COSIGN="${TENSOR_GREP_VERIFY_COSIGN:-auto}"
UV_TMP_DIR=""
ACTIVATION_IN_PROGRESS=0
ACTIVATION_PROMOTION_STARTED=0
ACTIVATION_COMMITTED=0
ACTIVATION_MARKER_NAME=".tg-activation-in-progress"

show_help() {
    cat << 'EOF'
tensor-grep installer (Linux / macOS)

Usage:
  install.sh [OPTIONS]

Options:
  -v, --version <VER>   Install a specific version-pinned release (e.g. 2.1.12)
      --verify-cosign   Require Cosign Sigstore bundle verification (fails if cosign missing)
      --no-verify-cosign Skip Cosign bundle verification (SHA-256 still enforced)
  -h, --help            Show this help message and exit

Environment:
  TENSOR_GREP_VERSION   Version to install (pinned tag v<VER>)
  TENSOR_GREP_CHANNEL   stable (PyPI + release tag) or tag (git tag v<VER>)
  TENSOR_GREP_VERIFY_COSIGN  auto (verify if cosign in PATH), 1/true (require), 0/false (skip)
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help)
            show_help
            exit 0
            ;;
        -v|--version)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                echo "ERROR: --version requires a value (e.g. 2.1.12)" >&2
                exit 1
            fi
            REQUESTED_VERSION="$2"
            shift 2
            ;;
        --version=*)
            REQUESTED_VERSION="${1#*=}"
            shift
            ;;
        --verify-cosign)
            VERIFY_COSIGN="1"
            shift
            ;;
        --no-verify-cosign)
            VERIFY_COSIGN="0"
            shift
            ;;
        *)
            echo "ERROR: Unknown option '$1'. Run with --help for usage." >&2
            exit 1
            ;;
    esac
done

restore_original_dir() {
    if [ "${ACTIVATION_IN_PROGRESS:-0}" = "1" ] && [ "${ACTIVATION_COMMITTED:-0}" != "1" ]; then
        if [ "${ACTIVATION_PROMOTION_STARTED:-0}" = "1" ]; then
            restore_previous_install 0 || echo "ERROR: Failed to restore previous install after interruption." >&2
        else
            restore_previous_install 1 || echo "ERROR: Failed to restore previous install after interruption." >&2
        fi
        ACTIVATION_IN_PROGRESS=0
        ACTIVATION_PROMOTION_STARTED=0
    fi
    if [ -n "${STAGING_INSTALL_DIR:-}" ] && [ -d "$STAGING_INSTALL_DIR" ]; then
        rm -rf "$STAGING_INSTALL_DIR"
    fi
    if [ -n "${UV_TMP_DIR:-}" ] && [ -d "$UV_TMP_DIR" ]; then
        rm -rf "$UV_TMP_DIR"
    fi
    cd "$ORIGINAL_DIR" || return
    echo "Returned to original directory: $ORIGINAL_DIR"
}

trap 'exit 130' INT
trap 'exit 143' TERM
trap restore_original_dir EXIT

clear_tensor_grep_uv_cache() {
    if [ "$INSTALL_CHANNEL" != "stable" ]; then
        return
    fi
    echo "      Clearing cached tensor-grep package metadata for stable install..."
    if ! "$UV_BIN_PATH" cache clean tensor-grep; then
        echo "      Unable to clear cached tensor-grep package metadata; continuing with fresh install attempt." >&2
    fi
}

native_frontdoor_asset_candidates() {
    local requested_flavor="${TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR:-${TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR:-cpu}}"
    requested_flavor="$(printf '%s' "$requested_flavor" | tr '[:upper:]' '[:lower:]')"
    case "$requested_flavor" in
        nvidia|cuda)
            printf '%s\n' nvidia cpu
            ;;
        cpu)
            printf '%s\n' cpu
            ;;
        *)
            echo "      Unknown native front-door asset flavor '$requested_flavor'; using CPU asset." >&2
            printf '%s\n' cpu
            ;;
    esac
}

MANAGED_SUBDIRS=(".venv" "bin")

restore_previous_install() {
    local preserve_unbacked="${1:-0}"
    local require_marker="${2:-0}"
    local sub entry marker_path phase bak_clean expected_parent expected_dir orig_pwd tmp_marker
    if [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ]; then
        return 0
    fi
    if [ ! -d "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        echo "ERROR: Refusing rollback because backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    bak_clean="${BACKUP_INSTALL_DIR%/}"
    expected_parent="$(cd -P "$(dirname "$bak_clean")" && pwd -P)" || return 1
    expected_dir="$expected_parent/$(basename "$bak_clean")"
    marker_path="$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
    if [ "." -ef "$BACKUP_INSTALL_DIR" ]; then
        orig_pwd="$expected_parent"
    else
        orig_pwd="$(pwd)"
    fi
    if ! cd "$BACKUP_INSTALL_DIR"; then
        echo "ERROR: Failed to enter backup directory for rollback: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    if [ "$(pwd -P)" != "$expected_dir" ] || [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ]; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback because backup directory identity could not be verified: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    if [ -L "./$ACTIVATION_MARKER_NAME" ] || { [ -e "./$ACTIVATION_MARKER_NAME" ] && [ ! -f "./$ACTIVATION_MARKER_NAME" ]; }; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback because activation marker is not a regular file: $marker_path" >&2
        return 1
    fi
    if [ -f "./$ACTIVATION_MARKER_NAME" ]; then
        phase="$(tr -d '\r\n' < "./$ACTIVATION_MARKER_NAME" 2>/dev/null || true)"
        if [ "$phase" != "promote" ]; then
            preserve_unbacked=1
        fi
    elif [ "$require_marker" = "1" ]; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback because expected activation marker disappeared: $marker_path" >&2
        return 1
    fi
    mkdir -p "$INSTALL_DIR" || { cd "$orig_pwd" 2>/dev/null || true; return 1; }
    if [ "$preserve_unbacked" != "1" ]; then
        for sub in "${MANAGED_SUBDIRS[@]}"; do
            if [ -e "$INSTALL_DIR/$sub" ] || [ -L "$INSTALL_DIR/$sub" ]; then
                rm -rf "$INSTALL_DIR/$sub" || {
                    cd "$orig_pwd" 2>/dev/null || true
                    echo "ERROR: Failed to remove $INSTALL_DIR/$sub during rollback." >&2
                    return 1
                }
            fi
            if [ -e "$INSTALL_DIR/$sub" ] || [ -L "$INSTALL_DIR/$sub" ]; then
                cd "$orig_pwd" 2>/dev/null || true
                echo "ERROR: Failed to remove $INSTALL_DIR/$sub during rollback." >&2
                return 1
            fi
        done
        if [ -L "./$ACTIVATION_MARKER_NAME" ] || { [ -e "./$ACTIVATION_MARKER_NAME" ] && [ ! -f "./$ACTIVATION_MARKER_NAME" ]; }; then
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Refusing rollback because activation marker is not a regular file: $marker_path" >&2
            return 1
        fi
        tmp_marker="$(mktemp ./.tg-activation-tmp.XXXXXX)" || {
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Failed to stage rollback phase marker in $BACKUP_INSTALL_DIR" >&2
            return 1
        }
        if ! printf 'rollback\n' > "$tmp_marker" || ! mv -f "$tmp_marker" "./$ACTIVATION_MARKER_NAME"; then
            rm -f "$tmp_marker" 2>/dev/null || true
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Failed to record rollback phase in $marker_path" >&2
            return 1
        fi
        ACTIVATION_PROMOTION_STARTED=0
    fi
    for sub in "${MANAGED_SUBDIRS[@]}"; do
        if [ -e "./$sub" ] || [ -L "./$sub" ]; then
            if [ -e "$INSTALL_DIR/$sub" ] || [ -L "$INSTALL_DIR/$sub" ]; then
                rm -rf "$INSTALL_DIR/$sub" || {
                    cd "$orig_pwd" 2>/dev/null || true
                    echo "ERROR: Failed to remove $INSTALL_DIR/$sub during rollback." >&2
                    return 1
                }
            fi
            if [ -e "$INSTALL_DIR/$sub" ] || [ -L "$INSTALL_DIR/$sub" ]; then
                cd "$orig_pwd" 2>/dev/null || true
                echo "ERROR: Failed to remove $INSTALL_DIR/$sub during rollback." >&2
                return 1
            fi
            mv "./$sub" "$INSTALL_DIR/$sub" || { cd "$orig_pwd" 2>/dev/null || true; return 1; }
        fi
    done
    if [ -L "./.tg-activation-session" ] || { [ -e "./.tg-activation-session" ] && [ ! -f "./.tg-activation-session" ]; }; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback cleanup because activation session token is not a regular file: $BACKUP_INSTALL_DIR/.tg-activation-session" >&2
        return 1
    fi
    if [ -f "./.tg-activation-session" ]; then
        rm -f "./.tg-activation-session" || {
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Failed to remove activation session token in $BACKUP_INSTALL_DIR after rollback." >&2
            return 1
        }
    fi
    if [ -L "./$ACTIVATION_MARKER_NAME" ] || { [ -e "./$ACTIVATION_MARKER_NAME" ] && [ ! -f "./$ACTIVATION_MARKER_NAME" ]; }; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback cleanup because activation marker is not a regular file: $marker_path" >&2
        return 1
    fi
    if [ -f "./$ACTIVATION_MARKER_NAME" ]; then
        rm -f "./$ACTIVATION_MARKER_NAME" || {
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Failed to remove activation marker in $BACKUP_INSTALL_DIR after rollback." >&2
            return 1
        }
    fi
    for entry in ./* ./.[!.]* ./..?*; do
        if [ -e "$entry" ] || [ -L "$entry" ]; then
            cd "$orig_pwd" 2>/dev/null || true
            echo "ERROR: Refusing recursive cleanup of non-empty backup directory $BACKUP_INSTALL_DIR (remaining entry: $entry)" >&2
            return 1
        fi
    done
    if [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ]; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing rollback directory removal because backup directory identity changed: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    cd "$orig_pwd" || return 1
    rmdir "$BACKUP_INSTALL_DIR" || {
        echo "ERROR: Failed to remove backup directory $BACKUP_INSTALL_DIR after rollback." >&2
        return 1
    }
    if [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        echo "ERROR: Backup directory still exists after rollback: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    return 0
}

recover_incomplete_prior_activation() {
    local marker_path marker_state sub entry base skip_managed has_remaining has_managed claim_parent claimed_backup bak_clean expected_parent expected_dir
    if [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ]; then
        return 0
    fi
    if [ ! -d "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        echo "ERROR: Refusing recovery because backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    bak_clean="${BACKUP_INSTALL_DIR%/}"
    expected_parent="$(cd -P "$(dirname "$bak_clean")" && pwd -P)" || return 1
    expected_dir="$expected_parent/$(basename "$bak_clean")"
    marker_path="$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
    marker_state="$(
        cd "$BACKUP_INSTALL_DIR" || exit 1
        [ "$(pwd -P)" = "$expected_dir" ] || exit 1
        [ ! -L "$BACKUP_INSTALL_DIR" ] && [ "." -ef "$BACKUP_INSTALL_DIR" ] || exit 1
        if [ -L "./$ACTIVATION_MARKER_NAME" ] || { [ -e "./$ACTIVATION_MARKER_NAME" ] && [ ! -f "./$ACTIVATION_MARKER_NAME" ]; }; then
            exit 2
        fi
        if [ -f "./$ACTIVATION_MARKER_NAME" ]; then
            printf 'FOUND'
        else
            printf 'NONE'
        fi
    )" || {
        echo "ERROR: Refusing recovery because backup directory or activation marker is unsafe: $marker_path" >&2
        return 1
    }
    if [ "$marker_state" = "FOUND" ]; then
        restore_previous_install 0 1
        return $?
    fi
    claim_parent="$(mktemp -d "${bak_clean}.claim.XXXXXX")" || {
        echo "ERROR: Refusing recovery because private claim parent could not be created for $BACKUP_INSTALL_DIR" >&2
        return 1
    }
    chmod 700 "$claim_parent" 2>/dev/null || true
    claimed_backup="$claim_parent/backup"
    if ! mv "$BACKUP_INSTALL_DIR" "$claimed_backup"; then
        rmdir "$claim_parent" 2>/dev/null || true
        echo "ERROR: Refusing recovery because backup directory could not be claimed: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    if [ ! -d "$claimed_backup" ] || [ -L "$claimed_backup" ]; then
        [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
        rmdir "$claim_parent" 2>/dev/null || true
        echo "ERROR: Refusing recovery because claimed backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    if [ -e "$claimed_backup/$ACTIVATION_MARKER_NAME" ] || [ -L "$claimed_backup/$ACTIVATION_MARKER_NAME" ]; then
        [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
        rmdir "$claim_parent" 2>/dev/null || true
        echo "ERROR: Refusing markerless recovery because activation marker appeared during claim: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    has_managed=0
    for sub in "${MANAGED_SUBDIRS[@]}"; do
        if [ -e "$claimed_backup/$sub" ] || [ -L "$claimed_backup/$sub" ]; then
            has_managed=1
            break
        fi
    done
    if [ "$has_managed" -eq 0 ]; then
        if ! mv "$claimed_backup" "$BACKUP_INSTALL_DIR"; then
            rmdir "$claim_parent" 2>/dev/null || true
            return 1
        fi
        rmdir "$claim_parent" 2>/dev/null || true
        return 0
    fi
    mkdir -p "$INSTALL_DIR" || {
        [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
        rmdir "$claim_parent" 2>/dev/null || true
        return 1
    }
    has_remaining=0
    for entry in "$claimed_backup"/* "$claimed_backup"/.[!.]* "$claimed_backup"/..?*; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        base="${entry##*/}"
        skip_managed=0
        for sub in "${MANAGED_SUBDIRS[@]}"; do
            if [ "$base" = "$sub" ]; then
                skip_managed=1
                break
            fi
        done
        [ "$skip_managed" -eq 1 ] && continue
        if [ ! -e "$INSTALL_DIR/$base" ] && [ ! -L "$INSTALL_DIR/$base" ]; then
            if ! mv "$entry" "$INSTALL_DIR/$base"; then
                [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                rmdir "$claim_parent" 2>/dev/null || true
                return 1
            fi
        else
            has_remaining=1
        fi
    done
    for sub in "${MANAGED_SUBDIRS[@]}"; do
        if [ -e "$claimed_backup/$sub" ] || [ -L "$claimed_backup/$sub" ]; then
            if [ ! -e "$INSTALL_DIR/$sub" ] && [ ! -L "$INSTALL_DIR/$sub" ]; then
                if ! mv "$claimed_backup/$sub" "$INSTALL_DIR/$sub"; then
                    [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                    rmdir "$claim_parent" 2>/dev/null || true
                    return 1
                fi
            elif [ "$has_remaining" -eq 0 ]; then
                if [ -L "$claimed_backup/$sub" ]; then
                    [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                    rmdir "$claim_parent" 2>/dev/null || true
                    echo "ERROR: Refusing recursive removal of symlinked managed subdir $BACKUP_INSTALL_DIR/$sub during recovery." >&2
                    return 1
                fi
                if ! rm -rf "$claimed_backup/$sub"; then
                    [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                    rmdir "$claim_parent" 2>/dev/null || true
                    echo "ERROR: Failed to remove superseded $BACKUP_INSTALL_DIR/$sub during recovery." >&2
                    return 1
                fi
            fi
        fi
    done
    for entry in "$claimed_backup"/* "$claimed_backup"/.[!.]* "$claimed_backup"/..?*; do
        if [ -e "$entry" ] || [ -L "$entry" ]; then
            [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
            rmdir "$claim_parent" 2>/dev/null || true
            echo "ERROR: Refusing recursive cleanup of backup directory $BACKUP_INSTALL_DIR because remaining entries exist (e.g. $entry)" >&2
            return 1
        fi
    done
    if ! rmdir "$claimed_backup"; then
        [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
        rmdir "$claim_parent" 2>/dev/null || true
        echo "ERROR: Failed to remove recovered backup directory $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    rmdir "$claim_parent" 2>/dev/null || true
    if [ -e "$claimed_backup" ] || [ -L "$claimed_backup" ] || [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        echo "ERROR: Backup directory still exists after recovery cleanup: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    return 0
}

# Compare a downloaded release asset with the published CHECKSUMS.txt before it is
# made executable or run. The unsigned manifest checks consistency only; an attacker
# who can replace both the asset and manifest can still install arbitrary code (audit S4).
_compute_sha256_hex() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" 2>/dev/null | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" 2>/dev/null | awk '{print $1}'
    fi
    return 0
}

_expected_asset_sha256() {
    # $1 = CHECKSUMS.txt path, $2 = asset name. Lines are "<sha256>  <asset>".
    [ -f "$1" ] || return 0
    awk -v asset="$2" '$NF == asset { print $1; exit }' "$1"
    return 0
}

_verify_cosign_bundle() {
    # $1 = file path, $2 = bundle URL, $3 = bundle temp path
    local file_path="$1"
    local bundle_url="$2"
    local bundle_path="$3"
    local oidc_issuer="https://token.actions.githubusercontent.com"
    local cert_identity="https://github.com/oimiragieo/tensor-grep/.github/workflows/ci.yml@refs/heads/main"

    if [ "$VERIFY_COSIGN" = "0" ] || [ "$VERIFY_COSIGN" = "false" ]; then
        return 0
    fi
    if ! command -v cosign >/dev/null 2>&1; then
        if [ "$VERIFY_COSIGN" = "1" ] || [ "$VERIFY_COSIGN" = "true" ]; then
            echo "      ERROR: --verify-cosign requested but 'cosign' is not installed." >&2
            return 1
        fi
        echo "      WARNING: 'cosign' not found in PATH; skipping Cosign Sigstore signature verification (SHA-256 checksum still enforced). Pass --verify-cosign or set TENSOR_GREP_VERIFY_COSIGN=1 to enforce." >&2
        return 0
    fi
    if ! curl --proto '=https' --tlsv1.2 -fsSL "$bundle_url" -o "$bundle_path"; then
        echo "      ERROR: Failed to download Sigstore bundle from $bundle_url" >&2
        return 1
    fi
    if ! cosign verify-blob \
        --bundle "$bundle_path" \
        --certificate-identity "$cert_identity" \
        --certificate-oidc-issuer "$oidc_issuer" \
        "$file_path" >/dev/null 2>&1; then
        echo "      ERROR: Cosign signature verification FAILED for $file_path" >&2
        return 1
    fi
    echo "      Cosign Sigstore bundle verified OK."
    return 0
}

_verify_native_asset() {
    # $1 = downloaded file, $2 = CHECKSUMS.txt path, $3 = asset name. 0 = verified.
    local expected actual
    expected="$(_expected_asset_sha256 "$2" "$3")"
    actual="$(_compute_sha256_hex "$1")"
    if [ -z "$expected" ]; then
        echo "      No published checksum for $3; refusing to trust the download." >&2
        return 1
    fi
    if [ -z "$actual" ]; then
        echo "      Cannot compute sha256 (need sha256sum or shasum); refusing the download." >&2
        return 1
    fi
    if [ "$expected" != "$actual" ]; then
        echo "      Checksum MISMATCH for $3 (expected $expected, got $actual); refusing the download." >&2
        return 1
    fi
    return 0
}

commit_staged_install() {
    local sub s marker_path entry claim_parent claimed_backup bak_clean expected_parent expected_dir orig_pwd tmp_marker activation_nonce
    recover_incomplete_prior_activation || return 1
    if [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        if [ ! -d "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
            echo "ERROR: Refusing activation because backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
        for entry in "$BACKUP_INSTALL_DIR"/* "$BACKUP_INSTALL_DIR"/.[!.]* "$BACKUP_INSTALL_DIR"/..?*; do
            if [ -e "$entry" ] || [ -L "$entry" ]; then
                echo "ERROR: Refusing recursive cleanup of non-empty backup directory $BACKUP_INSTALL_DIR (remaining entry: $entry)" >&2
                return 1
            fi
        done
        rmdir "$BACKUP_INSTALL_DIR" || {
            echo "ERROR: Failed to remove previous backup directory $BACKUP_INSTALL_DIR" >&2
            return 1
        }
        if [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
            echo "ERROR: Failed to remove previous backup directory $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
    fi
    bak_clean="${BACKUP_INSTALL_DIR%/}"
    mkdir -p "$INSTALL_DIR" "$(dirname "$bak_clean")" || return 1
    mkdir "$BACKUP_INSTALL_DIR" || {
        echo "ERROR: Refusing activation because backup directory could not be created exclusively: $BACKUP_INSTALL_DIR" >&2
        return 1
    }
    expected_parent="$(cd -P "$(dirname "$bak_clean")" && pwd -P)" || return 1
    expected_dir="$expected_parent/$(basename "$bak_clean")"
    marker_path="$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
    activation_nonce="$$-$(date +%s 2>/dev/null || echo 0)-${RANDOM:-0}-${RANDOM:-0}"
    if [ -r /dev/urandom ] && command -v od >/dev/null 2>&1; then
        activation_nonce="${activation_nonce}-$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
    fi
    orig_pwd="$(pwd)"
    if ! cd "$BACKUP_INSTALL_DIR"; then
        echo "ERROR: Failed to enter backup directory for activation: $BACKUP_INSTALL_DIR" >&2
        return 1
    fi
    if [ "$(pwd -P)" != "$expected_dir" ] || [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ] || [ -L "./$ACTIVATION_MARKER_NAME" ] || [ -e "./$ACTIVATION_MARKER_NAME" ] || [ -L "./.tg-activation-session" ] || [ -e "./.tg-activation-session" ]; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing activation because backup directory or marker path is unsafe: $marker_path" >&2
        return 1
    fi
    tmp_marker="$(mktemp ./.tg-activation-tmp.XXXXXX)" || { cd "$orig_pwd" 2>/dev/null || true; return 1; }
    chmod 600 "$tmp_marker" 2>/dev/null || true
    if ! printf '%s\n' "$activation_nonce" > "$tmp_marker" || ! mv -f "$tmp_marker" "./.tg-activation-session"; then
        rm -f "$tmp_marker" 2>/dev/null || true
        cd "$orig_pwd" 2>/dev/null || true
        return 1
    fi
    tmp_marker="$(mktemp ./.tg-activation-tmp.XXXXXX)" || { rm -f "./.tg-activation-session" 2>/dev/null || true; cd "$orig_pwd" 2>/dev/null || true; return 1; }
    if ! printf 'backup\n' > "$tmp_marker" || ! mv -f "$tmp_marker" "./$ACTIVATION_MARKER_NAME"; then
        rm -f "$tmp_marker" "./.tg-activation-session" 2>/dev/null || true
        cd "$orig_pwd" 2>/dev/null || true
        return 1
    fi
    ACTIVATION_IN_PROGRESS=1
    ACTIVATION_PROMOTION_STARTED=0
    ACTIVATION_COMMITTED=0
    for sub in "${MANAGED_SUBDIRS[@]}"; do
        if [ -e "$INSTALL_DIR/$sub" ]; then
            if [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ] || [ "$(pwd -P)" != "$expected_dir" ] || [ -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ ! -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" != "$activation_nonce" ]; then
                if [ ! "." -ef "$BACKUP_INSTALL_DIR" ] && [ ! -L "./.tg-activation-session" ] && [ -f "./.tg-activation-session" ] && [ "$(tr -d '\r\n' < "./.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                    for s in "${MANAGED_SUBDIRS[@]}"; do
                        if [ -e "./$s" ] || [ -L "./$s" ]; then
                            rm -rf "$INSTALL_DIR/$s" 2>/dev/null || true
                            mv "./$s" "$INSTALL_DIR/$s" 2>/dev/null || true
                        fi
                    done
                    rm -f "./$ACTIVATION_MARKER_NAME" "./.tg-activation-session" 2>/dev/null || true
                fi
                cd "$orig_pwd" 2>/dev/null || true
                ACTIVATION_IN_PROGRESS=0
                ACTIVATION_PROMOTION_STARTED=0
                echo "ERROR: Refusing activation because backup directory identity changed: $BACKUP_INSTALL_DIR" >&2
                return 1
            fi
            if ! mv "$INSTALL_DIR/$sub" "$BACKUP_INSTALL_DIR/$sub"; then
                if [ ! -L "$BACKUP_INSTALL_DIR" ] && [ "." -ef "$BACKUP_INSTALL_DIR" ] && [ "$(pwd -P)" = "$expected_dir" ] && [ ! -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                    cd "$orig_pwd" 2>/dev/null || true
                    restore_previous_install 1 || true
                else
                    if [ ! "." -ef "$BACKUP_INSTALL_DIR" ] && [ ! -L "./.tg-activation-session" ] && [ -f "./.tg-activation-session" ] && [ "$(tr -d '\r\n' < "./.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                        for s in "${MANAGED_SUBDIRS[@]}"; do
                            if [ -e "./$s" ] || [ -L "./$s" ]; then
                                rm -rf "$INSTALL_DIR/$s" 2>/dev/null || true
                                mv "./$s" "$INSTALL_DIR/$s" 2>/dev/null || true
                            fi
                        done
                        rm -f "./$ACTIVATION_MARKER_NAME" "./.tg-activation-session" 2>/dev/null || true
                    fi
                    cd "$orig_pwd" 2>/dev/null || true
                fi
                ACTIVATION_IN_PROGRESS=0
                ACTIVATION_PROMOTION_STARTED=0
                return 1
            fi
        fi
    done
    if [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ] || [ "$(pwd -P)" != "$expected_dir" ] || [ -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ ! -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" != "$activation_nonce" ] || [ -L "./$ACTIVATION_MARKER_NAME" ] || [ ! -f "./$ACTIVATION_MARKER_NAME" ]; then
        echo "ERROR: Refusing promotion because backup directory identity or activation marker changed: $marker_path" >&2
        if [ ! -L "$BACKUP_INSTALL_DIR" ] && [ "." -ef "$BACKUP_INSTALL_DIR" ] && [ "$(pwd -P)" = "$expected_dir" ] && [ ! -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
            cd "$orig_pwd" 2>/dev/null || true
            restore_previous_install 1 || true
        else
            if [ ! "." -ef "$BACKUP_INSTALL_DIR" ] && [ ! -L "./.tg-activation-session" ] && [ -f "./.tg-activation-session" ] && [ "$(tr -d '\r\n' < "./.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                for s in "${MANAGED_SUBDIRS[@]}"; do
                    if [ -e "./$s" ] || [ -L "./$s" ]; then
                        rm -rf "$INSTALL_DIR/$s" 2>/dev/null || true
                        mv "./$s" "$INSTALL_DIR/$s" 2>/dev/null || true
                    fi
                done
                rm -f "./$ACTIVATION_MARKER_NAME" "./.tg-activation-session" 2>/dev/null || true
            fi
            cd "$orig_pwd" 2>/dev/null || true
        fi
        ACTIVATION_IN_PROGRESS=0
        ACTIVATION_PROMOTION_STARTED=0
        return 1
    fi
    tmp_marker="$(mktemp ./.tg-activation-tmp.XXXXXX)" || {
        cd "$orig_pwd" 2>/dev/null || true
        restore_previous_install 1 || true
        ACTIVATION_IN_PROGRESS=0
        ACTIVATION_PROMOTION_STARTED=0
        return 1
    }
    if ! printf 'promote\n' > "$tmp_marker" || ! mv -f "$tmp_marker" "./$ACTIVATION_MARKER_NAME"; then
        rm -f "$tmp_marker" 2>/dev/null || true
        cd "$orig_pwd" 2>/dev/null || true
        restore_previous_install 1 || true
        ACTIVATION_IN_PROGRESS=0
        ACTIVATION_PROMOTION_STARTED=0
        return 1
    fi
    ACTIVATION_PROMOTION_STARTED=1
    for sub in "${MANAGED_SUBDIRS[@]}"; do
        if [ -e "$STAGING_INSTALL_DIR/$sub" ]; then
            if ! mv "$STAGING_INSTALL_DIR/$sub" "$INSTALL_DIR/$sub"; then
                if [ ! -L "$BACKUP_INSTALL_DIR" ] && [ "." -ef "$BACKUP_INSTALL_DIR" ] && [ "$(pwd -P)" = "$expected_dir" ] && [ ! -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] && [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                    cd "$orig_pwd" 2>/dev/null || true
                    restore_previous_install 0 || true
                else
                    if [ ! "." -ef "$BACKUP_INSTALL_DIR" ] && [ ! -L "./.tg-activation-session" ] && [ -f "./.tg-activation-session" ] && [ "$(tr -d '\r\n' < "./.tg-activation-session" 2>/dev/null || true)" = "$activation_nonce" ]; then
                        for s in "${MANAGED_SUBDIRS[@]}"; do
                            rm -rf "$INSTALL_DIR/$s" 2>/dev/null || true
                            if [ -e "./$s" ] || [ -L "./$s" ]; then
                                mv "./$s" "$INSTALL_DIR/$s" 2>/dev/null || true
                            fi
                        done
                        rm -f "./$ACTIVATION_MARKER_NAME" "./.tg-activation-session" 2>/dev/null || true
                    fi
                    cd "$orig_pwd" 2>/dev/null || true
                fi
                ACTIVATION_IN_PROGRESS=0
                ACTIVATION_PROMOTION_STARTED=0
                return 1
            fi
        fi
    done
    if [ -L "$BACKUP_INSTALL_DIR" ] || [ ! "." -ef "$BACKUP_INSTALL_DIR" ] || [ "$(pwd -P)" != "$expected_dir" ] || [ -L "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ ! -f "$BACKUP_INSTALL_DIR/.tg-activation-session" ] || [ "$(tr -d '\r\n' < "$BACKUP_INSTALL_DIR/.tg-activation-session" 2>/dev/null || true)" != "$activation_nonce" ] || [ -L "./$ACTIVATION_MARKER_NAME" ] || [ ! -f "./$ACTIVATION_MARKER_NAME" ] || ! rm -f "./$ACTIVATION_MARKER_NAME"; then
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: Refusing commit because activation marker could not be removed safely: $marker_path" >&2
        return 1
    fi
    rm -f "./.tg-activation-session" || {
        cd "$orig_pwd" 2>/dev/null || true
        echo "ERROR: New installation committed to $INSTALL_DIR, but failed to remove activation session token." >&2
        return 1
    }
    ACTIVATION_COMMITTED=1
    ACTIVATION_IN_PROGRESS=0
    ACTIVATION_PROMOTION_STARTED=0
    cd "$orig_pwd" || return 1
    if [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
        if [ ! -d "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
            echo "ERROR: New installation committed to $INSTALL_DIR, but backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
        claim_parent="$(mktemp -d "${bak_clean}.claim.XXXXXX")" || {
            echo "ERROR: New installation committed to $INSTALL_DIR, but failed to create private claim parent for $BACKUP_INSTALL_DIR" >&2
            return 1
        }
        chmod 700 "$claim_parent" 2>/dev/null || true
        claimed_backup="$claim_parent/backup"
        if ! mv "$BACKUP_INSTALL_DIR" "$claimed_backup"; then
            rmdir "$claim_parent" 2>/dev/null || true
            echo "ERROR: New installation committed to $INSTALL_DIR, but failed to claim backup directory $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
        if [ ! -d "$claimed_backup" ] || [ -L "$claimed_backup" ]; then
            [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
            rmdir "$claim_parent" 2>/dev/null || true
            echo "ERROR: New installation committed to $INSTALL_DIR, but claimed backup path is not a directory: $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
        for sub in "${MANAGED_SUBDIRS[@]}"; do
            if [ -L "$claimed_backup/$sub" ]; then
                [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                rmdir "$claim_parent" 2>/dev/null || true
                echo "ERROR: New installation committed to $INSTALL_DIR, but refusing recursive cleanup of symlinked $BACKUP_INSTALL_DIR/$sub" >&2
                return 1
            fi
            if [ -e "$claimed_backup/$sub" ]; then
                if ! rm -rf "$claimed_backup/$sub"; then
                    [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                    rmdir "$claim_parent" 2>/dev/null || true
                    echo "ERROR: New installation committed to $INSTALL_DIR, but failed to remove $BACKUP_INSTALL_DIR/$sub" >&2
                    return 1
                fi
            fi
        done
        for entry in "$claimed_backup"/* "$claimed_backup"/.[!.]* "$claimed_backup"/..?*; do
            if [ -e "$entry" ] || [ -L "$entry" ]; then
                [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
                rmdir "$claim_parent" 2>/dev/null || true
                echo "ERROR: New installation committed to $INSTALL_DIR, but refusing recursive cleanup of non-empty backup directory $BACKUP_INSTALL_DIR (remaining entry: $entry)" >&2
                return 1
            fi
        done
        if ! rmdir "$claimed_backup"; then
            [ ! -e "$BACKUP_INSTALL_DIR" ] && [ ! -L "$BACKUP_INSTALL_DIR" ] && mv "$claimed_backup" "$BACKUP_INSTALL_DIR" 2>/dev/null || true
            rmdir "$claim_parent" 2>/dev/null || true
            echo "ERROR: New installation committed to $INSTALL_DIR, but failed to remove backup directory $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
        rmdir "$claim_parent" 2>/dev/null || true
        if [ -e "$claimed_backup" ] || [ -L "$claimed_backup" ] || [ -e "$BACKUP_INSTALL_DIR" ] || [ -L "$BACKUP_INSTALL_DIR" ]; then
            echo "ERROR: New installation committed to $INSTALL_DIR, but backup directory still exists: $BACKUP_INSTALL_DIR" >&2
            return 1
        fi
    fi
    if [ -e "$STAGING_INSTALL_DIR" ]; then
        rm -rf "$STAGING_INSTALL_DIR" || {
            echo "ERROR: New installation committed to $INSTALL_DIR, but failed to remove staging directory $STAGING_INSTALL_DIR" >&2
            return 1
        }
    fi
    return 0
}

echo "=========================================================="
echo "           TENSOR-GREP LINUX/MACOS INSTALLER              "
echo "=========================================================="

# 1. Download and verify uv
# Pin uv to an exact version AND verify its SHA-256 before use. We download the uv release archive
# directly from GitHub and check it against a committed, inlined checksum table (mirrored in
# scripts/uv_checksums.json) instead of piping the astral.sh remote installer *script* to a shell,
# which executes an unverified remote script (audit: bring Linux/macOS to install.ps1 parity;
# see https://github.com/astral-sh/uv/issues/13074). Bump UV_VERSION + every checksum together.
UV_VERSION="0.13.4"
echo "[1/4] Downloading uv package manager (pinned ${UV_VERSION}, checksum-verified)..."
uv_os="$(uname -s)"
uv_machine="$(uname -m)"
case "${uv_os}-${uv_machine}" in
    Linux-x86_64)              uv_triple="x86_64-unknown-linux-gnu" ;;
    Linux-aarch64|Linux-arm64) uv_triple="aarch64-unknown-linux-gnu" ;;
    Darwin-x86_64)             uv_triple="x86_64-apple-darwin" ;;
    Darwin-arm64)              uv_triple="aarch64-apple-darwin" ;;
    *)
        echo "ERROR: unsupported platform '${uv_os}-${uv_machine}' for the pinned uv install." >&2
        echo "Install uv ${UV_VERSION} manually (https://docs.astral.sh/uv/) and re-run." >&2
        exit 1
        ;;
esac
# SHA-256 of uv-<triple>.tar.gz (source of truth: scripts/uv_checksums.json). Inlined so this
# script self-verifies even when run via `curl ... | sh`.
case "${uv_triple}" in
    x86_64-unknown-linux-gnu)  uv_expected_sha="2b428396f12572d4429cf210ca234dd599a33b3af0958a4d5ed569d63e3f344f" ;;
    aarch64-unknown-linux-gnu) uv_expected_sha="1ae72b4718729e2ccc4f1ae2c6d1e531ca8467800e0546e9130b3886023a60ab" ;;
    x86_64-apple-darwin)       uv_expected_sha="7be2dcd316122f4b3e5a0a7889f6248266c14425374e105ff7dc9779184603a6" ;;
    aarch64-apple-darwin)      uv_expected_sha="e0b1d4743ce64c55d9f0f4a444afa6b81125680070ee04e853fcd0f6c1ebf8f1" ;;
esac
uv_url="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_triple}.tar.gz"
uv_tmp="$(mktemp -d)"
UV_TMP_DIR="${uv_tmp}"
if ! curl --proto '=https' --tlsv1.2 -fsSL "${uv_url}" -o "${uv_tmp}/uv.tar.gz"; then
    echo "ERROR: failed to download uv archive from ${uv_url}" >&2
    rm -rf "${uv_tmp}"; exit 1
fi
if command -v sha256sum &> /dev/null; then
    uv_actual_sha="$(sha256sum "${uv_tmp}/uv.tar.gz" | awk '{print $1}')"
else
    uv_actual_sha="$(shasum -a 256 "${uv_tmp}/uv.tar.gz" | awk '{print $1}')"
fi
if [ "${uv_actual_sha}" != "${uv_expected_sha}" ]; then
    echo "ERROR: uv archive checksum mismatch for ${uv_triple}." >&2
    echo "  expected ${uv_expected_sha}" >&2
    echo "  actual   ${uv_actual_sha}" >&2
    rm -rf "${uv_tmp}"; exit 1
fi
tar -xzf "${uv_tmp}/uv.tar.gz" -C "${uv_tmp}"
UV_BIN_PATH="$(find "${uv_tmp}" -type f -name uv -print -quit)"
if [ -z "${UV_BIN_PATH}" ] || [ ! -x "${UV_BIN_PATH}" ]; then
    echo "ERROR: verified uv archive did not contain an executable uv binary." >&2
    exit 1
fi
# 2. Detect GPU Configuration
echo "[2/4] Detecting hardware for optimal routing..."
HARDWARE_FLAG="cpu"
INDEX_URL=""

if command -v nvidia-smi &> /dev/null; then
    echo "      Detected NVIDIA GPU. Configuring for CUDA 12.8."
    HARDWARE_FLAG="nvidia"
    INDEX_URL="--index-url https://download.pytorch.org/whl/cu128"
elif command -v rocm-smi &> /dev/null || lspci | grep -i "vga.*amd" &> /dev/null; then
    echo "      Detected AMD GPU. Configuring for ROCm 7.2."
    HARDWARE_FLAG="amd"
    INDEX_URL="--index-url https://download.pytorch.org/whl/rocm7.2"
else
    echo "      No compatible GPU detected (or macOS). Configuring for CPU/Metal execution."
fi

# 3. Create Isolated Environment
INSTALL_DIR="$HOME/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
rm -rf "$STAGING_INSTALL_DIR"
mkdir -p "$STAGING_INSTALL_DIR"

echo "[3/4] Building isolated Python 3.12 environment..."
clear_tensor_grep_uv_cache
cd "$STAGING_INSTALL_DIR"
"$UV_BIN_PATH" venv --python 3.12 .venv

# 4. Install PyTorch bindings and the tool
echo "[4/4] Installing tensor-grep and ML bindings (this may take a few minutes for CUDA/ROCm)..."
TAG_VERSION="${REQUESTED_VERSION:-$PINNED_RELEASE_VERSION}"
if [ "$INSTALL_CHANNEL" = "tag" ]; then
    PKG_SPEC="git+https://github.com/oimiragieo/tensor-grep.git@v${TAG_VERSION}"
elif [ -n "$REQUESTED_VERSION" ]; then
    PKG_SPEC="tensor-grep==$REQUESTED_VERSION"
else
    PKG_SPEC="tensor-grep"
fi
echo "      Install source: $INSTALL_CHANNEL"
if [ "$INSTALL_CHANNEL" = "stable" ]; then
    echo "      Package: $PKG_SPEC"
fi

build_pkg_requirement() {
    local extras="$1"
    if [ "$INSTALL_CHANNEL" = "tag" ]; then
        printf 'tensor-grep[%s] @ %s\n' "$extras" "$PKG_SPEC"
    elif [ -n "$REQUESTED_VERSION" ]; then
        printf 'tensor-grep[%s]==%s\n' "$extras" "$REQUESTED_VERSION"
    else
        printf 'tensor-grep[%s]\n' "$extras"
    fi
}

if [ "$HARDWARE_FLAG" != "cpu" ]; then
    "$UV_BIN_PATH" pip install torch torchvision torchaudio $INDEX_URL --python .venv/bin/python
    # For linux, we also install kvikio and cudf dependencies if NVIDIA
    if [ "$HARDWARE_FLAG" == "nvidia" ]; then
        PKG_REQUIREMENT="$(build_pkg_requirement "gpu,nlp,ast")"
        "$UV_BIN_PATH" pip install "$PKG_REQUIREMENT" --python .venv/bin/python
    else
        PKG_REQUIREMENT="$(build_pkg_requirement "gpu-win,nlp,ast")"
        "$UV_BIN_PATH" pip install "$PKG_REQUIREMENT" --python .venv/bin/python
    fi
else
    PKG_REQUIREMENT="$(build_pkg_requirement "ast,nlp")"
    "$UV_BIN_PATH" pip install "$PKG_REQUIREMENT" --python .venv/bin/python
fi

# Ensure AST runtime grammars are present explicitly across environments.
"$UV_BIN_PATH" pip install tree-sitter tree-sitter-python tree-sitter-javascript --python .venv/bin/python

# 5. Prepare the front-door wrapper inside the staged install before replacing
# the existing managed directory. A failed native download or interrupted shim
# write must not leave public shims pointing at a half-built install.
mkdir -p "$STAGING_INSTALL_DIR/bin"
INSTALLED_VERSION="$("$STAGING_INSTALL_DIR/.venv/bin/python" -c 'import importlib.metadata; print(importlib.metadata.version("tensor-grep"))')"
NATIVE_BINARY="$INSTALL_DIR/bin/tg-native"
STAGING_NATIVE_BINARY="$STAGING_INSTALL_DIR/bin/tg-native"
STAGING_NATIVE_METADATA="$STAGING_INSTALL_DIR/bin/tg-native-metadata.json"
TG_NATIVE_FRONTDOOR_FLAVOR="cpu"
TG_NATIVE_FRONTDOOR_ASSET_NAME=""
TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="${TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR:-${TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR:-cpu}}"
TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="$(printf '%s' "$TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR" | tr '[:upper:]' '[:lower:]')"
case "$TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR" in
    nvidia|cuda)
        TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="nvidia"
        ;;
    cpu)
        TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="cpu"
        ;;
    *)
        TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="cpu"
        ;;
esac
if [ -n "$INSTALLED_VERSION" ]; then
    NATIVE_CHECKSUMS_FILE="$STAGING_INSTALL_DIR/bin/CHECKSUMS.txt"
    NATIVE_CHECKSUMS_URL="https://github.com/oimiragieo/tensor-grep/releases/download/v${INSTALLED_VERSION}/CHECKSUMS.txt"
    if ! curl --proto '=https' --tlsv1.2 -fsSL "$NATIVE_CHECKSUMS_URL" -o "$NATIVE_CHECKSUMS_FILE"; then
        NATIVE_CHECKSUMS_FILE=""
        echo "      Could not fetch CHECKSUMS.txt; native front door will be skipped (Python fallback)." >&2
    fi
    for NATIVE_FLAVOR in $(native_frontdoor_asset_candidates); do
        NATIVE_ASSET=""
        case "$(uname -s):$(uname -m):$NATIVE_FLAVOR" in
            Linux:x86_64:nvidia|Linux:amd64:nvidia)
                NATIVE_ASSET="tg-linux-amd64-nvidia"
                ;;
            Linux:x86_64:cpu|Linux:amd64:cpu)
                NATIVE_ASSET="tg-linux-amd64-cpu"
                ;;
            Linux:aarch64:cpu|Linux:arm64:cpu)
                NATIVE_ASSET="tg-linux-arm64-cpu"
                ;;
            Darwin:x86_64:cpu|Darwin:amd64:cpu)
                NATIVE_ASSET="tg-macos-amd64-cpu"
                ;;
            Darwin:arm64:cpu|Darwin:aarch64:cpu)
                NATIVE_ASSET="tg-macos-arm64-cpu"
                ;;
            Darwin:*:nvidia)
                continue
                ;;
            *)
                echo "      No release-native tg asset for $(uname -s)/$(uname -m); using Python front door."
                ;;
        esac
        if [ -z "$NATIVE_ASSET" ]; then
            continue
        fi
        NATIVE_URL="https://github.com/oimiragieo/tensor-grep/releases/download/v${INSTALLED_VERSION}/${NATIVE_ASSET}"
        echo "      Downloading native tg front door asset flavor ${NATIVE_FLAVOR}: $NATIVE_ASSET"
        if curl --proto '=https' --tlsv1.2 -fsSL "$NATIVE_URL" -o "$STAGING_NATIVE_BINARY.tmp"; then
            if ! _verify_native_asset "$STAGING_NATIVE_BINARY.tmp" "$NATIVE_CHECKSUMS_FILE" "$NATIVE_ASSET"; then
                rm -f "$STAGING_NATIVE_BINARY.tmp"
                if [ "$NATIVE_FLAVOR" = "nvidia" ]; then
                    echo "      Falling back to CPU native tg front-door asset after NVIDIA checksum verification failed." >&2
                    continue
                fi
                echo "      Native tg front-door checksum verification failed; using Python fallback." >&2
                continue
            fi
            if ! _verify_cosign_bundle "$STAGING_NATIVE_BINARY.tmp" "${NATIVE_URL}.sigstore.json" "$STAGING_NATIVE_BINARY.sigstore.json"; then
                rm -f "$STAGING_NATIVE_BINARY.tmp" "$STAGING_NATIVE_BINARY.sigstore.json"
                if [ "$VERIFY_COSIGN" = "1" ] || [ "$VERIFY_COSIGN" = "true" ]; then
                    echo "ERROR: Required Cosign Sigstore verification failed for $NATIVE_ASSET; aborting install." >&2
                    exit 1
                fi
                if [ "$NATIVE_FLAVOR" = "nvidia" ]; then
                    echo "      Falling back to CPU native tg front-door asset after NVIDIA Cosign verification failed." >&2
                    continue
                fi
                echo "      Native tg front-door Cosign verification failed; using Python fallback." >&2
                continue
            fi
            rm -f "$STAGING_NATIVE_BINARY.sigstore.json"
            mv "$STAGING_NATIVE_BINARY.tmp" "$STAGING_NATIVE_BINARY"
            chmod +x "$STAGING_NATIVE_BINARY"
            if "$STAGING_NATIVE_BINARY" --version; then
                TG_NATIVE_FRONTDOOR_FLAVOR="$NATIVE_FLAVOR"
                TG_NATIVE_FRONTDOOR_ASSET_NAME="$NATIVE_ASSET"
                echo "      Native tg front door installed: $NATIVE_BINARY (asset flavor: $NATIVE_FLAVOR)"
                break
            else
                rm -f "$STAGING_NATIVE_BINARY"
                if [ "$NATIVE_FLAVOR" = "nvidia" ]; then
                    echo "      Falling back to CPU native tg front-door asset after NVIDIA smoke test failed: $NATIVE_URL" >&2
                    continue
                fi
                echo "      Native tg front-door smoke test failed; using Python fallback." >&2
            fi
        else
            rm -f "$STAGING_NATIVE_BINARY.tmp"
            if [ "$NATIVE_FLAVOR" = "nvidia" ]; then
                echo "      Falling back to CPU native tg front-door asset after NVIDIA asset failed: $NATIVE_URL" >&2
                continue
            fi
            echo "      Native tg front-door download failed; using Python fallback: $NATIVE_URL" >&2
        fi
    done
else
    echo "      Main-channel install: using Python front door until release-native assets exist."
fi
if [ -x "$STAGING_NATIVE_BINARY" ]; then
    cat > "$STAGING_NATIVE_METADATA" << EOF
{
  "artifact": "tensor_grep_native_frontdoor_metadata",
  "asset_flavor": "$TG_NATIVE_FRONTDOOR_FLAVOR",
  "asset_name": "$TG_NATIVE_FRONTDOOR_ASSET_NAME",
  "requested_asset_flavor": "$TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR",
  "version": "$INSTALLED_VERSION"
}
EOF
fi
cat > "$STAGING_INSTALL_DIR/bin/tg" << EOF
#!/usr/bin/env bash
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export TG_SIDECAR_PYTHON="$INSTALL_DIR/.venv/bin/python"
export TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR="$TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR"
export TG_NATIVE_FRONTDOOR_FLAVOR="$TG_NATIVE_FRONTDOOR_FLAVOR"
NATIVE_BINARY="$NATIVE_BINARY"
if [ -x "\$NATIVE_BINARY" ]; then
    export TG_NATIVE_TG_BINARY="\$NATIVE_BINARY"
    exec "\$NATIVE_BINARY" "\$@"
fi
exec "$INSTALL_DIR/.venv/bin/python" -m tensor_grep "\$@"
EOF
chmod +x "$STAGING_INSTALL_DIR/bin/tg"

cd "$HOME"
commit_staged_install
cd "$INSTALL_DIR"

echo "      Installing managed external LSP providers..."
LSP_SETUP_RC=0
LSP_SETUP_JSON="$("$INSTALL_DIR/bin/tg" lsp-setup --json 2>/dev/null)" || LSP_SETUP_RC=$?
if [ "$LSP_SETUP_RC" -ne 0 ]; then
  echo "      Managed external LSP provider setup failed; run 'tg lsp-setup' manually." >&2
fi
LSP_SUMMARY_LINES="$(printf '%s' "$LSP_SETUP_JSON" | "$INSTALL_DIR/.venv/bin/python" -c '
import json, sys
try:
    payload = json.load(sys.stdin)
    summary = payload.get("summary") or {}
    avail = summary.get("available_count")
    total = summary.get("total_count")
    langs = summary.get("available_languages") or []
    hint = summary.get("next_step_hint")
    if avail is not None and total is not None:
        langs_text = ", ".join(str(lang) for lang in langs) if langs else "none"
        print(f"      Managed external LSPs ready: {avail}/{total} ({langs_text}).")
        if hint:
            print(f"      {hint}")
except Exception:
    pass
' 2>/dev/null || true)"
if [ -n "$LSP_SUMMARY_LINES" ]; then
  printf '%s\n' "$LSP_SUMMARY_LINES"
elif [ "$LSP_SETUP_RC" -eq 0 ]; then
  echo "      Managed external LSP providers installed."
fi

SHIM_DIRS=("$HOME/.local/bin" "$HOME/bin")
INSTALLED_SHIMS=()
# The shim is a byte-identical copy of the already-committed front-door script (same
# native-or-python exec logic) rather than a wrapper that re-execs the front door as a second
# bash process: 1 bash hop per invocation, not 2.
for SHIM_DIR in "${SHIM_DIRS[@]}"; do
    mkdir -p "$SHIM_DIR"
    SHIM_PATH="$SHIM_DIR/tg"
    cp "$INSTALL_DIR/bin/tg" "$SHIM_PATH"
    chmod +x "$SHIM_PATH"
    INSTALLED_SHIMS+=("$SHIM_PATH")
done

# 6. Add Alias and PATH wiring to User Profile
PROFILE_FILE=""
if [ -n "$BASH_VERSION" ]; then
    PROFILE_FILE="$HOME/.bashrc"
elif [ -n "$ZSH_VERSION" ]; then
    PROFILE_FILE="$HOME/.zshrc"
else
    PROFILE_FILE="$HOME/.profile"
fi

ALIAS_CMD="alias tg='$INSTALL_DIR/bin/tg'"
PATH_EXPORT_LOCAL='export PATH="$HOME/.local/bin:$PATH"'
PATH_EXPORT_BIN='export PATH="$HOME/bin:$PATH"'

touch "$PROFILE_FILE"

if [ -f "$PROFILE_FILE" ] && grep -qE '^[[:space:]]*alias[[:space:]]+tg=' "$PROFILE_FILE"; then
    # Replace any existing tg alias to avoid stale paths/versions.
    TMP_PROFILE="${PROFILE_FILE}.tg.tmp"
    sed -E "s|^[[:space:]]*alias[[:space:]]+tg=.*$|$ALIAS_CMD|" "$PROFILE_FILE" > "$TMP_PROFILE"
    mv "$TMP_PROFILE" "$PROFILE_FILE"
    echo -e "\nSuccessfully installed tensor-grep! Updated existing tg alias in $PROFILE_FILE."
else
    echo -e "\n# Tensor-Grep Alias" >> "$PROFILE_FILE"
    echo "$ALIAS_CMD" >> "$PROFILE_FILE"
    echo -e "\nSuccessfully installed tensor-grep! Added tg alias to $PROFILE_FILE."
fi

if ! grep -qF "$PATH_EXPORT_LOCAL" "$PROFILE_FILE"; then
    echo "$PATH_EXPORT_LOCAL" >> "$PROFILE_FILE"
fi
if ! grep -qF "$PATH_EXPORT_BIN" "$PROFILE_FILE"; then
    echo "$PATH_EXPORT_BIN" >> "$PROFILE_FILE"
fi

# Ensure the current shell session also resolves tg to the fresh install.
alias tg="$INSTALL_DIR/bin/tg"
export PATH="$HOME/.local/bin:$HOME/bin:$PATH"
echo "Current session alias now points to: $(command -v tg)"
echo "Installed PATH shims:"
for SHIM_PATH in "${INSTALLED_SHIMS[@]}"; do
    echo "  - $SHIM_PATH"
done
echo "If your shell doesn't apply aliases in non-interactive mode, run: source $PROFILE_FILE"

echo "=========================================================="
echo " Installation complete! Try running: tg search \"ERROR\" ."
"$INSTALL_DIR/bin/tg" --version || true
echo "=========================================================="
