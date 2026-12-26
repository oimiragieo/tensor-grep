from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import venv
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


def _extract_ps_concat_template(source: str, var_name: str) -> str:
    match = re.search(
        rf"\${re.escape(var_name)}\s*=\s*\((.*?)\r?\n\s*\)",
        source,
        re.DOTALL,
    )
    assert match is not None, f"Could not extract ${var_name}"
    raw = match.group(1)
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch in " \t\r\n+":
            i += 1
            continue
        if ch == "'":
            i += 1
            while i < n:
                if raw[i] == "'" and i + 1 < n and raw[i + 1] == "'":
                    out.append("'")
                    i += 2
                elif raw[i] == "'":
                    i += 1
                    break
                else:
                    out.append(raw[i])
                    i += 1
        elif ch == '"':
            i += 1
            while i < n:
                if raw[i] == "`" and i + 1 < n:
                    esc = raw[i + 1]
                    out.append({"r": "\r", "n": "\n", "t": "\t"}.get(esc, esc))
                    i += 2
                elif raw[i] == '"':
                    i += 1
                    break
                else:
                    out.append(raw[i])
                    i += 1
        else:
            raise AssertionError(f"Unexpected token char {ch!r} in ${var_name}")
    return "".join(out)


def test_cmd_launchers_preserve_explicit_empty_string_arguments_in_templates() -> None:
    install_ps1 = _read_script("scripts/install.ps1")
    stage_ps1 = _read_script("scripts/stage_windows_ci_launchers.ps1")

    for name, content in (
        ("scripts/install.ps1", install_ps1),
        ("scripts/stage_windows_ci_launchers.ps1", stage_ps1),
    ):
        assert 'if "%~1"=="" goto tg_arg_done' not in content, (
            f"{name} still truncates argv on explicit empty quoted args"
        )

    expected_guard = (
        'if not "%~1"=="" goto tg_arg_keep',
        "if [%1]==[] goto tg_arg_done",
        ":tg_arg_keep",
    )
    for marker in expected_guard:
        assert install_ps1.count(marker) == 2, (
            f"Expected {marker!r} in both CMD templates in scripts/install.ps1"
        )
        assert stage_ps1.count(marker) == 1, (
            f"Expected {marker!r} in scripts/stage_windows_ci_launchers.ps1"
        )

    assert install_ps1.count("setlocal DisableDelayedExpansion`r`n") == 2
    assert stage_ps1.count("setlocal DisableDelayedExpansion`r`n") == 1


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows cmd.exe execution")
def test_cmd_launchers_preserve_empty_and_special_args_via_cmd_exe(tmp_path: Path) -> None:
    install_ps1 = _read_script("scripts/install.ps1")
    stage_ps1 = _read_script("scripts/stage_windows_ci_launchers.ps1")

    bridge_match = re.search(
        r"\$cmdArgvBridgeContent\s*=\s*@'\r?\n(.*?)\r?\n'@",
        install_ps1,
        re.DOTALL,
    )
    assert bridge_match is not None
    bridge_code = bridge_match.group(1)

    stage_bridge_match = re.search(
        r"\$bridgeContent\s*=\s*@'\r?\n(.*?)\r?\n'@",
        stage_ps1,
        re.DOTALL,
    )
    assert stage_bridge_match is not None
    assert stage_bridge_match.group(1) == bridge_code

    # The launchers import only what is installed beside their own Python.
    venv.create(tmp_path / "venv", with_pip=False)
    python = str(tmp_path / "venv" / "Scripts" / "python.exe")
    pkg_dir = tmp_path / "venv" / "Lib" / "site-packages" / "tensor_grep"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8-sig",
    )

    bridge_path = tmp_path / "tg-cmd-bridge.py"
    bridge_path.write_text(bridge_code, encoding="ascii")

    templates = {
        "frontdoor": _extract_ps_concat_template(install_ps1, "frontdoorCmdContent"),
        "shim": _extract_ps_concat_template(install_ps1, "cmdShimContent"),
        "ci_stage": _extract_ps_concat_template(stage_ps1, "cmdContent"),
    }

    env = dict(os.environ)
    env["TG_NATIVE_TG_BINARY"] = str(tmp_path / "missing-tg.exe")
    env["TG_CMD_SHIM_ARG_1"] = "stale-value-must-not-leak"

    for label, template in templates.items():
        rendered = (
            template
            .replace("%~dp0$shimRelToInstall\\.venv\\Scripts\\python.exe", python)
            .replace("%~dp0$shimRelToInstall\\bin\\tg-cmd-bridge.py", str(bridge_path))
            .replace("%~dp0$shimRelToInstall\\bin\\tg.exe", str(tmp_path / "missing-tg.exe"))
            .replace("%~dp0..\\.venv\\Scripts\\python.exe", python)
            .replace("%~dp0tg-cmd-bridge.py", str(bridge_path))
            .replace("%~dp0tg.exe", str(tmp_path / "missing-tg.exe"))
            .replace("$pythonExe", python)
            .replace("$bridgePath", str(bridge_path))
            .replace("$nativeFrontdoorRequestedFlavor", "cpu")
            .replace("$nativeFrontdoorFlavor", "cpu")
        )
        cmd_file = tmp_path / f"tg_{label}.cmd"
        cmd_file.write_bytes(rendered.encode("ascii"))

        for argv_case in (
            [],
            ["search", "-F", "--replace", "", "tensor-grep", "README.md", "-m", "1"],
            ["", ""],
            ["search", "hello world", "a(b)", "a)b", "a]b", "", "end"],
        ):
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", str(cmd_file), *argv_case],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            assert proc.returncode == 0, (
                f"{label} failed for {argv_case} (rc={proc.returncode}):\n"
                f"stdout={proc.stdout}\nstderr={proc.stderr}"
            )
            assert json.loads(proc.stdout.strip()) == argv_case, (
                f"{label} altered argv for {argv_case}: got {proc.stdout.strip()}"
            )

        meta_cmd = f'cmd.exe /d /c ""{cmd_file}" search "a&b" "a|b" "" end"'
        meta_proc = subprocess.run(
            meta_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert meta_proc.returncode == 0, (
            f"{label} metachar failed: stdout={meta_proc.stdout} stderr={meta_proc.stderr}"
        )
        assert json.loads(meta_proc.stdout.strip()) == ["search", "a&b", "a|b", "", "end"]

        # Verify delayed expansion (/V:ON) and quoted <, >, %, &, | preservation
        delayed_cmd = (
            f'cmd.exe /d /V:ON /c ""{cmd_file}" '
            'search "^!PATH^!" "hello^!world" "unmatched^!" "a<b" "a>b" "%NOT_SET%" "100%" "a&b" "a|b" "" end"'
        )
        delayed_proc = subprocess.run(
            delayed_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert delayed_proc.returncode == 0, (
            f"{label} /V:ON failed: stdout={delayed_proc.stdout} stderr={delayed_proc.stderr}"
        )
        assert json.loads(delayed_proc.stdout.strip()) == [
            "search",
            "!PATH!",
            "hello!world",
            "unmatched!",
            "a<b",
            "a>b",
            "%NOT_SET%",
            "100%",
            "a&b",
            "a|b",
            "",
            "end",
        ]


def test_install_sh_profile_selection_respects_override_login_shell_and_fallback() -> None:
    bash = _find_working_bash()
    content = _read_script("scripts/install.sh")
    normalize_fn = _extract_sh_function(content, "normalize_home_dir")
    validate_fn = _extract_sh_function(content, "validate_profile_path")
    ancestors_fn = _extract_sh_function(content, "validate_profile_ancestors")
    resolve_fn = _extract_sh_function(content, "resolve_shell_profile")

    profile_block_match = re.search(
        r"^# 6\. Add Alias and PATH wiring to User Profile\n(.*?)\n"
        r'echo "=========================================================="',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert profile_block_match is not None, "Could not locate profile wiring block in install.sh"
    profile_block = profile_block_match.group(1)

    bash_script = f"""
set -euo pipefail
{normalize_fn}
{validate_fn}
{ancestors_fn}
{resolve_fn}

WORK_HOME="$(mktemp -d)"
trap 'rm -rf "$WORK_HOME"' EXIT

assert_eq() {{
    local actual="$1"
    local expected="$2"
    local label="$3"
    if [ "$actual" != "$expected" ]; then
        echo "FAIL [$label]: expected '$expected', got '$actual'" >&2
        exit 1
    fi
}}

HOME="$WORK_HOME"
RESOLVE_FILE="$WORK_HOME/resolve.sh"
cat << 'EOF_RESOLVE' > "$RESOLVE_FILE"
{normalize_fn}
{validate_fn}
{ancestors_fn}
{resolve_fn}
EOF_RESOLVE

# 1. Zsh login shell under Bash interpreter -> ~/.zshrc
assert_eq "$(env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=/bin/zsh HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "$HOME/.zshrc" "zsh-login"

# 1b. Trailing-slash HOME is normalized and resolves ~/.zshrc cleanly
assert_eq "$(env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=/bin/zsh HOME="$WORK_HOME/" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "$WORK_HOME/.zshrc" "zsh-login-trailing-slash-home"

# 2. Bash login shell under Bash interpreter -> ~/.bashrc
assert_eq "$(env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=/usr/local/bin/bash HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "$HOME/.bashrc" "bash-login"

# 3. Fish login shell under Bash interpreter -> ~/.profile (must not write POSIX exports to config.fish or .bashrc)
assert_eq "$(env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=/usr/bin/fish HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "$HOME/.profile" "fish-login"

# 3b. Option-like SHELL=--help must not trigger basename option parsing
assert_eq "$(env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=--help HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "$HOME/.profile" "shell-dash-help"

# 4. Explicit profile overrides take precedence over SHELL
assert_eq "$(TG_SHELL_PROFILE=/tmp/custom_tg_rc SHELL=/bin/zsh HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "/tmp/custom_tg_rc" "override-tg-shell-profile"
assert_eq "$(TG_PROFILE_FILE=/tmp/custom_profile SHELL=/bin/bash HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "/tmp/custom_profile" "override-tg-profile-file"
assert_eq "$(TENSOR_GREP_PROFILE_FILE=/tmp/custom_tensor_grep_rc SHELL=/bin/zsh HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE")" "/tmp/custom_tensor_grep_rc" "override-tensor-grep-profile-file"

# 5. Unset SHELL with getent fallback -> ~/.zshrc
out_getent="$(
    SHELL=""
    USER="alice"
    TG_SHELL_PROFILE=""
    TENSOR_GREP_SHELL_PROFILE=""
    TG_PROFILE_FILE=""
    TENSOR_GREP_PROFILE_FILE=""
    command() {{
        if [ "$1" = "-v" ] && [ "$2" = "getent" ]; then return 0; fi
        builtin command "$@"
    }}
    getent() {{
        printf 'alice:x:1000:1000::/home/alice:/usr/bin/zsh\\n'
    }}
    resolve_shell_profile
)"
assert_eq "$out_getent" "$HOME/.zshrc" "getent-zsh-fallback"

# 6. Unset SHELL with dscl fallback (when getent missing) -> ~/.zshrc
out_dscl="$(
    SHELL=""
    USER="alice"
    TG_SHELL_PROFILE=""
    TENSOR_GREP_SHELL_PROFILE=""
    TG_PROFILE_FILE=""
    TENSOR_GREP_PROFILE_FILE=""
    command() {{
        if [ "$1" = "-v" ] && [ "$2" = "getent" ]; then return 1; fi
        if [ "$1" = "-v" ] && [ "$2" = "dscl" ]; then return 0; fi
        builtin command "$@"
    }}
    dscl() {{
        printf 'UserShell: /bin/zsh\\n'
    }}
    resolve_shell_profile
)"
assert_eq "$out_dscl" "$HOME/.zshrc" "dscl-zsh-fallback"

# 7. Unknown login shell (empty SHELL and no passwd entry) under Bash -> ~/.bashrc fallback
out_bash_fallback="$(
    SHELL=""
    USER="unknown_tg_user"
    TG_SHELL_PROFILE=""
    TENSOR_GREP_SHELL_PROFILE=""
    TG_PROFILE_FILE=""
    TENSOR_GREP_PROFILE_FILE=""
    command() {{
        if [ "$1" = "-v" ] && {{ [ "$2" = "getent" ] || [ "$2" = "dscl" ]; }}; then return 1; fi
        builtin command "$@"
    }}
    resolve_shell_profile
)"
assert_eq "$out_bash_fallback" "$HOME/.bashrc" "unknown-shell-bash-fallback"

# 8. Unset and empty HOME fail closed under set -u
if env -u HOME -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE SHELL=/bin/zsh bash -u -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE" 2>/dev/null; then
    echo "FAIL: expected unset HOME to fail" >&2
    exit 1
fi
if env -u TG_SHELL_PROFILE -u TENSOR_GREP_SHELL_PROFILE -u TG_PROFILE_FILE -u TENSOR_GREP_PROFILE_FILE HOME="" SHELL=/bin/zsh bash -u -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE" 2>/dev/null; then
    echo "FAIL: expected empty HOME to fail" >&2
    exit 1
fi

# 9. Unsafe overrides (option-like, relative, traversal, or newline/CR control chars) fail closed
for bad_override in "-foo" "foo" "dir/foo" "./foo" "/tmp/../etc/foo" "/tmp/.."; do
    if env TG_PROFILE_FILE="$bad_override" HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE" 2>/dev/null; then
        echo "FAIL: expected unsafe override '$bad_override' to fail" >&2
        exit 1
    fi
done
if env TG_PROFILE_FILE=$'/tmp/bad\\nprofile' HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE" 2>/dev/null; then
    echo "FAIL: expected newline override to fail" >&2
    exit 1
fi
if env TG_PROFILE_FILE=$'/tmp/bad\\rprofile' HOME="$HOME" bash -c 'source "$1"; resolve_shell_profile' _ "$RESOLVE_FILE" 2>/dev/null; then
    echo "FAIL: expected CR override to fail" >&2
    exit 1
fi

# 10. End-to-end profile wiring block with SHELL=/bin/zsh under Bash writes ~/.zshrc and prints safe source command
INSTALL_DIR="$WORK_HOME/.tensor-grep"
mkdir -p "$INSTALL_DIR/bin"
printf '#!/usr/bin/env bash\necho tg 2.1.14\n' > "$INSTALL_DIR/bin/tg"
chmod +x "$INSTALL_DIR/bin/tg"
INSTALLED_SHIMS=("$WORK_HOME/.local/bin/tg" "$WORK_HOME/bin/tg")
mkdir -p "$WORK_HOME/.local/bin" "$WORK_HOME/bin"
cp "$INSTALL_DIR/bin/tg" "$WORK_HOME/.local/bin/tg"
cp "$INSTALL_DIR/bin/tg" "$WORK_HOME/bin/tg"
SHELL="/bin/zsh"
TG_SHELL_PROFILE=""
TENSOR_GREP_SHELL_PROFILE=""
TG_PROFILE_FILE=""
TENSOR_GREP_PROFILE_FILE=""
PROFILE_OUT="$(
{profile_block}
)"
[ -f "$WORK_HOME/.zshrc" ] || {{ echo "FAIL: .zshrc was not created" >&2; exit 1; }}
[ ! -e "$WORK_HOME/.bashrc" ] || {{ echo "FAIL: .bashrc must not be created for zsh user" >&2; exit 1; }}
grep -qE '^alias tg=.*\\.tensor-grep/bin/tg' "$WORK_HOME/.zshrc" || {{ echo "FAIL: alias missing in .zshrc" >&2; exit 1; }}
expected_source_cmd="$(printf 'source %q' "$WORK_HOME/.zshrc")"
printf '%s' "$PROFILE_OUT" | grep -qF -- "$expected_source_cmd" || {{ echo "FAIL: source guidance missing $expected_source_cmd: $PROFILE_OUT" >&2; exit 1; }}

# 11. Updating existing alias ignores pre-created predictable .tg.tmp symlink
TMP_TRAP_TARGET="$WORK_HOME/trap-target.txt"
printf 'SAFE' > "$TMP_TRAP_TARGET"
ln -s "$TMP_TRAP_TARGET" "$WORK_HOME/.zshrc.tg.tmp" 2>/dev/null || true
PROFILE_OUT_2="$(
{profile_block}
)"
[ "$(cat "$TMP_TRAP_TARGET")" = "SAFE" ] || {{ echo "FAIL: predictable .tg.tmp symlink was overwritten" >&2; exit 1; }}

# 12. Symlink profile target is rejected without modifying its target
SYMLINK_TARGET="$WORK_HOME/real-target.rc"
SYMLINK_PROFILE="$WORK_HOME/link-profile.rc"
printf 'ORIGINAL\n' > "$SYMLINK_TARGET"
if ln -s "$SYMLINK_TARGET" "$SYMLINK_PROFILE" 2>/dev/null && [ -L "$SYMLINK_PROFILE" ]; then
    set +e
    (
        set -euo pipefail
        TG_PROFILE_FILE="$SYMLINK_PROFILE"
{profile_block}
    ) 2>/dev/null
    sym_rc=$?
    set -e
    [ "$sym_rc" -ne 0 ] || {{ echo "FAIL: expected symlink profile to be rejected" >&2; exit 1; }}
    [ "$(cat "$SYMLINK_TARGET")" = "ORIGINAL" ] || {{ echo "FAIL: symlink profile target was modified" >&2; exit 1; }}
else
    set +e
    (
        set -euo pipefail
        [() {{
            if builtin test "$1" = "-L" && builtin test "$2" = "$SYMLINK_TARGET"; then
                return 0
            fi
            builtin [ "$@"
        }}
        TG_PROFILE_FILE="$SYMLINK_TARGET"
{profile_block}
    ) 2>/dev/null
    sym_rc=$?
    set -e
    [ "$sym_rc" -ne 0 ] || {{ echo "FAIL: expected symlink profile check to fail closed" >&2; exit 1; }}
    [ "$(cat "$SYMLINK_TARGET")" = "ORIGINAL" ] || {{ echo "FAIL: symlink target was modified" >&2; exit 1; }}
fi

# 13. Symlinked parent directory is rejected before mkdir or profile writes
REAL_PARENT="$WORK_HOME/real_parent"
SYM_PARENT="$WORK_HOME/sym_parent"
mkdir -p "$REAL_PARENT"
if ln -s "$REAL_PARENT" "$SYM_PARENT" 2>/dev/null && [ -L "$SYM_PARENT" ]; then
    set +e
    (
        set -euo pipefail
        TG_PROFILE_FILE="$SYM_PARENT/nested/.zshrc"
{profile_block}
    ) 2>/dev/null
    parent_sym_rc=$?
    set -e
    [ "$parent_sym_rc" -ne 0 ] || {{ echo "FAIL: expected symlinked parent directory to be rejected" >&2; exit 1; }}
    [ ! -e "$REAL_PARENT/nested" ] || {{ echo "FAIL: mkdir ran under symlinked parent directory" >&2; exit 1; }}
else
    set +e
    (
        set -euo pipefail
        [() {{
            if builtin test "$1" = "-L" && builtin test "$2" = "$REAL_PARENT"; then
                return 0
            fi
            builtin [ "$@"
        }}
        TG_PROFILE_FILE="$REAL_PARENT/nested/.zshrc"
{profile_block}
    ) 2>/dev/null
    parent_sym_rc=$?
    set -e
    [ "$parent_sym_rc" -ne 0 ] || {{ echo "FAIL: expected symlinked parent check to fail closed" >&2; exit 1; }}
    [ ! -e "$REAL_PARENT/nested" ] || {{ echo "FAIL: mkdir ran under rejected parent directory" >&2; exit 1; }}
fi

# 14. Override containing spaces and shell metacharacters prints shell-escaped source command
METACHAR_PROFILE="$WORK_HOME/my profile \\$(id) \\`uname\\` \\"x\\".sh"
METACHAR_OUT="$(
    TG_PROFILE_FILE="$METACHAR_PROFILE"
{profile_block}
)"
[ -f "$METACHAR_PROFILE" ] || {{ echo "FAIL: metachar profile not created" >&2; exit 1; }}
expected_meta_source="$(printf 'source %q' "$METACHAR_PROFILE")"
printf '%s' "$METACHAR_OUT" | grep -qF -- "$expected_meta_source" || {{ echo "FAIL: metachar source command not safely escaped: $METACHAR_OUT" >&2; exit 1; }}
if printf '%s' "$METACHAR_OUT" | grep -qF 'source "'; then
    echo "FAIL: activation command still uses unescaped double-quoted path: $METACHAR_OUT" >&2
    exit 1
fi
"""
    bash_env = dict(os.environ)
    if sys.platform == "win32":
        bash_env["MSYS"] = "winsymlinks:nativestrict"
    proc = subprocess.run(
        [bash, "-s"],
        input=bash_script.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        env=bash_env,
        timeout=30,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, (
        f"bash failed (rc={proc.returncode}):\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )


def test_install_sh_fails_before_side_effects_on_invalid_home_or_override(tmp_path: Path) -> None:
    bash = _find_working_bash()
    install_sh = ROOT / "scripts" / "install.sh"

    trap_bin = tmp_path / "trap_bin"
    trap_bin.mkdir()
    curl_marker = tmp_path / "curl_was_called"
    fake_uname = trap_bin / "uname"
    fake_uname.write_text(
        '#!/usr/bin/env bash\nif [ "${1:-}" = "-m" ]; then echo x86_64; else echo Linux; fi\n',
        encoding="utf-8-sig",
    )
    fake_uname.chmod(0o755)
    fake_curl = trap_bin / "curl"
    fake_curl.write_text(
        f"#!/usr/bin/env bash\ntouch '{curl_marker.as_posix()}'\nexit 99\n",
        encoding="utf-8-sig",
    )
    fake_curl.chmod(0o755)

    work_home = tmp_path / "home"
    work_home.mkdir()

    def _run_install_sh(env_overrides: dict[str, str | None]) -> subprocess.CompletedProcess[bytes]:
        env = dict(os.environ)
        env["PATH"] = f"{trap_bin}{os.pathsep}{env.get('PATH', '')}"
        for k in (
            "TG_PROFILE_FILE",
            "TENSOR_GREP_PROFILE_FILE",
            "TG_SHELL_PROFILE",
            "TENSOR_GREP_SHELL_PROFILE",
        ):
            env.pop(k, None)
        for k, v in env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        if "HOME" in env_overrides:
            if env_overrides["HOME"] is None:
                return subprocess.run(
                    [bash, "-c", 'exec env -u HOME bash "$1"', "_", install_sh.as_posix()],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    env=env,
                    timeout=15,
                )
            if env_overrides["HOME"] == "":
                return subprocess.run(
                    [bash, "-c", 'exec env HOME="" bash "$1"', "_", install_sh.as_posix()],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    env=env,
                    timeout=15,
                )
        return subprocess.run(
            [bash, install_sh.as_posix()],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=15,
        )

    for label, env_case in (
        ("unset-home", {"HOME": None}),
        ("empty-home", {"HOME": ""}),
        ("relative-override", {"HOME": work_home.as_posix(), "TG_PROFILE_FILE": "rel/profile"}),
        (
            "traversal-override",
            {"HOME": work_home.as_posix(), "TG_PROFILE_FILE": "/tmp/../etc/profile"},
        ),
    ):
        proc = _run_install_sh(env_case)
        assert proc.returncode != 0, (
            f"{label} unexpectedly succeeded: stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )
        assert b"[1/4] Downloading uv" not in proc.stdout, (
            f"{label} reached step 1 before preflight failed: stdout={proc.stdout!r}"
        )
        assert not curl_marker.exists(), f"{label} invoked curl before preflight failed"
        assert not (work_home / ".tensor-grep").exists(), (
            f"{label} created .tensor-grep before preflight failed"
        )
        assert not (work_home / ".tensor-grep.installing").exists(), (
            f"{label} created .tensor-grep.installing before preflight failed"
        )


def test_docs_contracts_documents_cmd_embedded_quote_limit_and_bridge_preserves_quotes(
    tmp_path: Path,
) -> None:
    contracts = _read_script("docs/CONTRACTS.md")
    assert "tg.cmd" in contracts
    assert "tg.exe" in contracts
    assert "tg.ps1" in contracts
    assert "embedded double quotes" in contracts
    assert "%~1" in contracts

    install_ps1 = _read_script("scripts/install.ps1")
    bridge_match = re.search(
        r"\$cmdArgvBridgeContent\s*=\s*@'\r?\n(.*?)\r?\n'@",
        install_ps1,
        re.DOTALL,
    )
    assert bridge_match is not None
    bridge_path = tmp_path / "tg-cmd-bridge.py"
    bridge_path.write_text(bridge_match.group(1), encoding="ascii")

    site_dir = tmp_path / "site"
    pkg_dir = site_dir / "tensor_grep"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8-sig",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(site_dir)
    env["TG_NATIVE_TG_BINARY"] = str(tmp_path / "missing-tg.exe")
    env["TG_CMD_SHIM_ARGC"] = "4"
    env["TG_CMD_SHIM_ARG_1"] = "search"
    env["TG_CMD_SHIM_ARG_2"] = ""
    env["TG_CMD_SHIM_ARG_3"] = 'a"b'
    env["TG_CMD_SHIM_ARG_4"] = "README.md"

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(bridge_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == ["search", "", 'a"b', "README.md"]


def test_install_sh_accepts_trailing_slash_home_in_preflight(tmp_path: Path) -> None:
    bash = _find_working_bash()
    install_sh = ROOT / "scripts" / "install.sh"

    work_home = tmp_path / "home_slash"
    work_home.mkdir()
    trap_bin = tmp_path / "trap_bin"
    trap_bin.mkdir()
    (trap_bin / "curl").write_text("#!/usr/bin/env bash\nexit 42\n", encoding="utf-8")
    (trap_bin / "curl").chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{trap_bin}{os.pathsep}{env.get('PATH', '')}"
    env["HOME"] = f"{work_home.as_posix()}/"
    env["SHELL"] = "/bin/zsh"
    for k in (
        "TG_PROFILE_FILE",
        "TENSOR_GREP_PROFILE_FILE",
        "TG_SHELL_PROFILE",
        "TENSOR_GREP_SHELL_PROFILE",
    ):
        env.pop(k, None)

    proc = subprocess.run(
        [bash, install_sh.as_posix()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=15,
    )
    # Preflight must pass (reach step 1 banner instead of rejecting trailing-slash HOME)
    assert b"Refusing directory path as shell profile" not in proc.stderr, proc.stderr
    assert b"TENSOR-GREP LINUX/MACOS INSTALLER" in proc.stdout, (
        f"Expected preflight to accept trailing-slash HOME; stderr={proc.stderr!r}"
    )


def test_install_sh_profile_updater_dir_fd_nofollow_mode_and_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import errno as real_errno
    import os as real_os
    import posixpath as _posixpath  # noqa: F401
    import secrets as _secrets  # noqa: F401
    import stat

    content = _read_script("scripts/install.sh")
    py_match = re.search(
        r"<< 'TG_PROFILE_PY'\n(.*?)\nTG_PROFILE_PY",
        content,
        re.DOTALL,
    )
    assert py_match is not None, "Expected TG_PROFILE_PY inline helper in scripts/install.sh"
    helper_code = py_match.group(1)

    # Execute the extracted POSIX dir_fd helper against a simulated VFS supporting
    # O_NOFOLLOW, dir_fd, fstat, fchmod, lstat, and parent-swap injection.
    class _SimStat:
        def __init__(self, mode: int, dev: int, ino: int) -> None:
            self.st_mode = mode
            self.st_dev = dev
            self.st_ino = ino

    class _VfsDir:
        def __init__(self, ino: int, name: str) -> None:
            self.ino = ino
            self.name = name
            self.entries: dict[str, object] = {}

    class _VfsFile:
        def __init__(self, ino: int, mode: int, data: bytes) -> None:
            self.ino = ino
            self.mode = stat.S_IFREG | (mode & 0o7777)
            self.data = data

    class _VfsSymlink:
        def __init__(self, ino: int, target: str) -> None:
            self.ino = ino
            self.target = target

    next_ino = [100]

    def _alloc_ino() -> int:
        next_ino[0] += 1
        return next_ino[0]

    root_dir = _VfsDir(1, "/")
    home_dir = _VfsDir(2, "home")
    alice_dir = _VfsDir(3, "alice")
    sym_parent = _VfsSymlink(4, "/home/alice")
    evil_dir = _VfsDir(5, "evil")
    fresh_dir = _VfsDir(6, "fresh")
    zshrc = _VfsFile(_alloc_ino(), 0o600, b"alias tg='/old/tg'\n")
    alice_dir.entries[".zshrc"] = zshrc
    home_dir.entries["alice"] = alice_dir
    home_dir.entries["sym_alice"] = sym_parent
    home_dir.entries["evil"] = evil_dir
    home_dir.entries["fresh"] = fresh_dir
    root_dir.entries["home"] = home_dir

    open_fds: dict[int, tuple[str, object]] = {}
    next_fd = [10]
    swap_triggered = {"done": False}
    fchmod_calls: list[int] = []
    sim_umask = {"value": 0o022}

    def _resolve_dir_fd(dir_fd: int | None) -> _VfsDir:
        assert dir_fd is not None and dir_fd in open_fds
        kind, obj = open_fds[dir_fd]
        assert kind == "dir" and isinstance(obj, _VfsDir)
        return obj

    def sim_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        nofollow = bool(flags & 0x20000)
        is_dir_req = bool(flags & 0x10000)
        is_creat = bool(flags & os.O_CREAT)
        is_excl = bool(flags & os.O_EXCL)

        if path == "/" and dir_fd is None:
            fd = next_fd[0]
            next_fd[0] += 1
            open_fds[fd] = ("dir", root_dir)
            return fd

        parent = _resolve_dir_fd(dir_fd)
        if path in parent.entries:
            entry = parent.entries[path]
            if isinstance(entry, _VfsSymlink):
                if nofollow:
                    raise OSError(real_errno.ELOOP, "Too many levels of symbolic links", path)
                raise RuntimeError("Unexpected symlink follow")
            if is_creat and is_excl:
                raise FileExistsError(real_errno.EEXIST, "File exists", path)
            if isinstance(entry, _VfsDir):
                fd = next_fd[0]
                next_fd[0] += 1
                open_fds[fd] = ("dir", entry)
                return fd
            if is_dir_req:
                raise NotADirectoryError(real_errno.ENOTDIR, "Not a directory", path)
            assert isinstance(entry, _VfsFile)
            fd = next_fd[0]
            next_fd[0] += 1
            open_fds[fd] = ("file", [entry, bytearray()])
            return fd

        if not is_creat:
            raise FileNotFoundError(real_errno.ENOENT, "No such file", path)

        new_file = _VfsFile(_alloc_ino(), mode & ~sim_umask["value"], b"")
        parent.entries[path] = new_file
        fd = next_fd[0]
        next_fd[0] += 1
        open_fds[fd] = ("file", [new_file, bytearray()])
        return fd

    def sim_mkdir(path: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        parent = _resolve_dir_fd(dir_fd)
        if path in parent.entries:
            raise FileExistsError(real_errno.EEXIST, "File exists", path)
        parent.entries[path] = _VfsDir(_alloc_ino(), path)

    def sim_fstat(fd: int) -> _SimStat:
        kind, obj = open_fds[fd]
        if kind == "dir":
            assert isinstance(obj, _VfsDir)
            return _SimStat(stat.S_IFDIR | 0o755, 1, obj.ino)
        fobj = obj[0]
        assert isinstance(fobj, _VfsFile)
        return _SimStat(fobj.mode, 1, fobj.ino)

    def sim_lstat(path: str, *, dir_fd: int | None = None) -> _SimStat:
        parent = _resolve_dir_fd(dir_fd)
        if path not in parent.entries:
            raise FileNotFoundError(real_errno.ENOENT, "No such file", path)
        entry = parent.entries[path]
        if isinstance(entry, _VfsSymlink):
            return _SimStat(stat.S_IFLNK | 0o777, 1, entry.ino)
        if isinstance(entry, _VfsDir):
            return _SimStat(stat.S_IFDIR | 0o755, 1, entry.ino)
        assert isinstance(entry, _VfsFile)
        return _SimStat(entry.mode, 1, entry.ino)

    def sim_fchmod(fd: int, mode: int) -> None:
        kind, obj = open_fds[fd]
        assert kind == "file"
        fobj = obj[0]
        assert isinstance(fobj, _VfsFile)
        fobj.mode = stat.S_IFREG | (mode & 0o7777)
        fchmod_calls.append(mode & 0o7777)

    class _SimReader:
        def __init__(self, fd: int, data: bytes) -> None:
            self._fd = fd
            self._data = data

        def __enter__(self) -> _SimReader:
            return self

        def __exit__(self, *_a: object) -> None:
            sim_close(self._fd)

        def read(self) -> bytes:
            # Simulate concurrent parent swap right after reading the profile!
            if not swap_triggered["done"]:
                swap_triggered["done"] = True
                home_dir.entries["alice"] = evil_dir
            return self._data

    def sim_fdopen(fd: int, mode: str) -> _SimReader:
        kind, obj = open_fds[fd]
        assert kind == "file" and mode == "rb"
        return _SimReader(fd, obj[0].data)

    def sim_write(fd: int, data: bytes | memoryview) -> int:
        kind, obj = open_fds[fd]
        assert kind == "file"
        b = bytes(data)
        obj[0].data += b
        return len(b)

    def sim_close(fd: int) -> None:
        open_fds.pop(fd, None)

    def sim_replace(
        src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
    ) -> None:
        src_parent = _resolve_dir_fd(src_dir_fd)
        dst_parent = _resolve_dir_fd(dst_dir_fd)
        assert src_parent is dst_parent and src_parent in (alice_dir, fresh_dir)
        dst_parent.entries[dst] = src_parent.entries.pop(src)

    def sim_unlink(path: str, *, dir_fd: int | None = None) -> None:
        parent = _resolve_dir_fd(dir_fd)
        parent.entries.pop(path, None)

    sim_ns: dict[str, object] = {}
    monkeypatch.setenv("TG_PROFILE_TARGET", "/home/alice/.zshrc")
    monkeypatch.setenv("TG_BIN_PATH", "/new/tg")
    monkeypatch.setenv("TG_ALIAS_CMD", "alias tg='echo pwned'")
    monkeypatch.setenv("TG_PATH_LOCAL", 'export PATH="$HOME/.local/bin:$PATH"')
    monkeypatch.setenv("TG_PATH_BIN", 'export PATH="$HOME/bin:$PATH"')

    def sim_rename(
        src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
    ) -> None:
        sim_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    fake_os = type(
        "FakeOs",
        (),
        {
            "environ": real_os.environ,
            "name": "posix",
            "O_RDONLY": 0,
            "O_WRONLY": 1,
            "O_CREAT": real_os.O_CREAT,
            "O_EXCL": real_os.O_EXCL,
            "O_DIRECTORY": 0x10000,
            "O_NOFOLLOW": 0x20000,
            "supports_dir_fd": {sim_open, sim_mkdir, sim_lstat, sim_rename, sim_unlink},
            "rename": staticmethod(sim_rename),
            "open": staticmethod(sim_open),
            "mkdir": staticmethod(sim_mkdir),
            "fstat": staticmethod(sim_fstat),
            "lstat": staticmethod(sim_lstat),
            "fchmod": staticmethod(sim_fchmod),
            "fdopen": staticmethod(sim_fdopen),
            "write": staticmethod(sim_write),
            "fsync": staticmethod(lambda _fd: None),
            "close": staticmethod(sim_close),
            "replace": staticmethod(sim_replace),
            "unlink": staticmethod(sim_unlink),
            "getpid": staticmethod(real_os.getpid),
        },
    )

    # Verify _write_temp_and_replace_posix executes against fake_os with parent-swap + 0o600 mode preserved
    orig_import = builtins.__import__

    def _patched_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "os":
            return fake_os
        return orig_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", _patched_import)
    # Run with open() patched in module globals only if helper defines functions first
    exec(compile(helper_code, "<TG_PROFILE_PY>", "exec"), sim_ns)

    assert swap_triggered["done"] is True
    assert fchmod_calls == [0o600]
    assert ".zshrc" in alice_dir.entries
    assert ".zshrc" not in evil_dir.entries
    updated_file = alice_dir.entries[".zshrc"]
    assert isinstance(updated_file, _VfsFile)
    assert stat.S_IMODE(updated_file.mode) == 0o600
    assert b"alias tg=/new/tg" in updated_file.data
    assert b"pwned" not in updated_file.data
    assert open_fds == {}

    # Also verify symlinked parent is rejected via O_NOFOLLOW (ELOOP) before any write
    monkeypatch.setenv("TG_PROFILE_TARGET", "/home/sym_alice/.zshrc")
    with pytest.raises(OSError) as exc_info:
        exec(compile(helper_code, "<TG_PROFILE_PY>", "exec"), {})
    assert exc_info.value.errno == real_errno.ELOOP
    assert open_fds == {}

    # Also verify new profiles honor umask (e.g., umask 077 -> 0o600) and do not call fchmod
    fchmod_calls.clear()
    sim_umask["value"] = 0o077
    monkeypatch.setenv("TG_PROFILE_TARGET", "/home/fresh/.zshrc")
    exec(compile(helper_code, "<TG_PROFILE_PY>", "exec"), {})
    assert fchmod_calls == [], f"fchmod must not override umask for new profiles: {fchmod_calls}"
    fresh_file = fresh_dir.entries[".zshrc"]
    assert isinstance(fresh_file, _VfsFile)
    assert stat.S_IMODE(fresh_file.mode) == 0o600
    assert open_fds == {}


def test_c6_02_install_sh_render_updated_preserves_compound_commands_and_comments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bash = _find_working_bash()
    content = _read_script("scripts/install.sh")
    py_match = re.search(
        r"<< 'TG_PROFILE_PY'\n(.*?)\nTG_PROFILE_PY",
        content,
        re.DOTALL,
    )
    assert py_match is not None
    helper_code = py_match.group(1)
    render_only_code = helper_code[: helper_code.index("def _write_temp_and_replace_posix")]

    new_bin = (tmp_path / "new_tg").as_posix()
    new_alias = f"alias tg={new_bin}"
    path_local = 'export PATH="$HOME/.local/bin:$PATH"'
    path_bin = 'export PATH="$HOME/bin:$PATH"'
    monkeypatch.setenv("TG_PROFILE_TARGET", "/tmp/unused.rc")
    monkeypatch.setenv("TG_BIN_PATH", new_bin)
    monkeypatch.setenv("TG_ALIAS_CMD", "alias tg='echo pwned'")
    monkeypatch.setenv("TG_PATH_LOCAL", path_local)
    monkeypatch.setenv("TG_PATH_BIN", path_bin)

    ns: dict[str, object] = {}
    exec(compile(render_only_code, "<TG_PROFILE_PY_RENDER>", "exec"), ns)
    render_updated = ns["_render_updated"]
    assert callable(render_updated)

    tail = f"{path_local}\n{path_bin}\n"

    # Simple standalone literal aliases are replaced in-place.
    for orig_line, expected_line in (
        ("alias tg='old'\n", f"{new_alias}\n"),
        ("  alias tg='old'   # keep comment\n", f"{new_alias}   # keep comment\n"),
        ('alias tg="/home/O\'Reilly/tg" # comment\n', f"{new_alias} # comment\n"),
        ('alias tg="\\$HOME/bin/tg"\n', f"{new_alias}\n"),
        ("alias tg='$(echo pwned)'\n", f"{new_alias}\n"),
        ("alias tg=/usr/local/bin/tg\n", f"{new_alias}\n"),
    ):
        updated, flag = render_updated(f"{orig_line}{tail}")
        assert flag is True, f"Expected in-place update for {orig_line!r}"
        assert updated == f"{expected_line}{tail}"
        assert "pwned" not in updated

    # Compound statements, expansions, and comments are preserved 100% verbatim untouched;
    # the clean alias is appended at the end, and re-running is idempotent.
    compound_cases = (
        "alias tg='old'; export EDITOR=vim\n",
        'alias tg="o;ld" && echo ok\n',
        "alias tg=$(command -v old) && export EDITOR=vim\n",
        "alias tg=`command -v old` && export EDITOR=vim\n",
        'alias tg="$(command -v "old tg")" && export EDITOR=vim\n',
        "alias tg=$(echo $(which old) 'a)b') && echo ok\n",
        'alias tg=$(case "$x" in old) echo old;; *) echo other;; esac) && echo tail\n',
        'alias tg="/home/O\'Reilly/tg" && echo ok\n',
        "alias tg=/usr/local/bin/tg || echo fallback\n",
        'alias tg="$HOME/bin/tg"\n',
        "alias tg=foo#bar\n",
        "# alias tg='keep'\n",
    )
    for orig_line in compound_cases:
        updated_1, flag_1 = render_updated(f"{orig_line}{tail}")
        assert flag_1 is False, f"Expected verbatim preservation for {orig_line!r}"
        assert orig_line in updated_1
        assert updated_1.endswith(f"\n# Tensor-Grep Alias\n{new_alias}\n")
        assert updated_1.count(new_alias) == 1

        updated_2, flag_2 = render_updated(updated_1)
        assert flag_2 is True, f"Expected idempotent in-place update on 2nd run for {orig_line!r}"
        assert updated_2 == updated_1
        assert updated_2.count(new_alias) == 1
        assert updated_2.count("# Tensor-Grep Alias") == 1

    # Verify idempotency even when the binary path contains spaces and apostrophes.
    spaced_ns: dict[str, object] = {}
    monkeypatch.setenv("TG_BIN_PATH", "/home/O'Reilly User/.tensor-grep/bin/tg")
    exec(compile(render_only_code, "<TG_PROFILE_PY_SPACED>", "exec"), spaced_ns)
    render_spaced = spaced_ns["_render_updated"]
    assert callable(render_spaced)
    spaced_1, sflag_1 = render_spaced(f"alias tg='old'; export EDITOR=vim\n{tail}")
    assert sflag_1 is False
    spaced_2, sflag_2 = render_spaced(spaced_1)
    assert sflag_2 is True
    assert spaced_2 == spaced_1

    # Live bash -n and bash -c verification on compound and case-in-$(...) lines.
    stub_tg = tmp_path / "new_tg"
    stub_tg.write_text("#!/usr/bin/env bash\necho NEW_TG_OK\n", encoding="utf-8")
    stub_tg.chmod(0o755)

    # bash 3.2 (macOS) cannot parse an unbalanced case pattern inside $( ) at all, so there
    # the user's own line has to use the (pattern) form.
    old_case, any_case = ("(old)", "(*)") if sys.platform == "darwin" else ("old)", "*)")

    for label, orig_line, expected_marker in (
        ("semi_export", "alias tg='old'; export EDITOR=vim\n", "EDITOR=vim"),
        (
            "case_subshell",
            f'alias tg=$(case "$x" in {old_case} echo old;; {any_case} echo other;; esac) && echo tail\n',
            "tail",
        ),
    ):
        rendered_1, flag_r1 = render_updated(f"{orig_line}{tail}")
        assert flag_r1 is False
        rendered_2, flag_r2 = render_updated(rendered_1)
        assert flag_r2 is True
        assert rendered_2 == rendered_1

        rc_file = tmp_path / f"{label}.rc"
        rc_file.write_text(rendered_1, encoding="utf-8")

        syn_proc = subprocess.run(
            [bash, "-n", rc_file.as_posix()],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert syn_proc.returncode == 0, f"bash -n failed for {label}: {syn_proc.stderr}"

        run_proc = subprocess.run(
            [
                bash,
                "--noprofile",
                "--norc",
                "-c",
                (
                    'set -euo pipefail; shopt -s expand_aliases; PATH="/usr/bin:/bin"; x=old; '
                    'source "$1"; printf "EDITOR=%s\\n" "${EDITOR:-}"; '
                    'a=$(alias tg); eval "a=${a#*=}"; printf "ALIAS_VAL=%s\\n" "$a"; eval tg'
                ),
                "_",
                rc_file.as_posix(),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert run_proc.returncode == 0, (
            f"bash -c failed for {label}:\nstdout={run_proc.stdout}\nstderr={run_proc.stderr}"
        )
        assert expected_marker in run_proc.stdout, (
            f"{label} did not preserve side effect {expected_marker!r}: {run_proc.stdout!r}"
        )
        assert f"ALIAS_VAL={new_bin}" in run_proc.stdout, (
            f"{label} alias tg did not resolve to {new_bin!r}: {run_proc.stdout!r}"
        )
        assert "NEW_TG_OK" in run_proc.stdout, f"{label} tg invocation failed: {run_proc.stdout!r}"


def test_c6_02_install_sh_render_updated_mixed_simple_before_compound_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bash = _find_working_bash()
    content = _read_script("scripts/install.sh")
    py_match = re.search(
        r"<< 'TG_PROFILE_PY'\n(.*?)\nTG_PROFILE_PY",
        content,
        re.DOTALL,
    )
    assert py_match is not None
    helper_code = py_match.group(1)
    render_only_code = helper_code[: helper_code.index("def _write_temp_and_replace_posix")]

    stub_tg = tmp_path / "new_tg"
    stub_tg.write_text("#!/usr/bin/env bash\necho NEW_TG_OK\n", encoding="utf-8")
    stub_tg.chmod(0o755)

    new_bin = stub_tg.as_posix()
    new_alias = f"alias tg={new_bin}"
    path_local = 'export PATH="$HOME/.local/bin:$PATH"'
    path_bin = 'export PATH="$HOME/bin:$PATH"'
    monkeypatch.setenv("TG_PROFILE_TARGET", "/tmp/unused.rc")
    monkeypatch.setenv("TG_BIN_PATH", new_bin)
    monkeypatch.setenv("TG_ALIAS_CMD", "alias tg='echo pwned'")
    monkeypatch.setenv("TG_PATH_LOCAL", path_local)
    monkeypatch.setenv("TG_PATH_BIN", path_bin)

    ns: dict[str, object] = {}
    exec(compile(render_only_code, "<TG_PROFILE_PY_RENDER_MIXED>", "exec"), ns)
    render_updated = ns["_render_updated"]
    assert callable(render_updated)

    mixed_profile = "alias tg='/old/simple'\nalias tg=$(printf /usr/bin/false)\n"
    rendered_1, flag_1 = render_updated(mixed_profile)
    assert flag_1 is False
    assert "alias tg=$(printf /usr/bin/false)\n" in rendered_1
    assert f"\n# Tensor-Grep Alias\n{new_alias}\n" in rendered_1

    rendered_2, flag_2 = render_updated(rendered_1)
    assert flag_2 is True
    assert rendered_2 == rendered_1
    assert rendered_2.count("# Tensor-Grep Alias") == 1

    rc_file = tmp_path / "mixed.rc"
    rc_file.write_text(rendered_1, encoding="utf-8")

    syn_proc = subprocess.run(
        [bash, "-n", rc_file.as_posix()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert syn_proc.returncode == 0, f"bash -n failed: {syn_proc.stderr}"

    run_proc = subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-c",
            (
                'set -euo pipefail; shopt -s expand_aliases; PATH="/usr/bin:/bin"; '
                'source "$1"; a=$(alias tg); eval "a=${a#*=}"; '
                'printf "FINAL_ALIAS=%s\\n" "$a"; eval tg'
            ),
            "_",
            rc_file.as_posix(),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run_proc.returncode == 0, (
        f"bash -c failed:\nstdout={run_proc.stdout}\nstderr={run_proc.stderr}"
    )
    assert f"FINAL_ALIAS={new_bin}" in run_proc.stdout, (
        f"FINAL_ALIAS did not resolve to {new_bin!r}: {run_proc.stdout!r}"
    )
    assert "NEW_TG_OK" in run_proc.stdout, f"tg invocation failed: {run_proc.stdout!r}"


def test_c6_23_install_sh_alias_works_with_spaces_and_apostrophes_in_home() -> None:
    bash = _find_working_bash()
    content = _read_script("scripts/install.sh")
    normalize_fn = _extract_sh_function(content, "normalize_home_dir")
    validate_fn = _extract_sh_function(content, "validate_profile_path")
    ancestors_fn = _extract_sh_function(content, "validate_profile_ancestors")
    resolve_fn = _extract_sh_function(content, "resolve_shell_profile")
    profile_block_match = re.search(
        r"^# 6\. Add Alias and PATH wiring to User Profile\n(.*?)\n"
        r'echo "=========================================================="',
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert profile_block_match is not None
    profile_block = profile_block_match.group(1)

    py_dir = Path(sys.executable).resolve().parent.as_posix()
    bash_script = f"""
set -euo pipefail
shopt -s expand_aliases
export PATH="{py_dir}:$PATH"
{normalize_fn}
{validate_fn}
{ancestors_fn}
{resolve_fn}

WORK_ROOT="$(mktemp -d)"
trap 'rm -rf "$WORK_ROOT"' EXIT

for label in "A User" "O'Reilly User"; do
    HOME="$WORK_ROOT/$label"
    INSTALL_DIR="$HOME/.tensor-grep"
    mkdir -p "$INSTALL_DIR/bin" "$HOME/.local/bin" "$HOME/bin"
    printf '#!/usr/bin/env bash\\nprintf "TG_ALIAS_OK:%%s\\\\n" "$*"\\n' > "$INSTALL_DIR/bin/tg"
    chmod +x "$INSTALL_DIR/bin/tg"
    cp "$INSTALL_DIR/bin/tg" "$HOME/.local/bin/tg"
    cp "$INSTALL_DIR/bin/tg" "$HOME/bin/tg"
    INSTALLED_SHIMS=("$HOME/.local/bin/tg" "$HOME/bin/tg")
    SHELL="/bin/bash"
    TG_ALIAS_CMD="alias tg='echo pwned'"
    export TG_ALIAS_CMD
    TG_SHELL_PROFILE=""
    TENSOR_GREP_SHELL_PROFILE=""
    TG_PROFILE_FILE=""
    TENSOR_GREP_PROFILE_FILE=""

    (
{profile_block}
    )

    # Invoke ONLY through the alias by excluding ~/.local/bin and ~/bin from PATH.
    out="$(
        env PATH="/usr/bin:/bin" bash --noprofile --norc -s << EOF_INVOKE
set -euo pipefail
shopt -s expand_aliases
source "$HOME/.bashrc"
tg hello world
EOF_INVOKE
    )"
    if [ "$out" != "TG_ALIAS_OK:hello world" ]; then
        echo "FAIL [$label]: expected 'TG_ALIAS_OK:hello world', got '$out'" >&2
        exit 1
    fi
done
"""
    proc = subprocess.run(
        [bash, "--noprofile", "--norc", "-s"],
        input=bash_script.replace("\r\n", "\n").encode("utf-8"),
        capture_output=True,
        timeout=30,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, (
        f"bash failed (rc={proc.returncode}):\nstdout={stdout}\nstderr={stderr}"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell and cmd.exe")
@pytest.mark.parametrize("profile_name", ["José", "José & Co"], ids=["jose", "jose-and-co"])
def test_c6_22_install_ps1_launchers_preserve_non_ascii_userprofile_paths(
    tmp_path: Path,
    profile_name: str,
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install_ps1_path = ROOT / "scripts" / "install.ps1"
    install_ps1 = _read_script("scripts/install.ps1")

    user_profile = tmp_path / profile_name
    install_dir = user_profile / ".tensor-grep"
    staging_frontdoor_dir = install_dir / "bin"
    venv_scripts_dir = install_dir / ".venv" / "Scripts"
    local_shim_dir = user_profile / ".local" / "bin"
    home_shim_dir = user_profile / "bin"
    for d in (staging_frontdoor_dir, venv_scripts_dir, local_shim_dir, home_shim_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Seed real Python launcher inside José\.tensor-grep\.venv so launchers actually execute.
    shutil.copy2(sys.executable, venv_scripts_dir / "python.exe")
    pyvenv_cfg = Path(sys.executable).resolve().parent.parent / "pyvenv.cfg"
    if pyvenv_cfg.is_file():
        shutil.copy2(pyvenv_cfg, install_dir / ".venv" / "pyvenv.cfg")

    pkg_dir = install_dir / ".venv" / "Lib" / "site-packages" / "tensor_grep"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'exe': sys.executable, 'argv': sys.argv[1:], "
        "'sidecar': os.environ.get('TG_SIDECAR_PYTHON')}))\n",
        encoding="utf-8-sig",
    )

    frontdoor_templates = install_ps1[
        install_ps1.index("$frontdoorCmdContent = (") : install_ps1.index(
            "Commit-StagedManagedInstall `"
        )
    ]
    frontdoor_templates = frontdoor_templates[: frontdoor_templates.index("Set-Location -Path")]

    cmd_shim_match = re.search(
        r"^[ \t]*\$cmdShimContent\s*=\s*\(.*?^[ \t]*\)",
        install_ps1,
        re.MULTILINE | re.DOTALL,
    )
    ps1_shim_match = re.search(
        r'^[ \t]*\$ps1ShimContent\s*=\s*@"\r?\n.*?\r?\n"@',
        install_ps1,
        re.MULTILINE | re.DOTALL,
    )
    rel_calc_match = re.search(
        r"^[ \t]*\$shimRelToInstall\s*=.*?$",
        install_ps1,
        re.MULTILINE,
    )
    cmd_write_match = re.search(
        r"^[ \t]*Write-[A-Za-z0-9]+File\s+-Path\s+\$cmdShimPath\s+-Value\s+\$cmdShimContent",
        install_ps1,
        re.MULTILINE,
    )
    ps1_write_match = re.search(
        r"^[ \t]*Write-[A-Za-z0-9]+File\s+-Path\s+\$ps1ShimPath\s+-Value\s+\$ps1ShimContent",
        install_ps1,
        re.MULTILINE,
    )
    bash_write_match = re.search(
        r"^[ \t]*Write-BashFile\s+-Path\s+\$bashShimPath\s+-Value\s+\$frontdoorBashContent",
        install_ps1,
        re.MULTILINE,
    )
    assert cmd_shim_match and ps1_shim_match
    assert cmd_write_match and ps1_write_match and bash_write_match

    rel_calc_line = rel_calc_match.group(0) if rel_calc_match else ""
    harness = tmp_path / "gen_launchers.ps1"
    harness.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{install_ps1_path}', [ref]$null, [ref]$null)
$fns = $ast.FindAll({{
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in @('Convert-ToMsysPath', 'Convert-ToWslPath', 'Write-AsciiFile', 'Write-Utf8NoBomFile', 'Write-BashFile')
}}, $true)
foreach ($fn in $fns) {{ . ([scriptblock]::Create($fn.Extent.Text)) }}

$env:USERPROFILE = '{user_profile}'
$installDir = '{install_dir}'
$frontdoorDir = Join-Path $installDir 'bin'
$stagingFrontdoorDir = $frontdoorDir
$nativeFrontdoorPath = Join-Path $frontdoorDir 'tg.exe'
$nativeFrontdoorRequestedFlavor = 'cpu'
$nativeFrontdoorFlavor = 'cpu'
$frontdoorCmdPath = Join-Path $frontdoorDir 'tg.cmd'
$frontdoorPs1Path = Join-Path $frontdoorDir 'tg.ps1'
$frontdoorBashPath = Join-Path $frontdoorDir 'tg'
$frontdoorArgBridgePath = Join-Path $frontdoorDir 'tg-cmd-bridge.py'
$stagingFrontdoorCmdPath = $frontdoorCmdPath
$stagingFrontdoorPs1Path = $frontdoorPs1Path
$stagingFrontdoorBashPath = $frontdoorBashPath
$stagingFrontdoorArgBridgePath = $frontdoorArgBridgePath
$msysInstallDir = Convert-ToMsysPath $installDir
$wslInstallDir = Convert-ToWslPath $installDir

{frontdoor_templates}

$shimDirs = @('{local_shim_dir}', '{home_shim_dir}')
foreach ($shimDir in $shimDirs) {{
    $cmdShimPath = Join-Path $shimDir 'tg.cmd'
    $ps1ShimPath = Join-Path $shimDir 'tg.ps1'
    $bashShimPath = Join-Path $shimDir 'tg'
    {rel_calc_line}
    {cmd_shim_match.group(0)}
    {ps1_shim_match.group(0)}
    {cmd_write_match.group(0)}
    {ps1_write_match.group(0)}
    {bash_write_match.group(0)}
}}
""",
        encoding="utf-8-sig",
    )
    gen_proc = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert gen_proc.returncode == 0, f"pwsh failed:\n{gen_proc.stdout}\n{gen_proc.stderr}"

    for cmd_file in (
        staging_frontdoor_dir / "tg.cmd",
        local_shim_dir / "tg.cmd",
        home_shim_dir / "tg.cmd",
    ):
        raw = cmd_file.read_bytes()
        text = raw.decode("ascii")
        assert "Jos?" not in text, f"ASCII-mangled path in {cmd_file}: {text}"
        assert "%~dp0" in text, f"Expected %~dp0 relative path in {cmd_file}: {text}"
        assert 'set "TG_SIDECAR_PYTHON=%~dp0' in text
        assert 'set "TG_NATIVE_TG_BINARY=%~dp0' in text
        assert 'set "TG_CMD_BRIDGE=%~dp0' in text

    for bash_file in (
        staging_frontdoor_dir / "tg",
        local_shim_dir / "tg",
        home_shim_dir / "tg",
    ):
        raw = bash_file.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw
        text = raw.decode("utf-8")
        assert "Jos?" not in text, f"ASCII-mangled path in {bash_file}: {text}"
        assert f"{profile_name}/.tensor-grep" in text, (
            f"Missing Unicode path in {bash_file}: {text}"
        )

    env = dict(os.environ)
    env["TG_NATIVE_TG_BINARY"] = str(tmp_path / "missing-tg.exe")

    for cmd_file in (
        staging_frontdoor_dir / "tg.cmd",
        local_shim_dir / "tg.cmd",
        home_shim_dir / "tg.cmd",
    ):
        proc = subprocess.run(
            f'cmd.exe /d /c ""{cmd_file}" search hello"',
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        assert proc.returncode == 0, (
            f"{cmd_file} failed (rc={proc.returncode}): stdout={proc.stdout} stderr={proc.stderr}"
        )
        payload = json.loads(proc.stdout.strip())
        assert payload["argv"] == ["search", "hello"]
        assert Path(payload["exe"]).resolve() == (venv_scripts_dir / "python.exe").resolve()
        assert Path(payload["sidecar"]).resolve() == (venv_scripts_dir / "python.exe").resolve()

    ps_shells = [pwsh]
    win_ps = shutil.which("powershell")
    if win_ps and Path(win_ps).resolve() != Path(pwsh).resolve():
        ps_shells.append(win_ps)

    for shell_bin in ps_shells:
        for ps1_file in (
            staging_frontdoor_dir / "tg.ps1",
            local_shim_dir / "tg.ps1",
            home_shim_dir / "tg.ps1",
        ):
            proc = subprocess.run(
                [
                    shell_bin,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps1_file),
                    "search",
                    "hello",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            assert proc.returncode == 0, (
                f"{shell_bin} failed on {ps1_file} (rc={proc.returncode}): "
                f"stdout={proc.stdout} stderr={proc.stderr}"
            )
            payload = json.loads(proc.stdout.strip())
            assert payload["argv"] == ["search", "hello"]
            assert Path(payload["exe"]).resolve() == (venv_scripts_dir / "python.exe").resolve()
