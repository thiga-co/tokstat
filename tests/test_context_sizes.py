# SPDX-License-Identifier: MIT
"""Offline unit tests: context sizing of tool results (no agent binary needed)."""
from __future__ import annotations

from tokstat.cli import _result_size


def test_image_blocks_are_counted_apart_not_by_base64_length():
    blob = "A" * 200_000                       # a base64 screenshot
    content = [
        {"type": "text", "text": "ok"},
        {"type": "image", "source": {"type": "base64", "data": blob}},
    ]
    chars, images = _result_size(content)
    assert images == 1
    assert chars < 100                         # the blob never reaches the char count


def test_plain_results_keep_their_length():
    assert _result_size("hello") == (len('"hello"'), 0)
    assert _result_size(None) == (0, 0)
    chars, images = _result_size([{"type": "text", "text": "x" * 1000}])
    assert images == 0 and chars > 1000
