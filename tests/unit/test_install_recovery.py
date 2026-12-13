import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read_script(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _find_working_bash() -> str:
    candidates: list[str] = []
    if sys.platform == "win32":
        for git_bash in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(git_bash).is_file():
                candidates.append(git_bash)
    which_bash = shutil.which("bash")
    if which_bash and which_bash not in candidates:
        candidates.append(which_bash)
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "true"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            continue
        if probe.returncode == 0:
            return candidate
    pytest.skip("working bash not available")


def _extract_sh_function(content: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\)\s*\{{.*?^\}}", content, re.MULTILINE | re.DOTALL)
    assert match is not None, f"Could not extract bash function {name} from scripts/install.sh"
    return match.group(0)


def _build_sh_preamble() -> str:
    content = _read_script("scripts/install.sh")
    subdirs_match = re.search(r"^MANAGED_SUBDIRS=\(.*?\)$", content, re.MULTILINE)
    subdirs_decl = subdirs_match.group(0) if subdirs_match else ""
    activation_decls = "\n".join(re.findall(r"^ACTIVATION_[A-Z0-9_]+=.*$", content, re.MULTILINE))
    restore_fn = _extract_sh_function(content, "restore_previous_install")
    recover_fn = _extract_sh_function(content, "recover_incomplete_prior_activation")
    commit_fn = _extract_sh_function(content, "commit_staged_install")
    return f"""
set -euo pipefail
{activation_decls}
{subdirs_decl}
{restore_fn}
{recover_fn}
{commit_fn}
"""


def _run_sh_snippet(body: str) -> subprocess.CompletedProcess[bytes]:
    bash = _find_working_bash()
    preamble = _build_sh_preamble()
    script = f"""
{preamble}
WORK_ROOT="$(mktemp -d)"
trap 'rm -rf "$WORK_ROOT"' EXIT

check_mode_600() {{
    local target="$1"
    case "$(uname -s)" in
        Linux)
            local mode
            mode="$(stat -c '%a' "$target")"
            [ "$mode" = "600" ] || {{ echo "FAIL: expected mode 600 on $target, got $mode" >&2; exit 1; }}
            ;;
        Darwin)
            local mode
            mode="$(stat -f '%Lp' "$target")"
            [ "$mode" = "600" ] || {{ echo "FAIL: expected mode 600 on $target, got $mode" >&2; exit 1; }}
            ;;
    esac
}}

seed_staging() {{
    local root="$1"
    local label="${{2:-v2}}"
    mkdir -p "$root/.venv" "$root/bin"
    printf '%s-venv' "$label" > "$root/.venv/new.txt"
    printf '%s-bin' "$label" > "$root/bin/new.txt"
}}

{body}
"""
    return subprocess.run(
        [bash, "-s"],
        input=script.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        timeout=30,
    )


def _assert_sh_ok(proc: subprocess.CompletedProcess[bytes]) -> None:
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, (
        f"bash failed (rc={proc.returncode}):\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )


def _run_ps1_harness(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install_ps1 = ROOT / "scripts" / "install.ps1"
    harness = tmp_path / "recovery_harness.ps1"
    harness.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count -gt 0) {{
    throw ("Parse error in install.ps1: " + ($errors[0].Message))
}}
$fns = $ast.FindAll({{
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in @('Restore-PreviousManagedInstall', 'Recover-IncompleteManagedActivation', 'Commit-StagedManagedInstall')
}}, $true)
if ($fns.Count -ne 3) {{
    throw "Expected Restore-PreviousManagedInstall, Recover-IncompleteManagedActivation, and Commit-StagedManagedInstall in install.ps1"
}}
foreach ($fn in $fns) {{
    . ([scriptblock]::Create($fn.Extent.Text))
}}

{body}
""",
        encoding="utf-8",
    )
    return subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _seed_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_install_sh_legacy_backup_case_a_recovers_all_persistent_data_and_dotfiles() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin" "$BACKUP_INSTALL_DIR/keys" "$BACKUP_INSTALL_DIR/models" "$BACKUP_INSTALL_DIR/custom"
printf 'v1-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$BACKUP_INSTALL_DIR/bin/old.txt"
printf 'PRIVATE-KEY-BYTES' > "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key"
chmod 0600 "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key"
printf 'MODEL-BYTES' > "$BACKUP_INSTALL_DIR/models/m.bin"
printf 'NOTES-WITH-SPACES' > "$BACKUP_INSTALL_DIR/custom/my notes.txt"
printf 'USER-ENV' > "$BACKUP_INSTALL_DIR/.user-env"
printf 'DOUBLE-DOT' > "$BACKUP_INSTALL_DIR/..double-dot"

seed_staging "$STAGING_INSTALL_DIR" "v2"
commit_staged_install

[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v2-venv" ] || { echo "FAIL: missing v2 .venv" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/new.txt")" = "v2-bin" ] || { echo "FAIL: missing v2 bin" >&2; exit 1; }
[ ! -e "$INSTALL_DIR/.venv/old.txt" ] || { echo "FAIL: stale .venv survived" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ] || { echo "FAIL: key lost" >&2; exit 1; }
check_mode_600 "$INSTALL_DIR/keys/evidence_ed25519.key"
[ "$(cat "$INSTALL_DIR/models/m.bin")" = "MODEL-BYTES" ] || { echo "FAIL: model lost" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/custom/my notes.txt")" = "NOTES-WITH-SPACES" ] || { echo "FAIL: spaced file lost" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/.user-env")" = "USER-ENV" ] || { echo "FAIL: dotfile lost" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/..double-dot")" = "DOUBLE-DOT" ] || { echo "FAIL: ..double-dot lost" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
[ ! -e "$STAGING_INSTALL_DIR" ] || { echo "FAIL: staging dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_legacy_backup_case_a_recovers_all_persistent_data_and_dotfiles(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(
        bak,
        {
            ".venv/old.txt": "v1-venv",
            "bin/old.txt": "v1-bin",
            "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES",
            "models/m.bin": "MODEL-BYTES",
            "custom/my notes.txt": "NOTES-WITH-SPACES",
            ".user-env": "USER-ENV",
            "..double-dot": "DOUBLE-DOT",
        },
    )
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    assert (inst / ".venv" / "new.txt").read_text(encoding="utf-8") == "v2-venv"
    assert (inst / "bin" / "new.txt").read_text(encoding="utf-8") == "v2-bin"
    assert not (inst / ".venv" / "old.txt").exists()
    assert (inst / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert (inst / "models" / "m.bin").read_text(encoding="utf-8") == "MODEL-BYTES"
    assert (inst / "custom" / "my notes.txt").read_text(encoding="utf-8") == "NOTES-WITH-SPACES"
    assert (inst / ".user-env").read_text(encoding="utf-8") == "USER-ENV"
    assert (inst / "..double-dot").read_text(encoding="utf-8") == "DOUBLE-DOT"
    assert not bak.exists()
    assert not stg.exists()


def test_install_sh_legacy_backup_case_b_recovers_stranded_persistent_data() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1.5-venv' > "$INSTALL_DIR/.venv/mid.txt"
printf 'v1.5-bin' > "$INSTALL_DIR/bin/mid.txt"

mkdir -p "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin" "$BACKUP_INSTALL_DIR/keys" "$BACKUP_INSTALL_DIR/models"
printf 'v1-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$BACKUP_INSTALL_DIR/bin/old.txt"
printf 'PRIVATE-KEY-BYTES' > "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key"
chmod 0600 "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key"
printf 'MODEL-BYTES' > "$BACKUP_INSTALL_DIR/models/m.bin"

seed_staging "$STAGING_INSTALL_DIR" "v2"
commit_staged_install

[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v2-venv" ] || { echo "FAIL: missing v2 .venv" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/new.txt")" = "v2-bin" ] || { echo "FAIL: missing v2 bin" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ] || { echo "FAIL: stranded key lost" >&2; exit 1; }
check_mode_600 "$INSTALL_DIR/keys/evidence_ed25519.key"
[ "$(cat "$INSTALL_DIR/models/m.bin")" = "MODEL-BYTES" ] || { echo "FAIL: stranded model lost" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_legacy_backup_case_b_recovers_stranded_persistent_data(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(inst, {".venv/mid.txt": "v1.5-venv", "bin/mid.txt": "v1.5-bin"})
    _seed_tree(
        bak,
        {
            ".venv/old.txt": "v1-venv",
            "bin/old.txt": "v1-bin",
            "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES",
            "models/m.bin": "MODEL-BYTES",
        },
    )
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    assert (inst / ".venv" / "new.txt").read_text(encoding="utf-8") == "v2-venv"
    assert (inst / "bin" / "new.txt").read_text(encoding="utf-8") == "v2-bin"
    assert (inst / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert (inst / "models" / "m.bin").read_text(encoding="utf-8") == "MODEL-BYTES"
    assert not bak.exists()


def test_install_sh_legacy_backup_conflict_refuses_overwrite_and_cleanup() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin" "$INSTALL_DIR/keys"
printf 'v1.5-venv' > "$INSTALL_DIR/.venv/mid.txt"
printf 'v1.5-bin' > "$INSTALL_DIR/bin/mid.txt"
printf 'NEW-KEY' > "$INSTALL_DIR/keys/evidence_ed25519.key"

mkdir -p "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin" "$BACKUP_INSTALL_DIR/keys" "$BACKUP_INSTALL_DIR/models"
printf 'old-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
printf 'old-bin' > "$BACKUP_INSTALL_DIR/bin/old.txt"
printf 'OLD-KEY' > "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key"
printf 'MODEL' > "$BACKUP_INSTALL_DIR/models/m.bin"

seed_staging "$STAGING_INSTALL_DIR" "v2"

if commit_staged_install; then
    echo "FAIL: expected conflict to fail closed" >&2
    exit 1
fi

[ "$(cat "$INSTALL_DIR/keys/evidence_ed25519.key")" = "NEW-KEY" ] || { echo "FAIL: install key overwritten" >&2; exit 1; }
[ "$(cat "$BACKUP_INSTALL_DIR/keys/evidence_ed25519.key")" = "OLD-KEY" ] || { echo "FAIL: backup key deleted" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/models/m.bin")" = "MODEL" ] || { echo "FAIL: non-conflicting model not recovered" >&2; exit 1; }
[ -d "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir removed despite conflict" >&2; exit 1; }
[ "$(cat "$BACKUP_INSTALL_DIR/.venv/old.txt")" = "old-venv" ] || { echo "FAIL: backup .venv deleted despite conflict" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_legacy_backup_conflict_refuses_overwrite_and_cleanup(tmp_path: Path) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(
        inst,
        {
            ".venv/mid.txt": "v1.5-venv",
            "bin/mid.txt": "v1.5-bin",
            "keys/evidence_ed25519.key": "NEW-KEY",
        },
    )
    _seed_tree(
        bak,
        {
            ".venv/old.txt": "old-venv",
            "bin/old.txt": "old-bin",
            "keys/evidence_ed25519.key": "OLD-KEY",
            "models/m.bin": "MODEL",
        },
    )
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$failed = $false
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    $failed = $true
}}
Write-Output "FAILED:$failed"
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "FAILED:True" in proc.stdout
    assert (inst / "keys" / "evidence_ed25519.key").read_text(encoding="utf-8") == "NEW-KEY"
    assert (bak / "keys" / "evidence_ed25519.key").read_text(encoding="utf-8") == "OLD-KEY"
    assert (inst / "models" / "m.bin").read_text(encoding="utf-8") == "MODEL"
    assert bak.is_dir()
    assert (bak / ".venv" / "old.txt").read_text(encoding="utf-8") == "old-venv"


def test_install_sh_refuses_recursive_cleanup_when_unrecognized_entry_in_backup() -> None:
    proc = _run_sh_snippet("""
# Subcase 4a: unrecognized entry without marker or managed subdirs
A_INST="$WORK_ROOT/a/.tensor-grep"
A_STG="$A_INST.installing"
A_BAK="$A_INST.previous"
mkdir -p "$A_INST/.venv" "$A_INST/bin" "$A_BAK/unrecognized"
printf 'v1-venv' > "$A_INST/.venv/old.txt"
printf 'v1-bin' > "$A_INST/bin/old.txt"
printf 'KEEP-SECRET' > "$A_BAK/unrecognized/secret.txt"
seed_staging "$A_STG" "v2"

INSTALL_DIR="$A_INST"; STAGING_INSTALL_DIR="$A_STG"; BACKUP_INSTALL_DIR="$A_BAK"
if commit_staged_install; then
    echo "FAIL 4a: expected failure when unrecognized entry in backup" >&2
    exit 1
fi
[ "$(cat "$A_BAK/unrecognized/secret.txt")" = "KEEP-SECRET" ] || { echo "FAIL 4a: secret deleted" >&2; exit 1; }
[ "$(cat "$A_INST/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL 4a: install modified" >&2; exit 1; }
[ ! -e "$A_INST/unrecognized" ] || { echo "FAIL 4a: unrecognized moved to install" >&2; exit 1; }

# Subcase 4b: marker backup + .venv + unexpected extra.txt
B_INST="$WORK_ROOT/b/.tensor-grep"
B_STG="$B_INST.installing"
B_BAK="$B_INST.previous"
mkdir -p "$B_INST/bin" "$B_BAK/.venv"
printf 'v1-bin' > "$B_INST/bin/old.txt"
printf 'v1-venv' > "$B_BAK/.venv/old.txt"
printf 'backup\\n' > "$B_BAK/.tg-activation-in-progress"
printf 'EXTRA-KEEP' > "$B_BAK/extra.txt"
seed_staging "$B_STG" "v2"

INSTALL_DIR="$B_INST"; STAGING_INSTALL_DIR="$B_STG"; BACKUP_INSTALL_DIR="$B_BAK"
if commit_staged_install; then
    echo "FAIL 4b: expected failure when extra.txt in marked backup" >&2
    exit 1
fi
[ "$(cat "$B_BAK/extra.txt")" = "EXTRA-KEEP" ] || { echo "FAIL 4b: extra.txt deleted" >&2; exit 1; }
[ "$(cat "$B_INST/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL 4b: .venv not restored" >&2; exit 1; }

# Subcase 4c: non-directory backup (regular file)
C_INST="$WORK_ROOT/c/.tensor-grep"
C_STG="$C_INST.installing"
C_BAK="$C_INST.previous"
mkdir -p "$C_INST/.venv" "$C_INST/bin"
printf 'v1-venv' > "$C_INST/.venv/old.txt"
printf 'v1-bin' > "$C_INST/bin/old.txt"
printf 'FILE-BACKUP' > "$C_BAK"
seed_staging "$C_STG" "v2"

INSTALL_DIR="$C_INST"; STAGING_INSTALL_DIR="$C_STG"; BACKUP_INSTALL_DIR="$C_BAK"
if commit_staged_install; then
    echo "FAIL 4c: expected failure when backup path is a file" >&2
    exit 1
fi
[ -f "$C_BAK" ] && [ "$(cat "$C_BAK")" = "FILE-BACKUP" ] || { echo "FAIL 4c: file backup deleted" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_refuses_recursive_cleanup_when_unrecognized_entry_in_backup(
    tmp_path: Path,
) -> None:
    # Subcase 4a
    a_base = tmp_path / "a"
    a_inst = a_base / ".tensor-grep"
    a_stg = a_base / ".tensor-grep.installing"
    a_bak = a_base / ".tensor-grep.previous"
    _seed_tree(a_inst, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    _seed_tree(a_bak, {"unrecognized/secret.txt": "KEEP-SECRET"})
    _seed_tree(a_stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    # Subcase 4b
    b_base = tmp_path / "b"
    b_inst = b_base / ".tensor-grep"
    b_stg = b_base / ".tensor-grep.installing"
    b_bak = b_base / ".tensor-grep.previous"
    _seed_tree(b_inst, {"bin/old.txt": "v1-bin"})
    _seed_tree(
        b_bak,
        {
            ".venv/old.txt": "v1-venv",
            ".tg-activation-in-progress": "backup",
            "extra.txt": "EXTRA-KEEP",
        },
    )
    _seed_tree(b_stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    # Subcase 4c: file instead of directory at backupInstallDir
    c_base = tmp_path / "c"
    c_inst = c_base / ".tensor-grep"
    c_stg = c_base / ".tensor-grep.installing"
    c_bak = c_base / ".tensor-grep.previous"
    _seed_tree(c_inst, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    c_bak.parent.mkdir(parents=True, exist_ok=True)
    c_bak.write_text("FILE-BACKUP", encoding="utf-8")
    _seed_tree(c_stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$fail4a = $false
try {{
    Commit-StagedManagedInstall -installDir '{a_inst}' -stagingInstallDir '{a_stg}' -backupInstallDir '{a_bak}'
}} catch {{ $fail4a = $true }}

$fail4b = $false
try {{
    Commit-StagedManagedInstall -installDir '{b_inst}' -stagingInstallDir '{b_stg}' -backupInstallDir '{b_bak}'
}} catch {{ $fail4b = $true }}

$fail4c = $false
try {{
    Commit-StagedManagedInstall -installDir '{c_inst}' -stagingInstallDir '{c_stg}' -backupInstallDir '{c_bak}'
}} catch {{ $fail4c = $true }}

Write-Output "F4A:$fail4a;F4B:$fail4b;F4C:$fail4c"
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "F4A:True" in proc.stdout
    assert "F4B:True" in proc.stdout
    assert "F4C:True" in proc.stdout

    assert (a_bak / "unrecognized" / "secret.txt").read_text(encoding="utf-8") == "KEEP-SECRET"
    assert (a_inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert not (a_inst / "unrecognized").exists()

    assert (b_bak / "extra.txt").read_text(encoding="utf-8") == "EXTRA-KEEP"
    assert (b_inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"

    assert c_bak.is_file()
    assert c_bak.read_text(encoding="utf-8") == "FILE-BACKUP"


def test_install_sh_retry_after_post_commit_cleanup_failure_succeeds() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin" "$INSTALL_DIR/keys"
printf 'v2-venv' > "$INSTALL_DIR/.venv/mid.txt"
printf 'v2-bin' > "$INSTALL_DIR/bin/mid.txt"
printf 'PRIVATE-KEY-BYTES' > "$INSTALL_DIR/keys/evidence_ed25519.key"

mkdir -p "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin"
printf 'v1-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$BACKUP_INSTALL_DIR/bin/old.txt"

seed_staging "$STAGING_INSTALL_DIR" "v3"
commit_staged_install

[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v3-venv" ] || { echo "FAIL: missing v3 .venv" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/new.txt")" = "v3-bin" ] || { echo "FAIL: missing v3 bin" >&2; exit 1; }
[ ! -e "$INSTALL_DIR/.venv/mid.txt" ] || { echo "FAIL: stale v2 .venv survived" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ] || { echo "FAIL: key lost" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_retry_after_post_commit_cleanup_failure_succeeds(tmp_path: Path) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(
        inst,
        {
            ".venv/mid.txt": "v2-venv",
            "bin/mid.txt": "v2-bin",
            "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES",
        },
    )
    _seed_tree(bak, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    _seed_tree(stg, {".venv/new.txt": "v3-venv", "bin/new.txt": "v3-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    assert (inst / ".venv" / "new.txt").read_text(encoding="utf-8") == "v3-venv"
    assert (inst / "bin" / "new.txt").read_text(encoding="utf-8") == "v3-bin"
    assert not (inst / ".venv" / "mid.txt").exists()
    assert (inst / "keys" / "evidence_ed25519.key").read_text(
        encoding="utf-8"
    ) == "PRIVATE-KEY-BYTES"
    assert not bak.exists()
