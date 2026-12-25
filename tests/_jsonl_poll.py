"""Byte-safe JSONL polling helper for live subprocess log tests."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_jsonl_polling(path: Path) -> list[dict[str, Any]]:
    """Read complete newline-terminated JSONL records while a live subprocess may still append.

    Truncates raw bytes at the last ``b"\\n"`` before UTF-8 decoding so a partially flushed
    trailing line (including one split mid-multibyte UTF-8 sequence) is safely ignored
    without raising ``UnicodeDecodeError`` or ``JSONDecodeError``. Complete lines that are
    genuinely malformed still raise immediately.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    nl_idx = raw.rfind(b"\n")
    if nl_idx < 0:
        return []
    text = raw[:nl_idx].decode("utf-8")
    out: list[dict[str, Any]] = []
    for raw_ln in text.split("\n"):
        ln = raw_ln[:-1] if raw_ln.endswith("\r") else raw_ln
        s = ln.strip(" \t")
        if s:
            out.append(json.loads(s))
    return out
