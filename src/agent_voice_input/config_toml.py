"""Pure-stdlib Python 3.10 fallback TOML parser (zero intra-package dependencies)."""
from __future__ import annotations

import math
import re
from typing import Any


class TomlParseError(ValueError):
    """Raised when TOML syntax is invalid (translated to ``ConfigError`` by ``config.parse_toml``)."""


_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9](?:_?[0-9])*)$")
_HEX_INT_RE = re.compile(r"^0x[0-9a-fA-F](?:_?[0-9a-fA-F])*$")
_FLOAT_RE = re.compile(
    r"^[+-]?(?:0|[1-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[eE][+-]?[0-9](?:_?[0-9])*)$"
)


def _toml_lineno(src: str, pos: int) -> int:
    return src.count("\n", 0, max(0, min(pos, len(src)))) + 1


def _is_disallowed_toml_ctrl(ch: str) -> bool:
    code = ord(ch)
    return (code < 0x20 and ch != "\t") or code == 0x7F


def _decode_unicode_scalar(hex_part: str, expected_len: int, lineno: int) -> str:
    if len(hex_part) != expected_len or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
        raise TomlParseError(f"line {lineno}: invalid Unicode escape")
    cp = int(hex_part, 16)
    if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
        raise TomlParseError(f"line {lineno}: invalid Unicode scalar U+{cp:04X}")
    return chr(cp)


_TOML_BASIC_ESCAPES: dict[str, str] = {
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "f": "\f",
    "r": "\r",
    '"': '"',
    "\\": "\\",
}


def _parse_toml_basic_string(src: str, pos: int, lineno: int) -> tuple[str, int]:
    """Parse single-line double-quoted string starting at ``pos`` (pointing to opening ``"``)."""
    i = pos + 1
    out: list[str] = []
    while i < len(src):
        ch = src[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch in "\r\n":
            raise TomlParseError(f"line {lineno}: unterminated string literal")
        if ch == "\\":
            esc_lineno = _toml_lineno(src, i)
            i += 1
            if i >= len(src) or src[i] in "\r\n":
                raise TomlParseError(f"line {esc_lineno}: unterminated escape sequence")
            esc = src[i]
            if esc in _TOML_BASIC_ESCAPES:
                out.append(_TOML_BASIC_ESCAPES[esc])
                i += 1
            elif esc == "u":
                out.append(_decode_unicode_scalar(src[i + 1 : i + 5], 4, esc_lineno))
                i += 5
            elif esc == "U":
                out.append(_decode_unicode_scalar(src[i + 1 : i + 9], 8, esc_lineno))
                i += 9
            else:
                raise TomlParseError(f"line {esc_lineno}: unsupported escape \\{esc}")
            continue
        if _is_disallowed_toml_ctrl(ch):
            raise TomlParseError(f"line {_toml_lineno(src, i)}: unescaped control character in string")
        out.append(ch)
        i += 1
    raise TomlParseError(f"line {lineno}: unterminated double-quoted string")


def _parse_toml_multiline_basic_string(src: str, pos: int, lineno: int) -> tuple[str, int]:
    """Parse TOML v1.0 multiline basic string ``\"\"\"...\"\"\"`` starting at ``pos``."""
    i = pos + 3
    n = len(src)
    if src.startswith("\r\n", i):
        i += 2
    elif i < n and src[i] == "\n":
        i += 1
    out: list[str] = []
    while i < n:
        if src.startswith('"""', i):
            qcount = 3
            while i + qcount < n and src[i + qcount] == '"':
                qcount += 1
            if qcount >= 6:
                raise TomlParseError(
                    f"line {_toml_lineno(src, i)}: too many consecutive quotes in multiline string"
                )
            out.append('"' * (qcount - 3))
            return "".join(out), i + qcount
        ch = src[i]
        if ch == "\\":
            # TOML line-ending backslash trims trailing whitespace + newline(s)
            j = i + 1
            while j < n and src[j] in " \t":
                j += 1
            if j < n and (src[j] == "\n" or src.startswith("\r\n", j)):
                i = j
                while i < n:
                    if src.startswith("\r\n", i):
                        i += 2
                    elif src[i] in " \t\n":
                        i += 1
                    else:
                        break
                continue
            esc_lineno = _toml_lineno(src, i)
            i += 1
            if i >= n:
                raise TomlParseError(f"line {esc_lineno}: unterminated escape sequence")
            esc = src[i]
            if esc in _TOML_BASIC_ESCAPES:
                out.append(_TOML_BASIC_ESCAPES[esc])
                i += 1
            elif esc == "u":
                out.append(_decode_unicode_scalar(src[i + 1 : i + 5], 4, esc_lineno))
                i += 5
            elif esc == "U":
                out.append(_decode_unicode_scalar(src[i + 1 : i + 9], 8, esc_lineno))
                i += 9
            else:
                raise TomlParseError(f"line {esc_lineno}: unsupported escape \\{esc}")
            continue
        if src.startswith("\r\n", i):
            out.append("\n")
            i += 2
            continue
        if ch == "\n":
            out.append("\n")
            i += 1
            continue
        if _is_disallowed_toml_ctrl(ch):
            raise TomlParseError(f"line {_toml_lineno(src, i)}: unescaped control character in string")
        out.append(ch)
        i += 1
    raise TomlParseError(f"line {lineno}: unterminated multiline double-quoted string")


def _parse_toml_literal_string(src: str, pos: int, lineno: int) -> tuple[str, int]:
    """Parse single-line literal string ``'...'`` starting at ``pos``."""
    i = pos + 1
    while i < len(src):
        ch = src[i]
        if ch == "'":
            return src[pos + 1 : i], i + 1
        if ch in "\r\n":
            raise TomlParseError(f"line {lineno}: unterminated single-quoted string")
        if _is_disallowed_toml_ctrl(ch):
            raise TomlParseError(f"line {_toml_lineno(src, i)}: control character in literal string")
        i += 1
    raise TomlParseError(f"line {lineno}: unterminated single-quoted string")


def _parse_toml_multiline_literal_string(src: str, pos: int, lineno: int) -> tuple[str, int]:
    """Parse TOML v1.0 multiline literal string ``'''...'''`` starting at ``pos``."""
    i = pos + 3
    n = len(src)
    if src.startswith("\r\n", i):
        i += 2
    elif i < n and src[i] == "\n":
        i += 1
    out: list[str] = []
    while i < n:
        if src.startswith("'''", i):
            qcount = 3
            while i + qcount < n and src[i + qcount] == "'":
                qcount += 1
            if qcount >= 6:
                raise TomlParseError(
                    f"line {_toml_lineno(src, i)}: too many consecutive quotes in multiline literal string"
                )
            out.append("'" * (qcount - 3))
            return "".join(out), i + qcount
        ch = src[i]
        if src.startswith("\r\n", i):
            out.append("\n")
            i += 2
            continue
        if ch == "\n":
            out.append("\n")
            i += 1
            continue
        if _is_disallowed_toml_ctrl(ch):
            raise TomlParseError(f"line {_toml_lineno(src, i)}: control character in literal string")
        out.append(ch)
        i += 1
    raise TomlParseError(f"line {lineno}: unterminated multiline single-quoted string")


def _skip_toml_inline_ws_and_comment(src: str, pos: int) -> int:
    n = len(src)
    while pos < n and src[pos] in " \t":
        pos += 1
    if pos < n and src[pos] == "#":
        pos += 1
        while pos < n:
            if src.startswith("\r\n", pos) or src[pos] == "\n":
                break
            if _is_disallowed_toml_ctrl(src[pos]):
                raise TomlParseError(f"line {_toml_lineno(src, pos)}: disallowed control character")
            pos += 1
    return pos


def _skip_toml_ws_and_comments(src: str, pos: int) -> int:
    n = len(src)
    while pos < n:
        ch = src[pos]
        if ch in " \t\n":
            pos += 1
            continue
        if ch == "\r":
            if src.startswith("\r\n", pos):
                pos += 2
                continue
            raise TomlParseError(f"line {_toml_lineno(src, pos)}: disallowed control character")
        if ch == "#":
            pos = _skip_toml_inline_ws_and_comment(src, pos)
            continue
        break
    return pos


def _expect_toml_eol_or_eof(src: str, pos: int) -> int:
    pos = _skip_toml_inline_ws_and_comment(src, pos)
    n = len(src)
    if pos >= n:
        return pos
    if src.startswith("\r\n", pos):
        return pos + 2
    if src[pos] == "\n":
        return pos + 1
    line_end = src.find("\n", pos)
    if line_end == -1:
        raw_rem = src[pos:]
    elif line_end > pos and src[line_end - 1] == "\r":
        raw_rem = src[pos : line_end - 1]
    else:
        raw_rem = src[pos:line_end]
    if any(_is_disallowed_toml_ctrl(c) for c in raw_rem):
        raise TomlParseError(f"line {_toml_lineno(src, pos)}: disallowed control character")
    rem = raw_rem.strip()
    raise TomlParseError(f"line {_toml_lineno(src, pos)}: unexpected trailing tokens {rem!r}")


def _parse_toml_key_path(raw_key: str, lineno: int) -> list[str]:
    s = raw_key.strip()
    if not s:
        raise TomlParseError(f"line {lineno}: empty key")
    parts: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            raise TomlParseError(f"line {lineno}: trailing dot in key {raw_key!r}")
        if s[i] == '"':
            if s.startswith('"""', i):
                raise TomlParseError(f"line {lineno}: multiline string not allowed in key")
            seg, i = _parse_toml_basic_string(s, i, lineno)
            parts.append(seg)
        elif s[i] == "'":
            if s.startswith("'''", i):
                raise TomlParseError(f"line {lineno}: multiline string not allowed in key")
            seg, i = _parse_toml_literal_string(s, i, lineno)
            parts.append(seg)
        else:
            start = i
            while i < n and s[i] not in ". \t":
                i += 1
            seg = s[start:i]
            if not _BARE_KEY_RE.match(seg):
                raise TomlParseError(f"line {lineno}: invalid key segment {seg!r}")
            parts.append(seg)
        while i < n and s[i] in " \t":
            i += 1
        if i < n:
            if s[i] != ".":
                raise TomlParseError(f"line {lineno}: unexpected character {s[i]!r} in key")
            i += 1
            if i >= n:
                raise TomlParseError(f"line {lineno}: trailing dot in key {raw_key!r}")
    return parts


def _toml_type_tag(val: Any) -> str:
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    if isinstance(val, str):
        return "str"
    if isinstance(val, list):
        return "array"
    return type(val).__name__


def _parse_toml_value(src: str, pos: int) -> tuple[Any, int]:
    pos = _skip_toml_ws_and_comments(src, pos)
    n = len(src)
    lineno = _toml_lineno(src, pos)
    if pos >= n:
        raise TomlParseError(f"line {lineno}: missing value")
    ch = src[pos]
    if ch == '"':
        if src.startswith('"""', pos):
            return _parse_toml_multiline_basic_string(src, pos, lineno)
        return _parse_toml_basic_string(src, pos, lineno)
    if ch == "'":
        if src.startswith("'''", pos):
            return _parse_toml_multiline_literal_string(src, pos, lineno)
        return _parse_toml_literal_string(src, pos, lineno)
    if ch == "[":
        arr_lineno = lineno
        i = pos + 1
        items: list[Any] = []
        elem_tag: str | None = None
        while True:
            i = _skip_toml_ws_and_comments(src, i)
            if i >= n:
                raise TomlParseError(f"line {arr_lineno}: unterminated array")
            if src[i] == "]":
                return items, i + 1
            elem_lineno = _toml_lineno(src, i)
            val, i = _parse_toml_value(src, i)
            vtag = _toml_type_tag(val)
            if elem_tag is None:
                elem_tag = vtag
            elif elem_tag != vtag:
                raise TomlParseError(
                    f"line {elem_lineno}: heterogeneous array types ({elem_tag} vs {vtag})"
                )
            items.append(val)
            i = _skip_toml_ws_and_comments(src, i)
            if i >= n:
                raise TomlParseError(f"line {arr_lineno}: unterminated array")
            if src[i] == ",":
                i += 1
                continue
            if src[i] == "]":
                return items, i + 1
            raise TomlParseError(f"line {_toml_lineno(src, i)}: expected ',' or ']' in array")
    start = pos
    while pos < n and src[pos] not in " \t\r\n,]#":
        if _is_disallowed_toml_ctrl(src[pos]):
            raise TomlParseError(f"line {_toml_lineno(src, pos)}: disallowed control character")
        pos += 1
    tok = src[start:pos]
    if tok == "true":
        return True, pos
    if tok == "false":
        return False, pos
    if _INT_RE.match(tok):
        return int(tok.replace("_", ""), 10), pos
    if _HEX_INT_RE.match(tok):
        return int(tok.replace("_", ""), 16), pos
    if _FLOAT_RE.match(tok):
        fval = float(tok.replace("_", ""))
        if not math.isfinite(fval):
            raise TomlParseError(f"line {lineno}: non-finite float value {tok!r}")
        return fval, pos
    raise TomlParseError(f"line {lineno}: invalid TOML value {tok!r}")


def _scan_toml_single_line_delim(src: str, pos: int, target: str) -> int:
    """Find unquoted single-line ``target`` char before EOL/comment, validating control chars."""
    n = len(src)
    in_single = False
    in_double = False
    escaped = False
    i = pos
    while i < n:
        ch = src[i]
        if ch == "\n" or src.startswith("\r\n", i):
            return -1
        if _is_disallowed_toml_ctrl(ch):
            raise TomlParseError(f"line {_toml_lineno(src, i)}: disallowed control character")
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == "#":
                return -1
            if ch == target:
                return i
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
        i += 1
    return -1


def _parse_simple_toml(text: str) -> dict[str, Any]:
    """Pure-stdlib TOML parser for Python 3.10 fallback (supports multiline strings, arrays, & [[array.of.tables]])."""
    if text.startswith("\ufeff"):
        text = text[1:]
    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root
    explicit_tables: set[tuple[str, ...]] = set()
    array_of_tables_ids: set[int] = set()

    pos = 0
    n = len(text)
    while True:
        pos = _skip_toml_ws_and_comments(text, pos)
        if pos >= n:
            break
        lineno = _toml_lineno(text, pos)

        if text[pos] == "[":
            if text.startswith("[[", pos):
                close_idx = _scan_toml_single_line_delim(text, pos + 2, "]")
                if close_idx == -1 or close_idx + 1 >= n or text[close_idx + 1] != "]":
                    line_end = text.find("\n", pos)
                    snippet = (text[pos:] if line_end == -1 else text[pos:line_end]).rstrip("\r").strip()
                    raise TomlParseError(f"line {lineno}: invalid array-of-tables header {snippet!r}")
                header_body = text[pos + 2 : close_idx].strip()
                path_parts = _parse_toml_key_path(header_body, lineno)
                pos = _expect_toml_eol_or_eof(text, close_idx + 2)
                path_tuple = tuple(path_parts)
                if path_tuple in explicit_tables:
                    raise TomlParseError(
                        f"line {lineno}: cannot redefine table [{header_body}] as array of tables"
                    )
                node = root
                for part in path_parts[:-1]:
                    existing = node.get(part)
                    if existing is None:
                        nxt_aot: dict[str, Any] = {}
                        node[part] = nxt_aot
                        node = nxt_aot
                    elif isinstance(existing, dict):
                        node = existing
                    elif isinstance(existing, list) and id(existing) in array_of_tables_ids:
                        node = existing[-1]
                    else:
                        raise TomlParseError(
                            f"line {lineno}: cannot traverse non-table key {part!r} in [[{header_body}]]"
                        )
                leaf_key = path_parts[-1]
                leaf_existing = node.get(leaf_key)
                if leaf_existing is None:
                    arr_list: list[dict[str, Any]] = []
                    array_of_tables_ids.add(id(arr_list))
                    node[leaf_key] = arr_list
                elif isinstance(leaf_existing, list) and id(leaf_existing) in array_of_tables_ids:
                    arr_list = leaf_existing
                else:
                    raise TomlParseError(
                        f"line {lineno}: cannot redefine key {leaf_key!r} as array of tables"
                    )
                for p_ex in list(explicit_tables):
                    if len(p_ex) > len(path_tuple) and p_ex[: len(path_tuple)] == path_tuple:
                        explicit_tables.discard(p_ex)
                new_elem: dict[str, Any] = {}
                arr_list.append(new_elem)
                current_table = new_elem
                continue

            close_idx = _scan_toml_single_line_delim(text, pos + 1, "]")
            if close_idx == -1:
                line_end = text.find("\n", pos)
                snippet = (text[pos:] if line_end == -1 else text[pos:line_end]).rstrip("\r").strip()
                raise TomlParseError(f"line {lineno}: invalid table header {snippet!r}")
            header_body = text[pos + 1 : close_idx].strip()
            path_parts = _parse_toml_key_path(header_body, lineno)
            pos = _expect_toml_eol_or_eof(text, close_idx + 1)
            path_tuple = tuple(path_parts)
            if path_tuple in explicit_tables:
                raise TomlParseError(f"line {lineno}: duplicate table [{header_body}]")
            node = root
            for idx_p, part in enumerate(path_parts):
                existing = node.get(part)
                if existing is None:
                    nxt: dict[str, Any] = {}
                    node[part] = nxt
                    node = nxt
                elif isinstance(existing, dict):
                    node = existing
                elif (
                    idx_p < len(path_parts) - 1
                    and isinstance(existing, list)
                    and id(existing) in array_of_tables_ids
                ):
                    node = existing[-1]
                else:
                    raise TomlParseError(
                        f"line {lineno}: cannot redefine key {part!r} as table"
                    )
            explicit_tables.add(path_tuple)
            current_table = node
            continue

        eq_pos = _scan_toml_single_line_delim(text, pos, "=")
        if eq_pos == -1:
            # Ensure control chars on the rest of the malformed line are still caught
            line_end = text.find("\n", pos)
            rest = text[pos:] if line_end == -1 else text[pos:line_end]
            if rest.endswith("\r"):
                rest = rest[:-1]
            for off, ch in enumerate(rest):
                if ch == "#":
                    _skip_toml_inline_ws_and_comment(text, pos + off)
                    break
                if _is_disallowed_toml_ctrl(ch):
                    raise TomlParseError(f"line {_toml_lineno(text, pos + off)}: disallowed control character")
            raise TomlParseError(f"line {lineno}: expected 'key = value'")

        key_parts = _parse_toml_key_path(text[pos:eq_pos], lineno)
        vpos = eq_pos + 1
        while vpos < n and text[vpos] in " \t":
            vpos += 1
        if vpos >= n or text[vpos] in "\r\n#":
            if vpos < n and text[vpos] == "#":
                _skip_toml_inline_ws_and_comment(text, vpos)
            elif vpos < n and text[vpos] == "\r" and not text.startswith("\r\n", vpos):
                raise TomlParseError(f"line {lineno}: disallowed control character")
            raise TomlParseError(f"line {lineno}: missing value after '='")

        val, end_pos = _parse_toml_value(text, vpos)
        pos = _expect_toml_eol_or_eof(text, end_pos)

        target = current_table
        for part in key_parts[:-1]:
            existing = target.get(part)
            if existing is None:
                sub: dict[str, Any] = {}
                target[part] = sub
                target = sub
            elif isinstance(existing, dict):
                target = existing
            else:
                raise TomlParseError(f"line {lineno}: key conflict at {part!r}")
        leaf = key_parts[-1]
        if leaf in target:
            raise TomlParseError(f"line {lineno}: duplicate key {leaf!r}")
        target[leaf] = val

    return root
