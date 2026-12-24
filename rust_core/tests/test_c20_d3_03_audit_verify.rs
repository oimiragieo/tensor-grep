//! C20-D3-03: `tg audit-verify` must bind the previous manifest's body, not just the
//! `manifest_sha256` it claims for itself. Twin of
//! `tests/unit/test_audit_manifest_chain_body_integrity.py`.

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::{tempdir, TempDir};

const BODY_ERROR: &str =
    "Previous manifest body does not match its own manifest_sha256 (tampered or corrupt).";
const LINK_ERROR: &str = "Previous manifest digest does not match previous_manifest_sha256.";

struct Chain {
    _dir: TempDir,
    source: PathBuf,
    current: PathBuf,
    previous: PathBuf,
}

fn workspace(source_name: &str) -> Chain {
    let dir = tempdir().unwrap();
    let source = dir.path().join(source_name);
    fs::write(&source, "def add(x, y): return x + y\n").unwrap();
    let current = dir.path().join("current.json");
    let previous = dir.path().join("previous.json");
    Chain {
        _dir: dir,
        source,
        current,
        previous,
    }
}

fn apply(chain: &Chain, pattern: &str, rewrite: &str) {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .args(["run", "--lang", "python", "--rewrite", rewrite])
        .args(["--apply", "--json", "--audit-manifest"])
        .arg(&chain.current)
        .arg(pattern)
        .arg(&chain.source)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
}

fn apply_first(chain: &Chain) {
    apply(
        chain,
        "def $F($$$ARGS): return $EXPR",
        "lambda $$$ARGS: $EXPR",
    );
}

/// Two real applies: `current` chains to `previous` (a copy of the first manifest).
fn native_chain(source_name: &str) -> Chain {
    let chain = workspace(source_name);
    apply_first(&chain);
    fs::copy(&chain.current, &chain.previous).unwrap();
    apply(&chain, "lambda $$$ARGS: $EXPR", "lambda $$$ARGS: ($EXPR)");
    chain
}

/// The real writer chains onto whatever bytes already sit at the manifest path.
fn chain_onto(previous_bytes: &[u8]) -> Chain {
    let chain = workspace("a.py");
    fs::write(&chain.current, previous_bytes).unwrap();
    fs::write(&chain.previous, previous_bytes).unwrap();
    apply_first(&chain);
    chain
}

fn verify(current: &Path, previous: &Path) -> (Option<i32>, Value) {
    let output = Command::new(env!("CARGO_BIN_EXE_tg"))
        .arg("audit-verify")
        .arg(current)
        .arg("--previous-manifest")
        .arg(previous)
        .arg("--json")
        .output()
        .unwrap();
    let payload = serde_json::from_slice(&output.stdout).unwrap_or_else(|error| {
        panic!(
            "no JSON ({error}); stderr={}",
            String::from_utf8_lossy(&output.stderr)
        )
    });
    (output.status.code(), payload)
}

fn assert_valid(chain: &Chain) {
    let (code, payload) = verify(&chain.current, &chain.previous);
    assert_eq!(payload["checks"]["chain_valid"], true, "{payload}");
    assert_eq!(payload["valid"], true, "{payload}");
    assert_eq!(payload["errors"], json!([]));
    assert_eq!(code, Some(0));
}

fn assert_chain_refused(current: &Path, previous: &Path, error: &str) {
    let (code, payload) = verify(current, previous);
    assert_eq!(payload["checks"]["chain_valid"], false, "{payload}");
    assert_eq!(payload["valid"], false, "{payload}");
    assert!(
        payload["errors"]
            .as_array()
            .unwrap()
            .contains(&json!(error)),
        "{payload}"
    );
    assert_eq!(code, Some(1));
}

fn edit(path: &Path, from: &str, to: &str) {
    let text = fs::read_to_string(path).unwrap();
    assert!(text.contains(from), "fixture lacks {from:?}: {text}");
    fs::write(path, text.replacen(from, to, 1)).unwrap();
}

fn stored_digest(path: &Path) -> String {
    let value: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    value["manifest_sha256"].as_str().unwrap().to_string()
}

#[test]
fn d3_03_edited_previous_manifest_fails_the_chain() {
    let chain = native_chain("a.py");
    edit(
        &chain.previous,
        "\"lang\": \"python\"",
        "\"lang\": \"pythoN\"",
    );

    assert_chain_refused(&chain.current, &chain.previous, BODY_ERROR);
}

#[test]
fn d3_03_intact_previous_manifest_verifies() {
    assert_valid(&native_chain("a.py"));
}

#[test]
fn d3_03_intact_non_ascii_native_chain_verifies() {
    // Writer and verifier must agree on the canonical form for native non-ASCII content.
    assert_valid(&native_chain("\u{e4}\u{65e5}.py"));
}

#[test]
fn d3_03_previous_manifest_without_digest_links_by_raw_bytes() {
    for previous in [
        &br#"{"version":1,"note":"legacy"}"#[..],
        br#"{"version":1,"manifest_sha256":""}"#,
        b"not json at all",
        b"\xff\xfe not utf-8",
    ] {
        assert_valid(&chain_onto(previous));
    }
}

#[test]
fn d3_03_previous_manifest_replaced_by_non_json_fails_the_chain() {
    let chain = native_chain("a.py");
    for bytes in [&b"not json at all"[..], b"\xff\xfe not utf-8", b""] {
        fs::write(&chain.previous, bytes).unwrap();
        assert_chain_refused(&chain.current, &chain.previous, LINK_ERROR);
    }
}

#[test]
fn d3_03_missing_or_unreadable_previous_manifest_is_invalid() {
    let chain = native_chain("a.py");
    let missing = chain.previous.with_file_name("missing.json");
    let directory = chain.previous.parent().unwrap().to_path_buf();
    for previous in [missing, directory] {
        let (code, payload) = verify(&chain.current, &previous);
        assert_eq!(payload["valid"], false, "{payload}");
        assert_eq!(code, Some(1));
    }
}

#[test]
fn d3_03_non_ascii_digest_fields_are_refused_without_panicking() {
    let chain = native_chain("a.py");
    let digest = stored_digest(&chain.previous);
    let forged = "\u{e9}".repeat(32);
    edit(&chain.previous, &digest, &forged);
    assert_chain_refused(&chain.current, &chain.previous, LINK_ERROR);

    // Forged text on both sides of a self-consistent current manifest: the link matches, so
    // the refusal can only come from the previous manifest's body check.
    let mut current: Value = serde_json::from_slice(&fs::read(&chain.current).unwrap()).unwrap();
    current["previous_manifest_sha256"] = json!(forged);
    write_with_digest(&chain.current, current);

    let (_, payload) = verify(&chain.current, &chain.previous);
    assert_eq!(payload["checks"]["digest_valid"], true, "{payload}");
    assert_chain_refused(&chain.current, &chain.previous, BODY_ERROR);
}

/// Write an unsigned manifest whose own `manifest_sha256` matches its body.
fn write_with_digest(path: &Path, mut manifest: Value) {
    manifest.as_object_mut().unwrap().remove("manifest_sha256");
    // The verifier excludes `signature` from the digest; every fixture here is unsigned.
    manifest.as_object_mut().unwrap().remove("signature");
    let digest = Sha256::digest(serde_json::to_vec_pretty(&manifest).unwrap());
    manifest["manifest_sha256"] = json!(digest
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>());
    fs::write(path, serde_json::to_vec_pretty(&manifest).unwrap()).unwrap();
}

#[test]
fn d3_03_chain_written_by_released_2_1_19_still_verifies() {
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/audit_chain_2_1_19");
    let current = fixtures.join("current.json");
    let previous = fixtures.join("previous.json");
    let (code, payload) = verify(&current, &previous);
    assert_eq!(payload["checks"]["digest_valid"], true, "{payload}");
    assert_eq!(payload["checks"]["chain_valid"], true, "{payload}");
    assert_eq!(payload["valid"], true, "{payload}");
    assert_eq!(code, Some(0));

    let dir = tempdir().unwrap();
    let tampered = dir.path().join("previous.json");
    fs::copy(&previous, &tampered).unwrap();
    edit(&tampered, "\"lang\": \"python\"", "\"lang\": \"pythoN\"");
    assert_chain_refused(&current, &tampered, BODY_ERROR);
}

#[test]
fn d3_03_empty_digest_field_never_links() {
    // A current manifest claiming an empty link must not match an empty stored digest.
    let chain = workspace("a.py");
    fs::write(&chain.previous, br#"{"version":1,"manifest_sha256":""}"#).unwrap();
    let current = json!({
        "version": 1,
        "kind": "rewrite-audit-manifest",
        "created_at": "2026-01-02T00:00:00Z",
        "lang": "python",
        "path": ".",
        "plan_total_edits": 0,
        "applied_edit_ids": [],
        "previous_manifest_sha256": "",
        "checkpoint": null,
        "validation": null,
        "files": [],
    });
    write_with_digest(&chain.current, current);

    let (_, payload) = verify(&chain.current, &chain.previous);
    assert_eq!(payload["checks"]["digest_valid"], true, "{payload}");
    assert_chain_refused(&chain.current, &chain.previous, LINK_ERROR);
}
