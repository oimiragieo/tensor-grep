"""EvidenceReceipt v1 -- Phase 2: Ed25519 signing layer.

Isolates ALL cryptography used by `tg evidence emit --sign` / `tg evidence verify` / `tg evidence
keygen` / `tg evidence pubkey` in one module, per the Backend Fail-Closed Contract (AGENTS.md):
signing/verification errors raise `EvidenceSigningError` -- this module never silently emits an
unsigned receipt when signing was requested, and never reports a forged/tampered receipt as valid.

Design (see docs/plans/backlog-100/cluster-124-evidence-signing.md for the full spec):
  * Algorithm: Ed25519 (asymmetric -- gotcontext, a SEPARATE trust domain, verifies without ever
    holding tg's private key). `audit_manifest.py`'s HMAC-SHA256 pattern is correct for that
    module's use case (same-operator local tamper-evidence) but wrong here: a symmetric key would
    have to be shared with every verifier, which could also then forge receipts.
  * Canonicalization (`tg-canonical-json-v1`): compact, key-sorted, ASCII-only JSON
    (`canonical_receipt_bytes`) with only `signature` and `receipt_sha256` excluded -- the whole
    `signing` block (including the `algorithm` claim) is INSIDE the signed bytes, so an attacker
    cannot downgrade the algorithm or swap the embedded public key without invalidating both the
    digest and the signature.
  * `receipt_sha256` and the Ed25519 signature are computed over the SAME canonical bytes, so a
    receipt's keyless integrity digest and its signature always agree by construction.
  * S2 trust-bootstrap: an embedded public key is self-authenticating for CONSISTENCY (anyone can
    generate a keypair, sign with it, and embed the matching public key -- that only proves
    internal consistency, not who signed it) but never for AUTHENTICITY. `verify_receipt` always
    reports the signer's key fingerprint; only a caller-supplied, out-of-band pinned key list
    (`--trusted-key` / `TG_EVIDENCE_TRUSTED_KEYS`) can upgrade `key_trusted` to `True`, and
    `--require-trusted` is the hard gate that fails `valid` closed on an unpinned key. This
    mirrors `audit_manifest.verify_audit_manifest`'s refusal to trust a manifest's own embedded
    `signature.key_path` (audit_manifest.py:779-786).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import stat
import sys
import uuid
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from tensor_grep.cli._index_lock import atomic_write_bytes
from tensor_grep.cli.audit_manifest import _utc_now_iso

ALGORITHM = "ed25519"
CANONICALIZATION = "tg-canonical-json-v1"

_SIGNING_KEY_ENV = "TG_EVIDENCE_SIGNING_KEY"
_TRUSTED_KEYS_ENV = "TG_EVIDENCE_TRUSTED_KEYS"
_DEFAULT_KEY_DIRNAME = ".tensor-grep"
_DEFAULT_KEY_SUBDIR = "keys"
_DEFAULT_KEY_FILENAME = "evidence_ed25519.key"

# AGENTS.md "pre-auth unbounded read" pattern, applied to a local file instead of a socket: a real
# evidence receipt is a few KB; refuse to even attempt to parse anything drastically larger before
# `json.loads` runs (DoS guard for `tg evidence verify` on an attacker-supplied receipt file).
_MAX_RECEIPT_FILE_BYTES = 5 * 1024 * 1024  # 5 MB


class EvidenceSigningError(RuntimeError):
    """Fail-closed signing/verification precondition error (never produces a partial receipt)."""


# ---------------------------------------------------------------------------
# Missing-crypto fail-closed guard (defense-in-depth; see AGENTS.md Backend
# Fail-Closed Contract). `cryptography` is a declared core dependency
# (pyproject.toml [project].dependencies), so the imports above always
# succeed in a correctly-installed environment -- this sentinel exists so a
# broken/partial install still fails closed instead of silently emitting an
# unsigned receipt while --sign was requested, and so tests can simulate
# that failure mode without process-level import-cache gymnastics (a real
# ImportError can only be observed once, at first module import).
# ---------------------------------------------------------------------------
_CRYPTOGRAPHY_IMPORT_ERROR: Exception | None = None


def _require_cryptography() -> None:
    if _CRYPTOGRAPHY_IMPORT_ERROR is not None:
        raise EvidenceSigningError(
            "The `cryptography` package is required for EvidenceReceipt signing but is "
            f"unavailable ({_CRYPTOGRAPHY_IMPORT_ERROR}). Reinstall tensor-grep or run "
            "`pip install cryptography>=50.0.0`."
        )


# ---------------------------------------------------------------------------
# Canonicalization + digest
# ---------------------------------------------------------------------------


def canonical_receipt_bytes(receipt: dict[str, Any]) -> bytes:
    """`tg-canonical-json-v1`: compact, key-sorted, ASCII-only JSON with `signature` and
    `receipt_sha256` excluded (self-referential -- computed FROM these bytes). Everything else,
    including the `signing` block, is included, so the algorithm/key-id claims are authenticated.
    """
    canonical = dict(receipt)
    canonical.pop("signature", None)
    canonical.pop("receipt_sha256", None)
    return json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def receipt_digest(receipt: dict[str, Any]) -> str:
    """The keyless integrity/dedup/chain digest -- always attached as `receipt_sha256`, signed or
    not."""
    return hashlib.sha256(canonical_receipt_bytes(receipt)).hexdigest()


def _digests_equal(left: str, right: str) -> bool:
    """Constant-time equality for two digest strings that NEVER raises.

    `hmac.compare_digest` raises TypeError on a non-ASCII `str`, and every digest read from a receipt
    file is attacker-controlled JSON, so a hostile `{"receipt_sha256": "é"}` used to crash the
    verifier. Comparing the UTF-8 bytes (`surrogatepass`, so a lone surrogate cannot raise either)
    keeps the constant-time property and turns a hostile value into an ordinary "not equal".
    (`audit_manifest._digests_equal` is the manifest-side twin.)"""
    return hmac.compare_digest(
        left.encode("utf-8", "surrogatepass"), right.encode("utf-8", "surrogatepass")
    )


# ---------------------------------------------------------------------------
# Key resolution
# ---------------------------------------------------------------------------


def _default_signing_key_path() -> Path:
    # Per-USER home, deliberately NEVER the per-repo .tensor-grep/ that audit_manifest.py writes
    # to (a repo-scoped signing key would ship inside a cloned/shared repo).
    return Path.home() / _DEFAULT_KEY_DIRNAME / _DEFAULT_KEY_SUBDIR / _DEFAULT_KEY_FILENAME


def resolve_signing_key_path(flag: str | Path | None) -> Path:
    """Precedence: --signing-key flag > TG_EVIDENCE_SIGNING_KEY env > the per-user default."""
    if flag is not None:
        return Path(os.path.abspath(Path(flag).expanduser()))
    env_value = os.environ.get(_SIGNING_KEY_ENV)
    if env_value:
        return Path(os.path.abspath(Path(env_value).expanduser()))
    return _default_signing_key_path()


def _looks_like_ed25519_public_b64(entry: str) -> bool:
    if entry.endswith(".pub") or "\\" in entry:
        return False
    try:
        raw = base64.b64decode(entry, validate=True)
    except (ValueError, TypeError):
        return False
    return len(raw) == 32


def _resolve_trusted_key_entry(entry: str) -> str:
    if _looks_like_ed25519_public_b64(entry):
        return entry
    candidate = Path(entry).expanduser()
    looks_like_path = entry.endswith(".pub") or "/" in entry or "\\" in entry or candidate.is_file()
    if not looks_like_path:
        return entry
    import stat

    from tensor_grep.io.root_probe import open_regular_nontraversing_fd

    fd = open_regular_nontraversing_fd(candidate)
    if fd is None:
        raise EvidenceSigningError(f"Trusted public key file not found or not regular: {candidate}")
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise EvidenceSigningError(f"Trusted public key file is not regular: {candidate}")
            if st.st_size > 4096:
                raise EvidenceSigningError(
                    f"Trusted public key file exceeds 4096 byte limit: {candidate}"
                )
            raw = handle.read(4097)
    except OSError as exc:
        raise EvidenceSigningError(
            f"Unable to read Trusted public key file {candidate}: {exc}"
        ) from exc
    if len(raw) > 4096:
        raise EvidenceSigningError(f"Trusted public key file exceeds 4096 byte limit: {candidate}")
    try:
        key_text = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise EvidenceSigningError(
            f"Trusted public key file is not valid UTF-8: {candidate}"
        ) from exc
    if not key_text:
        raise EvidenceSigningError(f"Trusted public key file is empty: {candidate}")
    return key_text


def resolve_trusted_public_keys(
    flag_values: list[str] | None, *, env_var: str = _TRUSTED_KEYS_ENV
) -> list[str]:
    """Merge repeatable --trusted-key flag values (raw base64 or .pub file paths) with the
    comma-separated TG_EVIDENCE_TRUSTED_KEYS env fallback into one ordered list of base64
    Ed25519 public keys."""
    values = [_resolve_trusted_key_entry(v) for v in flag_values] if flag_values else []
    env_value = os.environ.get(env_var)
    if env_value:
        values.extend(
            _resolve_trusted_key_entry(part.strip())
            for part in env_value.split(",")
            if part.strip()
        )
    return values


# ---------------------------------------------------------------------------
# Key material
# ---------------------------------------------------------------------------


def public_key_b64(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def key_id_from_public_b64(public_key_b64_value: str) -> str:
    """`sha256:<hex>` fingerprint of the raw 32-byte public key -- the value `verify_receipt`
    compares (via `hmac.compare_digest`) against a caller-supplied trusted-key set. Never trust a
    claimed `key_id` label; always recompute it from the actual key bytes (S2)."""
    try:
        raw = base64.b64decode(public_key_b64_value, validate=True)
    except (ValueError, TypeError) as exc:
        raise EvidenceSigningError(f"Malformed base64 Ed25519 public key: {exc}") from exc
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def load_private_key(path: str | Path) -> Ed25519PrivateKey:
    _require_cryptography()
    from tensor_grep.io.root_probe import open_regular_nontraversing_fd

    resolved = Path(os.path.abspath(Path(path).expanduser()))
    fd = open_regular_nontraversing_fd(resolved)
    if fd is None:
        if os.path.lexists(resolved):
            raise EvidenceSigningError(
                f"Evidence signing key is not a regular non-symlink file: {resolved}"
            )
        raise EvidenceSigningError(
            f"Evidence signing key not found: {resolved}\n"
            "Run `tg evidence keygen` to create one, or pass --signing-key / set "
            f"{_SIGNING_KEY_ENV}."
        )
    try:
        with os.fdopen(fd, "rb", buffering=0) as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise EvidenceSigningError(f"Evidence signing key is not regular: {resolved}")
            if st.st_size > 64:
                raise EvidenceSigningError(
                    f"Evidence signing key exceeds 64 byte limit: {resolved}"
                )
            chunks: list[bytes] = []
            remaining = 65
            while remaining > 0:
                chunk = handle.read(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
    except OSError as exc:
        raise EvidenceSigningError(
            f"Evidence signing key could not be read: {resolved} ({exc})"
        ) from exc
    if len(raw) > 64:
        raise EvidenceSigningError(f"Evidence signing key exceeds 64 byte limit: {resolved}")
    try:
        return Ed25519PrivateKey.from_private_bytes(raw)
    except Exception as exc:
        raise EvidenceSigningError(
            f"Evidence signing key at {resolved} is not a valid raw 32-byte Ed25519 private key: "
            f"{exc}"
        ) from exc


def _write_private_key_atomic(path: Path, raw_private_bytes: bytes, *, force: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Refuse to write THROUGH a pre-existing symlink at the target path regardless of --force: a
    # symlink there could redirect the private key material somewhere the caller does not expect
    # (write-side symlink-attack class; see AGENTS.md "Symlink-follow disclosure", the read-side
    # sibling of this same concern). `atomic_write_bytes` repeats this same check internally
    # (defense-in-depth against the outer-check/write TOCTOU window), but this explicit check
    # stays here so the caller-visible exception on the common path is EvidenceSigningError, not
    # the shared helper's generic OSError.
    if path.is_symlink():
        raise EvidenceSigningError(f"Refusing to write a signing key through a symlink: {path}")
    if path.exists() and not force:
        raise EvidenceSigningError(
            f"Signing key already exists: {path} (pass --force to overwrite)"
        )

    if sys.platform == "win32":
        import msvcrt
        from uuid import uuid4

        from tensor_grep.cli import session_daemon_trust as trust
        from tensor_grep.io import windows_publication

        sid = trust._win_current_user_sid()
        if sid is None:
            raise EvidenceSigningError(
                f"Unable to write signing key {path}: cannot determine current user SID"
            )
        tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        fd: int | None = None
        try:
            fd = windows_publication.open_temporary(tmp, restrict_to_sid=sid)
            handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
            queried = trust._win_owner_and_dacl(handle)
            if (
                queried is None
                or queried[0] not in trust._our_owners(sid)
                or any(granted != sid for granted in queried[1])
            ):
                raise OSError("created signing key has an unexpected security descriptor")
            view = memoryview(raw_private_bytes)
            written = 0
            while written < len(view):
                step = os.write(fd, view[written:])
                if step <= 0:
                    raise OSError("short write while writing signing key")
                written += step
            os.fsync(fd)
            windows_publication.rename_open(fd, path, replace=force)
        except OSError as exc:
            if fd is not None:
                discard_fd = fd
                fd = None
                windows_publication.close_discarded(discard_fd)
            raise EvidenceSigningError(f"Unable to write signing key {path}: {exc}") from exc
        except BaseException:
            if fd is not None:
                discard_fd = fd
                fd = None
                windows_publication.close_discarded(discard_fd)
            raise
        finally:
            if fd is not None:
                os.close(fd)
    else:
        atomic_write_bytes(path, raw_private_bytes, mode=0o600)


def generate_keypair(out_path: str | Path, *, force: bool = False) -> dict[str, str]:
    """Generate a new Ed25519 keypair: the private key is written to `out_path` at 0600 (refusing
    to overwrite an existing file/symlink unless `force=True`); the public key is written
    alongside at `<out_path>.pub` (0644, informational)."""
    _require_cryptography()
    # Check for a symlink BEFORE `.resolve()`: `Path.resolve()` follows symlinks, so resolving
    # first and then checking `is_symlink()` on the RESULT would always see the real target file
    # (never a symlink) and silently defeat the write-side symlink-attack guard in
    # `_write_private_key_atomic` below. Check the expanded-but-unresolved path first.
    expanded = Path(out_path).expanduser()
    if expanded.is_symlink():
        raise EvidenceSigningError(f"Refusing to write a signing key through a symlink: {expanded}")
    resolved = expanded.resolve()
    private_key = Ed25519PrivateKey.generate()
    raw_private = private_key.private_bytes(
        encoding=Encoding.Raw,
        format=PrivateFormat.Raw,
        encryption_algorithm=NoEncryption(),
    )
    _write_private_key_atomic(resolved, raw_private, force=force)

    pub_b64 = public_key_b64(private_key)
    key_id = key_id_from_public_b64(pub_b64)
    pub_path = resolved.with_name(resolved.name + ".pub")
    # audit C4/#659 residual (task #211): this sibling write had NO symlink precheck, no
    # atomicity, and no fsync at all (a bare write_text) even though it is a signing artifact
    # emitted alongside the already-hardened private key. Mirror `_write_private_key_atomic`'s own
    # precheck-then-shared-helper shape (so a refused attempt here raises the same
    # EvidenceSigningError type as every other failure mode in this module) and route the actual
    # write through the same shared baseline. Public-key material is not secret, but the
    # write-through-symlink / partial-write-on-crash risk classes apply just the same.
    if pub_path.is_symlink():
        raise EvidenceSigningError(f"Refusing to write a signing key through a symlink: {pub_path}")
    atomic_write_bytes(pub_path, (pub_b64 + "\n").encode("utf-8"), mode=0o644)

    return {
        "private_key_path": str(resolved),
        "public_key_path": str(pub_path),
        "public_key": pub_b64,
        "key_id": key_id,
    }


def public_key_info(private_key_path: str | Path) -> dict[str, str]:
    """`tg evidence pubkey`: derive the public key + key_id from a private key file, without ever
    printing/logging the private key material itself."""
    private_key = load_private_key(private_key_path)
    pub_b64 = public_key_b64(private_key)
    return {"public_key": pub_b64, "key_id": key_id_from_public_b64(pub_b64)}


# ---------------------------------------------------------------------------
# Chain linking (previous_receipt_sha256)
# ---------------------------------------------------------------------------


def _read_bounded_file_bytes(resolved: Path, *, max_bytes: int, description: str) -> bytes:
    """Bounded file read shared by EVERY receipt-file reader -- the primary `read_receipt_file` AND
    the `--previous` chain reader `previous_receipt_digest`. Reads at most `max_bytes + 1` and
    refuses anything over the cap BEFORE any decode/parse/hash, so no receipt-file path (primary or
    chain, `emit` or `verify`) can be pointed at a huge file to exhaust memory (AGENTS.md "pre-auth
    unbounded read", applied to a local file). `resolved` is assumed already
    `.expanduser().resolve()`-d by the caller."""
    if not resolved.exists():
        raise EvidenceSigningError(f"{description} not found: {resolved}")
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise EvidenceSigningError(f"{description} could not be read: {resolved} ({exc})") from exc
    if len(raw) > max_bytes:
        raise EvidenceSigningError(
            f"{description} at {resolved} exceeds the {max_bytes}-byte limit; refusing to read "
            "(DoS guard)."
        )
    return raw


def _previous_receipt_link(
    path: str | Path, *, max_bytes: int = _MAX_RECEIPT_FILE_BYTES
) -> tuple[str, bool]:
    """``(digest to link against, body_intact)`` for the previous receipt, from ONE bounded read.

    Mirrors `audit_manifest._previous_manifest_link`: the link is the prior receipt's own stored
    `receipt_sha256`, else the sha256 of its raw file bytes (covers a pre-P2 receipt that predates
    the field, or a file that is not JSON). `body_intact` is False only when a stored digest exists
    AND does not match the digest recomputed from the body -- a link that merely repeats the stored
    field would still verify after the body was edited, so the chain would not be tamper-evident
    for the record it links to.

    Reachable from BOTH `tg evidence emit --previous` and `tg evidence verify --previous`, so the
    file read is bounded (`_read_bounded_file_bytes`) exactly like the primary receipt read -- an
    oversized `--previous` file is refused with a bounded error instead of OOMing on
    `read_bytes()`."""
    resolved = Path(path).expanduser().resolve()
    raw = _read_bounded_file_bytes(
        resolved, max_bytes=max_bytes, description="Previous evidence receipt"
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        # ValueError covers bad JSON and bad UTF-8; RecursionError a pathologically nested file.
        return hashlib.sha256(raw).hexdigest(), True
    if isinstance(payload, dict):
        digest = payload.get("receipt_sha256")
        if isinstance(digest, str) and digest:
            try:
                body_intact = _digests_equal(digest, receipt_digest(payload))
            except (TypeError, ValueError, RecursionError):
                # A body the canonicaliser rejects (NaN) or one nested deep enough to overflow on
                # dump: this code never produced such a receipt, so it is not intact (fail closed,
                # never crash the verifier). A hostile digest STRING cannot raise here.
                body_intact = False
            return digest, body_intact
    return hashlib.sha256(raw).hexdigest(), True


def previous_receipt_digest(path: str | Path, *, max_bytes: int = _MAX_RECEIPT_FILE_BYTES) -> str:
    """The digest a chained receipt records for its predecessor (see `_previous_receipt_link`).

    CREATION path (`tg evidence emit --previous`): refuses a predecessor whose body no longer
    matches its own stored digest. Linking onto a record already known to be corrupt would mint a
    chain that fails verification later and lies in the meantime. (`verify_receipt_chain` reads
    `_previous_receipt_link` directly and REPORTS the same condition instead of raising.)"""
    digest, body_intact = _previous_receipt_link(path, max_bytes=max_bytes)
    if not body_intact:
        raise EvidenceSigningError(
            "The previous evidence receipt body does not match its own receipt_sha256 "
            "(tampered or corrupt); refusing to chain onto it."
        )
    return digest


def verify_receipt_chain(receipt: dict[str, Any], *, previous_path: str | Path) -> dict[str, Any]:
    """The `tg evidence verify --previous` chain check: compares `receipt["previous_receipt_sha256"]`
    against the digest of the file at `previous_path`. Kept separate from `verify_receipt` so the
    latter's return shape matches the spec exactly; `--previous` is optional at the CLI layer."""
    claimed = receipt.get("previous_receipt_sha256")
    if claimed is None:
        return {
            "chain_valid": False,
            "chain_error": "Receipt has no previous_receipt_sha256 to verify against --previous.",
        }
    if not isinstance(claimed, str) or not claimed:
        return {
            "chain_valid": False,
            "chain_error": "previous_receipt_sha256 must be a non-empty string when present.",
        }
    try:
        actual, previous_body_intact = _previous_receipt_link(previous_path)
    except EvidenceSigningError as exc:
        return {"chain_valid": False, "chain_error": str(exc)}
    # Both sides are attacker-controlled JSON; `_digests_equal` never raises on non-ASCII text.
    if not _digests_equal(claimed, actual):
        return {
            "chain_valid": False,
            "chain_error": "previous_receipt_sha256 does not match the --previous digest.",
        }
    if not previous_body_intact:
        return {
            "chain_valid": False,
            "chain_error": (
                "The --previous receipt body does not match its own receipt_sha256 "
                "(tampered or corrupt)."
            ),
        }
    return {"chain_valid": True, "chain_error": None}


# ---------------------------------------------------------------------------
# Sign / verify
# ---------------------------------------------------------------------------


def sign_receipt(
    receipt: dict[str, Any],
    *,
    private_key_path: str | Path,
    previous_receipt_sha256: str | None = None,
) -> dict[str, Any]:
    """Return a NEW receipt dict (never mutates `receipt`) with `signing`, `receipt_sha256`, and
    `signature` attached (and `previous_receipt_sha256` if given). Raises `EvidenceSigningError`
    -- never returns a partially-signed receipt -- if the key cannot be resolved/loaded or
    `cryptography` is unavailable (Backend Fail-Closed Contract: --sign must never silently fall
    back to an unsigned emission)."""
    _require_cryptography()
    private_key = load_private_key(private_key_path)
    pub_b64 = public_key_b64(private_key)
    key_id = key_id_from_public_b64(pub_b64)

    signed_receipt = dict(receipt)
    signed_receipt.pop("signature", None)
    signed_receipt.pop("receipt_sha256", None)
    if previous_receipt_sha256 is not None:
        signed_receipt["previous_receipt_sha256"] = previous_receipt_sha256
    signed_receipt["signing"] = {
        "algorithm": ALGORITHM,
        "key_id": key_id,
        "public_key": pub_b64,
        "signed_at": _utc_now_iso(),
        "canonicalization": CANONICALIZATION,
        "receipt_id": str(uuid.uuid4()),
    }

    canonical_bytes = canonical_receipt_bytes(signed_receipt)
    digest_hex = hashlib.sha256(canonical_bytes).hexdigest()
    signature_bytes = private_key.sign(canonical_bytes)

    signed_receipt["receipt_sha256"] = digest_hex
    signed_receipt["signature"] = {"value": base64.b64encode(signature_bytes).decode("ascii")}
    return signed_receipt


def _fingerprint_of_trusted_candidate(candidate: str) -> str | None:
    try:
        return key_id_from_public_b64(candidate)
    except EvidenceSigningError:
        return None  # malformed trusted-key entry never matches; does not crash verify


def verify_receipt(
    receipt: dict[str, Any],
    *,
    trusted_public_keys: list[str] | None = None,
    require_trusted: bool = False,
) -> dict[str, Any]:
    """Verify a receipt's digest and (if present) its Ed25519 signature.

    S2 trust-bootstrap: an embedded public key can always self-verify (that only proves internal
    consistency -- anyone can generate a keypair and sign with it). `key_trusted` is `True` only
    when the embedded key's fingerprint matches an entry in `trusted_public_keys` (compared with
    `hmac.compare_digest`); `require_trusted=True` folds that into `valid` (fails closed on an
    unpinned or absent key). Never raises for a tampered/untrusted receipt -- that outcome is
    reported in the returned dict, matching `audit_manifest.verify_audit_manifest`.
    """
    errors: list[str] = []

    canonical_bytes: bytes | None
    try:
        canonical_bytes = canonical_receipt_bytes(receipt)
    except (TypeError, ValueError, RecursionError):
        # The canonicaliser refuses NaN/Infinity (`allow_nan=False`) and a body nested deep enough
        # to overflow on dump, yet `json.loads` happily ACCEPTS the text `NaN`. Such a receipt is
        # not one this code produced; report it invalid instead of raising (the never-raises
        # contract in the docstring above).
        canonical_bytes = None
        expected_digest = ""
    else:
        expected_digest = hashlib.sha256(canonical_bytes).hexdigest()
    stored_digest = receipt.get("receipt_sha256")
    digest_valid = (
        canonical_bytes is not None
        and isinstance(stored_digest, str)
        and _digests_equal(stored_digest, expected_digest)
    )
    if not digest_valid:
        errors.append("Receipt digest does not match receipt_sha256 (tampered or malformed).")

    signing_block = receipt.get("signing")
    signature_block = receipt.get("signature")
    signed = isinstance(signing_block, dict) and isinstance(signature_block, dict)

    trusted_set = list(trusted_public_keys) if trusted_public_keys else []
    trust_requested = bool(trusted_set) or require_trusted

    algorithm: str | None = None
    fingerprint: str | None = None
    key_trusted: bool | None = None
    signature_valid: bool

    if not signed:
        if trust_requested:
            # Symmetric to audit_manifest.py:813-815 ("signing key provided but manifest
            # unsigned"): asking for trust verification against an unsigned receipt is a hard
            # failure, never a silent pass.
            signature_valid = False
            errors.append("Trusted-key verification was requested but the receipt is unsigned.")
        else:
            signature_valid = True  # nothing to cryptographically check; digest-only receipt
    else:
        _require_cryptography()
        # `signed` was computed from these exact isinstance checks, but mypy cannot narrow through
        # the intermediate bool -- re-assert here (true by construction) rather than re-run the
        # isinstance checks inline at every `.get()` call site below.
        assert isinstance(signing_block, dict)
        assert isinstance(signature_block, dict)
        algorithm = str(signing_block.get("algorithm") or "")
        public_key_field = signing_block.get("public_key")
        signature_value = signature_block.get("value")
        if algorithm != ALGORITHM:
            signature_valid = False
            errors.append(f"Unsupported signing algorithm: {algorithm or '<empty>'}")
        elif not isinstance(public_key_field, str) or not public_key_field:
            signature_valid = False
            errors.append("Signing block is missing a public_key.")
        elif not isinstance(signature_value, str) or not signature_value:
            signature_valid = False
            errors.append("Signature block is missing a value.")
        elif canonical_bytes is None:
            signature_valid = False
            errors.append(
                "Receipt body cannot be canonicalised, so its signature cannot be verified."
            )
        else:
            assert canonical_bytes is not None  # true by construction: the elif above handled None
            # M7 audit: `key_id_from_public_b64` raises EvidenceSigningError on a malformed
            # embedded public key, and it used to sit OUTSIDE this try -- one corrupt receipt
            # aborted a whole review-bundle verify as a raw error instead of recording a normal
            # invalid result. Move it inside + catch it so verify_receipt keeps its
            # never-raises contract.
            try:
                fingerprint = key_id_from_public_b64(public_key_field)
                public_key = Ed25519PublicKey.from_public_bytes(
                    base64.b64decode(public_key_field, validate=True)
                )
                public_key.verify(base64.b64decode(signature_value, validate=True), canonical_bytes)
                signature_valid = True
            except (InvalidSignature, ValueError, TypeError, EvidenceSigningError) as exc:
                signature_valid = False
                errors.append(f"Signature does not verify against the embedded public key: {exc}")

        if trusted_set:
            key_trusted = fingerprint is not None and any(
                candidate_fingerprint is not None
                and _digests_equal(fingerprint, candidate_fingerprint)
                for candidate_fingerprint in (
                    _fingerprint_of_trusted_candidate(candidate) for candidate in trusted_set
                )
            )
        elif require_trusted:
            key_trusted = False  # nothing configured to trust against -> fail closed

    valid = digest_valid and signature_valid
    if signed and require_trusted:
        valid = valid and bool(key_trusted)

    if not signed:
        signature_status = "unsigned_trust_required" if trust_requested else "unsigned"
    elif not signature_valid:
        signature_status = "invalid"
    elif require_trusted and not key_trusted:
        signature_status = "untrusted_key"
    else:
        signature_status = "valid"

    return {
        "valid": valid,
        "checks": {
            "digest_valid": digest_valid,
            "signature_valid": signature_valid,
            "signature_status": signature_status,
            "key_trusted": key_trusted,
        },
        "signed": signed,
        "key_id": fingerprint,
        "fingerprint": fingerprint,
        "algorithm": algorithm,
        "trust": {
            "trusted_keys_configured": bool(trusted_set),
            "require_trusted": require_trusted,
        },
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Bounded receipt file read (DoS guard; `tg evidence verify <path>`)
# ---------------------------------------------------------------------------


def read_receipt_file(
    path: str | Path, *, max_bytes: int = _MAX_RECEIPT_FILE_BYTES
) -> dict[str, Any]:
    resolved = Path(path).expanduser().resolve()
    raw = _read_bounded_file_bytes(resolved, max_bytes=max_bytes, description="Evidence receipt")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceSigningError(
            f"Evidence receipt at {resolved} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise EvidenceSigningError(f"Evidence receipt at {resolved} must be a JSON object.")
    return payload
