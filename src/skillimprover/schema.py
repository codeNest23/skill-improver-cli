"""Checks a model's reply against the JSON Schema a stage asked for. Covers the
keywords this package's schemas use; smaller models need the check most."""

from __future__ import annotations

import json
import re

_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool,
    "number": (int, float), "integer": int, "null": type(None),
}
_THINKING = re.compile(r"<think>.*?</think>", re.DOTALL)


def problem(value, schema: dict, where: str = "reply") -> str | None:
    """None if `value` conforms, otherwise what is wrong with it."""
    allowed = schema.get("type")
    if allowed:
        names = allowed if isinstance(allowed, list) else [allowed]
        # bool is an int in Python, but not a number in JSON Schema.
        if not any(isinstance(value, _TYPES[n]) and not (isinstance(value, bool) and n != "boolean") for n in names):
            return f"{where} should be {' or '.join(names)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where} should be one of {schema['enum']}"
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                return f"{where} is missing '{key}'"
        extra = schema.get("additionalProperties")
        for key, item in value.items():
            child = schema.get("properties", {}).get(key, extra if isinstance(extra, dict) else None)
            if child and (found := problem(item, child, f"{where}.{key}")):
                return found
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            if found := problem(item, schema["items"], f"{where}[{index}]"):
                return found
    return None


def extract_object(text: str) -> dict | None:
    """The first JSON object in a reply that may wrap it in prose, a code
    fence or a reasoning block."""
    text = _THINKING.sub("", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    return None
