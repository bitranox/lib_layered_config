"""Looking for URLs anywhere in a value stays linear in the value's length.

Redaction masks the password of every URL in a string value, so it searches the whole value for a
``scheme://``. A search that may start at any position rescans a long run of letters from each of its
positions when no ``://`` follows the run: 20,000 letters took about 3 s, and a long token or base64
blob in a configuration value would stall every redacted view.

The tests bound how the time GROWS, not the time itself: a fixed limit measures the machine and the
coverage tracer. The scan of 40,000 URLs runs about five times slower under coverage's ``sys.settrace``
core, the one used before Python 3.14, and a 1 s limit failed there on slow runners at every length
alike.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from lib_layered_config.domain.redaction import REDACTED_PLACEHOLDER, redact_mapping
from tests.support.growth import cost_growth_per_item

if TYPE_CHECKING:
    from collections.abc import Callable

_SMALL = 2_500
_LARGE = 40_000
#: A character costs about the same at both sizes on the linear scan and 10x to 16x as much on a quadratic one.
_MAX_GROWTH = 4.0


def _assert_linear(case: Callable[[int], tuple[str, str]]) -> None:
    """*case* returns a value of the given size and what redaction shows for it."""

    def redaction_of(size: int) -> Callable[[], None]:
        value, shown = case(size)

        def redact() -> None:
            assert redact_mapping({"note": value})["note"] == shown

        return redact

    growth = cost_growth_per_item(redaction_of, small=_SMALL, large=_LARGE, rounds=3)
    assert growth < _MAX_GROWTH, f"a character cost {growth:.1f}x as much in the {_LARGE // _SMALL}x longer value"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("unit", "gap"),
    [
        ("a", "! "),
        ("a:", ""),
        ("x://", " "),
        # One run per character class a scheme may hold, each glued to the URL, so no class is left
        # out of the bound: a scan that treats one of them differently is quadratic on that run alone.
        ("a1", ""),
        ("a.", ""),
        ("a-", ""),
        ("a+", ""),
        ("1:", ""),
        ("a1:", ""),
    ],
    ids=["letters", "scheme-like-chain", "many-schemes", "digits", "dots", "dashes", "pluses", "digit-colons", "mixed"],
)
def test_a_long_run_before_a_url_is_scanned_in_linear_time(unit: str, gap: str) -> None:
    def case(length: int) -> tuple[str, str]:
        prefix = unit * (length // len(unit)) + gap
        return f"{prefix}x://u:pw@h", f"{prefix}x://u:{REDACTED_PLACEHOLDER}@h"

    _assert_linear(case)


# A scan that searches again for a list separator it already knows is missing is caught here. Searching
# again for a missing '@' is quadratic too but is not: str.find is so fast that at these sizes the growth
# stays under the bound (3.8x at most).
@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("head", "unit", "tail", "masked"),
    [
        ("https://u:", "a://", "@h", f"https://u:{REDACTED_PLACEHOLDER}@h"),
        ("", "x://", "@h", f"x://x:{REDACTED_PLACEHOLDER}@h"),
        # Each 'ua://' opens a URL (a scheme character before every '://'), with no '@' anywhere after it.
        ("", "ua://", "", None),
        # Each 'ua://' opens a URL whose '@' lies beyond a list separator.
        ("", "ua://", ",@h", None),
    ],
    ids=["user-info-chain", "schemes-then-at", "no-at", "separator-before-at"],
)
def test_a_long_chain_of_user_info_markers_is_scanned_in_linear_time(
    head: str, unit: str, tail: str, masked: str | None
) -> None:
    def case(count: int) -> tuple[str, str]:
        value = head + unit * count + tail
        return value, value if masked is None else masked

    _assert_linear(case)
