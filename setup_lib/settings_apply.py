"""Parse and serialize settings while preserving unrelated decimal values."""

import decimal
import json

from . import core


MAX_SETTINGS_BYTES = 4 * 1024 * 1024


def _parse(raw):
    if len(raw) > MAX_SETTINGS_BYTES:
        raise core.SetupError("settings exceeds the 4 MiB safety limit")
    try:
        result = json.loads(
            raw,
            object_pairs_hook=core._unique_pairs,
            parse_float=decimal.Decimal,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
        if type(result) is not dict:
            raise ValueError()
        return result
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise core.SetupError("invalid settings JSON; no changes made") from exc


def _encode(value):
    """Serialize JSON without converting unrelated decimal numbers to floats."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, decimal.Decimal) and value.is_finite():
        return str(value)
    if type(value) is str:
        return json.dumps(value, ensure_ascii=True)
    if type(value) is list:
        return "[" + ",".join(_encode(item) for item in value) + "]"
    if type(value) is dict:
        return (
            "{"
            + ",".join(
                _encode(key) + ":" + _encode(item) for key, item in value.items()
            )
            + "}"
        )
    raise core.SetupError("unsupported settings value")


def _document(raw):
    return {} if raw is None else _parse(raw)
