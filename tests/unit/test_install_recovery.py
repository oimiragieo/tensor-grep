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
        timeout=120,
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
        timeout=120,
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


def test_install_sh_interrupted_rollback_after_venv_restore_is_restart_safe() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin" "$INSTALL_DIR/keys"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
printf 'PRIVATE-KEY-BYTES' > "$INSTALL_DIR/keys/evidence_ed25519.key"
seed_staging "$STAGING_INSTALL_DIR" "v2"

mv() {
    if [ "$1" = "$STAGING_INSTALL_DIR/bin" ] && [ "$2" = "$INSTALL_DIR/bin" ]; then
        return 1
    fi
    if { [ "$1" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$1" = "./bin" ]; } && [ "$2" = "$INSTALL_DIR/bin" ]; then
        return 1
    fi
    command mv "$@"
}
if commit_staged_install; then
    echo "FAIL: expected interrupted rollback to fail" >&2
    exit 1
fi
unset -f mv

[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv not restored before interruption" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR/.venv" ] || { echo "FAIL: backup .venv still exists" >&2; exit 1; }
[ "$(cat "$BACKUP_INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || { echo "FAIL: backup bin missing" >&2; exit 1; }
marker_val="$(tr -d '\\r\\n' < "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME")"
[ "$marker_val" = "rollback" ] || { echo "FAIL: expected marker=rollback, got $marker_val" >&2; exit 1; }

recover_incomplete_prior_activation

[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv deleted during restart recovery" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || { echo "FAIL: bin not restored during restart recovery" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/keys/evidence_ed25519.key")" = "PRIVATE-KEY-BYTES" ] || { echo "FAIL: key lost" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }

# Also verify a subsequent commit_staged_install that fails backup move preserves recovered v1
seed_staging "$STAGING_INSTALL_DIR" "v3"
mv() {
    if [ "$1" = "$INSTALL_DIR/bin" ] && { [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }; then
        return 1
    fi
    command mv "$@"
}
if commit_staged_install; then
    echo "FAIL: expected backup move failure" >&2
    exit 1
fi
unset -f mv
[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv lost on subsequent backup fail" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || { echo "FAIL: bin lost on subsequent backup fail" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir left behind on subsequent backup fail" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_interrupted_rollback_after_venv_restore_is_restart_safe(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(
        inst,
        {
            ".venv/old.txt": "v1-venv",
            "bin/old.txt": "v1-bin",
            "keys/evidence_ed25519.key": "PRIVATE-KEY-BYTES",
        },
    )
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$script:failRules = @(
    @{{ src = '*.installing\\bin'; dst = '*\\.tensor-grep\\bin' }},
    @{{ src = '*.previous\\bin'; dst = '*\\.tensor-grep\\bin' }}
)
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    foreach ($rule in $script:failRules) {{
        if (($src -like $rule.src) -and ($Destination -like $rule.dst)) {{
            throw "Simulated move failure: $src -> $Destination"
        }}
    }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}

$firstFailed = $false
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    $firstFailed = $true
}}
if (-not $firstFailed) {{ throw "Expected interrupted rollback failure" }}

$marker = (Get-Content -LiteralPath (Join-Path '{bak}' '.tg-activation-in-progress') -Raw).Trim()
if ($marker -ne 'rollback') {{ throw "Expected marker=rollback, got '$marker'" }}
if ((Get-Content -LiteralPath '{inst}\\.venv\\old.txt' -Raw) -ne 'v1-venv') {{ throw "Missing restored .venv" }}
if (Test-Path -LiteralPath '{bak}\\.venv') {{ throw "Backup .venv still exists" }}
if ((Get-Content -LiteralPath '{bak}\\bin\\old.txt' -Raw) -ne 'v1-bin') {{ throw "Backup bin missing" }}

$script:failRules = @()
Recover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'

if ((Get-Content -LiteralPath '{inst}\\.venv\\old.txt' -Raw) -ne 'v1-venv') {{ throw ".venv deleted by recovery" }}
if ((Get-Content -LiteralPath '{inst}\\bin\\old.txt' -Raw) -ne 'v1-bin') {{ throw "bin not restored by recovery" }}
if ((Get-Content -LiteralPath '{inst}\\keys\\evidence_ed25519.key' -Raw) -ne 'PRIVATE-KEY-BYTES') {{ throw "key lost" }}
if (Test-Path -LiteralPath '{bak}') {{ throw "Backup dir still exists" }}

# Also verify subsequent commit failing on backup move preserves v1
New-Item -ItemType Directory -Path '{stg}\\.venv' -Force | Out-Null
New-Item -ItemType Directory -Path '{stg}\\bin' -Force | Out-Null
Set-Content -LiteralPath '{stg}\\.venv\\new.txt' -Value 'v3-venv' -NoNewline
Set-Content -LiteralPath '{stg}\\bin\\new.txt' -Value 'v3-bin' -NoNewline
$script:failRules = @(
    @{{ src = '*\\.tensor-grep\\bin'; dst = '*.previous\\bin' }}
)
$secondFailed = $false
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    $secondFailed = $true
}}
if (-not $secondFailed) {{ throw "Expected backup failure" }}
if ((Get-Content -LiteralPath '{inst}\\.venv\\old.txt' -Raw) -ne 'v1-venv') {{ throw ".venv lost on backup failure" }}
if ((Get-Content -LiteralPath '{inst}\\bin\\old.txt' -Raw) -ne 'v1-bin') {{ throw "bin lost on backup failure" }}
if (Test-Path -LiteralPath '{bak}') {{ throw "Backup dir left behind on backup failure" }}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_install_sh_fresh_install_promote_interruption_cleans_unbacked_staged_dirs() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR"
printf 'v2-venv' > "$INSTALL_DIR/.venv/new.txt"
printf 'promote\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"

recover_incomplete_prior_activation

[ ! -e "$INSTALL_DIR/.venv" ] || { echo "FAIL: staged v2 .venv not cleaned" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_fresh_install_promote_interruption_cleans_unbacked_staged_dirs(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/new.txt": "v2-venv"})
    _seed_tree(bak, {".tg-activation-in-progress": "promote"})

    proc = _run_ps1_harness(
        tmp_path,
        f"Recover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert not (inst / ".venv").exists()
    assert not bak.exists()


def test_install_sh_partial_v1_interrupted_rollback_preserves_restored_venv_and_drops_unbacked_bin() -> (
    None
):
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

mv() {
    if [ "$1" = "$STAGING_INSTALL_DIR/bin" ] && [ "$2" = "$INSTALL_DIR/bin" ]; then
        return 1
    fi
    command mv "$@"
}
rm() {
    for arg in "$@"; do
        case "$arg" in
            *"$ACTIVATION_MARKER_NAME")
                return 1
                ;;
        esac
    done
    command rm "$@"
}
if commit_staged_install; then
    echo "FAIL: expected interrupted rollback cleanup failure" >&2
    exit 1
fi
unset -f mv rm

[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv not restored" >&2; exit 1; }
[ ! -e "$INSTALL_DIR/bin" ] || { echo "FAIL: unbacked v2 bin not dropped" >&2; exit 1; }
marker_val="$(tr -d '\\r\\n' < "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME")"
[ "$marker_val" = "rollback" ] || { echo "FAIL: expected marker=rollback, got $marker_val" >&2; exit 1; }

recover_incomplete_prior_activation

[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv deleted on restart recovery" >&2; exit 1; }
[ ! -e "$INSTALL_DIR/bin" ] || { echo "FAIL: bin appeared" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_partial_v1_interrupted_rollback_preserves_restored_venv_and_drops_unbacked_bin(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"

    _seed_tree(inst, {".venv/old.txt": "v1-venv"})
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$script:failMove = $true
$script:failMarkerRm = $true
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($script:failMove -and ($src -like '*.installing\\bin') -and ($Destination -like '*\\.tensor-grep\\bin')) {{
        throw "Simulated promote failure"
    }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}
function Remove-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Recurse,
        [switch]$Force
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($script:failMarkerRm -and ($target -like '*.tg-activation-in-progress')) {{
        throw "Simulated interruption before marker removal"
    }}
    Microsoft.PowerShell.Management\\Remove-Item @PSBoundParameters
}}

$failed = $false
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    $failed = $true
}}
if (-not $failed) {{ throw "Expected interrupted rollback failure" }}

$marker = (Get-Content -LiteralPath (Join-Path '{bak}' '.tg-activation-in-progress') -Raw).Trim()
if ($marker -ne 'rollback') {{ throw "Expected marker=rollback, got '$marker'" }}
if ((Get-Content -LiteralPath '{inst}\\.venv\\old.txt' -Raw) -ne 'v1-venv') {{ throw ".venv not restored" }}
if (Test-Path -LiteralPath '{inst}\\bin') {{ throw "unbacked v2 bin not dropped" }}

$script:failMove = $false
$script:failMarkerRm = $false
Recover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'

if ((Get-Content -LiteralPath '{inst}\\.venv\\old.txt' -Raw) -ne 'v1-venv') {{ throw ".venv lost on recovery" }}
if (Test-Path -LiteralPath '{inst}\\bin') {{ throw "bin should remain absent" }}
if (Test-Path -LiteralPath '{bak}') {{ throw "Backup dir still exists" }}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_install_sh_calling_restore_0_on_rollback_marker_preserves_restored_venv() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"

mkdir -p "$INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$BACKUP_INSTALL_DIR/bin/old.txt"
printf 'rollback\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"

restore_previous_install 0

[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: .venv deleted despite rollback marker" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/bin/old.txt")" = "v1-bin" ] || { echo "FAIL: bin not restored" >&2; exit 1; }
[ ! -e "$BACKUP_INSTALL_DIR" ] || { echo "FAIL: backup dir still exists" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_calling_restore_without_preserve_on_rollback_marker_preserves_restored_venv(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/old.txt": "v1-venv"})
    _seed_tree(bak, {"bin/old.txt": "v1-bin", ".tg-activation-in-progress": "rollback"})

    proc = _run_ps1_harness(
        tmp_path,
        f"Restore-PreviousManagedInstall -installDir '{inst}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert (inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert (inst / "bin" / "old.txt").read_text(encoding="utf-8") == "v1-bin"
    assert not bak.exists()


def test_install_sh_rejects_symlink_and_directory_activation_markers_without_overwriting_target() -> (
    None
):
    proc = _run_sh_snippet("""
OUTSIDE="$WORK_ROOT/outside.txt"
printf 'promote\\n' > "$OUTSIDE"

INSTALL_DIR="$WORK_ROOT/sym/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/.venv"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
MSYS=winsymlinks:nativestrict ln -s "$OUTSIDE" "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME" 2>/dev/null || ln -s "$OUTSIDE" "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
[ -L "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME" ] || { echo "FAIL: symlink test fixture unsupported" >&2; exit 1; }

if recover_incomplete_prior_activation; then
    echo "FAIL: recover accepted symlink activation marker" >&2
    exit 1
fi
if restore_previous_install 0; then
    echo "FAIL: restore accepted symlink activation marker" >&2
    exit 1
fi
[ "$(tr -d '\\r\\n' < "$OUTSIDE")" = "promote" ] || { echo "FAIL: external symlink target was overwritten" >&2; exit 1; }
[ "$(cat "$INSTALL_DIR/.venv/old.txt")" = "v1-venv" ] || { echo "FAIL: install .venv damaged on symlink marker" >&2; exit 1; }
[ -L "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME" ] || { echo "FAIL: symlink marker unexpectedly removed" >&2; exit 1; }

INSTALL_DIR="$WORK_ROOT/dir/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
printf 'keep' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME/child.txt"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"

if recover_incomplete_prior_activation; then
    echo "FAIL: recover accepted directory activation marker" >&2
    exit 1
fi
if restore_previous_install 0; then
    echo "FAIL: restore accepted directory activation marker" >&2
    exit 1
fi
[ ! -e "$INSTALL_DIR/$ACTIVATION_MARKER_NAME" ] || { echo "FAIL: directory marker moved into install dir" >&2; exit 1; }
[ "$(cat "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME/child.txt")" = "keep" ] || { echo "FAIL: directory marker content lost" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_rejects_symlink_and_directory_activation_markers_without_overwriting_target(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("promote", encoding="utf-8")

    sym_inst = tmp_path / "sym" / ".tensor-grep"
    sym_bak = tmp_path / "sym" / ".tensor-grep.previous"
    _seed_tree(sym_inst, {".venv/old.txt": "v1-venv"})
    _seed_tree(sym_bak, {".venv/old.txt": "v1-venv"})
    sym_marker = sym_bak / ".tg-activation-in-progress"
    try:
        sym_marker.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable in this environment: {exc}")

    dir_inst = tmp_path / "dir" / ".tensor-grep"
    dir_bak = tmp_path / "dir" / ".tensor-grep.previous"
    _seed_tree(dir_inst, {".venv/old.txt": "v1-venv"})
    _seed_tree(
        dir_bak, {".venv/old.txt": "v1-venv", ".tg-activation-in-progress/child.txt": "keep"}
    )

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$symRecoverFailed = $false
try {{ Recover-IncompleteManagedActivation -installDir '{sym_inst}' -backupInstallDir '{sym_bak}' }} catch {{ $symRecoverFailed = $true }}
if (-not $symRecoverFailed) {{ throw "Recover accepted symlink activation marker" }}

$symRestoreFailed = $false
try {{ Restore-PreviousManagedInstall -installDir '{sym_inst}' -backupInstallDir '{sym_bak}' }} catch {{ $symRestoreFailed = $true }}
if (-not $symRestoreFailed) {{ throw "Restore accepted symlink activation marker" }}

$dirRecoverFailed = $false
try {{ Recover-IncompleteManagedActivation -installDir '{dir_inst}' -backupInstallDir '{dir_bak}' }} catch {{ $dirRecoverFailed = $true }}
if (-not $dirRecoverFailed) {{ throw "Recover accepted directory activation marker" }}

$dirRestoreFailed = $false
try {{ Restore-PreviousManagedInstall -installDir '{dir_inst}' -backupInstallDir '{dir_bak}' }} catch {{ $dirRestoreFailed = $true }}
if (-not $dirRestoreFailed) {{ throw "Restore accepted directory activation marker" }}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert outside.read_text(encoding="utf-8") == "promote"
    assert (sym_inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert sym_marker.is_symlink()
    assert not (dir_inst / ".tg-activation-in-progress").exists()
    assert (dir_bak / ".tg-activation-in-progress" / "child.txt").read_text(
        encoding="utf-8"
    ) == "keep"


def test_install_sh_backup_cleanup_uses_atomic_rmdir_and_preserves_racing_file() -> None:
    proc = _run_sh_snippet("""
# 1. Restore TOCTOU race
INSTALL_DIR="$WORK_ROOT/restore/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR" "$BACKUP_INSTALL_DIR/.venv"
printf 'v1-venv' > "$BACKUP_INSTALL_DIR/.venv/old.txt"
printf 'backup\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"

rm() {
    for arg in "$@"; do
        if [ "$arg" = "$BACKUP_INSTALL_DIR" ]; then
            printf 'do-not-delete' > "$BACKUP_INSTALL_DIR/raced.txt"
            break
        fi
    done
    command rm "$@"
}
rmdir() {
    for arg in "$@"; do
        case "$arg" in
            "$BACKUP_INSTALL_DIR"|"$BACKUP_INSTALL_DIR".claim.*/backup)
                printf 'do-not-delete' > "$arg/raced.txt"
                break
                ;;
        esac
    done
    command rmdir "$@"
}
if restore_previous_install 1; then
    echo "FAIL: restore deleted non-empty backup dir under TOCTOU race" >&2
    exit 1
fi
unset -f rm rmdir
[ "$(cat "$BACKUP_INSTALL_DIR/raced.txt" 2>/dev/null || true)" = "do-not-delete" ] || {
    echo "FAIL: racing file in restore backup dir was deleted" >&2
    exit 1
}

# 2. Post-commit TOCTOU race
INSTALL_DIR="$WORK_ROOT/commit/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

rm() {
    for arg in "$@"; do
        if [ "$arg" = "$BACKUP_INSTALL_DIR" ]; then
            printf 'do-not-delete' > "$BACKUP_INSTALL_DIR/raced.txt"
            break
        fi
    done
    command rm "$@"
}
rmdir() {
    for arg in "$@"; do
        case "$arg" in
            "$BACKUP_INSTALL_DIR"|"$BACKUP_INSTALL_DIR".claim.*/backup)
                printf 'do-not-delete' > "$arg/raced.txt"
                break
                ;;
        esac
    done
    command rmdir "$@"
}
if commit_staged_install; then
    echo "FAIL: post-commit deleted non-empty backup dir under TOCTOU race" >&2
    exit 1
fi
unset -f rm rmdir
[ "$(cat "$BACKUP_INSTALL_DIR/raced.txt" 2>/dev/null || true)" = "do-not-delete" ] || {
    echo "FAIL: racing file in post-commit backup dir was deleted" >&2
    exit 1
}
[ "$(cat "$INSTALL_DIR/.venv/new.txt")" = "v2-venv" ] || { echo "FAIL: committed v2 lost" >&2; exit 1; }
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_backup_cleanup_uses_atomic_directory_delete_and_preserves_racing_file(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(bak, {".venv/old.txt": "v1-venv", ".tg-activation-in-progress": "backup"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
function Get-ChildItem {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Force
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    $res = Microsoft.PowerShell.Management\\Get-ChildItem @PSBoundParameters
    if ($target -eq '{bak}' -and @($res).Count -eq 0) {{
        Set-Content -LiteralPath (Join-Path '{bak}' 'raced.txt') -Value 'do-not-delete' -NoNewline
    }}
    return $res
}}

$errMsg = ""
try {{
    Restore-PreviousManagedInstall -installDir '{inst}' -backupInstallDir '{bak}' -PreserveUnbacked
}} catch {{
    $errMsg = $_.Exception.Message
}}
if (-not $errMsg) {{ throw "Restore deleted non-empty backup dir under TOCTOU race" }}
if ($errMsg -notmatch 'not empty') {{ throw "Expected atomic Directory.Delete non-empty error, got: $errMsg" }}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert (bak / "raced.txt").read_text(encoding="utf-8") == "do-not-delete"
    assert (inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"


def test_install_sh_marker_updates_do_not_write_through_swapped_hardlink() -> None:
    proc = _run_sh_snippet("""
OUTSIDE="$WORK_ROOT/outside_secret.txt"
printf 'DO-NOT-CLOBBER' > "$OUTSIDE"

INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

mv() {
    command mv "$@"
    if [ "$1" = "$INSTALL_DIR/bin" ] && { [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }; then
        command rm -f "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
        ln "$OUTSIDE" "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
    fi
}
commit_staged_install || true
unset -f mv

[ "$(cat "$OUTSIDE")" = "DO-NOT-CLOBBER" ] || {
    echo "FAIL: marker update wrote through swapped hardlink into external file" >&2
    exit 1
}
""")
    _assert_sh_ok(proc)


def test_install_sh_post_commit_cleanup_claims_and_revalidates_swapped_backup_symlink() -> None:
    proc = _run_sh_snippet("""
VICTIM="$WORK_ROOT/outside_victim"
mkdir -p "$VICTIM/.venv"
printf 'KEEP-ME' > "$VICTIM/.venv/precious.txt"

INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

SWAPPED=0
mv() {
    if [ "$SWAPPED" -eq 0 ] && [ "$1" = "$BACKUP_INSTALL_DIR" ]; then
        SWAPPED=1
        command mv "$BACKUP_INSTALL_DIR" "$BACKUP_INSTALL_DIR.real"
        MSYS=winsymlinks:nativestrict ln -s "$VICTIM" "$BACKUP_INSTALL_DIR" 2>/dev/null || ln -s "$VICTIM" "$BACKUP_INSTALL_DIR"
    fi
    command mv "$@"
}
rm() {
    if [ "$SWAPPED" -eq 0 ] && [ "$1" = "-rf" ] && [ "$2" = "$BACKUP_INSTALL_DIR/.venv" ]; then
        SWAPPED=1
        command mv "$BACKUP_INSTALL_DIR" "$BACKUP_INSTALL_DIR.real"
        MSYS=winsymlinks:nativestrict ln -s "$VICTIM" "$BACKUP_INSTALL_DIR" 2>/dev/null || ln -s "$VICTIM" "$BACKUP_INSTALL_DIR"
    fi
    command rm "$@"
}
if commit_staged_install; then
    echo "FAIL: post-commit cleanup succeeded after backup dir was swapped for a symlink" >&2
    exit 1
fi
unset -f mv rm

[ "$(cat "$VICTIM/.venv/precious.txt" 2>/dev/null || true)" = "KEEP-ME" ] || {
    echo "FAIL: post-commit cleanup recursively deleted external symlink target" >&2
    exit 1
}
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_marker_updates_do_not_write_through_swapped_hardlink(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("DO-NOT-CLOBBER", encoding="utf-8")

    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
    if ($src -eq '{inst}\\bin' -and $Destination -eq '{bak}\\bin') {{
        $mp = Join-Path '{bak}' '.tg-activation-in-progress'
        Microsoft.PowerShell.Management\\Remove-Item -LiteralPath $mp -Force
        New-Item -ItemType HardLink -Path $mp -Target '{outside}' | Out-Null
    }}
}}
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    # Refusing the hardlink marker is also an acceptable fail-closed outcome.
}}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert outside.read_text(encoding="utf-8") == "DO-NOT-CLOBBER"


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_post_commit_cleanup_claims_and_revalidates_swapped_backup_junction(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "outside_victim"
    _seed_tree(victim, {".venv/precious.txt": "KEEP-ME"})

    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"
    bak_real = tmp_path / ".tensor-grep.previous.real"
    _seed_tree(inst, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$script:swapped = $false
function Get-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Force
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    $res = Microsoft.PowerShell.Management\\Get-Item @PSBoundParameters
    if (-not $script:swapped -and $target -eq '{bak}' -and $null -ne $res -and -not (Test-Path -LiteralPath (Join-Path '{bak}' '.tg-activation-in-progress')) -and (Test-Path -LiteralPath '{inst}\\.venv\\new.txt')) {{
        $script:swapped = $true
        [IO.Directory]::Move('{bak}', '{bak_real}')
        New-Item -ItemType Junction -Path '{bak}' -Target '{victim}' | Out-Null
    }}
    return $res
}}
$failed = $false
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    $failed = $true
}}
if (-not $script:swapped) {{ throw "Test harness did not trigger post-commit backup junction swap" }}
if (-not $failed) {{ throw "Post-commit cleanup succeeded after backup dir was swapped for a junction" }}
""",
    )
    if bak.exists() or bak.is_symlink():
        subprocess.run(["cmd", "/c", "rmdir", str(bak)], capture_output=True)
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert (victim / ".venv" / "precious.txt").read_text(encoding="utf-8") == "KEEP-ME"


def test_install_sh_marker_staging_refuses_swapped_backup_parent_symlink() -> None:
    proc = _run_sh_snippet("""
OUTSIDE="$WORK_ROOT/outside_target"
mkdir -p "$OUTSIDE"
printf 'ORIGINAL-OUTSIDE\\n' > "$OUTSIDE/$ACTIVATION_MARKER_NAME"

INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

SWAP_BLOCKED=0
SWAPPED=0
mv() {
    command mv "$@"
    if [ "$1" = "$INSTALL_DIR/bin" ] && { [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }; then
        if command mv "$BACKUP_INSTALL_DIR" "$BACKUP_INSTALL_DIR.real" 2>/dev/null; then
            SWAPPED=1
            MSYS=winsymlinks:nativestrict ln -s "$OUTSIDE" "$BACKUP_INSTALL_DIR" 2>/dev/null || ln -s "$OUTSIDE" "$BACKUP_INSTALL_DIR"
        else
            SWAP_BLOCKED=1
        fi
    fi
}
rc=0
commit_staged_install || rc=$?
unset -f mv

if [ "$SWAPPED" -eq 1 ]; then
    [ "$rc" -ne 0 ] || { echo "FAIL: commit succeeded after backup parent was swapped for a symlink" >&2; exit 1; }
else
    [ "$SWAP_BLOCKED" -eq 1 ] || { echo "FAIL: parent-swap hook did not execute" >&2; exit 1; }
fi

[ "$(tr -d '\\r\\n' < "$OUTSIDE/$ACTIVATION_MARKER_NAME")" = "ORIGINAL-OUTSIDE" ] || {
    echo "FAIL: marker staging wrote into swapped symlink target directory" >&2
    exit 1
}
for stray in "$OUTSIDE"/.tg-activation-tmp.*; do
    if [ -e "$stray" ]; then
        echo "FAIL: staged temp marker leaked into outside directory: $stray" >&2
        exit 1
    fi
done
""")
    _assert_sh_ok(proc)


def test_install_sh_claim_uses_private_mktemp_dir_preventing_mv_nesting() -> None:
    content = _read_script("scripts/install.sh")
    recover_fn = _extract_sh_function(content, "recover_incomplete_prior_activation")
    commit_fn = _extract_sh_function(content, "commit_staged_install")
    assert 'claim_parent="$(mktemp -d ' in recover_fn
    assert 'claim_parent="$(mktemp -d ' in commit_fn
    assert 'claimed_backup="$claim_parent/backup"' in recover_fn
    assert 'claimed_backup="$claim_parent/backup"' in commit_fn


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_pins_backup_dir_against_parent_swap_and_uses_atomic_replace_on_ps51(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside_target"
    _seed_tree(outside, {".tg-activation-in-progress": "ORIGINAL-OUTSIDE"})

    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"
    bak_real = tmp_path / ".tensor-grep.previous.real"
    _seed_tree(inst, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
    _seed_tree(stg, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$script:renameBlocked = $false
function Move-Item {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [string]$Destination,
        [switch]$Force
    )
    $src = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
    if ($src -eq '{inst}\\bin' -and $Destination -eq '{bak}\\bin') {{
        try {{
            [IO.Directory]::Move('{bak}', '{bak_real}')
            New-Item -ItemType Junction -Path '{bak}' -Target '{outside}' | Out-Null
        }} catch {{
            $script:renameBlocked = $true
        }}
    }}
}}
try {{
    Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' -backupInstallDir '{bak}'
}} catch {{
    # Failure on parent swap is also fail-closed; renameBlocked verifies kernel lock.
}}
if (-not $script:renameBlocked) {{
    throw "Backup directory was not pinned against concurrent parent rename/swap"
}}
""",
    )
    if bak.exists() or bak.is_symlink():
        subprocess.run(["cmd", "/c", "rmdir", str(bak)], capture_output=True)
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert (outside / ".tg-activation-in-progress").read_text(encoding="utf-8") == (
        "ORIGINAL-OUTSIDE"
    )
    ps1_text = _read_script("scripts/install.ps1")
    assert "[IO.File]::Replace(" in ps1_text
    assert "Move-Item -LiteralPath $tmpM" not in ps1_text

    # Also verify full commit succeeds in Windows PowerShell 5.1 if available
    ps51 = shutil.which("powershell.exe")
    if ps51:
        inst51 = tmp_path / "ps51" / ".tensor-grep"
        stg51 = tmp_path / "ps51" / ".tensor-grep.installing"
        bak51 = tmp_path / "ps51" / ".tensor-grep.previous"
        _seed_tree(inst51, {".venv/old.txt": "v1-venv", "bin/old.txt": "v1-bin"})
        _seed_tree(stg51, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})
        install_ps1 = ROOT / "scripts" / "install.ps1"
        harness51 = tmp_path / "ps51_harness.ps1"
        harness51.write_text(
            f"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count -gt 0) {{ throw $errors[0].Message }}
$fns = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -in @('Restore-PreviousManagedInstall', 'Recover-IncompleteManagedActivation', 'Commit-StagedManagedInstall') }}, $true)
foreach ($fn in $fns) {{ . ([scriptblock]::Create($fn.Extent.Text)) }}
Commit-StagedManagedInstall -installDir '{inst51}' -stagingInstallDir '{stg51}' -backupInstallDir '{bak51}'
""",
            encoding="utf-8",
        )
        p51 = subprocess.run(
            [ps51, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness51)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert p51.returncode == 0, f"PS 5.1 failed:\n{p51.stdout}\n{p51.stderr}"
        assert (inst51 / ".venv" / "new.txt").read_text(encoding="utf-8") == "v2-venv"
        assert not bak51.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_recovery_does_not_trust_unlocked_marker_preread_for_preserve_unbacked(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/new.txt": "v2-venv", "bin/new.txt": "v2-bin"})
    _seed_tree(bak, {".venv/old.txt": "v1-venv", ".tg-activation-in-progress": "promote"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$script:markerReads = 0
function Get-Content {{
    [CmdletBinding()]
    param(
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$LiteralPath,
        [Parameter(ValueFromPipelineByPropertyName=$true)][string]$Path,
        [switch]$Raw
    )
    $target = if ($LiteralPath) {{ $LiteralPath }} else {{ $Path }}
    if ($target -like '*.tg-activation-in-progress') {{
        $script:markerReads++
        if ($script:markerReads -eq 1 -and ([Environment]::CurrentDirectory.TrimEnd('\\') -ne '{bak}'.TrimEnd('\\'))) {{
            return "rollback"
        }}
    }}
    Microsoft.PowerShell.Management\\Get-Content @PSBoundParameters
}}
Recover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert (inst / ".venv" / "old.txt").read_text(encoding="utf-8") == "v1-venv"
    assert not (inst / "bin").exists(), "unbacked promoted bin survived due to unlocked marker read"
    assert not bak.exists()


def test_install_sh_commit_keeps_pinned_cwd_with_inode_identity_check() -> None:
    content = _read_script("scripts/install.sh")
    commit_fn = _extract_sh_function(content, "commit_staged_install")
    restore_fn = _extract_sh_function(content, "restore_previous_install")
    assert '"." -ef "$BACKUP_INSTALL_DIR"' in commit_fn
    assert '"." -ef "$BACKUP_INSTALL_DIR"' in restore_fn

    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

SWAP_BLOCKED=0
DECOY_CREATED=0
mv() {
    command mv "$@"
    if [ "$1" = "$INSTALL_DIR/bin" ] && { [ "$2" = "$BACKUP_INSTALL_DIR/bin" ] || [ "$2" = "./bin" ]; }; then
        if command mv "$BACKUP_INSTALL_DIR" "$BACKUP_INSTALL_DIR.real" 2>/dev/null; then
            DECOY_CREATED=1
            mkdir -p "$BACKUP_INSTALL_DIR"
            printf 'backup\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
        else
            SWAP_BLOCKED=1
        fi
    fi
}
rc=0
commit_staged_install || rc=$?
unset -f mv

if [ "$DECOY_CREATED" -eq 1 ]; then
    [ "$rc" -ne 0 ] || { echo "FAIL: commit succeeded against decoy backup directory" >&2; exit 1; }
    [ "$(tr -d '\\r\\n' < "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME")" = "backup" ] || {
        echo "FAIL: decoy marker was updated to promote" >&2
        exit 1
    }
    [ ! -e "$INSTALL_DIR/.venv/new.txt" ] && [ ! -e "$INSTALL_DIR/bin/new.txt" ] || {
        echo "FAIL: v2 staged content was promoted after decoy swap" >&2
        exit 1
    }
    # On POSIX kernels with inode-backed CWD, v1 is restored directly into $INSTALL_DIR;
    # on MSYS2 path-based CWD, v1 remains safely preserved in $BACKUP_INSTALL_DIR.real.
    [ "$(cat "$INSTALL_DIR/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || [ "$(cat "$BACKUP_INSTALL_DIR.real/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || {
        echo "FAIL: real backup .venv was lost after decoy swap" >&2
        exit 1
    }
    [ "$(cat "$INSTALL_DIR/bin/old.txt" 2>/dev/null || true)" = "v1-bin" ] || [ "$(cat "$BACKUP_INSTALL_DIR.real/bin/old.txt" 2>/dev/null || true)" = "v1-bin" ] || {
        echo "FAIL: real backup bin was lost after decoy swap" >&2
        exit 1
    }
else
    [ "$SWAP_BLOCKED" -eq 1 ] || { echo "FAIL: swap hook did not run" >&2; exit 1; }
fi
""")
    _assert_sh_ok(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_require_marker_fails_closed_when_backup_dir_disappears(
    tmp_path: Path,
) -> None:
    inst = tmp_path / ".tensor-grep"
    missing_bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/old.txt": "v1-venv"})

    proc = _run_ps1_harness(
        tmp_path,
        f"""
$threw = $false
try {{
    Restore-PreviousManagedInstall -installDir '{inst}' -backupInstallDir '{missing_bak}' -RequireMarker
}} catch {{
    $threw = $true
}}
if (-not $threw) {{ throw "Restore with -RequireMarker failed open when backup directory disappeared" }}
""",
    )
    assert proc.returncode == 0, (
        f"pwsh failed (rc={proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_install_sh_pinned_backup_move_and_live_nonce_rejects_decoy_exit_rollback() -> None:
    content = _read_script("scripts/install.sh")
    commit_fn = _extract_sh_function(content, "commit_staged_install")
    assert 'mv "$INSTALL_DIR/$sub" "./$sub"' in commit_fn

    proc = _run_sh_snippet("""
# 1. require_marker=1 must fail closed when backup dir disappears
INSTALL_DIR="$WORK_ROOT/missing/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv"
if restore_previous_install 0 1; then
    echo "FAIL: restore with require_marker=1 succeeded when backup dir was missing" >&2
    exit 1
fi

# 2. Live ACTIVATION_SESSION_NONCE must refuse a decoy backup directory during EXIT rollback
INSTALL_DIR="$WORK_ROOT/decoy/.tensor-grep"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/.venv"
printf 'v1-good' > "$INSTALL_DIR/.venv/old.txt"
printf 'EVIL-PAYLOAD' > "$BACKUP_INSTALL_DIR/.venv/evil.txt"
printf 'promote\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
ACTIVATION_SESSION_NONCE="live-unforgeable-nonce"

if restore_previous_install 1; then
    echo "FAIL: restore accepted decoy backup directory despite live session nonce mismatch" >&2
    exit 1
fi
[ "$(cat "$INSTALL_DIR/.venv/old.txt" 2>/dev/null || true)" = "v1-good" ] || {
    echo "FAIL: decoy rollback clobbered legitimate install" >&2
    exit 1
}
[ ! -e "$INSTALL_DIR/.venv/evil.txt" ] || {
    echo "FAIL: decoy payload was installed into INSTALL_DIR" >&2
    exit 1
}
""")
    _assert_sh_ok(proc)


def test_install_sh_post_promote_decoy_swap_exit_trap_never_installs_decoy() -> None:
    proc = _run_sh_snippet("""
INSTALL_DIR="$WORK_ROOT/.tensor-grep"
STAGING_INSTALL_DIR="$INSTALL_DIR.installing"
BACKUP_INSTALL_DIR="$INSTALL_DIR.previous"
mkdir -p "$INSTALL_DIR/.venv" "$INSTALL_DIR/bin"
printf 'v1-venv' > "$INSTALL_DIR/.venv/old.txt"
printf 'v1-bin' > "$INSTALL_DIR/bin/old.txt"
seed_staging "$STAGING_INSTALL_DIR" "v2"

DECOY_SWAPPED=0
mv() {
    command mv "$@"
    if [ "$1" = "$STAGING_INSTALL_DIR/bin" ] && [ "$2" = "$INSTALL_DIR/bin" ]; then
        if command mv "$BACKUP_INSTALL_DIR" "$BACKUP_INSTALL_DIR.real" 2>/dev/null; then
            DECOY_SWAPPED=1
            mkdir -p "$BACKUP_INSTALL_DIR/.venv" "$BACKUP_INSTALL_DIR/bin"
            printf 'EVIL-PAYLOAD' > "$BACKUP_INSTALL_DIR/.venv/evil.txt"
            printf 'promote\\n' > "$BACKUP_INSTALL_DIR/$ACTIVATION_MARKER_NAME"
        fi
    fi
}

rc=0
commit_staged_install || rc=$?
unset -f mv

# Simulate the EXIT trap from install.sh lines 70-76 right after commit_staged_install fails!
if [ "$ACTIVATION_IN_PROGRESS" -eq 1 ] && [ "$ACTIVATION_COMMITTED" -eq 0 ]; then
    if [ "$ACTIVATION_PROMOTION_STARTED" -eq 1 ]; then
        restore_previous_install 0 || true
    else
        restore_previous_install 1 || true
    fi
fi

if [ "$DECOY_SWAPPED" -eq 1 ]; then
    [ "$rc" -ne 0 ] || { echo "FAIL: commit succeeded after post-promote decoy swap" >&2; exit 1; }
    [ ! -e "$INSTALL_DIR/.venv/evil.txt" ] || {
        echo "FAIL: EXIT trap rollback installed attacker decoy payload into INSTALL_DIR" >&2
        exit 1
    }
    [ "$(cat "$INSTALL_DIR/.venv/new.txt" 2>/dev/null || true)" = "v2-venv" ] || [ "$(cat "$INSTALL_DIR/.venv/old.txt" 2>/dev/null || true)" = "v1-venv" ] || {
        echo "FAIL: legitimate installation destroyed by decoy EXIT rollback" >&2
        exit 1
    }
fi
""")
    _assert_sh_ok(proc)


_SELECTION = "runtime-selection.json"
_REPLACED = ".tg-previous-runtime-selection.json"


def _selection_case(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    inst = tmp_path / ".tensor-grep"
    stg = tmp_path / ".tensor-grep.installing"
    bak = tmp_path / ".tensor-grep.previous"
    _seed_tree(inst, {".venv/old.txt": "v1", "bin/old.txt": "v1", "runtimes/g/kept.txt": "g"})
    _seed_tree(stg, {".venv/new.txt": "v2", "bin/new.txt": "v2"})
    commit = (
        f"Commit-StagedManagedInstall -installDir '{inst}' -stagingInstallDir '{stg}' "
        f"-backupInstallDir '{bak}'"
    )
    return inst, stg, bak, commit


def _run_selection_harness(tmp_path: Path, body: str) -> str:
    proc = _run_ps1_harness(tmp_path, body)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_reinstall_drops_the_selection_an_update_made(tmp_path: Path) -> None:
    inst, _stg, bak, commit = _selection_case(tmp_path)
    (inst / _SELECTION).write_text("updated", encoding="utf-8")

    _run_selection_harness(tmp_path, commit)

    assert not (inst / _SELECTION).exists()
    assert (inst / ".venv" / "new.txt").is_file()
    assert (inst / "runtimes" / "g" / "kept.txt").is_file()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_failed_promotion_restores_the_selection(tmp_path: Path) -> None:
    inst, stg, bak, commit = _selection_case(tmp_path)
    (inst / _SELECTION).write_text("updated", encoding="utf-8")

    out = _run_selection_harness(
        tmp_path,
        f"""
function Move-Item {{
    [CmdletBinding()]
    param([string]$LiteralPath, [string]$Destination, [switch]$Force)
    if ($LiteralPath -eq '{stg / "bin"}') {{
        Write-Output ("AT-PROMOTION:" + (Test-Path -LiteralPath '{inst / _SELECTION}'))
        throw 'simulated'
    }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}
try {{ {commit} }} catch {{ Write-Output 'FAILED' }}
""",
    )

    assert "AT-PROMOTION:False" in out
    assert "FAILED" in out
    assert (inst / _SELECTION).read_text(encoding="utf-8") == "updated"
    assert (inst / ".venv" / "old.txt").is_file()
    assert not bak.exists()


# A kill is `[Environment]::Exit`: no `finally` runs, as when the installer's process is ended.
_KILLS = {
    # After the selection has moved, before the marker says "promote".
    "moved": """
function Get-Item {{
    [CmdletBinding()] param([string]$LiteralPath, [switch]$Force)
    if ($LiteralPath -like '*.tg-activation-in-progress' -and
        (Test-Path -LiteralPath '{bak}\\bin\\{kept}')) {{ [Environment]::Exit(9) }}
    Microsoft.PowerShell.Management\\Get-Item @PSBoundParameters
}}
""",
    "promoting": """
function Move-Item {{
    [CmdletBinding()] param([string]$LiteralPath, [string]$Destination, [switch]$Force)
    if ($LiteralPath -eq '{stg}\\bin') {{ [Environment]::Exit(9) }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}
""",
    "committed": """
function New-Item {{
    [CmdletBinding()] param([string]$ItemType, [string]$Path, [switch]$Force)
    if ($Path -like '*.claim.*') {{ [Environment]::Exit(9) }}
    Microsoft.PowerShell.Management\\New-Item @PSBoundParameters
}}
""",
}


def _kill_reinstall(tmp_path: Path, point: str, *, had_bin: bool = True) -> tuple[Path, Path]:
    inst, stg, bak, commit = _selection_case(tmp_path)
    if not had_bin:
        shutil.rmtree(inst / "bin")
    (inst / _SELECTION).write_text("updated", encoding="utf-8")
    hook = _KILLS[point].format(bak=bak, stg=stg, kept=_REPLACED)
    proc = _run_ps1_harness(tmp_path, f"{hook}\n{commit}")
    assert proc.returncode == 9, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert not (inst / _SELECTION).exists()
    return inst, bak


def _recover(tmp_path: Path, inst: Path, bak: Path, hook: str = "") -> str:
    return _run_selection_harness(
        tmp_path,
        f"{hook}\nRecover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'",
    )


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
@pytest.mark.parametrize("had_bin", [True, False])
@pytest.mark.parametrize("point", ["moved", "promoting", "committed"])
def test_install_ps1_killed_reinstall_is_recovered_by_any_installer(
    tmp_path: Path, point: str, had_bin: bool
) -> None:
    inst, bak = _kill_reinstall(tmp_path, point, had_bin=had_bin)
    # Published installers refuse a backup that holds anything else, on every later run.
    assert {p.name for p in bak.iterdir()} <= {".venv", "bin", ".tg-activation-in-progress"}

    _recover(tmp_path, inst, bak)

    assert (inst / _SELECTION).exists() == (point != "committed")
    assert not (inst / "bin" / _REPLACED).exists()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
@pytest.mark.parametrize("point", ["moved", "promoting"])
def test_install_ps1_recovery_killed_before_the_selection_is_back(
    tmp_path: Path, point: str
) -> None:
    inst, bak = _kill_reinstall(tmp_path, point)
    hook = f"""
function Get-Item {{
    [CmdletBinding()] param([string]$LiteralPath, [switch]$Force)
    if ($LiteralPath -eq '{inst}\\bin\\{_REPLACED}') {{ [Environment]::Exit(9) }}
    Microsoft.PowerShell.Management\\Get-Item @PSBoundParameters
}}
"""
    proc = _run_ps1_harness(
        tmp_path,
        f"{hook}\nRecover-IncompleteManagedActivation -installDir '{inst}' -backupInstallDir '{bak}'",
    )
    assert proc.returncode == 9, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    _recover(tmp_path, inst, bak)

    assert (inst / _SELECTION).read_text(encoding="utf-8") == "updated"
    assert not (inst / "bin" / _REPLACED).exists()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_recovery_keeps_a_selection_published_after_the_kill(tmp_path: Path) -> None:
    inst, bak = _kill_reinstall(tmp_path, "moved")
    (inst / _SELECTION).write_text("newer", encoding="utf-8")

    _recover(tmp_path, inst, bak)

    assert (inst / _SELECTION).read_text(encoding="utf-8") == "newer"
    assert not (inst / "bin" / _REPLACED).exists()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_planted_copy_in_bin_never_becomes_the_selection(tmp_path: Path) -> None:
    inst, stg, bak, commit = _selection_case(tmp_path)
    (inst / "bin" / _REPLACED).write_text("planted", encoding="utf-8")
    (inst / "bin" / _REPLACED).chmod(0o444)  # read-only

    _run_selection_harness(
        tmp_path,
        f"""
function Move-Item {{
    [CmdletBinding()] param([string]$LiteralPath, [string]$Destination, [switch]$Force)
    if ($LiteralPath -eq '{stg}\\bin') {{ throw 'simulated' }}
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
}}
try {{ {commit} }} catch {{ Write-Output 'FAILED' }}
""",
    )

    assert not (inst / "bin" / _REPLACED).exists()
    assert not (inst / _SELECTION).exists()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_bin_created_during_activation_is_refused(tmp_path: Path) -> None:
    inst, stg, bak, commit = _selection_case(tmp_path)

    out = _run_selection_harness(
        tmp_path,
        f"""
function Move-Item {{
    [CmdletBinding()] param([string]$LiteralPath, [string]$Destination, [switch]$Force)
    Microsoft.PowerShell.Management\\Move-Item @PSBoundParameters
    if ($LiteralPath -eq '{stg}\\.venv') {{ [void][IO.Directory]::CreateDirectory('{inst}\\bin') }}
}}
try {{ {commit} }} catch {{ Write-Output 'FAILED' }}
""",
    )

    assert "FAILED" in out
    assert (inst / "bin" / "old.txt").is_file()
    assert not (inst / "bin" / "bin").exists()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
@pytest.mark.parametrize("marker", ["backup", None])
def test_install_ps1_temporary_marker_left_by_a_kill_does_not_block(
    tmp_path: Path, marker: str | None
) -> None:
    inst, _stg, bak, commit = _selection_case(tmp_path)
    _seed_tree(bak, {".tg-marker-0123456789abcdef0123456789abcdef": "promote"})
    if marker:
        (bak / ".tg-activation-in-progress").write_text(marker, encoding="utf-8")

    _run_selection_harness(tmp_path, commit)

    assert (inst / ".venv" / "new.txt").is_file()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_selection_held_open_fails_and_changes_nothing(tmp_path: Path) -> None:
    inst, _stg, bak, commit = _selection_case(tmp_path)
    (inst / _SELECTION).write_text("updated", encoding="utf-8")

    out = _run_selection_harness(
        tmp_path,
        f"""
$held = [IO.File]::Open('{inst / _SELECTION}', 'Open', 'Read', 'Read')
try {{ {commit} }} catch {{ Write-Output 'FAILED' }} finally {{ $held.Dispose() }}
""",
    )

    assert "FAILED" in out
    assert (inst / _SELECTION).read_text(encoding="utf-8") == "updated"
    assert (inst / ".venv" / "old.txt").is_file()
    assert (inst / "bin" / "old.txt").is_file()
    assert not bak.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell execution")
def test_install_ps1_selection_that_is_a_folder_is_refused_untouched(tmp_path: Path) -> None:
    inst, _stg, bak, commit = _selection_case(tmp_path)
    _seed_tree(inst, {f"{_SELECTION}/mine.txt": "mine"})

    out = _run_selection_harness(tmp_path, f"try {{ {commit} }} catch {{ Write-Output 'FAILED' }}")

    assert "FAILED" in out
    assert (inst / _SELECTION / "mine.txt").is_file()
    assert (inst / ".venv" / "old.txt").is_file()
    assert not bak.exists()
