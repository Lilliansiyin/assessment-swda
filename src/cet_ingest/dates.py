"""Parse free-form date strings against an explicit list of formats from the contract.

Design notes (see docs/adr/0002-date-parsing-day-first.md):

* Each strptime format is compiled into an **anchored regex** first. That lets us tell
  "this value is in a known layout but is not a real date" (``2023-02-29``) apart from
  "this layout is not accepted at all", and stops strptime's leniency from leaking through.
* Ambiguity (``01-02-2024``) is resolved by **which formats the contract lists**. The
  enrolment contract lists only day-first numeric layouts.
* Plausibility (e.g. not before 2000) is a business rule, so it lives in the contract's
  ``quality`` section as SQL, not here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime
from functools import lru_cache

# strptime directive -> regex fragment. Deliberately small; extend with a test when needed.
_DIRECTIVE_PATTERNS: dict[str, str] = {
    "%Y": r"\d{4}",
    "%m": r"\d{1,2}",
    "%d": r"\d{1,2}",
    "%b": r"[A-Za-z]{3}",
    "%B": r"[A-Za-z]{3,9}",
}
SUPPORTED_DIRECTIVES = frozenset(_DIRECTIVE_PATTERNS)
_DIRECTIVE = re.compile(r"%.")


class DateParseError(ValueError):
    """Raised when a raw value cannot be turned into a trustworthy ``date``."""


def unsupported_directives(fmt: str) -> list[str]:
    """Directives in ``fmt`` that this parser cannot compile (used by contract validation)."""
    return sorted({d for d in _DIRECTIVE.findall(fmt) if d not in SUPPORTED_DIRECTIVES})


@lru_cache(maxsize=64)
def _compile(fmt: str) -> re.Pattern[str]:
    parts, pos = [], 0
    for m in _DIRECTIVE.finditer(fmt):
        parts.append(re.escape(fmt[pos : m.start()]))
        parts.append(_DIRECTIVE_PATTERNS[m.group()])
        pos = m.end()
    parts.append(re.escape(fmt[pos:]))
    return re.compile("^" + "".join(parts) + "$", re.IGNORECASE)


def parse_date(raw: str, formats: Iterable[str]) -> date:
    """Parse ``raw`` using the first format whose layout matches.

    Raises:
        DateParseError: empty value, no format layout matches, or the layout matches
            but the date does not exist on the calendar.
    """
    value = (raw or "").strip()
    if not value:
        raise DateParseError("value is empty")

    for fmt in formats:
        if not _compile(fmt).match(value):
            continue
        try:
            # Month names: normalise case ("jul" -> "Jul") for strptime's C locale.
            return datetime.strptime(value.title(), fmt).date()
        except ValueError as exc:
            raise DateParseError(f"'{raw}' is not a valid calendar date") from exc

    raise DateParseError(f"'{raw}' does not match any accepted date format")
