"""Properties of the scope-key string type and capability negotiation."""

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from qp_contracts.ctl.messages import CTL_CAPABILITIES, negotiate_capabilities
from qp_contracts.ctl.scope import Scope, format_scope_key, parse_scope_key
from qp_contracts.ids import BOOK_ID_PATTERN, SCOPE_KEY_STR_PATTERN, SHORT_STR_PATTERN, STRATEGY_ID_PATTERN

strategy_ids = st.from_regex(STRATEGY_ID_PATTERN, fullmatch=True)
book_ids = st.from_regex(BOOK_ID_PATTERN, fullmatch=True)
short_strs = st.from_regex(SHORT_STR_PATTERN, fullmatch=True)


@settings(max_examples=200, deadline=None)
@given(strategy_ids, book_ids)
def test_every_valid_book_scope_fits_scope_key_str(strategy_id: str, book: str) -> None:
    key = format_scope_key(Scope(kind="BOOK", strategy_id=strategy_id, book=book))
    assert parse_scope_key(key).kind == "BOOK"
    assert len(key) <= 86
    assert re.fullmatch(SCOPE_KEY_STR_PATTERN, key, re.ASCII)


@settings(max_examples=200, deadline=None)
@given(short_strs)
def test_short_str_is_contained_in_scope_key_str(value: str) -> None:
    assert re.fullmatch(SCOPE_KEY_STR_PATTERN, value, re.ASCII)


tokens = st.lists(st.sampled_from([*CTL_CAPABILITIES, "unknown_a", "unknown_b"]), max_size=20)


@settings(max_examples=200, deadline=None)
@given(tokens, tokens)
def test_negotiation_is_symmetric_sorted_and_known(offered: list[str], supported: list[str]) -> None:
    result = negotiate_capabilities(tuple(offered), tuple(supported))
    assert result == negotiate_capabilities(tuple(supported), tuple(offered))
    assert list(result) == sorted(set(result))
    assert set(result) <= set(offered) & set(supported) & set(CTL_CAPABILITIES)
