"""Wire Qlik Engine CSV exports into a generated Consumer Sales PBIP."""

from __future__ import annotations

import argparse
import csv
import contextlib
import json
import re
import threading
from pathlib import Path
from typing import Any


_QVD_SOURCE_RE = re.compile(
    r'(?m)^(?P<indent>[ \t]*)Source\s*=\s*Qvd\.Document\('
    r'File\.Contents\(DataFolder\s*&\s*"(?P<qvd>[^"\r\n]+?\.qvd)"\)\)'
    r'\s*\r?\n[ \t]*,[ \t]*\r?\n'
)
_SELECTED_COLUMNS_RE = re.compile(
    r'Table\.SelectColumns\(\s*Source\s*,\s*\{(?P<columns>.*?)\}\s*\)', re.DOTALL
)
_M_STRING_RE = re.compile(r'"((?:[^"]|"")*)"')
_CSV_FIELD_LIMIT = 64 * 1024 * 1024
_CSV_FIELD_LIMIT_LOCK = threading.RLock()


@contextlib.contextmanager
def _bounded_csv_field_limit():
    with _CSV_FIELD_LIMIT_LOCK:
        previous = csv.field_size_limit()
        try:
            if previous < _CSV_FIELD_LIMIT:
                csv.field_size_limit(_CSV_FIELD_LIMIT)
            yield
        finally:
            csv.field_size_limit(previous)


def parse_selected_columns(m_expression: str) -> list[str]:
    match = _SELECTED_COLUMNS_RE.search(m_expression)
    if not match:
        raise ValueError("QVD partition has no Table.SelectColumns(Source, {...}) step")
    return [value.replace('""', '"') for value in _M_STRING_RE.findall(match.group("columns"))]


def rewrite_qvd_partition(m_expression: str, csv_name: str) -> str:
    match = _QVD_SOURCE_RE.search(m_expression)
    if not match:
        raise ValueError("Could not find a Qvd.Document source and comma separator")

    indent = match.group("indent")
    replacement = (
        f'{indent}Source = Csv.Document(File.Contents(DataFolder & "\\\\{csv_name}"), '
        '[Delimiter=",", Encoding=65001, QuoteStyle=QuoteStyle.Csv]),\n'
        f'{indent}PromotedHeaders = Table.PromoteHeaders(Source, [PromoteAllScalars=true]),\n'
    )
    rewritten = m_expression[:match.start()] + replacement + m_expression[match.end():]
    select_match = re.search(r'Table\.SelectColumns\(Source\s*,', rewritten)
    if not select_match:
        raise ValueError("QVD partition has no source-column selection step")
    return (
        rewritten[:select_match.start()]
        + rewritten[select_match.start():].replace(
            "Table.SelectColumns(Source,", "Table.SelectColumns(PromotedHeaders,", 1
        )
    )


def project_rows(
    source_row: dict[str, str], selected_columns: list[str], numeric_fields: set[str],
    column_aliases: dict[str, str] | None = None,
) -> dict[str, str]:
    projected = {}
    for column in selected_columns:
        source_column = (column_aliases or {}).get(column, column)
        value = source_row.get(source_column, "")
        if column in numeric_fields and value.strip() in {"", "-"}:
            value = ""
        projected[column] = value
    return projected


def reconcile_csv_uniqueness(export_dir: Path, manifest: dict[str, Any],
                             source_uniqueness: dict[tuple[str, str], bool]) -> list[dict[str, Any]]:
    conflicts = []
    for table in manifest.get("tables", []):
        table_name = table["name"]
        columns = [field["name"] for field in table.get("fields", [])
                   if source_uniqueness.get((table_name, field["name"])) is True]
        if not columns:
            continue
        seen = {column: set() for column in columns}
        issues = {column: {"blank_rows": 0, "duplicate_rows": 0} for column in columns}
        with _bounded_csv_field_limit(), (export_dir / table["csv_file"]).open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                for column in columns:
                    value = (row.get(column) or "").strip().casefold()
                    if not value:
                        issues[column]["blank_rows"] += 1
                    elif value in seen[column]:
                        issues[column]["duplicate_rows"] += 1
                    else:
                        seen[column].add(value)
        for column, counts in issues.items():
            if counts["blank_rows"] or counts["duplicate_rows"]:
                source_uniqueness[(table_name, column)] = False
                conflicts.append({"table": table_name, "column": column, **counts})
    return conflicts


def wire_project(export_dir: Path, pbip_dir: Path,
                 column_aliases: dict[str, dict[str, str]] | None = None,
                 allow_unverified_field_order: bool = False,
                 allow_potentially_truncated_values: bool = False,
                 allow_oversized_text: bool = False) -> dict[str, Any]:
    manifest_path = export_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Qlik export manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    unverified_tables = [
        table.get("name", "") for table in manifest.get("tables", [])
        if int(table.get("row_count_exported", 0) or 0) > 0
        and len(table.get("fields", [])) > 1
        and table.get("field_order_verified") is not True
    ]
    if unverified_tables and not allow_unverified_field_order:
        raise ValueError(
            "Qlik Engine field order has not been independently verified for these tables; "
            "existing CSV values may be assigned to wrong columns: "
            + ", ".join(unverified_tables)
        )
    truncated_tables = [table.get('name', '') for table in manifest.get('tables', [])
                        if table.get('potentially_truncated_text_cells')]
    if truncated_tables and not allow_potentially_truncated_values:
        raise ValueError('Qlik Engine text values may be truncated; verify them before wiring: '
                         + ', '.join(truncated_tables))
    oversized_tables = [table.get('name', '') for table in manifest.get('tables', [])
                        if table.get('powerbi_oversized_text_cells')]
    if oversized_tables and not allow_oversized_text:
        raise ValueError('Qlik Engine text exceeds the Power BI text limit; verify before wiring: '
                         + ', '.join(oversized_tables))
    tables = {table["name"]: table for table in manifest.get("tables", [])}
    unknown_tables = set(column_aliases or {}) - set(tables)
    if unknown_tables:
        raise ValueError(f"Column aliases reference unknown tables: {sorted(unknown_tables)}")
    tmdl_dir = pbip_dir / f"{pbip_dir.name}.SemanticModel" / "definition" / "tables"
    pq_dirs = [pbip_dir / "power_query", tmdl_dir.parent / "expressions"]
    data_dir = pbip_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    table_results = []

    for tmdl_path in sorted(tmdl_dir.glob("*.tmdl")):
        text = tmdl_path.read_text(encoding="utf-8")
        source_match = _QVD_SOURCE_RE.search(text)
        if not source_match:
            if "Qvd.Document(" in text:
                raise ValueError(f"Unsupported QVD partition in {tmdl_path.name}")
            continue

        qvd_name = source_match.group("qvd")
        table_name = Path(qvd_name.lstrip("\\/")).stem
        exported = tables.get(table_name)
        if not exported or not exported.get("csv_file"):
            raise ValueError(f"No Qlik Engine CSV for QVD-backed table {table_name!r}")
        source_csv = export_dir / exported["csv_file"]
        target_csv = data_dir / f"{table_name}.csv"
        selected_columns = parse_selected_columns(text)
        header_fields = {field["name"] for field in exported.get("fields", [])}
        aliases = (column_aliases or {}).get(table_name, {})
        for target, source in aliases.items():
            if target not in selected_columns or target in header_fields or source not in header_fields:
                raise ValueError(f"Invalid column alias for {table_name}: {target} <- {source}")
        numeric_fields = {
            field["name"]
            for field in exported.get("fields", [])
            if "$numeric" in {str(tag).lower() for tag in field.get("tags", [])}
        }

        with _bounded_csv_field_limit(), source_csv.open(encoding="utf-8-sig", newline="") as source_handle:
            reader = csv.DictReader(source_handle)
            with target_csv.open("w", encoding="utf-8-sig", newline="") as target_handle:
                writer = csv.DictWriter(target_handle, fieldnames=selected_columns)
                writer.writeheader()
                row_count = 0
                for source_row in reader:
                    writer.writerow(project_rows(source_row, selected_columns, numeric_fields, aliases))
                    row_count += 1

        if row_count != int(exported["row_count_exported"]):
            raise ValueError(
                f"Row count mismatch for {table_name}: manifest={exported['row_count_exported']} "
                f"written={row_count}"
            )

        rewritten = rewrite_qvd_partition(text, target_csv.name)
        tmdl_path.write_text(rewritten, encoding="utf-8")
        for pq_dir in pq_dirs:
            pq_path = pq_dir / f"{table_name}.pq"
            if pq_path.exists():
                pq_text = pq_path.read_text(encoding="utf-8")
                pq_path.write_text(rewrite_qvd_partition(pq_text, target_csv.name), encoding="utf-8")

        table_results.append(
            {
                "table": table_name,
                "rows": row_count,
                "source_columns": len(header_fields),
                "model_columns": len(selected_columns),
                "blank_filled_columns": sorted(set(selected_columns) - header_fields - set(aliases)),
                "column_aliases": aliases,
                "csv": str(target_csv),
            }
        )

    data_folder = str(data_dir.resolve()).replace("\\", "\\\\")
    expressions = pbip_dir / f"{pbip_dir.name}.SemanticModel" / "definition" / "expressions.tmdl"
    expression_text = expressions.read_text(encoding="utf-8")
    expression_text, count = re.subn(
        r'(?m)^expression DataFolder = "[^"]*" meta ',
        f'expression DataFolder = "{data_folder}" meta ',
        expression_text,
        count=1,
    )
    if count != 1:
        raise ValueError("Could not locate DataFolder parameter expression")
    expressions.write_text(expression_text, encoding="utf-8")

    result = {
        "pbip_dir": str(pbip_dir),
        "source_export_dir": str(export_dir),
        "data_folder": str(data_dir),
        "table_count": len(table_results),
        "tables": table_results,
        "unverified_field_order_tables": unverified_tables,
        "potentially_truncated_tables": truncated_tables,
        "powerbi_oversized_text_tables": oversized_tables,
        "warning": (
            "Any unverified field orders must be independently checked against Qlik. "
            "Unmapped internal Qlik key fields not exposed by GetTableData are present as nulls. "
            "Explicit column aliases must be independently verified against Qlik."
        ),
    }
    (pbip_dir / "qvf_engine_wiring_manifest.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (data_dir / "README.md").write_text(
        "# Qlik Engine CSV sources\n\n"
        "These CSV files were exported from the Qlik Engine's currently loaded app state. "
        "Each table is row-count checked against the Engine metadata. "
        "Caller-provided field ordering must also be verified independently against Qlik.\n\n"
        "Qlik internal key columns that the Engine does not expose through GetTableData are blank-filled unless "
        "an explicit source-column alias is provided. Aliases require independent verification against Qlik. "
        "Blank-filled columns preserve the generated schema, but "
        "relationships that depend on those keys do not filter "
        "correctly until the original key values or source QVDs are available. See `qvf_engine_wiring_manifest.json`.\n",
        encoding="utf-8",
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-dir", type=Path, required=True)
    parser.add_argument("--pbip-dir", type=Path, required=True)
    parser.add_argument("--column-alias", action="append", default=[], metavar="TABLE.TARGET=SOURCE")
    parser.add_argument("--allow-unverified-field-order", action="store_true",
                        help="Allow legacy CSV exports whose field ordering was independently checked")
    parser.add_argument("--allow-potentially-truncated-values", action="store_true",
                        help="Allow CSV exports containing values that may have been truncated")
    parser.add_argument("--allow-oversized-text", action="store_true",
                        help="Allow text that may be truncated when loaded into Power BI")
    args = parser.parse_args()
    aliases: dict[str, dict[str, str]] = {}
    for spec in args.column_alias:
        target, separator, source = spec.partition("=")
        table, dot, column = target.partition(".")
        if not separator or not dot or not table or not column or not source:
            parser.error("--column-alias must have the form TABLE.TARGET=SOURCE")
        if column in aliases.setdefault(table, {}):
            parser.error(f"Duplicate alias for {table}.{column}")
        aliases[table][column] = source
    result = wire_project(args.export_dir, args.pbip_dir, aliases, args.allow_unverified_field_order,
                          args.allow_potentially_truncated_values, args.allow_oversized_text)
    print({"tables": result["table_count"], "data_folder": result["data_folder"]})


if __name__ == "__main__":
    main()