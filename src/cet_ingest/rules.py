"""Evaluate the contract's SQL quality rules over a staged batch.

Flow:
    1. ``stage_rows`` loads the coerced rows into ``temp.staging`` (typed columns, a
       ``<name>__raw`` twin per field, and ``_line`` = CSV line number).
    2. ``evaluate_rules`` runs every rule under a **read-only authoriser**:
         row   -> SELECT * FROM staging WHERE NOT coalesce((<check>), 1)
         batch -> <query>   (must return `_line`)
       and renders each rule's message for every violating row.

Rule SQL is authored, code-reviewed configuration, but it is still treated defensively:
the authoriser allows only reads, function calls and recursive CTEs, and sqlite3
refuses to run more than one statement per call, so a rule cannot modify data even by
mistake.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cet_ingest.contract import Contract, ContractError, QualityRule

STAGING = "staging"  # name rule SQL refers to (lives in the connection's temp schema)

_SQL_TYPES = {"integer": "INTEGER", "number": "REAL", "string": "TEXT", "date": "TEXT"}

# Authoriser action codes a rule query may use; everything else is denied.
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


@dataclass(frozen=True)
class StagedRow:
    line: int  # CSV line number (line 1 = header)
    values: dict[str, Any]  # typed fields + <field>__raw


@dataclass(frozen=True)
class Violation:
    rule: str
    title: str
    severity: str  # "error" | "warning"
    line: int
    message: str


def resolve_params(contract: Contract, overrides: Mapping[str, str]) -> dict[str, Any]:
    """Merge CLI overrides into contract params, coercing to the default's type.

    Typing matters: SQLite compares a REAL with a TEXT '0.01' as "number < text", which
    would silently make a tolerance check always pass.
    """
    params: dict[str, Any] = dict(contract.params)
    for name, text in overrides.items():
        if name not in params:
            raise ContractError(f"unknown param '{name}'; contract defines {sorted(params)}")
        default = params[name]
        try:
            params[name] = type(default)(text) if isinstance(default, int | float) else text
        except ValueError:
            raise ContractError(f"param {name}={text!r} must be {type(default).__name__}") from None
    return params


def stage_rows(conn: sqlite3.Connection, contract: Contract, rows: Sequence[StagedRow]) -> None:
    """(Re)create temp.staging and load the coerced rows into it."""
    columns = ["_line INTEGER PRIMARY KEY"]
    for spec in contract.schema_:
        columns.append(f'"{spec.name}" {_SQL_TYPES[spec.logical_type]}')
        columns.append(f'"{spec.name}__raw" TEXT')
    names = ["_line"] + [n for f in contract.field_names for n in (f, f"{f}__raw")]

    conn.execute(f"DROP TABLE IF EXISTS temp.{STAGING}")
    conn.execute(f"CREATE TEMP TABLE {STAGING} ({', '.join(columns)})")
    conn.executemany(
        f"INSERT INTO temp.{STAGING} ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})",
        [(r.line, *(r.values.get(n) for n in names[1:])) for r in rows],
    )


def _read_only(action: int, *_: Any) -> int:
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def _rule_sql(rule: QualityRule) -> str:
    if rule.type == "row":
        # NULL passes, matching SQL CHECK-constraint semantics; `required` covers nulls.
        return f"SELECT * FROM {STAGING} WHERE NOT coalesce(({rule.check}), 1)"
    assert rule.query is not None
    return rule.query


def _render(rule: QualityRule, row: Mapping[str, Any], params: Mapping[str, Any]) -> str:
    try:
        return " ".join(rule.message.format_map({**params, **row}).split())
    except (KeyError, IndexError, ValueError) as exc:
        raise ContractError(
            f"rule '{rule.name}': message template cannot be rendered ({exc!r}); "
            f"available names: {sorted({**params, **row})}"
        ) from None


def evaluate_rules(
    conn: sqlite3.Connection, contract: Contract, params: Mapping[str, Any]
) -> list[Violation]:
    """Run every quality rule against temp.staging; return violations sorted by line."""
    violations: list[Violation] = []
    conn.set_authorizer(_read_only)
    try:
        for rule in contract.quality:
            try:
                cursor = conn.execute(_rule_sql(rule), dict(params))
                columns = [d[0] for d in cursor.description or ()]
                result = [dict(zip(columns, values, strict=True)) for values in cursor]
            except sqlite3.Error as exc:  # syntax error, unknown column, not authorised...
                raise ContractError(f"rule '{rule.name}' failed: {exc}") from exc
            if "_line" not in columns:
                raise ContractError(f"rule '{rule.name}': query must return a _line column")
            violations.extend(
                Violation(
                    rule.name,
                    rule.title or rule.name,
                    rule.severity,
                    row["_line"],
                    _render(rule, row, params),
                )
                for row in result
            )
    finally:
        conn.set_authorizer(None)
    return sorted(violations, key=lambda v: (v.line, v.severity != "error", v.rule))
