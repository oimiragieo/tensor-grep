"""Confinement-checked helpers for AST resident worker diagnostics."""

from __future__ import annotations

import json
from pathlib import Path

from tensor_grep.io import confined

_MAX_WORKER_PORT_FILE_BYTES = 4096


def read_resident_worker_port(root: Path, port_file: Path) -> int:
    """Read and validate the resident AST worker TCP port from a confined endpoint file."""
    raw = confined.read_confined(root, port_file, _MAX_WORKER_PORT_FILE_BYTES)
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("invalid worker port file") from None
    if not text:
        raise ValueError("invalid worker port file")

    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError("invalid worker port file") from None
        if not isinstance(data, dict):
            raise ValueError("invalid worker port file")
        raw_port = data.get("port")
        if type(raw_port) is int and 1 <= raw_port <= 65535:
            return int(raw_port)
        raise ValueError("invalid worker port")

    if not (text.isascii() and text.isdigit()):
        raise ValueError("invalid worker port")
    port = int(text)
    if not (1 <= port <= 65535):
        raise ValueError("invalid worker port")
    return port
