"""Command-line entry point.

    uv run cet-ingest --csv <file> --db <sqlite> --contract <yml>
                      [--param NAME=VALUE ...] [--strict] [-v]

Exit codes (useful for schedulers / CI):
    0  run completed (rows may still have been quarantined unless --strict)
    1  --strict and at least one row was rejected (valid rows are still loaded)
    2  file-level error (invalid contract or broken rule SQL, missing/unreadable CSV or
       DB, non-SQLite or locked DB, bad header, missing target table); nothing loaded,
       but the failed run is still logged in ingestion_logs when the DB is usable
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
import textwrap
from collections.abc import Sequence

from cet_ingest.contract import ContractError
from cet_ingest.pipeline import CsvSchemaError, IngestReport, run_ingestion


def _param(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"expected NAME=VALUE, got {text!r}")
    return name.strip(), value.strip()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cet-ingest",
        description="Ingest a CSV into SQLite, validated by a YAML data contract.",
    )
    parser.add_argument("--csv", required=True, help="Path to the CSV submission.")
    parser.add_argument("--db", required=True, help="Path to the SQLite database.")
    parser.add_argument(
        "--contract", required=True, help="Path to the YAML data contract (contracts/*.yml)."
    )
    parser.add_argument(
        "--param",
        type=_param,
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Override a contract param, e.g. --param min_course_date=2010-01-01 (repeatable).",
    )
    parser.add_argument(
        "--strict", action="store_true", help="Exit with code 1 if any row is rejected."
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Show INFO/DEBUG pipeline logs."
    )
    return parser


_WIDTH = 100  # keep output readable in a standard-width terminal
_DETAIL_INDENT = " " * 6


def _detail(text: str) -> str:
    """Wrap a free-text reason/message under its heading line."""
    return textwrap.fill(
        text, width=_WIDTH, initial_indent=_DETAIL_INDENT, subsequent_indent=_DETAIL_INDENT
    )


def _print_report(report: IngestReport) -> None:
    title = f"Ingestion summary: {report.source_file}"
    print(title)
    print("=" * len(title))
    print(f"  Run id     {report.run_id}   -> ingestion_logs")
    print(f"  Rows read  {report.rows_read:>5}")
    print(f"  Loaded     {report.rows_loaded:>5}   -> {report.target_table}")
    print(f"  Rejected   {report.rows_rejected:>5}   -> rejected_{report.target_table}")
    print(f"  Warnings   {len(report.warnings):>5}   -> ingestion_warnings")

    print("\nRejected rows (not loaded; CET should fix and resubmit)")
    if not report.rejected:
        print("  none")
    for rej in report.rejected:
        print(f"  line {rej.source_line:<4} {report.key_name} {rej.record_key}")
        for reason in rej.reasons:
            print(_detail(reason))

    print("\nWarnings (review recommended)")
    if not report.warnings:
        print("  none")
    for violation, key in report.warnings:
        print(f"  {violation.title:<16} line {violation.line:<4} {report.key_name} {key}")
        print(_detail(violation.message))


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # The printed summary is the user-facing output; logs are opt-in to avoid duplication.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        report = run_ingestion(args.csv, args.db, args.contract, param_overrides=dict(args.param))
    except (ContractError, CsvSchemaError, RuntimeError, OSError, sqlite3.Error) as exc:
        # OSError: missing/unreadable CSV; sqlite3.Error: locked or non-SQLite DB file.
        # Report cleanly with exit 2 instead of a traceback (which would exit 1, like --strict).
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _print_report(report)
    return 1 if args.strict and report.rows_rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
