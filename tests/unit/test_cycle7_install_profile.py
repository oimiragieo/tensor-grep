from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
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
        "cat <<< \"hello\"\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "# cat <<EOF\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "echo \"cat <<EOF\"\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "echo 'cat <<EOF'\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "x='trailing\\'\nalias tg='/old/.tensor-grep/bin/tg'\n",
    )
    for control in control_cases:
        updated_ctrl, flag_ctrl = render_updated(f"{control}{tail}")
        assert flag_ctrl is True, f"Expected in-place update for control {control!r}"
        assert new_alias in updated_ctrl
        assert "alias tg='/old/.tensor-grep/bin/tg'" not in updated_ctrl

    # Active alias with inline comment containing <<EOF updates in-place and does not start heredoc.
    inline_cmt = (
        "alias tg='/old/.tensor-grep/bin/tg' # cat <<EOF\nalias tg='/old2/.tensor-grep/bin/tg'\n"
    )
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
    even_bs = "echo ok \\\\\nalias tg='/old/.tensor-grep/bin/tg'\n"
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
    before_heredoc = "alias tg='/old/.tensor-grep/bin/tg'\ncat <<'EOF'\nalias tg=example\nEOF\n"
    updated_before, flag_before = render_updated(f"{before_heredoc}{tail}")
    assert flag_before is True
    assert updated_before == f"{new_alias}\ncat <<'EOF'\nalias tg=example\nEOF\n{tail}"
    assert "# Tensor-Grep Alias" not in updated_before

    # Active alias after heredoc (including $'EOF' and line-continued <<EO\ + F): updates in-place.
    for after_heredoc in (
        "cat <<'EOF'\nalias tg=example\nEOF\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "cat <<$'EOF'\nalias tg=example\nEOF\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "cat <<EO\\\nF\nalias tg=example\nEOF\nalias tg='/old/.tensor-grep/bin/tg'\n",
        "out=`echo ok\nalias tg=example\n`\nalias tg='/old/.tensor-grep/bin/tg'\n",
    ):
        updated_after, flag_after = render_updated(f"{after_heredoc}{tail}")
        assert flag_after is True, f"Scanner stayed pending/stuck for {after_heredoc!r}"
        expected_after = (
            after_heredoc.replace("alias tg='/old/.tensor-grep/bin/tg'", new_alias) + tail
        )
        assert updated_after == expected_after

    # Controls: arithmetic $((...)) left-shifts are NOT heredocs (including nested parens and $((...)) ).
    for arith_profile in (
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$((1 << 2))\nalias tg='/old-last/.tensor-grep/bin/tg'\n",
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$(( (1 << 2) + 1 ))\nalias tg='/old-last/.tensor-grep/bin/tg'\n",
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$(( (1 << 2)))\nalias tg='/old-last/.tensor-grep/bin/tg'\n",
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$((1 + $((2 << 1))))\nalias tg='/old-last/.tensor-grep/bin/tg'\n",
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$((\n  1 << 2\n))\nalias tg='/old-last/.tensor-grep/bin/tg'\n",
    ):
        updated_ar, flag_ar = render_updated(f"{arith_profile}{tail}")
        assert flag_ar is True, f"Arithmetic << wrongly treated as heredoc in {arith_profile!r}"
        assert "/old-first/.tensor-grep/bin/tg" not in updated_ar
        assert "/old-last/.tensor-grep/bin/tg" not in updated_ar
        assert updated_ar.count(new_alias) == 2

    # Live bash -n and bash -c verification for arithmetic shift between aliases.
    arith_rc = tmp_path / "arith_c7.rc"
    arith_rendered, arith_flag = render_updated(
        "alias tg='/old-first/.tensor-grep/bin/tg'\nmask=$((1 << 2))\nalias tg='/old-last/.tensor-grep/bin/tg'\n"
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


_TAIL = 'export PATH="$HOME/.local/bin:$PATH"\nexport PATH="$HOME/bin:$PATH"\n'
_OLD = "alias tg='/home/u/.tensor-grep/bin/tg'"


@pytest.mark.parametrize(
    "own",
    (
        "alias tg='terragrunt'\n",
        'alias tg="terragrunt"\n',
        "alias tg=terragrunt\n",
        "alias tg=/usr/local/bin/tg\n",
        "alias tg='sudo /home/u/.tensor-grep/bin/tg'\n",
        "alias tg=$(command -v terragrunt)\n",
        "alias ll='ls -l' tg=terragrunt\n",
        'tg() { terragrunt "$@"; }\n',
        "tg ()\n{\n  terragrunt\n}\n",
        "function tg { terragrunt; }\n",
        "function tg() { terragrunt; }\n",
        "if true; then\n  alias tg=terragrunt\nfi\n",
        "true && alias tg=terragrunt\n",
        "alias tg='/usr/bin/env FOO=1 /home/u/.tensor-grep/bin/tg'\n",
        "alias tg='/usr/bin/nice -n 10 /home/u/.tensor-grep/bin/tg'\n",
        "alias tg='/usr/bin/nice $HOME/.tensor-grep/bin/tg'\n",
        "alias tg='/usr/bin/nice \"${HOME}/.tensor-grep/bin/tg\"'\n",
        "alias tg='/usr/bin/nice ~/.tensor-grep/bin/tg'\n",
        "alias tg=\"'/usr/bin/env' /home/u/.tensor-grep/bin/tg\"\n",
        "alias ll='ls;ls' tg=terragrunt\n",
        'alias ll="a \\" b;c" tg=terragrunt\n',
    ),
)
def test_install_sh_keeps_your_own_tg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    render_updated, _new_bin, _new_alias = _load_render_updated(tmp_path, monkeypatch)
    updated, flag = render_updated(own + _TAIL)
    assert (updated, flag) == (own + _TAIL, None)
    assert render_updated(updated) == (updated, None)


@pytest.mark.parametrize(
    "mention",
    (
        "cat <<EOF\ntg() { :; }\nEOF\n",
        "# tg() { :; }\n# alias tg=terragrunt\n",
        "echo 'alias tg=x; tg() { :; }'\n",
        'x="\nfunction tg { :; }\n"\n',
        "echo alias tg=x\n",
        "alias k='echo --var tg=1'\n",
        'alias k="echo tg=1" j=2\n',
        "tgx() { :; }\nfunction tg-x { :; }\nalias tgx=ls\nunalias tg\n",
    ),
)
def test_install_sh_adds_alias_when_tg_is_only_mentioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mention: str
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    updated, flag = render_updated(mention + _TAIL)
    assert flag is False
    assert updated == f"{mention}{_TAIL}\n# Tensor-Grep Alias\n{new_alias}\n"


@pytest.mark.parametrize(
    "old",
    (
        _OLD,
        "alias tg='/home/u/.tensor-grep/.venv/bin/tg'",
        'alias tg="/home/u/.tensor-grep/bin/tg"',
        "alias tg=/home/u/.tensor-grep/bin/tg",
        "alias tg='/home/A User/.tensor-grep/bin/tg'",
        "alias tg=" + shlex.quote(shlex.quote("/home/O'Reilly U/.tensor-grep/bin/tg")),
    ),
)
def test_install_sh_replaces_only_its_own_alias_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    for before, after in (("x=1\n", "\n" + _TAIL), ("if true; then\n  ", " # mine\nfi\n" + _TAIL)):
        updated, flag = render_updated(before + old + after)
        assert (updated, flag) == (before + new_alias + after, True)
        assert render_updated(updated) == (updated, True)


def test_install_sh_old_line_beside_your_own_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    # The flag is None only when the user's definition is the one the shell would run.
    for before, after, expected in (
        ("alias tg=terragrunt\n", "", True),
        ("", "alias tg=terragrunt\n", None),
        ("tg() { :; }\n", "", True),
        ("", "tg() { :; }\n", None),
        ("", "function tg { :; }\n", True),
    ):
        updated, flag = render_updated(f"{before}{_OLD}\n{after}{_TAIL}")
        assert (updated, flag) == (f"{before}{new_alias}\n{after}{_TAIL}", expected)
        assert render_updated(updated) == (updated, expected)


def test_install_sh_keeps_crlf_and_missing_final_newline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    render_updated, _new_bin, new_alias = _load_render_updated(tmp_path, monkeypatch)
    crlf_tail = _TAIL.replace("\n", "\r\n")
    own = "alias tg=terragrunt\r\n" + crlf_tail
    assert render_updated(own) == (own, None)
    assert render_updated(f"{_OLD}\r\n{crlf_tail}") == (f"{new_alias}\r\n{crlf_tail}", True)
    assert render_updated(_TAIL + _OLD) == (_TAIL + new_alias, True)
    assert render_updated(_TAIL + "alias tg=terragrunt") == (_TAIL + "alias tg=terragrunt", None)
    updated, _flag = render_updated("x=1")
    assert updated == f"x=1\n# Tensor-Grep Alias\n{new_alias}\n{_TAIL}"
    assert render_updated(updated) == (updated, True)


def test_install_sh_warns_once_and_leaves_the_file_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    helper = re.search(r"<< 'TG_PROFILE_PY'\n(.*?)\nTG_PROFILE_PY", _read_install_sh(), re.DOTALL)
    assert helper is not None
    profile = tmp_path.resolve() / ".bashrc"
    own = ("alias tg=terragrunt\n" + _TAIL).encode()
    profile.write_bytes(own)
    monkeypatch.setenv("TG_PROFILE_TARGET", str(profile))
    monkeypatch.setenv("TG_BIN_PATH", "/home/A User/.tensor-grep/bin/tg")
    monkeypatch.setenv("TG_PATH_LOCAL", _TAIL.splitlines()[0])
    monkeypatch.setenv("TG_PATH_BIN", _TAIL.splitlines()[1])

    exec(compile(helper.group(1), "<TG_PROFILE_PY>", "exec"), {})

    out, err = capsys.readouterr()
    assert profile.read_bytes() == own
    assert out.splitlines() == ["2", "'/home/A User/.tensor-grep/bin/tg'"]
    assert err == (
        f"WARNING: your own tg definition in {profile} was left as it is and may run instead of "
        "the new tg. Remove it from that file to use the new tg, or run "
        "'/home/A User/.tensor-grep/bin/tg' directly.\n"
    )


def test_install_sh_reads_a_very_long_alias_line_quickly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    render_updated, _new_bin, _new_alias = _load_render_updated(tmp_path, monkeypatch)
    started = time.monotonic()
    for line in ("alias " + "a='x y' " * 20000, "alias " + "a" * 100000 + " '"):
        render_updated(line + "\n")
    assert time.monotonic() - started < 10


_USER_FORMS = ("alias tg='echo USER'\n", "tg() { echo USER; }\n", "function tg { echo USER; }\n")


@pytest.mark.parametrize("order", ("alone", "ours_first", "ours_last"))
@pytest.mark.parametrize("own", _USER_FORMS, ids=("alias", "paren", "function"))
def test_install_sh_status_matches_the_tg_a_live_bash_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, order: str
) -> None:
    bash = _find_working_bash()
    render_updated, _new_bin, _new_alias = _load_render_updated(tmp_path, monkeypatch)
    ours = "alias tg=/old/.tensor-grep/bin/tg\n"
    profile = {"alone": own, "ours_first": ours + own, "ours_last": own + ours}[order]
    updated, flag = render_updated(profile)
    rc_file = tmp_path / "live.rc"
    rc_file.write_text(updated, encoding="utf-8", newline="\n")

    proc = subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-c",
            'shopt -s expand_aliases; PATH=/usr/bin:/bin; source "$1"; eval tg',
            "_",
            rc_file.as_posix(),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": tmp_path.as_posix()},
        timeout=20,
    )

    winner = proc.stdout.strip()
    assert winner in ("USER", "NEW_TG_OK"), proc.stderr
    assert (flag is None) == (winner == "USER"), (winner, flag)


@pytest.mark.parametrize(
    "rest,code", [("true", 1), ("exit 7", 7), ("INSTALL_DONE=1", 0)], ids=("early", "error", "done")
)
def test_install_sh_reports_success_only_at_its_end(rest: str, code: int) -> None:
    # A download that was cut off, or a syntax error on Bash 3.2, ends the script with status 0.
    script = _read_install_sh()
    on_exit = re.search(r"^restore_original_dir\(\) \{\n.*?^\}\n", script, re.DOTALL | re.MULTILINE)
    assert on_exit is not None
    assert script.rstrip().splitlines()[-1].endswith("; INSTALL_DONE=1")
    lines = (
        "set -e",
        'ORIGINAL_DIR="$(pwd)"',
        on_exit.group(0),
        "trap restore_original_dir EXIT",
        rest,
    )
    env = {name: value for name, value in os.environ.items() if name != "INSTALL_DONE"}
    proc = subprocess.run(
        [_find_working_bash(), "--noprofile", "--norc"],
        input="\n".join(lines).encode(),
        capture_output=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == code, proc.stderr
    assert (b"stopped before it was finished" in proc.stderr) == (code == 1)


@pytest.mark.parametrize("args,code", [((), 1), (("--help",), 0)], ids=("cut_off", "help"))
def test_install_sh_cut_off_near_its_start_is_an_error(args: tuple[str, ...], code: int) -> None:
    script = _read_install_sh()
    start = script[: script.index("\nnormalize_home_dir() {")]
    proc = subprocess.run(
        [_find_working_bash(), "--noprofile", "--norc", "-s", "--", *args],
        input=start.encode(),
        capture_output=True,
        env={**os.environ, "INSTALL_DONE": "1"},
        timeout=20,
    )
    assert proc.returncode == code, proc.stderr


def test_install_sh_has_no_here_document_inside_a_command_substitution() -> None:
    # Bash 3.2, which macOS still ships, misreads quotes there and stops in the middle of an install.
    inside = re.compile(r"\$\((?:[^\n)]*\\?\n)?(?:[^\n]*\\\n)*[^\n)]*<<")
    assert inside.search("X=\"$(\n    A=1 \\\n    python - << 'PY'\n")
    assert inside.search(_read_install_sh()) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the Bash 3.2 of macOS")
def test_install_sh_parses_with_the_bash_of_macos() -> None:
    bash = Path("/bin/bash")
    if not bash.is_file():
        pytest.skip("/bin/bash is missing")
    proc = subprocess.run(
        [str(bash), "-n", str(ROOT / "scripts" / "install.sh")],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (proc.returncode, proc.stderr) == (0, "")


def test_c7_06_install_sh_pure_lf_and_line_budget() -> None:
    raw = (ROOT / "scripts" / "install.sh").read_bytes()
    assert b"\r" not in raw
    line_count = len(raw.decode("utf-8").splitlines())
    assert line_count <= 1500, f"scripts/install.sh exceeded 1500 lines: {line_count}"
