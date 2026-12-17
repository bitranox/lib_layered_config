"""Replacing many containers across layers stays linear in their number.

Each container a later layer replaced (a table by a value, a list by a table) used to scan every
provenance entry for the keys below it, so N replacements over N entries cost N*N: 16,000 of them
took about 4 seconds, and the time quadrupled with each doubling.

The test bounds how the time GROWS, not the time itself: a fixed limit measured the machine, and an
older CPU runs this merge about 9x slower per container whatever the size.
"""

from __future__ import annotations

import tracemalloc
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from lib_layered_config.application.merge import LayerSnapshot, merge_layers
from lib_layered_config.domain.identifiers import Layer
from tests.support.growth import cost_growth_per_item

if TYPE_CHECKING:
    from collections.abc import Callable

_SMALL = 500
_LARGE = 8_000
#: A container costs about the same at both sizes on the linear path and about 8x as much on a quadratic one.
_MAX_GROWTH = 4.0


def _shapes(kind: str, count: int) -> tuple[dict[str, object], dict[str, object]]:
    if kind == "table_to_value":
        return {f"t{i}": {"x": 1} for i in range(count)}, {f"t{i}": 1 for i in range(count)}
    return {f"t{i}": [1] for i in range(count)}, {f"t{i}": {"x": 1} for i in range(count)}


def _merge_of(kind: str, count: int) -> Callable[[], None]:
    low, high = _shapes(kind, count)
    layers = [
        LayerSnapshot(Layer.APP, low, Path("/opt/app.toml")),
        LayerSnapshot(Layer.USER, high, Path("/opt/user.toml")),
    ]

    def merge() -> None:
        assert len(merge_layers(layers).data) == count

    return merge


@pytest.mark.os_agnostic
@pytest.mark.parametrize("kind", ["table_to_value", "list_to_table"])
def test_many_replaced_containers_are_merged_in_linear_time(kind: str) -> None:
    growth = cost_growth_per_item(lambda count: _merge_of(kind, count), small=_SMALL, large=_LARGE)

    assert growth < _MAX_GROWTH, f"a container cost {growth:.1f}x as much among {_LARGE} as among {_SMALL}"


@pytest.mark.os_agnostic
def test_a_container_replaced_twice_forgets_the_keys_of_each_version() -> None:
    layers = [
        LayerSnapshot(Layer.DEFAULTS, {"db": {"host": "h", "pool": {"size": 1}}, "dbx": 1}, None),
        LayerSnapshot(Layer.APP, {"db": "flat"}, None),
        LayerSnapshot(Layer.HOST, {"db": {"port": 2}}, None),
        LayerSnapshot(Layer.USER, {"db": "flat again"}, None),
    ]

    result = merge_layers(layers)

    assert result.data == {"db": "flat again", "dbx": 1}
    assert sorted(result.provenance) == ["db", "dbx"]
    assert result.provenance["db"]["layer"] == "user"


@pytest.mark.os_agnostic
def test_merge_result_provenance_is_a_plain_dict_in_merge_order() -> None:
    layers = [LayerSnapshot(Layer.APP, {"b": 1, "a": {"c": 2}}, None), LayerSnapshot(Layer.ENV, {"z": 3}, None)]

    result = merge_layers(layers)

    assert type(result.provenance) is dict
    assert list(result.provenance) == ["b", "a.c", "z"]


def _peak_bytes_merging_a_dotted_name(dots: int) -> int:
    """Peak traced memory of merging one key whose NAME holds *dots* dots (a quoted TOML key)."""
    name = ".".join(["a"] * (dots + 1))
    layers = [LayerSnapshot(Layer.APP, {name: 1}, Path("/opt/app.toml"))]
    merge_layers(layers)  # warm imports and caches outside the measurement
    tracemalloc.start()
    try:
        merge_layers(layers)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.os_agnostic
def test_dots_inside_one_key_name_cost_memory_linear_in_the_name() -> None:
    """User decision 2026-11-16 (R3-F1, "Index by real segments"): a dot inside a key name is no path.

    The provenance index filed every key under a copy of its text cut before each dot, so one key
    name with 16,000 dots (a 32 KB file) took about 250 MB. Twice the dots must cost about twice
    the memory, not four times.
    """
    small = _peak_bytes_merging_a_dotted_name(4_000)
    large = _peak_bytes_merging_a_dotted_name(8_000)

    assert large / small < 3.0, f"twice the dots took {large / small:.1f}x the memory ({small} -> {large} bytes)"


@pytest.mark.os_agnostic
def test_a_replaced_table_under_a_dotted_name_forgets_its_keys() -> None:
    """A table whose own name holds a dot is still one path segment: replacing it drops its keys."""
    layers = [
        LayerSnapshot(Layer.APP, {"a.b": {"c": 1, "d": {"e": 2}}, "a.bx": 3}, None),
        LayerSnapshot(Layer.USER, {"a.b": "flat"}, None),
    ]

    result = merge_layers(layers)

    assert result.data == {"a.b": "flat", "a.bx": 3}
    assert sorted(result.provenance) == ["a.b", "a.bx"]
    assert result.provenance["a.b"]["layer"] == "user"
