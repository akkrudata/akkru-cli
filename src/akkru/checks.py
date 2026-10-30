"""Checking a command against the tool definitions saved on this machine, so that a call the API
would refuse is refused here and never sent.

This only spares the round trip. The API checks every call itself and relies on none of it. Each
refusal is the one the API gives (code, sentence, ``params``, ``accepted``, hint), with
``source`` ``cli``: the tool layer's checks of names, flags and choices, then the values against
each parameter's schema (types, bounds, lengths, lists, required keys, patterns, dates). Value
checks are never stricter than the API: a value the API turns into the right type (``"2025"`` for
a year, a Unix time for a date) passes. Which parameters can go together is left to the API: it
depends on how the API answers each action, which the definitions do not say.
"""
from __future__ import annotations

import datetime
import math
import re
from typing import Any

from akkru.client import CliError, value_text

_INTEGER = re.compile(r"[+-]?\d+")
_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BOOLEAN_TEXT = {"true", "false", "1", "0", "yes", "no", "on", "off", "t", "f", "y", "n"}

# The API's hint for each code these checks give.
_HINTS = {
    "TOOL_PARAM_MISSING": "Pass one of the parameters in params.",
    "TOOL_PARAM_INVALID": "Use one of the values in accepted.",
    "TOOL_PARAM_NOT_ACCEPTED": "Remove the parameters in params; this action takes only those in accepted.",
    "TOOL_PARAM_CONFLICT": "Remove or change some of the parameters in params.",
    "VALIDATION_ERROR": "Correct the parameters listed in fields and call again.",
}


def _refused(code: str, message: str, **fields: Any) -> CliError:
    return CliError(code, message, _HINTS.get(code), **fields)


def _names(names: list[str], conjunction: str) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {conjunction} {names[-1]}"


# ---------------------------------------------------------------------------
# Flags (as the API reads them)
# ---------------------------------------------------------------------------

def _resolve(schema: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return defs.get(ref[len("#/$defs/"):], {})
    return schema


def _types(schema: dict[str, Any], defs: dict[str, Any]) -> list[str]:
    """The JSON types a parameter's schema allows, following ``$ref`` and ``anyOf``."""
    schema = _resolve(schema, defs)
    if "anyOf" in schema:
        return [t for option in schema["anyOf"] for t in _types(option, defs)]
    kind = schema.get("type")
    if isinstance(kind, list):
        return list(kind)
    if kind:
        return [kind]
    if "enum" in schema:
        return sorted({"string" if isinstance(v, str) else "integer" for v in schema["enum"]})
    return []


def _expected(types: list[str]) -> str:
    words = {"integer": "an integer", "number": "a number", "boolean": "true or false", "string": "text"}
    return " or ".join(dict.fromkeys(words.get(t, t) for t in types))


def _flag_value(flag: str, param: str, raw: Any, types: list[str]) -> Any:
    """A flag's text as a value of its parameter's type (``True``: given without a value)."""
    scalar = [t for t in types if t not in ("array", "object")]
    if types and not scalar:
        raise _refused("TOOL_FLAG_INVALID", f"`--{flag}` cannot be given as a flag; pass {param} in `--json`.",
                       params=[param])
    if raw is True:
        if not types or "boolean" in types:
            return True
        raise _refused("TOOL_FLAG_INVALID", f"`--{flag}` needs a value ({_expected(scalar)}).", params=[param])
    if not types:
        return raw
    text = raw.strip()
    if "integer" in scalar and _INTEGER.fullmatch(text):
        return int(text)
    if "number" in scalar and _NUMBER.fullmatch(text):
        return float(text)
    if "boolean" in scalar and text.lower() in ("true", "false"):
        return text.lower() == "true"
    if "string" in scalar:
        return raw
    raise _refused("TOOL_FLAG_INVALID",
                   f"Invalid value for `--{flag}`: {value_text(raw)} is not {_expected(scalar)}.", params=[param])


# ---------------------------------------------------------------------------
# Values (never stricter than the API)
# ---------------------------------------------------------------------------

def _number(value: Any) -> float | None:
    """A value as the API reads a number: a number, or text such as "2025", "2025.0", "1_000",
    "inf" (bounds are not checked on NaN)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _is(value: Any, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool) or value in (0, 1) or (
            isinstance(value, str) and value.strip().lower() in _BOOLEAN_TEXT)
    if kind == "integer":
        if isinstance(value, (bool, int)):
            return True
        number = _number(value)
        return number is not None and math.isfinite(number) and number.is_integer()
    if kind == "number":
        return _number(value) is not None
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    return True


_TYPE_ERRORS = {
    "integer": ("int_type", "Input should be a valid integer"),
    "number": ("float_type", "Input should be a valid number"),
    "boolean": ("bool_type", "Input should be a valid boolean"),
    "string": ("string_type", "Input should be a valid string"),
    "array": ("list_type", "Input should be a valid list"),
    "object": ("dict_type", "Input should be a valid object"),
}


def _date_ok(value: Any) -> bool:
    """Whether the API could read ``value`` as a date: "YYYY-MM-DD" (a time after it is the API's
    to judge) or a number (a Unix time)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if not isinstance(value, str):
        return False
    if _NUMBER.fullmatch(value):
        return True
    if not _DATE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value[:10])
    except ValueError:
        return False
    return len(value) == 10 or value[10] in "Tt _"


def _field(kind: str, loc: list[Any], msg: str, value: Any) -> dict[str, Any]:
    return {"type": kind, "loc": loc, "msg": msg, "input": value}


def _bound(n: float) -> str:
    return str(int(n)) if float(n).is_integer() else str(n)


def _choices(values: list[Any]) -> str:
    quoted = [f"'{v}'" if isinstance(v, str) else str(v) for v in values]
    return _names(quoted, "or")


def _problems(value: Any, schema: dict[str, Any], defs: dict[str, Any], loc: list[Any]) -> list[dict[str, Any]]:
    schema = _resolve(schema, defs)
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        failed = []
        for option in options:
            found = _problems(value, option, defs, loc)
            if not found:
                return []
            failed.append((option, found))
        # report the option of the value's own kind, else the first
        for option, found in failed:
            if any(_is(value, t) for t in _types(option, defs) if t not in ("null",)):
                return found
        return failed[0][1]
    if "enum" in schema:
        if any(type(value) is type(v) and value == v for v in schema["enum"]):
            return []
        return [_field("literal_error", loc, f"Input should be {_choices(schema['enum'])}", value)]
    if schema.get("format") == "date":
        # the API also takes a date-time at midnight and a Unix time, not only "YYYY-MM-DD"
        if _date_ok(value):
            return []
        return [_field("date_from_datetime_parsing", loc, "Input should be a valid date or datetime", value)]
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else ([kinds] if kinds else [])
    if kinds and not any(_is(value, k) for k in kinds):
        kind, msg = _TYPE_ERRORS.get(kinds[0], ("type_error", "Input has an invalid type"))
        return [_field(kind, loc, msg, value)]
    out: list[dict[str, Any]] = []
    number = _number(value) if not isinstance(value, bool) and any(k in ("integer", "number") for k in kinds) else None
    if number is not None:
        if "minimum" in schema and number < schema["minimum"]:
            out.append(_field("greater_than_equal", loc,
                              f"Input should be greater than or equal to {_bound(schema['minimum'])}", value))
        if "maximum" in schema and number > schema["maximum"]:
            out.append(_field("less_than_equal", loc,
                              f"Input should be less than or equal to {_bound(schema['maximum'])}", value))
    if isinstance(value, str):
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            out.append(_field("string_pattern_mismatch", loc, f"String should match pattern '{schema['pattern']}'",
                              value))
        if "minLength" in schema and len(value) < schema["minLength"]:
            n = schema["minLength"]
            out.append(_field("string_too_short", loc,
                              f"String should have at least {n} character{'s' if n != 1 else ''}", value))
        # surrounding spaces a request model strips before measuring do not count here
        if "maxLength" in schema and len(value.strip()) > schema["maxLength"]:
            out.append(_field("string_too_long", loc, f"String should have at most {schema['maxLength']} characters",
                              value))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append(_field("too_short", loc, f"List should have at least {schema['minItems']} item"
                              f"{'s' if schema['minItems'] != 1 else ''} after validation, not {len(value)}", value))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append(_field("too_long", loc, f"List should have at most {schema['maxItems']} items after "
                              f"validation, not {len(value)}", value))
        if "items" in schema:
            for i, item in enumerate(value):
                out += _problems(item, schema["items"], defs, [*loc, i])
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                out += _problems(item, properties[key], defs, [*loc, key])
            elif schema.get("additionalProperties") is False:
                out.append(_field("extra_forbidden", [*loc, key], "Extra inputs are not permitted", item))
        for key in schema.get("required", []):
            if key not in value:
                out.append(_field("missing", [*loc, key], "Field required", value))
    return out


# ---------------------------------------------------------------------------
# One command
# ---------------------------------------------------------------------------

def check(tool: dict[str, Any], action: dict[str, Any], params: dict[str, Any], flags: dict[str, Any]) -> None:
    """Refuse the command (``CliError``) when the API would; ``params`` is ``--json``, ``flags``
    the other options as typed. The same order as the API's own checks."""
    schema = action["schema"]
    defs = schema.get("$defs", {})
    properties = schema["properties"]
    accepted = list(properties)
    command = f"`akkru {tool['name']} {action['name']}`"
    if "action" in params:
        raise _refused("TOOL_PARAM_NOT_ACCEPTED", f"{command} does not take action.", params=["action"],
                       accepted=accepted)
    given = {k: v for k, v in params.items() if v is not None}
    from_flags: dict[str, str] = {}
    for flag, raw in flags.items():
        param = flag.replace("-", "_")
        if param == "action":
            raise _refused("TOOL_PARAM_NOT_ACCEPTED", f"{command} does not take action.", params=["action"],
                           accepted=accepted)
        if param in params:
            raise _refused("TOOL_PARAM_CONFLICT", f"`--{flag}` and {param} in `--json` give the same parameter twice.",
                           params=[param])
        if param in from_flags:
            raise _refused("TOOL_PARAM_CONFLICT", f"`--{from_flags[param]}` and `--{flag}` give the same parameter "
                           "twice.", params=[param])
        from_flags[param] = flag
        given[param] = _flag_value(flag, param, raw, _types(properties[param], defs)) if param in properties else raw
    extra = sorted(k for k in given if k not in properties)
    if extra:
        raise _refused("TOOL_PARAM_NOT_ACCEPTED", f"{command} does not take {_names(extra, 'or')}.", params=extra,
                       accepted=accepted)
    one_of = [r["required"][0] for r in schema.get("anyOf", []) if r.get("required")]
    if one_of and not any(p in given for p in one_of):
        raise _refused("TOOL_PARAM_MISSING", f"Missing parameter: {_names(one_of, 'or')}.", params=one_of)
    for selector, values in (action.get("selectors") or {}).items():
        if selector in given and not any(type(given[selector]) is type(v) and given[selector] == v for v in values):
            raise _refused("TOOL_PARAM_INVALID", f"Invalid value for {selector}: {value_text(given[selector])}.",
                           params=[selector], accepted=values)
    # detail is left to the API: an action without detail levels ignores any value
    fields = [f for name, value in given.items() if name != "detail"
              for f in _problems(value, properties[name], defs, [name])]
    if fields:
        message = " | ".join(f"{'.'.join(str(p) for p in f['loc'])}: {f['msg']}" for f in fields)
        raise _refused("VALIDATION_ERROR", message, fields=fields)
