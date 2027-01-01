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
        line = f", see line {exc.lineno}" if hasattr(exc, "lineno") else ""
        raise core.SetupError(
            f"~/.prime/agent/settings.json is not valid JSON{line}; nothing was changed. "
            "Correct it, then run setup again"
        ) from exc


def _encode(value, line="\n"):
    """Serialize JSON as json.dumps(indent=2), but keep decimal numbers exactly.

    `line` is a line break with the indentation of the value.
    """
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
    inner = line + "  "
    if type(value) is list:
        rows = [_encode(item, inner) for item in value]
        return "[" + inner + ("," + inner).join(rows) + line + "]" if rows else "[]"
    if type(value) is dict:
        rows = [
            _encode(key) + ": " + _encode(item, inner) for key, item in value.items()
        ]
        return "{" + inner + ("," + inner).join(rows) + line + "}" if rows else "{}"
    raise core.SetupError("unsupported settings value")


def _document(raw):
    return {} if raw is None else _parse(raw)
