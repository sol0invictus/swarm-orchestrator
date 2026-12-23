"""The one check of config values: a dataclass field's type, and the rule its metadata declares."""

import copy
import difflib
from dataclasses import MISSING, field, fields
from types import UnionType
from typing import Any, get_args, get_origin

from .errors import SwarmError


class ConfigError(SwarmError):
    """What is wrong with a config, in one line that names the table and the key."""


def checked(default: Any = MISSING, **check) -> Any:
    """A field with what its value must be, beyond its type. Numbers: `min` (0 unless given; None for
    no bound), `above`, `max`. Strings: `choices`, or `registry`, the mods.py registry of a named choice
    (checked once the run's mods are known; "" is always allowed), or a `pattern` ("" is allowed when
    the field has a default). `live=False`: read only at start."""
    if isinstance(default, list | dict):
        return field(default_factory=lambda: copy.deepcopy(default), metadata=check)
    return field(default=default, metadata=check)


def _fits(kind, value) -> bool:
    if kind is float:
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if get_origin(kind) is list:
        return isinstance(value, list) and all(_fits(get_args(kind)[0], v) for v in value)
    if isinstance(kind, UnionType):
        return any(_fits(k, value) for k in get_args(kind))
    return isinstance(value, kind)


KINDS = {bool: "true or false", int: "a whole number", float: "a number", str: "a string", dict: "a table"}


def _kind(kind) -> str:
    if get_origin(kind) is list:
        return f"a list of {'whole numbers' if get_args(kind)[0] is int else 'strings'}"
    return KINDS.get(kind, "a number")  # float | None


def check_value(where: str, f, value) -> Any:
    """`value` for field `f`, checked against its type and its rule (see checked)."""
    if not _fits(f.type, value):
        raise ConfigError(f"{where} must be {_kind(f.type)}, not {value!r}")
    rule = f.metadata
    for v in value if isinstance(value, list) else [value]:
        if not isinstance(v, int | float) or isinstance(v, bool):
            continue
        if (low := rule.get("min", 0)) is not None and v < low:
            raise ConfigError(f"{where} must be at least {low}, not {v!r}")
        if "above" in rule and v <= rule["above"]:
            raise ConfigError(f"{where} must be more than {rule['above']}, not {v!r}")
        if "max" in rule and v > rule["max"]:
            raise ConfigError(f"{where} must be at most {rule['max']}, not {v!r}")
    if "pattern" in rule and (value or f.default is MISSING) and not rule["pattern"].match(value):
        raise ConfigError(f"{where} {value!r} must match {rule['pattern'].pattern}")
    if "choices" in rule and value not in rule["choices"]:
        raise ConfigError(f"{where} must be one of {', '.join(rule['choices'])}, not {value!r}")
    return value


def unknown(where: str, key: str, known) -> ConfigError:
    near = difflib.get_close_matches(key, list(known), 1)
    return ConfigError(f"{where}: unknown key {key!r}" + (f" (did you mean {near[0]!r}?)" if near else ""))


def make(cls, data, where: str):
    """An instance of the dataclass `cls` from a config table: every key known, every value of its
    field's type and within its rule. The one place a config value is checked."""
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a table, not {data!r}")
    known = {f.name: f for f in fields(cls)}
    for key in data:
        if key not in known:
            raise unknown(where, key, known)
    for f in known.values():
        if f.name not in data and f.default is MISSING and f.default_factory is MISSING:
            raise ConfigError(f"{where}: {f.name} is required")
    return cls(**{k: check_value(f"{where} {k}", known[k], v) for k, v in data.items()})
