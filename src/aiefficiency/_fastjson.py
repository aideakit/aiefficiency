"""json.loads for a hook process, without importing json (1.9.9, hook cost).

`import json` imports re, and re with its enum, functools and collections cost a hook process about 12 ms of the
50 ms an ordinary command takes (whole-process timings); the rest of the early path costs about 4 ms. The
C scanner json itself decodes with is the builtin `_json`, which imports nothing.

loads(text) returns what json.loads(text) returns and raises what it raises. The short way covers one JSON object
with nothing but JSON whitespace around it, which is every hook payload; any other text, and any error of the short
way, goes to json.loads itself.
"""

from __future__ import annotations

_WHITESPACE = " \t\n\r"  # json.decoder.WHITESPACE
_SCAN = None


class _Context:
    """The attributes _json.make_scanner reads from a json.JSONDecoder, with that class's default values."""

    strict = True
    object_hook = None
    object_pairs_hook = None
    parse_float = float
    parse_int = int
    parse_constant = {"-Infinity": float("-inf"), "Infinity": float("inf"), "NaN": float("nan")}.__getitem__


def loads(text):
    global _SCAN
    if isinstance(text, str):
        try:
            if _SCAN is None:
                import _json

                _SCAN = _json.make_scanner(_Context)
            body = text.strip(_WHITESPACE)
            if body[:1] == "{":
                value, end = _SCAN(body, 0)
                if end == len(body):
                    return value
        except Exception:  # noqa: BLE001, S110 - json.loads below gives the result or the error of record
            pass
    import json

    return json.loads(text)
