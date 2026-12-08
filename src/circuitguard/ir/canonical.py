"""One canonical wire format for circuit models, digests and signatures."""

from dataclasses import MISSING, fields, is_dataclass
from enum import Enum
from functools import cache
from hashlib import sha256
import json
from math import isfinite
from types import UnionType
from typing import Any, Literal, Self, get_args, get_origin, get_type_hints


def _plain(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return _plain(obj.value)
    if is_dataclass(obj) and not isinstance(obj, type):
        # Optional wire extensions must not invalidate digests of legacy boards.
        return {f.name: _plain(getattr(obj, f.name)) for f in fields(obj)
                if not (f.metadata.get("omit_default") and getattr(obj, f.name) == f.default)}
    if isinstance(obj, dict):
        if not all(isinstance(k, str) for k in obj):
            raise TypeError("JSON object keys must be strings")
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, float):
        if not isfinite(obj):
            raise ValueError("non-finite JSON number")
        return int(obj) if obj.is_integer() else obj
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    raise TypeError(f"unsupported JSON value: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Preserve array order; integral floats (including -0.0) encode as integers."""
    return json.dumps(_plain(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_digest(obj: Any) -> str:
    return sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _unique_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON number: {value}")


def _load(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


@cache
def _schema(cls: type) -> dict:
    hints = get_type_hints(cls)
    return {f.name: (f, hints[f.name]) for f in fields(cls)}


def _field_value(hint, value, path, *, decode=False, allow_empty=False):
    """Check the annotated schema; only wire input may construct nested models."""
    origin, args = get_origin(hint), get_args(hint)

    def item(t, v, label):
        return _field_value(t, v, label, decode=decode, allow_empty=allow_empty)

    if hint is Any:
        return _plain(value)
    if origin is UnionType:
        if value is None and type(None) in args:
            return None
        options = [t for t in args if t is not type(None)]
        if len(options) == 1:
            return item(options[0], value, path)
        for t in options:
            try:
                return item(t, value, path)
            except TypeError:
                continue
    elif origin is Literal:
        if type(value) is str and value in args:
            return value
        raise ValueError(f"{path}: expected one of {args}")
    elif origin is list and isinstance(value, list):
        return [item(args[0], v, f"{path}[{i}]") for i, v in enumerate(value)]
    elif origin is tuple and isinstance(value, (tuple, list)):
        if len(value) != len(args):
            raise ValueError(f"{path}: expected {len(args)} elements")
        return tuple(item(t, v, f"{path}[{i}]") for i, (t, v) in enumerate(zip(args, value)))
    elif origin is dict and isinstance(value, dict):
        return {item(args[0], k, f"{path} key"): item(args[1], v, f"{path}[{k!r}]")
                for k, v in value.items()}
    elif hint is float and type(value) in (int, float):
        try:
            number = float(value)
        except OverflowError as exc:
            raise ValueError(f"{path}: outside float range") from exc
        if not isfinite(number):
            raise ValueError(f"{path}: expected finite number")
        return number
    elif hint is str and isinstance(value, str):
        if not allow_empty and not value.strip():
            raise ValueError(f"{path}: expected non-blank string")
        return str.__str__(value)
    elif hint in (bool, int) and type(value) is hint:
        return value
    elif isinstance(hint, type) and issubclass(hint, Enum) and isinstance(value, str):
        return hint(value)
    elif isinstance(hint, type) and issubclass(hint, _Model):
        if isinstance(value, hint):
            return value
        if decode and isinstance(value, dict):
            return hint.from_dict(value)
    raise TypeError(f"{path}: expected {hint}, got {type(value).__name__}")


class _Model:
    """Shared strict field checking and JSON conversion for public dataclasses."""

    def __post_init__(self):
        for name, (f, hint) in _schema(type(self)).items():
            value = _field_value(hint, getattr(self, name), name, allow_empty=f.default == "")
            object.__setattr__(self, name, value)

    def to_dict(self) -> dict[str, Any]:
        return _plain(self)

    @classmethod
    def _from_dict(cls, data: dict[str, Any], **context) -> Self:
        if not isinstance(data, dict):
            raise TypeError(f"{cls.__name__}: expected object")
        schema = _schema(cls)
        if unknown := data.keys() - schema.keys():
            raise ValueError(f"{cls.__name__}: unknown fields {unknown}")
        kwargs = {}
        for name, (f, hint) in schema.items():
            if name in data:
                v = _field_value(hint, data[name], name, decode=True, allow_empty=f.default == "")
                if f.init:
                    kwargs[name] = v
            elif not f.init or (f.default is MISSING and f.default_factory is MISSING):
                raise ValueError(f"{cls.__name__}: missing {name}")
        return cls(**kwargs, **context)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls._from_dict(data)

    def to_json(self) -> str:
        return canonical_json(self)

    @classmethod
    def from_json(cls, text: str) -> Self:
        return cls.from_dict(_load(text))


def _choice(name: str, value: str, choices: tuple[str, ...]) -> None:
    if value not in choices:
        raise ValueError(f"{name}: expected one of {choices}")


def _orientation(quadrant: str, chirality: str) -> None:
    _choice("pin_1_quadrant", quadrant, ("Q1", "Q2", "Q3", "Q4"))
    _choice("chirality", chirality, ("CW", "CCW"))


def _digest(name: str, value: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or any(
        c not in "0123456789abcdefABCDEF" for c in value
    ):
        raise ValueError(f"{name}: expected 64 hex digits")


def _unique(name: str, values) -> None:
    seen = set()
    for value in values:
        if value in seen:
            raise ValueError(f"{name}: duplicate {value!r}")
        seen.add(value)
