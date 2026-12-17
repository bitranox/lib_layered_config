"""Placing many sibling keys stays linear in their number.

Every key placed by ``build_nested`` used to be matched case-insensitively against every key
already in its table, so N siblings cost N*N/2 comparisons: 30,000 keys took about 10 seconds,
which an ``.env`` file or an environment of that size turns into a startup stall.

The test bounds how the time GROWS, not the time itself: 30,000 keys take about 0.05 s here, yet a
loaded Windows host on Python 3.10 under coverage needed more than the 2.5 s once allowed.
"""

from __future__ import annotations

import re
import tracemalloc
from typing import TYPE_CHECKING, TypeGuard

import pytest

from lib_layered_config.adapters._nested_keys import NestedEntry, build_nested
from tests.support.growth import cost_growth_per_item

if TYPE_CHECKING:
    from collections.abc import Callable

_SMALL = 1_000
_LARGE = 8_000
#: A key costs about the same at both sizes on the linear path and 7x to 8x as much on a quadratic one.
_MAX_GROWTH = 4.0


def _is_table(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("prefix", ["", "DB__"], ids=["top_level", "under_a_table"])
def test_many_sibling_keys_are_placed_in_linear_time(prefix: str) -> None:
    def placing(count: int) -> Callable[[], None]:
        rows = [NestedEntry(f"{prefix}K{i}", i, f"{prefix}K{i}") for i in range(count)]

        def place() -> None:
            built = build_nested(rows, error_cls=ValueError)
            table = built["db"] if prefix else built
            assert _is_table(table)
            assert len(table) == count

        return place

    growth = cost_growth_per_item(placing, small=_SMALL, large=_LARGE)
    assert growth < _MAX_GROWTH, f"a key cost {growth:.1f}x as much among {_LARGE} siblings as among {_SMALL}"


@pytest.mark.os_agnostic
def test_a_repeated_key_in_another_case_keeps_its_first_spelling_and_last_value() -> None:
    rows = [NestedEntry("Timeout", 1, "a"), NestedEntry("TIMEOUT", 2, "b"), NestedEntry("timeout", 3, "c")]

    assert build_nested(rows, error_cls=ValueError) == {"timeout": 3}


@pytest.mark.os_agnostic
def test_a_deeper_key_reuses_a_json_table_key_in_its_original_case() -> None:
    rows = [NestedEntry("DB", {"Host": "h", "host": "shadowed"}, "DB"), NestedEntry("DB__HOST", "x", "DB__HOST")]

    assert build_nested(rows, error_cls=ValueError) == {"db": {"Host": "x", "host": "shadowed"}}


def _peak_bytes_refusing(segments: int) -> int:
    """Peak traced memory of build_nested refusing one key of *segments* segments."""
    key = "__".join(["a"] * segments)
    refusal = re.escape("configuration nesting exceeds the maximum depth of 100 at a.a.a")
    with pytest.raises(ValueError, match=refusal):  # warm imports and caches outside the measurement
        build_nested([NestedEntry(key, 1, key)], error_cls=ValueError)
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match=refusal):
            build_nested([NestedEntry(key, 1, key)], error_cls=ValueError)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.os_agnostic
def test_a_key_deeper_than_the_merge_allows_is_refused_without_building_it() -> None:
    """User decision 2026-11-16 (R3-F2, "Refuse before building"): a key of a million segments built a
    table a million levels deep (685 MB for a 3 MB .env) only for the merge to refuse it past 100.
    The refusal now comes first and builds nothing below the depth it reports, so its memory stays a
    few times the key itself: measured 4.0-4.9x at 25k to 400k segments (the unsplit rest of the key
    and its lowercased copy), where building every level cost 222x."""
    segments = 100_000
    key_bytes = len("__".join(["a"] * segments))

    peak = _peak_bytes_refusing(segments)

    assert peak < 10 * key_bytes, f"refusing a {key_bytes}-byte key peaked at {peak} bytes"
