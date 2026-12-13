"""Both JSON codecs answer by the library's rules, so a configuration behaves the same everywhere.

The pydantic-core codec reads and writes every document; the stdlib codec reads a document nested
deeper than pydantic-core's own limit. Each test runs against both. The expectations are the
library's rules; positions and spellings in them were measured from orjson 3.13.0.
"""

from __future__ import annotations

import datetime
import enum
import json
import sys
import uuid
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lib_layered_config.domain.json_codec import (
    CODEC,
    JSON_ENCODE_MAX_DEPTH,
    JSON_INT_MAX,
    JSON_INT_MIN,
    JSON_MAX_DEPTH,
    JsonCodec,
    JsonLoadError,
    PydanticCoreCodec,
    StdlibCodec,
)
from tests.support.os_markers import os_agnostic

#: A backslash, built so no escape sequence is typed into this source.
_B = chr(92)


CODECS: list[JsonCodec] = [PydanticCoreCodec(), StdlibCodec()]


def _codec_id(codec: JsonCodec) -> str:
    return type(codec).__name__


def _nested(depth: int, *, kind: str) -> object:
    value: object = 1
    for _ in range(depth):
        value = [value] if kind == "list" else {"a": value}
    return value


def _depth_and_leaf(value: object) -> tuple[int, object]:
    # Walked iteratively: `==` on a 1024-deep value recurses past the 3.10/3.11 recursion limit.
    depth = 0
    while isinstance(value, (list, dict)):
        depth += 1
        value = cast("list[object]", value)[0] if isinstance(value, list) else cast("dict[str, object]", value)["a"]
    return depth, value


def _nested_text(depth: int, *, kind: str) -> str:
    if kind == "list":
        return "[" * depth + "1" + "]" * depth
    return '{"a":' * depth + "1" + "}" * depth


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("18446744073709551615", JSON_INT_MAX),
        ("-9223372036854775808", JSON_INT_MIN),
        ("18446744073709551616", 1.8446744073709552e19),
        ("-9223372036854775809", -9.223372036854776e18),
        ("1" * 25, 1.1111111111111111e24),
        ('{"a":1,"a":2}', {"a": 2}),
        ('{"k":[1,2.5,null,true,"x"]}', {"k": [1, 2.5, None, True, "x"]}),
    ],
    ids=["uint64-max", "int64-min", "above-uint64", "below-int64", "25-digits", "duplicate-key", "mixed"],
)
def test_a_document_loads_to_the_same_value(codec: JsonCodec, text: str, expected: object) -> None:
    loaded = codec.loads(text)

    assert loaded == expected
    assert type(loaded) is type(expected)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize(
    "text",
    [
        "NaN",
        "Infinity",
        "-Infinity",
        "[NaN]",
        "1e400",
        "1" * 5000,
        '"' + _B + 'ud800"',
        '{"' + _B + 'udc00":1}',
        '{"x": }',
        "",
        '["a' + chr(0xDCFF) + '"]',
        '{"k' + chr(0xDCFF) + '": 1}',
    ],
    ids=[
        "nan",
        "infinity",
        "minus-infinity",
        "nan-in-list",
        "1e400",
        "5000-digits",
        "lone-high",
        "lone-key",
        "bad",
        "empty",
        "raw-surrogate",
        "raw-surrogate-key",
    ],
)
def test_a_document_the_library_refuses_is_refused(codec: JsonCodec, text: str) -> None:
    with pytest.raises(JsonLoadError) as caught:
        codec.loads(text)

    assert caught.value.too_deep is False


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize("kind", ["list", "dict"])
def test_nesting_up_to_the_limit_loads_and_one_more_is_too_deep(codec: JsonCodec, kind: str) -> None:
    if sys.version_info < (3, 12):
        pytest.skip(
            "both codecs read a document this deep with the stdlib parser, whose 3.10/3.11 C scanner "
            "stops at sys.getrecursionlimit() (1000); there 1001 to 1024 levels are refused as too deep"
        )

    assert _depth_and_leaf(codec.loads(_nested_text(JSON_MAX_DEPTH, kind=kind))) == (JSON_MAX_DEPTH, 1)

    with pytest.raises(JsonLoadError) as caught:
        codec.loads(_nested_text(JSON_MAX_DEPTH + 1, kind=kind))

    assert caught.value.too_deep is True


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize(
    ("text", "position"),
    # The column is one past the bracket that goes too deep, as measured from orjson 3.13.0.
    [
        ("[" * 1025 + "1" + "]" * 1025, (1, 1026)),
        ("[" * 1100 + "1" + "]" * 1099, (1, 1026)),
        ('{\n "a": ' + "[" * 1024 + "1" + "]" * 1024 + "}", (2, 1031)),
        ('["[[[' + _B + '"", ' + "[" * 1024 + "1" + "]" * 1025, (1, 1035)),
    ],
    ids=["list", "later-syntax-error", "second-line", "brackets-in-a-string"],
)
def test_too_deep_is_reported_one_past_the_bracket(codec: JsonCodec, text: str, position: tuple[int, int]) -> None:
    with pytest.raises(JsonLoadError) as caught:
        codec.loads(text)

    assert (caught.value.too_deep, caught.value.position) == (True, position)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
def test_nesting_past_the_interpreter_recursion_limit_is_too_deep(codec: JsonCodec) -> None:
    with pytest.raises(JsonLoadError) as caught:
        codec.loads(_nested_text(200_000, kind="list"))

    assert caught.value.too_deep is True


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
def test_a_syntax_error_names_its_line_and_column(codec: JsonCodec) -> None:
    with pytest.raises(JsonLoadError) as caught:
        codec.loads('{\n  "x": }')

    assert caught.value.position == (2, 8)


class _Colour(enum.Enum):
    RED = "red"


_DUMPABLE: dict[str, object] = {
    "text": 'quote " backslash \\ newline \n tab \t nul \x00 esc \x1b del \x7f line-sep '
    + chr(0x2028)
    + " e-acute "
    + chr(0xE9),
    "bounds": [JSON_INT_MIN, JSON_INT_MAX, 0, -1],
    "floats": [1.5, -0.25, 1e22],
    "flags": [True, False, None],
    "nested": {"a": {"b": [1, {"c": "d"}]}, "empty_list": [], "empty_dict": {}},
    "tuple": (1, 2),
    "moment": datetime.datetime(2026, 10, 29, 7, 32, 5, 123456, tzinfo=datetime.timezone.utc),
    "naive": datetime.datetime(2026, 10, 29, 7, 32),
    "day": datetime.date(2026, 10, 29),
    "clock": datetime.time(7, 32, 0, 123),
    "id": uuid.UUID(int=1),
    "colour": _Colour.RED,
}


#: How ``_DUMPABLE`` is written, measured from orjson 3.13.0; the text value is built from chr()
#: so no control or separator character is typed into this source.
_DUMPABLE_TEXT_JSON = (
    '"quote '
    + _B
    + '" backslash '
    + _B * 2
    + " newline "
    + _B
    + "n tab "
    + _B
    + "t nul "
    + _B
    + "u0000 esc "
    + _B
    + "u001b del "
    + chr(0x7F)
    + " line-sep "
    + chr(0x2028)
    + " e-acute "
    + chr(0xE9)
    + '"'
)
_DUMPABLE_JSON = (
    '{"text":' + _DUMPABLE_TEXT_JSON + ',"bounds":[-9223372036854775808,18446744073709551615,0,-1],'
    '"floats":[1.5,-0.25,1e+22],"flags":[true,false,null],'
    '"nested":{"a":{"b":[1,{"c":"d"}]},"empty_list":[],"empty_dict":{}},"tuple":[1,2],'
    '"moment":"2026-10-29T07:32:05.123456+00:00","naive":"2026-10-29T07:32:00","day":"2026-10-29",'
    '"clock":"07:32:00.000123","id":"00000000-0000-0000-0000-000000000001","colour":"red"}'
)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize("indent", [False, True], ids=["compact", "indented"])
def test_both_codecs_write_the_measured_text(codec: JsonCodec, indent: bool) -> None:
    # The indented form is orjson's: two spaces, ": " after a key, no space before a line end.
    expected = json.dumps(json.loads(_DUMPABLE_JSON), indent=2, ensure_ascii=False) if indent else _DUMPABLE_JSON

    assert codec.dumps(_DUMPABLE, indent=indent) == expected


@os_agnostic
def test_pydantic_core_writes_a_small_float_in_the_measured_form() -> None:
    assert PydanticCoreCodec().dumps([1e-7, 1e-5, 1e16]) == "[1e-7,0.00001,1e+16]"


@os_agnostic
def test_every_reader_and_writer_uses_the_pydantic_core_codec() -> None:
    assert isinstance(CODEC, PydanticCoreCodec)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
def test_dumps_writes_nan_and_infinity_as_null(codec: JsonCodec) -> None:
    assert codec.dumps({"a": [float("nan"), float("inf"), float("-inf")]}) == '{"a":[null,null,null]}'


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize(
    "value",
    [
        {"n": JSON_INT_MAX + 1},
        {"n": JSON_INT_MIN - 1},
        {1: "int key"},
        {"s": {1, 2}},
        {"b": b"raw"},
        {"o": object()},
        # A lone surrogate is escaped, not a reason to write anything else that is refused.
        {"s": "caf" + chr(0xDCE9), "n": JSON_INT_MAX + 1},
    ],
    ids=[
        "above-uint64",
        "below-int64",
        "int-key",
        "set",
        "bytes",
        "object",
        "surrogate-beside-a-refused-int",
    ],
)
def test_dumps_refuses_what_the_library_does_not_write(codec: JsonCodec, value: object) -> None:
    with pytest.raises(TypeError):
        codec.dumps(value)


class _Mode(str, enum.Enum):
    BAD = "m" + chr(0xDCE9)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # A lone surrogate is what an undecodable POSIX byte becomes (surrogateescape): written as that byte.
        ({"s": "caf" + chr(0xDCE9)}, {"s": "caf" + _B + "xe9"}),
        ({chr(0xDCFF): 1}, {_B + "xff": 1}),
        (["ok", ("x" + chr(0xDC80) + chr(0xDCFF),)], ["ok", ["x" + _B + "x80" + _B + "xff"]]),
        # A surrogate no byte maps to (only Python code can pass one) keeps its \u form.
        ({"s": "a" + chr(0xD800) + "b" + chr(0xDC7F)}, {"s": "a" + _B + "ud800b" + _B + "udc7f"}),
        ({"m": _Mode.BAD}, {"m": "m" + _B + "xe9"}),
        ({"s": "caf" + chr(0xE9), "t": "plain"}, {"s": "caf" + chr(0xE9), "t": "plain"}),
    ],
    ids=["value", "key", "nested-tuple", "not-a-byte", "str-enum", "valid-text-untouched"],
)
def test_dumps_writes_a_lone_surrogate_as_an_escape(codec: JsonCodec, value: object, expected: object) -> None:
    text = codec.dumps(value)

    text.encode("utf-8")
    assert json.loads(text) == expected


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@pytest.mark.parametrize("kind", ["list", "dict"])
def test_dumps_nests_up_to_its_limit_and_refuses_one_more(codec: JsonCodec, kind: str) -> None:
    assert codec.dumps(_nested(JSON_ENCODE_MAX_DEPTH, kind=kind)).count("1") == 1

    with pytest.raises(TypeError):
        codec.dumps(_nested(JSON_ENCODE_MAX_DEPTH + 1, kind=kind))


_TEXT = st.text(alphabet=st.characters(exclude_categories=("Cs",)))
_JSON_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=JSON_INT_MIN, max_value=JSON_INT_MAX)
    | st.floats(allow_nan=False, allow_infinity=False)
    | _TEXT,
    lambda children: st.lists(children, max_size=4) | st.dictionaries(_TEXT, children, max_size=4),
    max_leaves=20,
)


@os_agnostic
@given(value=_JSON_VALUES)
def test_both_codecs_load_any_document_to_the_same_value(value: object) -> None:
    text = json.dumps(value, ensure_ascii=False)

    assert StdlibCodec().loads(text) == PydanticCoreCodec().loads(text)


@os_agnostic
@pytest.mark.parametrize("codec", CODECS, ids=_codec_id)
@given(value=_JSON_VALUES)
def test_a_codec_reads_back_what_it_writes(codec: JsonCodec, value: object) -> None:
    assert codec.loads(codec.dumps(value)) == value
