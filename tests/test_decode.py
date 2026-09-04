"""Tests for response-body decoding.

The API is inconsistent about what a body even is: plain text on writes,
JSON on commands, and JSON-inside-JSON on reads.
"""

from __future__ import annotations

import json

import pytest

from marvin_connected_home.client import _decode
from marvin_connected_home.exceptions import MarvinAPIError


class TestPlainText:
    """Write endpoints answer with bare words, and not consistently."""

    @pytest.mark.parametrize(
        "body",
        ["Ok", "OK", "Success", "Perform OTA sent to device: 'eval3-0123456789ABCDEF01234567'"],
    )
    def test_text_bodies(self, body: str) -> None:
        assert _decode(body) == {"message": body}

    def test_empty(self) -> None:
        assert _decode("") == {}
        assert _decode("   \n ") == {}


class TestJson:
    def test_plain_object(self) -> None:
        assert _decode('{"code": 200}') == {"code": 200}

    def test_bare_array_is_wrapped(self) -> None:
        assert _decode("[1, 2]") == {"data": [1, 2]}

    def test_malformed_raises(self) -> None:
        with pytest.raises(MarvinAPIError):
            _decode('{"unterminated": ')


class TestDoubleEncoded:
    """Read endpoints return a JSON string whose content is the real JSON.

    Observed on /houses and /users: the body begins with a quote, not a brace.
    """

    def test_double_encoded_object(self) -> None:
        inner = '{"data": [{"id": "House_71ae0033", "type": "house"}]}'
        body = '"' + inner.replace('"', '\\"') + '"'
        decoded = _decode(body)
        assert decoded["data"][0]["id"] == "House_71ae0033"

    def test_double_encoded_with_crlf(self) -> None:
        """The real payload carries literal \\r\\n escapes inside the string."""
        inner = '{\r\n  "data": [\r\n    {\r\n      "id": "House_x"\r\n    }\r\n  ]\r\n}'
        body = json.dumps(inner)
        decoded = _decode(body)
        assert decoded["data"][0]["id"] == "House_x"

    def test_quoted_plain_string_stays_a_message(self) -> None:
        assert _decode('"Success"') == {"message": "Success"}

    def test_nesting_is_bounded(self) -> None:
        """A pathologically nested body must terminate rather than spin."""
        body = '"' + ('\\"' * 2) + '"'
        _decode(body)  # must simply return, not hang
