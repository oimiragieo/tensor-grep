"""The language of `tg run` without --lang, for the Python front door."""

from __future__ import annotations

import json
import os

from tensor_grep.backends.ast_backend import _AST_EXTENSION_LANGUAGES

_PYTHON_SUFFIXES = frozenset({".py", ".py3", ".pyi", ".pyw", ".bzl"})
_ASSUMED_PYTHON_NOTE = (
    "note: no --lang given, so files were read as Python; --lang selects another language."
)


def _run_language(path: str | None) -> tuple[str, bool]:
    """The language of `tg run` without --lang, as native tg decides it: a single file's own,
    else Python. The flag says that Python was only assumed."""
    if path and os.path.isfile(path):
        suffix = os.path.splitext(path)[1].lower()
        if suffix in _PYTHON_SUFFIXES:
            return "python", False
        if suffix in _AST_EXTENSION_LANGUAGES:
            return _AST_EXTENSION_LANGUAGES[suffix], False
    return "python", True


def _found_no_edit(rewrite_json: str) -> bool:
    payload = json.loads(rewrite_json)
    plan = payload.get("plan", payload)
    return not payload.get("error") and not plan.get("edits")
