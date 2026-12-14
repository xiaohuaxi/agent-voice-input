"""Pure-stdlib TOML parser adapter backed by vendored ``py_zerokit.toml`` (tomli 2.4.1)."""
from __future__ import annotations

import re
from typing import Any

from ._vendor.py_zerokit import toml as _zerokit_toml


class TomlParseError(ValueError):
    """Raised when TOML syntax is invalid (translated to ``ConfigError`` by ``config.parse_toml``)."""


_INT_RE = re.compile(r"^[+-]?(?:0|[1-9](?:_?[0-9])*)$")


def loads(text: str) -> dict[str, Any]:
    """Parse a TOML document string (stripping an optional UTF-8 BOM)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        return _zerokit_toml.loads(text)
    except (_zerokit_toml.TOMLDecodeError, ValueError, RecursionError) as exc:
        raise TomlParseError(str(exc)) from None


_parse_simple_toml = loads

__all__ = ["TomlParseError", "loads", "_parse_simple_toml", "_INT_RE"]
