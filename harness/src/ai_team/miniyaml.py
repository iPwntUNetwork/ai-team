"""A deliberately small YAML reader.

The harness only needs YAML for its layered configuration and for task
frontmatter.  Shipping a vendored parser keeps the harness dependency free
and ensures it works on machines without PyYAML.

Supported subset:

* block mappings and block sequences (including sequences of mappings)
* inline lists and inline mappings
* scalars: strings, quoted strings, ints, floats, booleans, null
* comments starting with ``#`` when preceded by whitespace
* ``${ENV_VAR}`` syntax is preserved as ordinary text (expanded by config)

Unsupported (and rejected by the task linter anyway): anchors, aliases,
multi-document streams, tags, block scalars.
"""

from __future__ import annotations

import ast
from typing import Any


class MiniYamlError(ValueError):
    pass


def load(text: str) -> Any:
    lines = _tokenize(text)
    if not lines:
        return {}
    value, index = _parse_block(lines, 0, lines[0][0])
    if index != len(lines):
        indent, content = lines[index]
        raise MiniYamlError(f"unexpected content at indentation {indent}: {content!r}")
    return value


def _tokenize(text: str) -> list[tuple[int, str]]:
    tokens: list[tuple[int, str]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        raw = raw.rstrip("\r")
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise MiniYamlError(f"line {lineno}: tabs are not allowed for indentation")
        stripped = raw.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(stripped)
        content = _strip_comment(stripped).rstrip()
        if not content:
            continue
        tokens.append((indent, content))
    return tokens


def _strip_comment(line: str) -> str:
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote == '"':
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _parse_block(lines: list[tuple[int, str]], index: int, indent: int):
    if index >= len(lines):
        return None, index
    actual_indent, content = lines[index]
    if actual_indent != indent:
        raise MiniYamlError(
            f"bad indentation: expected {indent}, got {actual_indent} near {content!r}"
        )
    if _is_sequence_item(content):
        return _parse_sequence(lines, index, indent)
    return _parse_mapping(lines, index, indent)


def _is_sequence_item(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _parse_mapping(lines: list[tuple[int, str]], index: int, indent: int):
    result: dict[str, Any] = {}
    while index < len(lines):
        actual_indent, content = lines[index]
        if actual_indent < indent:
            break
        if actual_indent > indent:
            raise MiniYamlError(f"bad indentation near {content!r}")
        if _is_sequence_item(content):
            break
        key, rest = _split_key(content)
        if key in result:
            raise MiniYamlError(f"duplicate key {key!r}")
        index += 1
        if rest == "":
            if index < len(lines) and lines[index][0] > indent:
                value, index = _parse_block(lines, index, lines[index][0])
            else:
                value = None
        else:
            value = _parse_scalar(rest)
        result[key] = value
    return result, index


def _parse_sequence(lines: list[tuple[int, str]], index: int, indent: int):
    result: list[Any] = []
    while index < len(lines):
        actual_indent, content = lines[index]
        if actual_indent < indent:
            break
        if actual_indent > indent:
            raise MiniYamlError(f"bad indentation near {content!r}")
        if not _is_sequence_item(content):
            break
        rest = content[1:].strip()
        index += 1
        if rest == "":
            if index < len(lines) and lines[index][0] > indent:
                value, index = _parse_block(lines, index, lines[index][0])
            else:
                value = None
            result.append(value)
            continue

        if _looks_like_mapping(rest):
            continuation_indent = indent + 2
            if index < len(lines) and lines[index][0] > indent:
                continuation_indent = lines[index][0]
            sub = [(continuation_indent, rest)]
            while index < len(lines) and lines[index][0] > indent:
                sub.append(lines[index])
                index += 1
            value, consumed = _parse_block(sub, 0, continuation_indent)
            if consumed != len(sub):
                raise MiniYamlError(f"could not parse sequence mapping near {rest!r}")
            result.append(value)
            continue

        result.append(_parse_scalar(rest))
    return result, index


def _split_key(content: str) -> tuple[str, str]:
    quote: str | None = None
    for i, ch in enumerate(content):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == ":":
            if i + 1 == len(content) or content[i + 1].isspace():
                key = content[:i].strip()
                if not key:
                    raise MiniYamlError(f"empty mapping key in {content!r}")
                return key, content[i + 1 :].strip()
    raise MiniYamlError(f"expected 'key: value' near {content!r}")


def _looks_like_mapping(content: str) -> bool:
    try:
        _split_key(content)
    except MiniYamlError:
        return False
    return True


def _parse_scalar(text: str) -> Any:
    text = text.strip()
    if text == "":
        return None
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_inline(inner)]
    if text.startswith("{") and text.endswith("}"):
        inner = text[1:-1].strip()
        if not inner:
            return {}
        result: dict[str, Any] = {}
        for part in _split_inline(inner):
            key, rest = _split_key(part)
            result[key] = _parse_scalar(rest)
        return result
    if text[0] in ("'", '"'):
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError) as exc:
            raise MiniYamlError(f"invalid quoted string {text!r}") from exc
        return value
    lowered = text.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if lowered in ("null", "~"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def _split_inline(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    depth = 0
    for ch in text:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts
