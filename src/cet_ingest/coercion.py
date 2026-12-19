"""Turn a raw CSV row into typed values according to the contract's ``schema``.

This is the only validation that is *not* SQL: raw strings must become typed values
before SQL rules can reason about them. A row with any coercion error is rejected
(there is no meaningful typed value to load), so these errors are always severity error.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from cet_ingest.contract import FieldSpec
from cet_ingest.dates import DateParseError, parse_date


def _coerce(value: str, spec: FieldSpec) -> Any:
    """Return the typed value or raise ValueError with a human-readable message."""
    match spec.logical_type:
        case "string":
            return value
        case "integer":
            try:
                return int(value)
            except ValueError:
                raise ValueError(f"'{value}' is not an integer") from None
        case "number":
            try:
                number = float(value)
            except ValueError:
                raise ValueError(f"'{value}' is not a number") from None
            if not math.isfinite(number):
                raise ValueError(f"'{value}' is not a number")
            return number
        case "date":
            try:
                return parse_date(value, spec.formats).isoformat()
            except DateParseError as exc:
                raise ValueError(str(exc)) from None
    raise AssertionError(f"unhandled logicalType {spec.logical_type}")  # pragma: no cover


def coerce_row(
    raw: Mapping[str, str | None], schema: Sequence[FieldSpec]
) -> tuple[dict[str, Any], list[str]]:
    """Coerce every field; collect *all* errors so the CET can fix them in one go.

    Returns ``(values, errors)``. ``values`` holds ``<field>`` (typed, or None on error)
    and ``<field>__raw`` (the submitted text) for every schema field.
    """
    values: dict[str, Any] = {}
    errors: list[str] = []
    for spec in schema:
        text = (raw.get(spec.name) or "").strip()
        values[f"{spec.name}__raw"] = raw.get(spec.name)
        if not text:
            values[spec.name] = None
            if spec.required:
                errors.append(f"{spec.name}: is required")
            continue
        try:
            values[spec.name] = _coerce(text, spec)
        except ValueError as exc:
            values[spec.name] = None
            errors.append(f"{spec.name}: {exc}")
    return values, errors
