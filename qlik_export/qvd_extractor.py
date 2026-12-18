"""Resolve literal QVD sources in a Qlik load script and export them to CSV.

This extracts referenced QVD tables as stored. It does not execute the Qlik
load script, so aliases, filters, joins and transformations are not applied.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_PATH_TOKEN = r'(?:\[[^\]\r\n]*\.qvd\]|"(?:[^"]|"")*\.qvd"|\'(?:[^\']|\'\')*\.qvd\'|[^\s;()]+\.qvd)'
_QVD_FROM = re.compile(
    rf'\bFROM\s+(?P<path>{_PATH_TOKEN})\s*(?:\(\s*qvd\s*\))?',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class QvdReference:
    path: str
    line: int


class QvdReaderUnavailable(RuntimeError):
    """Raised when the optional PyQvd dependency is not installed."""


def _mask_comments_and_literals(script: str) -> str:
    """Mask comments and non-path literals while retaining QVD FROM paths."""
    chars = list(script)
    index = 0
    while index < len(script):
        if script.startswith("//", index):
            end = script.find("\n", index)
            end = len(script) if end < 0 else end
            for position in range(index, end):
                chars[position] = " "
            index = end
            continue
        if script.startswith("/*", index):
            end = script.find("*/", index + 2)
            end = len(script) if end < 0 else end + 2
            for position in range(index, end):
                if chars[position] not in "\r\n":
                    chars[position] = " "
            index = end
            continue
        if script[index] in "'\"[":
            start = index
            opener = script[index]
            closer = "]" if opener == "[" else opener
            index += 1
            while index < len(script):
                if script[index] == closer:
                    if index + 1 < len(script) and script[index + 1] == closer:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            token = script[start:index]
            prefix = script[:start].rstrip()
            is_qvd_from_path = bool(
                re.search(r"(?i)\bFROM$", prefix)
                and token.casefold().endswith(".qvd" + closer)
            )
            if not is_qvd_from_path:
                for position in range(start, index):
                    if chars[position] not in "\r\n":
                        chars[position] = " "
            continue
        index += 1
    return "".join(chars)


def _unquote_path(token: str) -> str:
    token = token.strip()
    if token.startswith("[") and token.endswith("]"):
        return token[1:-1].replace("]]", "]").strip()
    if token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("''", "'").strip()
    if token.startswith('"') and token.endswith('"'):
        return token[1:-1].replace('""', '"').strip()
    return token


def find_qvd_references(script: str) -> list[QvdReference]:
    """Find literal QVD paths used by FROM clauses, excluding comments."""
    if not isinstance(script, str) or not script:
        return []
    searchable = _mask_comments_and_literals(script)
    references = []
    for match in _QVD_FROM.finditer(searchable):
        path = _unquote_path(match.group("path"))
        if path.casefold().endswith(".qvd"):
            references.append(QvdReference(path, script.count("\n", 0, match.start()) + 1))
    return references


def _within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _existing_unique(candidates: list[Path], *, root: Path | None = None) -> tuple[Path | None, str]:
    existing = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not resolved.is_file() or (root is not None and not _within(resolved, root)):
            continue
        if resolved not in existing:
            existing.append(resolved)
    if len(existing) == 1:
        return existing[0], "resolved"
    if len(existing) > 1:
        return None, "ambiguous"
    return None, "not_found"


def resolve_qvd_path(
    reference: str,
    qvf_path: str | Path,
    *,
    qvd_dirs: list[str | Path] | None = None,
    lib_mappings: dict[str, str | Path] | None = None,
) -> tuple[Path | None, str]:
    """Resolve a literal QVD path without guessing a Qlik connection folder."""
    if "$(" in reference:
        return None, "dynamic_reference"

    source_dir = Path(qvf_path).resolve().parent
    search_dirs = [Path(directory).resolve() for directory in (qvd_dirs or [])]
    lib_mappings = lib_mappings or {}

    if reference.casefold().startswith("lib://"):
        connection, separator, relative = reference[6:].partition("/")
        if not separator:
            return None, "invalid_library_reference"
        mapping = next((value for key, value in lib_mappings.items()
                        if key.casefold() == connection.casefold()), None)
        if mapping is None:
            return None, "unmapped_library"
        root = Path(mapping).resolve()
        candidate, status = _existing_unique([root / relative], root=root)
        return candidate, status

    path = Path(reference)
    if path.is_absolute():
        return _existing_unique([path])

    candidates = [source_dir / path]
    candidates.extend(directory / path for directory in search_dirs)
    if len(path.parts) == 1:
        candidates.extend(directory / path.name for directory in search_dirs)
    return _existing_unique(candidates)


def _load_pyqvd():
    try:
        from pyqvd import QvdTable
    except ImportError as exc:
        raise QvdReaderUnavailable(
            "QVD reading requires the optional dependency: pip install 'qlik-to-powerbi[qvd]'"
        ) from exc
    return QvdTable


def _iter_tables(qvd_path: Path, chunk_size: int) -> Iterator[Any]:
    qvd_table = _load_pyqvd()
    result = qvd_table.from_qvd(qvd_path, chunk_size=chunk_size)
    if isinstance(result, qvd_table):
        yield result
    else:
        yield from result


def _cell_parts(value: Any) -> tuple[Any, Any, bool]:
    if value is None:
        return None, None, False
    display = getattr(value, "display_value", value)
    calculation = getattr(value, "calculation_value", value)
    dual = str(display) != str(calculation)
    return display, calculation, dual


def _inspect_qvd(qvd_path: Path, chunk_size: int) -> dict[str, Any]:
    columns = None
    row_count = 0
    dual_cells_by_column: dict[str, int] = {}
    for table in _iter_tables(qvd_path, chunk_size):
        table_columns = table.columns
        if columns is None:
            columns = table_columns
        elif columns != table_columns:
            raise ValueError("QVD columns changed between read chunks")
        for row in table.data:
            for column, value in zip(table_columns, row):
                if _cell_parts(value)[2]:
                    dual_cells_by_column[column] = dual_cells_by_column.get(column, 0) + 1
            row_count += 1
    return {
        "columns": columns or [],
        "rows": row_count,
        "dual_cells_by_column": dual_cells_by_column,
        "dual_cell_count": sum(dual_cells_by_column.values()),
    }


def _csv_value(value: Any, policy: str) -> Any:
    display, calculation, dual = _cell_parts(value)
    if value is None:
        return ""
    if policy == "text":
        return display
    if policy == "number":
        return calculation
    if dual:
        raise ValueError("QVD contains dual values; choose an explicit --value-policy")
    return calculation


def _write_qvd_csv(qvd_path: Path, csv_path: Path, chunk_size: int, policy: str) -> int:
    rows_written = 0
    with csv_path.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_MINIMAL)
        columns = None
        for table in _iter_tables(qvd_path, chunk_size):
            table_columns = table.columns
            if columns is None:
                columns = table_columns
                writer.writerow(columns)
            elif columns != table_columns:
                raise ValueError("QVD columns changed between read chunks")
            for row in table.data:
                writer.writerow([_csv_value(value, policy) for value in row])
                rows_written += 1
    return rows_written


def generate_power_query_for_csv(csv_path: str | Path) -> str:
    """Return a Power Query M expression that loads one exported QVD CSV."""
    absolute_path = str(Path(csv_path).resolve())
    escaped_path = absolute_path.replace('"', '""')
    return "\n".join([
        "let",
        f'    Source = Csv.Document(File.Contents("{escaped_path}"), '
        '[Delimiter=",", Encoding=65001, QuoteStyle=QuoteStyle.Csv]),',
        '    PromotedHeaders = Table.PromoteHeaders(Source, [PromoteAllScalars=true])',
        "in",
        "    PromotedHeaders",
    ]) + "\n"


def write_power_query_for_csv(csv_path: str | Path, output_path: str | Path) -> Path:
    """Write a Power Query file for an existing CSV, without overwriting it."""
    csv_path = Path(csv_path).resolve(strict=True)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8", newline="") as handle:
        handle.write(generate_power_query_for_csv(csv_path))
    return output_path


def _safe_stem(path: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", path.stem).strip("._-") or "qvd"
    suffix = hashlib.sha256(str(path).casefold().encode("utf-8")).hexdigest()[:8]
    return f"{stem}_{suffix}.csv"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def extract_qvd_sources(
    script: str,
    qvf_path: str | Path,
    output_dir: str | Path,
    *,
    qvd_dirs: list[str | Path] | None = None,
    lib_mappings: dict[str, str | Path] | None = None,
    value_policy: str = "reject",
    chunk_size: int = 25000,
) -> dict[str, Any]:
    """Resolve and export QVDs referenced by a load script to a new folder."""
    if value_policy not in {"reject", "text", "number"}:
        raise ValueError("value_policy must be reject, text, or number")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    qvf_path = Path(qvf_path).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}")

    references = find_qvd_references(script)
    resolved_refs = []
    for reference in references:
        path, status = resolve_qvd_path(
            reference.path, qvf_path, qvd_dirs=qvd_dirs, lib_mappings=lib_mappings,
        )
        resolved_refs.append((reference, path, status))

    output_dir.mkdir(parents=True)
    manifest: dict[str, Any] = {
        "version": 1,
        "source_qvf": qvf_path.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "value_policy": value_policy,
        "chunk_size": chunk_size,
        "script_transformations_applied": False,
        "complete": False,
        "references": [],
        "tables": [],
    }

    unique_paths = {}
    for reference, path, status in resolved_refs:
        reference_name = Path(reference.path.replace("\\", "/")).name
        entry = {
            "line": reference.line,
            "source_name": reference_name,
            "status": status,
        }
        if path is not None:
            unique_paths.setdefault(path, []).append(entry)
        manifest["references"].append(entry)

    all_exported = bool(manifest["references"])
    for qvd_path, reference_entries in unique_paths.items():
        csv_name = _safe_stem(qvd_path)
        table_entry = {
            "source_name": qvd_path.name,
            "output_file": csv_name,
            "source_sha256": _sha256_file(qvd_path),
            "reference_count": len(reference_entries),
        }
        try:
            inspected = _inspect_qvd(qvd_path, chunk_size)
            table_entry.update(inspected)
            if inspected["dual_cell_count"] and value_policy == "reject":
                table_entry["status"] = "blocked_dual_values"
                all_exported = False
            else:
                written = _write_qvd_csv(qvd_path, output_dir / csv_name,
                                         chunk_size, value_policy)
                if written != inspected["rows"]:
                    raise ValueError("QVD row count changed between analysis and export")
                if _sha256_file(qvd_path) != table_entry["source_sha256"]:
                    raise ValueError("QVD changed between analysis and export")
                table_entry["status"] = "exported"
                table_entry["output_sha256"] = _sha256_file(output_dir / csv_name)
                table_entry["rows_written"] = written
                query_name = Path(csv_name).with_suffix(".pq").name
                query_path = write_power_query_for_csv(
                    output_dir / csv_name, output_dir / "power_query" / query_name,
                )
                table_entry["power_query_file"] = (Path("power_query") / query_name).as_posix()
        except Exception as exc:
            logger.warning("QVD export failed for %s (%s)", qvd_path.name, type(exc).__name__)
            table_entry["status"] = "read_error"
            table_entry["error_type"] = type(exc).__name__
            all_exported = False
            partial = output_dir / csv_name
            if partial.exists():
                partial.unlink()
            query_name = Path(csv_name).with_suffix(".pq").name
            partial_query = output_dir / "power_query" / query_name
            if partial_query.exists():
                partial_query.unlink()
        manifest["tables"].append(table_entry)

    if any(entry["status"] != "resolved" for entry in manifest["references"]):
        all_exported = False
    manifest["complete"] = all_exported
    manifest_path = output_dir / "qvd_extraction_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    return manifest


def _parse_lib_mapping(value: str) -> tuple[str, Path]:
    name, separator, directory = value.partition("=")
    if not separator or not name.strip() or not directory.strip():
        raise argparse.ArgumentTypeError("Expected CONNECTION=LOCAL_DIRECTORY")
    return name.strip(), Path(directory.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qvf", required=True, help="QVF whose load script references QVD files")
    parser.add_argument("--output-dir", required=True, help="New directory for CSVs and manifest")
    parser.add_argument("--qvd-dir", action="append", default=[],
                        help="Search root for relative QVD paths; can be repeated")
    parser.add_argument("--lib-map", action="append", type=_parse_lib_mapping, default=[],
                        metavar="CONNECTION=LOCAL_DIRECTORY",
                        help="Resolve a Qlik lib:// connection to a local folder; can be repeated")
    parser.add_argument("--value-policy", choices=("reject", "text", "number"), default="reject",
                        help="How to serialize Qlik dual values; default rejects loss-prone exports")
    parser.add_argument("--chunk-size", type=int, default=25000,
                        help="Rows per QVD read chunk (default: 25000)")
    args = parser.parse_args(argv)

    from qlik_export.extraction_orchestrator import ExtractionOrchestrator

    source = Path(args.qvf).resolve(strict=True)
    extracted = ExtractionOrchestrator().extract(str(source), resolve_binary=False)
    script_data = extracted.get("loadscript", {})
    script = script_data.get("script", "") if isinstance(script_data, dict) else script_data
    mappings = dict(args.lib_map)
    try:
        manifest = extract_qvd_sources(
            script, source, args.output_dir, qvd_dirs=args.qvd_dir,
            lib_mappings=mappings, value_policy=args.value_policy,
            chunk_size=args.chunk_size,
        )
    except (OSError, ValueError, QvdReaderUnavailable) as exc:
        parser.exit(2, f"QVD extraction failed: {exc}\n")
    print(json.dumps({
        "complete": manifest["complete"],
        "references": len(manifest["references"]),
        "exported_tables": sum(table["status"] == "exported" for table in manifest["tables"]),
        "manifest": str(Path(args.output_dir) / "qvd_extraction_manifest.json"),
        "script_transformations_applied": False,
    }, indent=2))
    return 0 if manifest["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())