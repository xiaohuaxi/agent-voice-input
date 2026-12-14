"""Consistent TOML 1.1.0 parser backed by bundled tomli 2.4.1 across Python 3.9+."""

from __future__ import annotations

from ._tomli import TOMLDecodeError, load, loads

TOML_SPEC: str = "1.1.0"

__all__ = [
    "TOMLDecodeError",
    "TOML_SPEC",
    "load",
    "loads",
]
