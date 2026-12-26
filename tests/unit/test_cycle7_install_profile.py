from __future__ import annotations

import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read_install_sh() -> str:
    return (ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")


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


def _load_render_updated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Callable[[str], tuple[str, bool]], str, str]:
    content = _read_install_sh()
    py_match = re.search(
        r"<< 'TG_PROFILE_PY'\n(.*?)\nTG_PROFILE_PY",
        content,
        re.DOTALL,
    )
    assert py_match is not None, "Expected TG_PROFILE_PY inline helper in scripts/install.sh"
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
    exec(compile(render_only_code, "<TG_PROFILE_PY_RENDER_C7>", "exec"), ns)
    render_updated = ns["_render_updated"]
    assert callable(render_updated)
    return render_updated, new_bin, new_alias  # type: ignore[return-value]


def test_c7_06_preserves_heredoc_alias_examples_and_appends_real_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    tail = 'export PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\n'

    profile = "cat <<'EOF'\nalias tg=example\nEOF\n"
    updated_1, flag_1 = render_updated(f"{profile}{tail}")

    assert flag_1 is False
    assert profile in updated_1
    assert updated_1.endswith(f"\n# Tensor-Grep Alias\n{new_alias}\n")
    assert updated_1.count(new_alias) == 1

    updated_2, flag_2 = render_updated(updated_1)
    assert flag_2 is True
    assert updated_2 == updated_1
    assert profile in updated_2


def test_c7_06_heredoc_delimiters_multiple_heredocs_and_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    tail = 'export PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\n'

    heredoc_variants = (
        "cat <<-EOF\n\talias tg=example\n\tEOF\n",
        'cat <<"END"\nalias tg=example\nEND\n',
        "cat <<\\DELIM\nalias tg=example\nDELIM\n",
        "cat <<'E'O\"F\"\nalias tg=example\nEOF\n",
        "cat <<FIRST <<SECOND\nalias tg=1\nFIRST\nalias tg=2\nSECOND\n",
        "cat <<OUTER\n<<INNER\nalias tg=nested_ignored\nOUTER\n",
        'cat <<""\nalias tg=empty_delim\n\n',
        "cat <<EOF \\\n| cat\nalias tg=after_cont\nEOF\n",
        'cat <<EOF "line1\nline2"\nalias tg=after_mq\nEOF\n',
        "cat <<$'EOF'\nalias tg=example\nEOF\n",
        "cat <<$'E\\tF'\nalias tg=example\nE\tF\n",
        "cat <<EO\\\nF\nalias tg=example\nEOF\n",
        "cat <<\\\nEOF\nalias tg=example\nEOF\n",
    )
    for snippet in heredoc_variants:
        updated, flag = render_updated(f"{snippet}{tail}")
        assert flag is False, f"Expected alias_updated=False for {snippet!r}"
        assert snippet in updated, f"Heredoc modified for {snippet!r}: {updated!r}"
        assert f"\n# Tensor-Grep Alias\n{new_alias}\n" in updated

    # Heredoc containing PATH export example must not suppress appending the real PATH exports.
    heredoc_with_path = (
        'cat <<\'EOF\'\nexport PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\nEOF\n'
    )
    updated_path, flag_path = render_updated(heredoc_with_path)
    assert flag_path is False
    assert heredoc_with_path in updated_path
    assert updated_path.count('export PATH="$HOME/.local/bin:$PATH"') == 2
    assert updated_path.count('export PATH="$HOME/bin:$PATH"') == 2

    # Commented or quoted PATH exports must NOT suppress appending the real PATH exports.
    fake_path_cases = (
        '# export PATH="$HOME/.local/bin:$PATH"\n# export PATH="$HOME/bin:$PATH"\n',
        'echo ok # export PATH="$HOME/.local/bin:$PATH"\n',
        "printf '%s\\n' 'export PATH=\"$HOME/.local/bin:$PATH\"'\n",
        'echo "export PATH=\\"$HOME/.local/bin:$PATH\\""\n',
        'echo export PATH="$HOME/.local/bin:$PATH"\n',
    )
    for snippet in fake_path_cases:
        updated_fp, flag_fp = render_updated(snippet)
        assert flag_fp is False
        assert snippet in updated_fp
        assert '\nexport PATH="$HOME/.local/bin:$PATH"\n' in updated_fp, (
            f"Fake PATH suppressed real export for {snippet!r}: {updated_fp!r}"
        )
        assert updated_fp.endswith('export PATH="$HOME/bin:$PATH"\n')

    # Control: active export PATH with leading whitespace, semicolon, or trailing comment IS recognized.
    active_path_cases = (
        '  export PATH="$HOME/.local/bin:$PATH" # keep\nexport PATH="$HOME/bin:$PATH"\n',
        'true; export PATH="$HOME/.local/bin:$PATH"; export PATH="$HOME/bin:$PATH"\n',
    )
    for snippet in active_path_cases:
        updated_ap, _ = render_updated(snippet)
        assert updated_ap.count('export PATH="$HOME/.local/bin:$PATH"') == 1
        assert updated_ap.count('export PATH="$HOME/bin:$PATH"') == 1

    # Controls: here-string (<<<), commented <<EOF, and quoted "cat <<EOF" do NOT start heredocs.
    control_cases = (
        "cat <<< \"hello\"\nalias tg='old'\n",
        "# cat <<EOF\nalias tg='old'\n",
        "echo \"cat <<EOF\"\nalias tg='old'\n",
        "echo 'cat <<EOF'\nalias tg='old'\n",
        "x='trailing\\'\nalias tg='old'\n",
    )
    for control in control_cases:
        updated_ctrl, flag_ctrl = render_updated(f"{control}{tail}")
        assert flag_ctrl is True, f"Expected in-place update for control {control!r}"
        assert new_alias in updated_ctrl
        assert "alias tg='old'" not in updated_ctrl

    # Active alias with inline comment containing <<EOF updates in-place and does not start heredoc.
    inline_cmt = "alias tg='old' # cat <<EOF\nalias tg='old2'\n"
    updated_ic, flag_ic = render_updated(f"{inline_cmt}{tail}")
    assert flag_ic is True
    assert updated_ic == f"{new_alias} # cat <<EOF\n{new_alias}\n{tail}"


def test_c7_06_preserves_multiline_quotes_and_line_continuations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    tail = 'export PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\n'

    multiline_cases = (
        "banner='\nalias tg=example\n'\n",
        'msg="\nalias tg=example\n"\n',
        'escaped_dq="\\"prefix\nalias tg=example\n"\n',
        "ansi=$'\\'\nalias tg=example\n'\n",
        "sq_backslash='trailing\\\\\nalias tg=example\n'\n",
        "echo ok \\\nalias tg=example\n",
        "echo ok \\\\\\\nalias tg=example\n",
        "out=`echo ok\nalias tg=example\n`\n",
        "out=`echo \\`still_in_bt\nalias tg=example\n`\n",
        'msg="`echo ok\nalias tg=example\n`"\n',
    )
    for snippet in multiline_cases:
        updated, flag = render_updated(f"{snippet}{tail}")
        assert flag is False, f"Expected alias_updated=False for {snippet!r}"
        assert snippet in updated, f"Snippet was modified: {snippet!r} -> {updated!r}"
        assert updated.endswith(f"\n# Tensor-Grep Alias\n{new_alias}\n")

    # Control: even trailing backslashes do NOT continue the line, so next line updates in-place.
    even_bs = "echo ok \\\\\nalias tg='old'\n"
    updated_even, flag_even = render_updated(f"{even_bs}{tail}")
    assert flag_even is True
    assert updated_even == f"echo ok \\\\\n{new_alias}\n{tail}"


def test_c7_06_control_arms_active_alias_with_heredoc_and_live_bash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bash = _find_working_bash()
    render_updated, new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    tail = 'export PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\n'

    # Active alias before heredoc: updates active line, preserves heredoc, no duplicate append.
    before_heredoc = "alias tg='old'\ncat <<'EOF'\nalias tg=example\nEOF\n"
    updated_before, flag_before = render_updated(f"{before_heredoc}{tail}")
    assert flag_before is True
    assert updated_before == f"{new_alias}\ncat <<'EOF'\nalias tg=example\nEOF\n{tail}"
    assert "# Tensor-Grep Alias" not in updated_before

    # Active alias after heredoc (including $'EOF' and line-continued <<EO\ + F): updates in-place.
    for after_heredoc in (
        "cat <<'EOF'\nalias tg=example\nEOF\nalias tg='old'\n",
        "cat <<$'EOF'\nalias tg=example\nEOF\nalias tg='old'\n",
        "cat <<EO\\\nF\nalias tg=example\nEOF\nalias tg='old'\n",
        "out=`echo ok\nalias tg=example\n`\nalias tg='old'\n",
    ):
        updated_after, flag_after = render_updated(f"{after_heredoc}{tail}")
        assert flag_after is True, f"Scanner stayed pending/stuck for {after_heredoc!r}"
        expected_after = after_heredoc.replace("alias tg='old'", new_alias) + tail
        assert updated_after == expected_after

    # Controls: arithmetic $((...)) left-shifts are NOT heredocs (including nested parens and $((...)) ).
    for arith_profile in (
        "alias tg='/old/first'\nmask=$((1 << 2))\nalias tg='/old/last'\n",
        "alias tg='/old/first'\nmask=$(( (1 << 2) + 1 ))\nalias tg='/old/last'\n",
        "alias tg='/old/first'\nmask=$(( (1 << 2)))\nalias tg='/old/last'\n",
        "alias tg='/old/first'\nmask=$((1 + $((2 << 1))))\nalias tg='/old/last'\n",
        "alias tg='/old/first'\nmask=$((\n  1 << 2\n))\nalias tg='/old/last'\n",
    ):
        updated_ar, flag_ar = render_updated(f"{arith_profile}{tail}")
        assert flag_ar is True, f"Arithmetic << wrongly treated as heredoc in {arith_profile!r}"
        assert "/old/first" not in updated_ar
        assert "/old/last" not in updated_ar
        assert updated_ar.count(new_alias) == 2

    # Live bash -n and bash -c verification for arithmetic shift between aliases.
    arith_rc = tmp_path / "arith_c7.rc"
    arith_rendered, arith_flag = render_updated(
        "alias tg='/old/first'\nmask=$((1 << 2))\nalias tg='/old/last'\n"
    )
    assert arith_flag is True
    arith_rc.write_text(arith_rendered, encoding="utf-8")
    arith_syn = subprocess.run(
        [bash, "-n", arith_rc.as_posix()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert arith_syn.returncode == 0, f"bash -n failed on arith rc: {arith_syn.stderr}"
    arith_run = subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-c",
            (
                'set -euo pipefail; shopt -s expand_aliases; PATH="/usr/bin:/bin"; '
                'source "$1"; a=$(alias tg); eval "a=${a#*=}"; '
                'printf "MASK=%s ALIAS_VAL=%s\\n" "$mask" "$a"; eval tg'
            ),
            "_",
            arith_rc.as_posix(),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert arith_run.returncode == 0, (
        f"bash -c failed on arith rc:\nstdout={arith_run.stdout}\nstderr={arith_run.stderr}"
    )
    assert "MASK=4 " in arith_run.stdout
    assert f"ALIAS_VAL={new_bin}" in arith_run.stdout
    assert "NEW_TG_OK" in arith_run.stdout

    # Live bash -n and bash -c verification on rendered profile with heredoc + multiline + cont.
    mixed_doc = (
        "cat <<'EOF' >/dev/null\n"
        "alias tg=example\n"
        "EOF\n"
        "banner='\n"
        "alias tg=banner_example\n"
        "'\n"
        "true \\\n"
        "alias tg=continued_arg\n"
    )
    rendered_live, flag_live = render_updated(mixed_doc)
    assert flag_live is False
    assert mixed_doc in rendered_live

    rc_file = tmp_path / "profile_c7.rc"
    rc_file.write_text(rendered_live, encoding="utf-8")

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
                'printf "ALIAS_VAL=%s\\n" "$a"; eval tg'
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
    assert f"ALIAS_VAL={new_bin}" in run_proc.stdout
    assert "NEW_TG_OK" in run_proc.stdout


def test_c7_06_install_sh_pure_lf_and_line_budget() -> None:
    raw = (ROOT / "scripts" / "install.sh").read_bytes()
    assert b"\r" not in raw
    line_count = len(raw.decode("utf-8").splitlines())
    assert line_count <= 1500, f"scripts/install.sh exceeded 1500 lines: {line_count}"
