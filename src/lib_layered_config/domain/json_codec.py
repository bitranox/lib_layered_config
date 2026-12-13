"""JSON with pydantic-core, under one set of rules on every interpreter.

pydantic-core (``pydantic_core.from_json`` and ``to_json``) reads and writes JSON on every build,
the free-threaded ones included. This module puts the library's rules around it, so a
configuration loads, is refused, and is written the same way everywhere:

- Reading: ``NaN`` and ``Infinity``, a number that overflows to infinity (``1e400``), a lone
  surrogate escape and nesting deeper than 1024 levels are refused; an integer outside
  ``-2**63 .. 2**64-1`` is read as a float. pydantic-core itself stops at about 200 levels, so a
  document nested deeper than that is read by :class:`StdlibCodec`, which applies the same rules.
  pydantic-core also stops writing at a platform-dependent depth (98 levels on Windows, 254 on
  Linux), so a value nested deeper than that is written by :class:`StdlibCodec` too.
- Writing: NaN and infinity are written as ``null``; datetimes, dates and times as ISO text; a UUID
  as its string and an Enum as its value. An integer outside the range above, a non-string key, a
  type not listed here, and nesting deeper than 254 levels are refused.
- Writing text with a lone surrogate - a POSIX path or name with a byte that is not UTF-8, which
  Python carries as ``U+DC80``-``U+DCFF`` - writes the byte as the four characters ``\\xff``
  (:func:`escape_lone_surrogates`), so a config under such a directory still prints.

Differences between the two codecs:

- A small float is spelled differently, valid JSON either way and the same value when read back:
  :class:`StdlibCodec` writes ``1e-07`` and ``1e-05`` where pydantic-core writes ``1e-7`` and
  ``0.00001``.
- A refusal message and some syntax-error columns differ. A refusal for a number that overflows
  to infinity, and any refusal from :class:`StdlibCodec`'s parse hooks (``NaN``, ``Infinity``, a
  lone surrogate), names no position.
- On Python 3.10 and 3.11 the stdlib parser stops at Python's recursion limit (1000) instead of
  1024 levels, so there a document 1001 to 1024 levels deep is refused as too deep.
- On Windows a value nested 99 to 254 levels deep is written by :class:`StdlibCodec`, so a small
  float in it is spelled the stdlib way.

Contents:
    - ``JSON_INT_MIN`` / ``JSON_INT_MAX``: the integer range a JSON view writes.
    - ``JsonCodec`` / ``PydanticCoreCodec`` / ``StdlibCodec``: the two backends behind one protocol.
    - ``JsonLoadError``: a refused document, with its position and whether it nests too deep.
    - ``CODEC`` / ``dumps`` / ``loads``: the codec every reader and writer uses.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import math
import re
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, Protocol, cast

import pydantic_core

from .source_position import SourcePosition

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "CODEC",
    "CONFIG_MAX_DEPTH",
    "JSON_ENCODE_MAX_DEPTH",
    "JSON_INT_MAX",
    "JSON_INT_MIN",
    "JSON_MAX_DEPTH",
    "JsonCodec",
    "JsonLoadError",
    "PydanticCoreCodec",
    "StdlibCodec",
    "dumps",
    "duplicate_keys",
    "escape_lone_surrogates",
    "loads",
    "nesting_depth",
]

#: The lowest integer a JSON view writes: anything outside ``-2**63 .. 2**64-1`` is refused, so a
#: value beyond it either stays text (environment, .env) or refuses its file (TOML, YAML).
JSON_INT_MIN: Final[int] = -(2**63)

#: The highest integer a JSON view writes; see :data:`JSON_INT_MIN`.
JSON_INT_MAX: Final[int] = 2**64 - 1

#: The deepest nesting a JSON document may have when read; level 1025 is refused.
JSON_MAX_DEPTH: Final[int] = 1024

#: The deepest nesting a value may have when written; level 255 is refused.
JSON_ENCODE_MAX_DEPTH: Final[int] = 254

#: The deepest a config may nest, counting its top-level table as level 1. ``read_config_json``
#: writes the config one level down, inside ``{"config": ..., "provenance": ...}``, so one level
#: of :data:`JSON_ENCODE_MAX_DEPTH` is spent before the config starts. A deeper value either stays
#: text (environment, .env) or refuses its file (JSON, YAML), as an out-of-range integer does.
CONFIG_MAX_DEPTH: Final[int] = JSON_ENCODE_MAX_DEPTH - 1

#: The longest integer text read as an int; longer ones are past the 64-bit range anyway, and
#: keeping them away from ``int()`` keeps them away from Python's 4300-digit conversion limit.
_MAX_INT_TEXT: Final[int] = 20

#: How a pydantic-core parse error that stopped at its own nesting limit begins.
_PYDANTIC_CORE_TOO_DEEP: Final[str] = "recursion limit exceeded"

#: What a pydantic-core write error says when the value nests past its own, platform-dependent
#: limit (measured with pydantic-core 2.50.5: 98 levels on Windows, 254 on Linux).
_PYDANTIC_CORE_WRITE_TOO_DEEP: Final[str] = "Maximum serialization depth exceeded"

#: The position a pydantic-core parse error names at its end.
_PYDANTIC_CORE_POSITION: Final[re.Pattern[str]] = re.compile(r" at line (\d+) column (\d+)\Z")

#: The UTF-16 surrogate range; a lone one has no UTF-8 encoding.
_SURROGATE_FIRST: Final[int] = 0xD800
_SURROGATE_LAST: Final[int] = 0xDFFF
#: Python's ``surrogateescape`` error handler maps an undecodable byte B to ``U+DC00 + B`` (B >= 0x80).
_SURROGATE_ESCAPE_BASE: Final[int] = 0xDC00
_ESCAPED_BYTE_FIRST: Final[int] = 0xDC80
_LONE_SURROGATE: Final[re.Pattern[str]] = re.compile(f"[{chr(_SURROGATE_FIRST)}-{chr(_SURROGATE_LAST)}]")

#: The characters that open, close or quote JSON structure; the depth scan skips everything else.
_JSON_STRUCTURE: Final[re.Pattern[str]] = re.compile(r'[\[\]{}"\\]')


class JsonLoadError(ValueError):
    """A JSON document was refused.

    Attributes:
        position: The 1-based line and column the parser stopped at, or ``None`` when unknown.
        too_deep: The document nests deeper than :data:`JSON_MAX_DEPTH`; it may be well formed.
    """

    def __init__(self, message: str, *, position: SourcePosition | None = None, too_deep: bool = False) -> None:
        """Record *message* and what is known about where and why the document was refused."""
        super().__init__(message)
        self.position = position
        self.too_deep = too_deep


class JsonCodec(Protocol):
    """Read and write JSON text."""

    def dumps(self, value: object, *, indent: bool = False) -> str:
        """Return *value* as JSON: compact, or indented by two spaces.

        Raises:
            TypeError: For a value the library does not write (see the module docstring).
        """
        ...

    def loads(self, text: str) -> object:
        """Return the value *text* holds.

        Raises:
            JsonLoadError: For a document the library refuses (see the module docstring).
        """
        ...


class PydanticCoreCodec:
    """Read and write with pydantic-core, the codec every reader and writer uses.

    Examples:
        >>> PydanticCoreCodec().dumps({"b": float("nan"), "a": 1e-7})
        '{"b":null,"a":1e-7}'
        >>> PydanticCoreCodec().loads("18446744073709551616")
        1.8446744073709552e+19
    """

    def dumps(self, value: object, *, indent: bool = False) -> str:
        """Return *value* as JSON text (see :class:`JsonCodec`).

        The shaping pass refuses what the library does not write and converts the rest into
        types pydantic-core writes as they are, so its own conversions (a Decimal or a set to a
        string or list, UTC as ``Z``) never apply.
        """
        shaped = _json_shape(value, depth=0)
        try:
            return pydantic_core.to_json(shaped, indent=2 if indent else None).decode()
        except pydantic_core.PydanticSerializationError as error:
            if _PYDANTIC_CORE_WRITE_TOO_DEEP not in str(error):
                raise
            # The shaping pass already allowed this depth (up to JSON_ENCODE_MAX_DEPTH), so
            # the value is the library's to write; the stdlib writer has no limit of its own
            # below Python's recursion limit.
            return _STDLIB.dumps(value, indent=indent)

    def loads(self, text: str) -> object:
        """Return the value *text* holds (see :class:`JsonCodec`).

        pydantic-core refuses ``NaN``, ``Infinity`` and a lone surrogate escape itself
        (``allow_inf_nan=False``) but reads ``1e400`` as infinity and an integer of any size
        exactly, so the parsed value is checked for both afterwards.
        """
        try:
            # Encoded first: a lone surrogate (a POSIX environment or argv byte that is not UTF-8,
            # decoded with surrogateescape) then raises UnicodeEncodeError, a ValueError, and is
            # refused like a lone surrogate escape; pydantic-core given the str raises TypeError.
            value: object = pydantic_core.from_json(text.encode("utf-8"), allow_inf_nan=False)
        except ValueError as error:
            message = str(error)
            if message.startswith(_PYDANTIC_CORE_TOO_DEEP):
                # pydantic-core stops at about 200 levels; the stdlib codec reads up to
                # JSON_MAX_DEPTH under the same rules and reports a deeper document as too deep.
                return _STDLIB.loads(text)
            raise JsonLoadError(message, position=_pydantic_core_position(message)) from error
        return _apply_number_rules(value)


def _pydantic_core_position(message: str) -> SourcePosition | None:
    """Return the line and column a pydantic-core parse error names at its end, if it names one.

    Examples:
        >>> _pydantic_core_position("expected value at line 2 column 8")
        SourcePosition(line=2, column=8)
        >>> _pydantic_core_position("EOF while parsing") is None
        True
    """
    match = _PYDANTIC_CORE_POSITION.search(message)
    return None if match is None else SourcePosition(int(match.group(1)), int(match.group(2)))


def _apply_number_rules(value: object) -> object:
    """Return *value* with every number read as the library reads it (see :func:`_number_rule`).

    Containers are changed in place and walked with an explicit stack.

    Raises:
        JsonLoadError: For a number that is infinite, or an integer too large to be a float.
    """
    if not _is_container(value):
        return _number_rule(value)
    pending: list[object] = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            mapping = cast("dict[object, object]", node)
            for key, item in list(mapping.items()):
                replaced = _visit(item, pending)
                if replaced is not item:
                    mapping[key] = replaced
        elif isinstance(node, list):
            items = cast("list[object]", node)
            for index, item in enumerate(items):
                replaced = _visit(item, pending)
                if replaced is not item:
                    items[index] = replaced
    return value


def _is_container(value: object) -> bool:
    """Return whether *value* is a parsed object or array.

    A predicate rather than an inline ``isinstance``: narrowing an ``object`` to ``dict | list``
    leaves their item types unknown, and the callers only need to route the value, not use it.
    """
    return isinstance(value, (dict, list))


def _visit(item: object, pending: list[object]) -> object:
    """Queue a container on *pending*, or return a scalar as :func:`_number_rule` reads it."""
    if _is_container(item):
        pending.append(item)
        return item
    return _number_rule(item)


def _number_rule(value: object) -> object:
    """Return a scalar as the library reads it: an integer outside the 64-bit range as a float.

    Raises:
        JsonLoadError: For an infinite float, or an integer too large for a float.

    Examples:
        >>> _number_rule(2**64 - 1), _number_rule(2**64), _number_rule("x")
        (18446744073709551615, 1.8446744073709552e+19, 'x')
        >>> _number_rule(float("inf"))
        Traceback (most recent call last):
        lib_layered_config.domain.json_codec.JsonLoadError: number is infinity when parsed as double
    """
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        raise JsonLoadError("number is infinity when parsed as double")
    if not isinstance(value, int) or isinstance(value, bool) or JSON_INT_MIN <= value <= JSON_INT_MAX:
        return value
    try:
        return float(value)
    except OverflowError as error:
        raise JsonLoadError("number is infinity when parsed as double") from error


class StdlibCodec:
    """Read and write with stdlib json, under the same rules as :class:`PydanticCoreCodec`.

    Examples:
        >>> StdlibCodec().dumps({"b": float("nan"), "a": 1})
        '{"b":null,"a":1}'
        >>> StdlibCodec().loads("18446744073709551616")
        1.8446744073709552e+19
    """

    def dumps(self, value: object, *, indent: bool = False) -> str:
        """Return *value* as JSON text (see :class:`JsonCodec`)."""
        return json.dumps(
            _json_shape(value, depth=0),
            ensure_ascii=False,
            indent=2 if indent else None,
            separators=None if indent else (",", ":"),
        )

    def loads(self, text: str) -> object:
        """Return the value *text* holds (see :class:`JsonCodec`).

        Depth is judged by a scan of the text, not by the parse: a document is too deep at the
        first bracket past :data:`JSON_MAX_DEPTH`, even when a syntax error follows, and the
        3.10/3.11 parser hits Python's recursion limit first.
        """
        try:
            value: object = json.loads(
                text, parse_int=_json_int, parse_float=_finite_float, parse_constant=_refuse_constant
            )
        except json.JSONDecodeError as error:
            _refuse_too_deep(text, end=error.pos)
            raise JsonLoadError(str(error), position=SourcePosition(error.lineno, error.colno)) from error
        except RecursionError as error:
            _refuse_too_deep(text, end=len(text))
            raise JsonLoadError("the document nests too deep", too_deep=True) from error
        except ValueError as error:  # raised by the parse hooks below
            raise JsonLoadError(str(error)) from error
        _refuse_too_deep(text, end=len(text))
        _refuse_lone_surrogates(value)
        return value


def _json_int(text: str) -> int | float:
    """Read an integer literal as the library does: an int inside the 64-bit range, else a float.

    Examples:
        >>> _json_int("18446744073709551615"), _json_int("18446744073709551616")
        (18446744073709551615, 1.8446744073709552e+19)
    """
    if len(text) > _MAX_INT_TEXT:
        return _finite_float(text)
    number = int(text)
    return number if JSON_INT_MIN <= number <= JSON_INT_MAX else float(text)


def _finite_float(text: str) -> float:
    """Read a number literal as a float, refusing one too large to be finite.

    Examples:
        >>> _finite_float("1.5")
        1.5
        >>> _finite_float("1e400")
        Traceback (most recent call last):
        ...
        ValueError: number is infinity when parsed as double: 1e400
    """
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"number is infinity when parsed as double: {text[:32]}")
    return number


def _refuse_constant(name: str) -> object:
    """Refuse ``NaN``, ``Infinity`` and ``-Infinity``, which are not JSON."""
    raise ValueError(f"{name} is not a JSON value")


def _refuse_too_deep(text: str, *, end: int) -> None:
    """Refuse *text* when a bracket before *end* opens a level deeper than :data:`JSON_MAX_DEPTH`.

    Scans the text rather than the parsed value, so the verdict and position are those of that
    bracket: a syntax error after it, or a parser that gives up earlier, does not change them.
    Brackets inside strings, escaped quotes included, are not counted.

    Raises:
        JsonLoadError: One column past the offending bracket.

    Examples:
        >>> _refuse_too_deep('["[[["]', end=7)
        >>> _refuse_too_deep("[" * 1025, end=1025)
        Traceback (most recent call last):
        lib_layered_config.domain.json_codec.JsonLoadError: the document nests deeper than 1024 levels
    """
    depth = 0
    in_string = False
    escaped_index = -1
    for match in _JSON_STRUCTURE.finditer(text, 0, end):
        index = match.start()
        char = match.group()
        if index == escaped_index:
            continue
        if in_string:
            if char == "\\":
                escaped_index = index + 1
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > JSON_MAX_DEPTH:
                raise JsonLoadError(
                    f"the document nests deeper than {JSON_MAX_DEPTH} levels",
                    position=_depth_error_position(text, index),
                    too_deep=True,
                )
        elif char in "]}":
            depth -= 1


def _depth_error_position(text: str, index: int) -> SourcePosition:
    """Return the line and column a depth refusal at *index* names: one column past the bracket.

    Examples:
        >>> _depth_error_position("ab\\ncd[", 5)
        SourcePosition(line=2, column=4)
    """
    line_start = text.rfind("\n", 0, index) + 1
    return SourcePosition(text.count("\n", 0, index) + 1, index - line_start + 2)


def _refuse_lone_surrogates(value: object) -> None:
    """Refuse a parsed document holding text with a lone surrogate.

    Walks with an explicit stack: the document is as deep as the parser allowed, and a recursive
    walk would hit Python's recursion limit first.

    Raises:
        JsonLoadError: When a key or value holds one.
    """
    stack: list[object] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            _refuse_lone_surrogate(node)
        elif isinstance(node, dict):
            mapping = cast("dict[str, object]", node)
            stack.extend(mapping)
            stack.extend(mapping.values())
        elif isinstance(node, list):
            stack.extend(cast("list[object]", node))


def _refuse_lone_surrogate(text: str) -> None:
    """Refuse text holding an unpaired surrogate (``\\ud800``), which is no character UTF-8 can carry."""
    if text.isascii():
        return
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise JsonLoadError("the document holds a lone surrogate escape") from error


def _json_shape(value: object, *, depth: int) -> object:
    """Return *value* built only from types JSON writes as they are, refusing what the library does not write.

    Raises:
        TypeError: For an integer outside the 64-bit range, a non-string key, an unknown type, or
            nesting deeper than :data:`JSON_ENCODE_MAX_DEPTH`.
    """
    if isinstance(value, (dict, list, tuple)):
        return _json_container(cast("dict[object, object] | list[object] | tuple[object, ...]", value), depth=depth)
    return _json_scalar(value)


def _json_container(
    value: dict[object, object] | list[object] | tuple[object, ...], *, depth: int
) -> dict[str, object] | list[object]:
    """Shape a container one level down (see :func:`_json_shape`)."""
    if depth >= JSON_ENCODE_MAX_DEPTH:
        raise TypeError("Recursion limit reached")
    if not isinstance(value, dict):
        return [_json_shape(item, depth=depth + 1) for item in value]
    shaped: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise TypeError("Dict key must be str")
        shaped[escape_lone_surrogates(key)] = _json_shape(item, depth=depth + 1)
    return shaped


def escape_lone_surrogates(text: str) -> str:
    r"""Return *text* with each lone surrogate written as an escape, so it has a UTF-8 form.

    A lone surrogate is what a POSIX byte that is not UTF-8 becomes when Python decodes a path,
    name or environment entry with ``surrogateescape`` (``b"x\xff"`` reads as ``"x\udcff"``). It
    has no UTF-8 form: pydantic-core refuses it, and stdlib json with ``ensure_ascii=False`` would
    write text no UTF-8 reader accepts. Such a byte becomes ``\xNN``, the byte on disk; any other lone
    surrogate (only Python code can pass one) becomes ``\uXXXX``. Text without one is returned
    as it is.

    Examples:
        >>> print(escape_lone_surrogates("K" + chr(0xDCFF) + "Y" + chr(0xD800)))
        K\xffY\ud800
        >>> escape_lone_surrogates("caf" + chr(0xE9)) == "caf" + chr(0xE9)
        True
    """
    if _LONE_SURROGATE.search(text) is None:
        return text
    return _LONE_SURROGATE.sub(_escape_surrogate, text)


def _escape_surrogate(match: re.Match[str]) -> str:
    code = ord(match.group())
    if code >= _ESCAPED_BYTE_FIRST:
        return f"\\x{code - _SURROGATE_ESCAPE_BASE:02x}"
    return f"\\u{code:04x}"


def _json_scalar(value: object) -> object:
    """Shape a scalar (see :func:`_json_shape`)."""
    if isinstance(value, (str, uuid.UUID)):
        # A str subclass (a str-valued Enum member) keeps its own text; a UUID becomes its string.
        return escape_lone_surrogates(value if isinstance(value, str) else str(value))
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if not JSON_INT_MIN <= value <= JSON_INT_MAX:
            raise TypeError("Integer exceeds 64-bit range")
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return _json_scalar(cast("object", value.value))
    raise TypeError(f"Type is not JSON serializable: {type(value).__name__}")


#: Reads a document deeper than pydantic-core's own nesting limit (see :class:`PydanticCoreCodec`).
_STDLIB: Final[StdlibCodec] = StdlibCodec()

#: The codec every reader and writer uses.
CODEC: Final[JsonCodec] = PydanticCoreCodec()


def dumps(value: object, *, indent: bool = False) -> str:
    """Write *value* with this interpreter's codec (see :class:`JsonCodec`).

    Examples:
        >>> dumps({"a": [1.5, None]})
        '{"a":[1.5,null]}'
    """
    return CODEC.dumps(value, indent=indent)


def loads(text: str) -> object:
    """Read *text* with this interpreter's codec (see :class:`JsonCodec`).

    Examples:
        >>> loads('{"a": [1, 2]}')
        {'a': [1, 2]}
    """
    return CODEC.loads(text)


class _ObjectPairs(list[tuple[str, object]]):
    """One JSON object as its pairs in file order, so a repeated key is still there to see."""


def _repeats_a_key(text: str) -> bool:
    """Return whether any object in *text* repeats a key, without building a position for anything.

    The pair-keeping parse in :func:`duplicate_keys` and its walk over every pair cost more than the
    file's own parse; this one keeps plain dicts and only compares each object's pair count with its
    key count, so the positions are built only for a file that will be refused. It parses with the
    same ``parse_int``, so it trips on nothing the positioned parse would not.

    Examples:
        >>> _repeats_a_key('{"a": {"x": 1}, "b": [{"x": 1, "x": 2}]}'), _repeats_a_key('{"a": 1, "b": {"a": 2}}')
        (True, False)
    """
    repeated = False

    def count(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal repeated
        table = dict(pairs)
        repeated = repeated or len(table) != len(pairs)
        return table

    json.loads(text, object_pairs_hook=count, parse_int=_json_int)
    return repeated


def duplicate_keys(text: str) -> list[str]:
    """Return the dotted position of every key *text* repeats within one object, sorted.

    pydantic-core and stdlib json both keep the last value of a repeated key without a word, so a parse
    that keeps every pair is the only place the repeat can be seen. *text* must already have
    loaded through a codec: that parse has refused what this one would trip on (bad syntax, a
    constant, a nesting past :data:`CONFIG_MAX_DEPTH`).

    Examples:
        >>> duplicate_keys('{"a": 1, "b": {"c": 1, "c": 2}, "a": 3, "d": [{"e": 1, "e": 2}]}')
        ['a', 'b.c', 'd.0.e']
        >>> duplicate_keys('{"a": {"x": 1}, "b": {"x": 2}}')
        []
    """
    if not _repeats_a_key(text):
        return []
    root: object = json.loads(text, object_pairs_hook=_ObjectPairs, parse_int=_json_int)
    found: list[str] = []
    pending: list[tuple[object, str]] = [(root, "")]
    while pending:
        node, position = pending.pop()
        if isinstance(node, _ObjectPairs):
            seen: set[str] = set()
            for key, value in node:
                child = f"{position}.{key}" if position else key
                if key in seen:
                    found.append(child)
                seen.add(key)
                pending.append((value, child))
        elif isinstance(node, list):
            items = cast("list[object]", node)
            pending.extend(
                (item, f"{position}.{index}" if position else str(index)) for index, item in enumerate(items)
            )
    return sorted(set(found))


def nesting_depth(value: object) -> int:
    """Return how many mappings and lists *value* nests, itself included; a scalar is 0.

    Counted with an explicit stack: a value read from JSON may nest 1024 levels, past Python's
    default recursion limit of 1000.

    Examples:
        >>> nesting_depth(1), nesting_depth([]), nesting_depth({"a": [[1], 2]})
        (0, 1, 3)
    """
    deepest = 0
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        node, depth = pending.pop()
        if isinstance(node, Mapping):
            children: Iterable[object] = cast("Mapping[object, object]", node).values()
        elif isinstance(node, (list, tuple)):
            children = cast("Iterable[object]", node)
        else:
            continue
        deepest = max(deepest, depth)
        pending.extend((child, depth + 1) for child in children)
    return deepest
