"""YAML data contract: loading and validation.

The contract (``contracts/*.yml``) is the single source of truth for what a valid
submission looks like:

* ``schema``  -> the shape of a row: columns, logical types, required, date formats.
* ``quality`` -> every rule, as SQL, each with a severity (``error`` | ``warning``).

The contract file is itself validated here with pydantic ("the contract of the contract"),
so a typo in YAML fails fast with a precise message instead of misbehaving mid-run.
See docs/adr/0003-data-contract-and-severities.md.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from cet_ingest.dates import SUPPORTED_DIRECTIVES, unsupported_directives

# Column/table names are interpolated into generated DDL/DML, so they must be plain
# identifiers. (Rule SQL is different: it is authored SQL and runs read-only.)
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

LogicalType = Literal["string", "integer", "number", "date"]
Severity = Literal["error", "warning"]


class ContractError(ValueError):
    """The contract file is missing, unparseable or semantically invalid."""


def _check_identifier(value: str, what: str) -> str:
    if not _IDENTIFIER.match(value):
        raise ValueError(f"{what} '{value}' is not a valid SQL identifier")
    return value


class _Strict(BaseModel):
    # Unknown keys are errors: a misspelt `severty:` must not be silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class FieldSpec(_Strict):
    name: str
    logical_type: LogicalType = Field(alias="logicalType")
    required: bool = False
    description: str | None = None
    formats: tuple[str, ...] = ()  # date only: accepted strptime formats, tried in order

    @field_validator("name")
    @classmethod
    def _name_is_identifier(cls, v: str) -> str:
        return _check_identifier(v, "field name")

    @model_validator(mode="after")
    def _formats_match_type(self) -> FieldSpec:
        if self.logical_type == "date":
            if not self.formats:
                raise ValueError(f"date field '{self.name}' needs at least one entry in formats")
            for fmt in self.formats:
                if bad := unsupported_directives(fmt):
                    raise ValueError(
                        f"field '{self.name}': unsupported date directive(s) {bad} in "
                        f"'{fmt}'; supported: {sorted(SUPPORTED_DIRECTIVES)}"
                    )
        elif self.formats:
            raise ValueError(f"formats is only valid for date fields ('{self.name}')")
        return self


class QualityRule(_Strict):
    name: str
    title: str | None = None  # short human label for reports; defaults to name
    description: str | None = None
    dimension: str | None = None  # ODCS-style: validity, uniqueness, consistency, ...
    type: Literal["row", "batch"]
    severity: Severity
    check: str | None = None  # row: SQL boolean expression
    query: str | None = None  # batch: SQL SELECT returning `_line` per violation
    message: str

    @field_validator("name")
    @classmethod
    def _name_is_identifier(cls, v: str) -> str:
        return _check_identifier(v, "rule name")

    @model_validator(mode="after")
    def _exactly_one_sql_body(self) -> QualityRule:
        expected = "check" if self.type == "row" else "query"
        has_check, has_query = self.check is not None, self.query is not None
        if (has_check, has_query) != (expected == "check", expected == "query"):
            raise ValueError(
                f"rule '{self.name}' (type {self.type}) must define exactly one of "
                f"check/query: '{expected}'"
            )
        if self.title is None:
            object.__setattr__(self, "title", self.name)
        return self


class SourceSpec(_Strict):
    format: Literal["csv"] = "csv"
    encoding: str = "utf-8-sig"
    header: Literal["exact"] = "exact"


class TargetSpec(_Strict):
    table: str
    key: Annotated[list[str], Field(min_length=1)]

    @field_validator("table")
    @classmethod
    def _table_is_identifier(cls, v: str) -> str:
        return _check_identifier(v, "target.table")


class Contract(_Strict):
    api_version: Literal["v1"] = Field(alias="apiVersion")
    kind: Literal["DataContract"]
    id: str
    version: str
    info: dict[str, Any] = Field(default_factory=dict)
    source: SourceSpec = Field(default_factory=SourceSpec)
    target: TargetSpec
    params: dict[str, str | int | float] = Field(default_factory=dict)
    schema_: Annotated[list[FieldSpec], Field(alias="schema", min_length=1)]
    quality: list[QualityRule] = Field(default_factory=list)

    @property
    def field_names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.schema_)

    @model_validator(mode="after")
    def _cross_references(self) -> Contract:
        names = self.field_names
        if len(set(names)) != len(names):
            raise ValueError("duplicate field name in schema")
        if missing := [k for k in self.target.key if k not in names]:
            raise ValueError(f"target.key column(s) {missing} are not in schema")
        rule_names = [r.name for r in self.quality]
        if dupes := sorted({n for n in rule_names if rule_names.count(n) > 1}):
            raise ValueError(f"duplicate rule name(s) {dupes}")
        # Params and staged columns share one namespace in message templates.
        reserved = set(names) | {f"{n}__raw" for n in names} | {"_line"}
        if clash := sorted(set(self.params) & reserved):
            raise ValueError(f"params {clash} collide with staging column names")
        for p in self.params:
            _check_identifier(p, "param name")
        return self


def _format_errors(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        lines.append(f"  - {loc}: {err['msg'].removeprefix('Value error, ')}")
    return "\n".join(lines)


def load_contract(path: Path | str) -> Contract:
    """Read and validate a contract file. Raises ContractError with every problem listed."""
    path = Path(path)
    if not path.is_file():
        raise ContractError(f"contract file not found: {path}")
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))  # safe_load: no YAML tags
    except yaml.YAMLError as exc:
        raise ContractError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise ContractError(f"{path}: top level must be a mapping")
    try:
        return Contract.model_validate(doc)
    except ValidationError as exc:
        raise ContractError(f"{path}: invalid contract\n{_format_errors(exc)}") from exc


def main(argv: list[str] | None = None) -> int:
    """`python -m cet_ingest.contract <file>`: validate a contract and list its rules."""
    import sys

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m cet_ingest.contract <contract.yml>", file=sys.stderr)
        return 2
    try:
        contract = load_contract(args[0])
    except ContractError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"{contract.id} v{contract.version} -> {contract.target.table}")
    print(f"params: {contract.params}")
    for rule in contract.quality:
        print(f"  {rule.severity:<8} {rule.type:<6} {rule.name:<28} {rule.title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
