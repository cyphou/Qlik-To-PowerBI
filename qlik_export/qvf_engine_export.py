"""Export loaded Qlik Sense Desktop tables through the local Engine API."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class QlikEngineClient:
    def __init__(self, url: str, origin: str, timeout: int = 30) -> None:
        self.url = url
        self.origin = origin
        self.timeout = timeout
        self._websocket: Any = None
        self._next_id = 1

    def __enter__(self) -> QlikEngineClient:
        try:
            import websocket
        except ImportError as exc:
            raise RuntimeError(
                "Install the optional Qlik Engine client with "
                "`pip install -e .[qlik-engine]`."
            ) from exc
        self._websocket = websocket.create_connection(
            self.url,
            origin=self.origin,
            timeout=self.timeout,
        )
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        if self._websocket is not None:
            self._websocket.close()
            self._websocket = None

    def request(self, handle: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._websocket is None:
            raise RuntimeError("Qlik Engine connection is not open.")

        message_id = self._next_id
        self._next_id += 1
        self._websocket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "handle": handle,
                    "method": method,
                    "params": params or {},
                    "delta": False,
                },
                ensure_ascii=False,
            )
        )

        while True:
            response = json.loads(self._websocket.recv())
            if response.get("id") != message_id:
                continue
            if "error" in response:
                raise RuntimeError(f"Qlik Engine {method} failed: {response['error']}")
            return response.get("result", {})

    def open_doc(self, doc_name: str) -> int:
        target_title = Path(doc_name).stem.casefold()
        try:
            active = self.request(-1, "GetActiveDoc")
            active_handle = active.get("qReturn", {}).get("qHandle")
            if active_handle is not None:
                layout = self.request(int(active_handle), "GetAppLayout").get("qLayout", {})
                if str(layout.get("qTitle", "")).casefold() == target_title:
                    return int(active_handle)
        except RuntimeError:
            pass

        result = self.request(-1, "OpenDoc", {"qDocName": doc_name})
        return int(result["qReturn"]["qHandle"])

    def get_tables_and_keys(self, doc_handle: int) -> dict[str, Any]:
        return self.request(
            doc_handle,
            "GetTablesAndKeys",
            {
                "qWindowSize": {"qcx": 100, "qcy": 100},
                "qNullSize": {"qcx": 0, "qcy": 0},
                "qCellHeight": 20,
                "qSyntheticMode": False,
                "qIncludeSysVars": False,
                "qIncludeProfiling": False,
            },
        )
    def get_tables(self, doc_handle: int) -> list[dict[str, Any]]:
        return self.get_tables_and_keys(doc_handle).get('qtr', [])

    def get_associations(self, doc_handle: int) -> list[dict[str, Any]]:
        keys = self.get_tables_and_keys(doc_handle).get('qk', [])
        if not isinstance(keys, list):
            raise ValueError('Invalid Qlik Engine association metadata')
        result = []
        for key in keys:
            if not isinstance(key, dict):
                raise ValueError('Invalid Qlik Engine association')
            fields, tables = key.get('qKeyFields'), key.get('qTables')
            if (not isinstance(fields, list) or not fields or not all(isinstance(field, str) and field for field in fields)
                    or not isinstance(tables, list) or len(tables) < 2
                    or not all(isinstance(table, str) and table for table in tables)):
                raise ValueError('Invalid Qlik Engine association fields or tables')
            result.append({'fields': fields, 'tables': tables})
        return result

    def get_table_page(
        self, doc_handle: int, table_name: str, offset: int, row_count: int
    ) -> list[dict[str, Any]]:
        result = self.request(
            doc_handle,
            "GetTableData",
            {
                "qOffset": offset,
                "qRows": row_count,
                "qSyntheticMode": False,
                "qTableName": table_name,
            },
        )
        return result.get("qData", [])


def _data_fields(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [field for field in table.get("qFields", []) if field.get("qPresent") is True]


def _ordered_data_fields(table: dict[str, Any], order: list[str] | None) -> list[dict[str, Any]]:
    fields = _data_fields(table)
    name = str(table.get("qName", ""))
    if order is None:
        if len(fields) > 1 and int(table.get("qNoOfRows", 0) or 0) > 0:
            raise ValueError(f"Column order required for table {name!r}; Engine metadata does not establish row-value order")
        return fields
    field_names = [field.get("qName", "") for field in fields]
    if (not isinstance(order, list) or not all(isinstance(item, str) for item in order)
            or len(set(order)) != len(order) or len(set(field_names)) != len(field_names)
            or set(order) != set(field_names)):
        raise ValueError(f"Column order for table {name!r} must contain every present field exactly once")
    by_name = {field["qName"]: field for field in fields}
    return [by_name[item] for item in order]


class AmbiguousFieldOrderError(ValueError):
    def __init__(self, candidates: list[set[str]]) -> None:
        super().__init__('Field order is ambiguous; independent evidence is required')
        self.candidates = [sorted(names) for names in candidates]


def refine_field_candidates_with_pairs(
    rows: list[dict[str, Any]], candidates: list[list[str]], pair_provider,
) -> tuple[list[set[str]], int]:
    remaining = [set(names) for names in candidates]
    anchors = []
    for index, names in enumerate(remaining):
        if len(names) != 1:
            continue
        values = {row['qValue'][index].get('qText') for row in rows
                  if isinstance(row['qValue'][index].get('qText'), str)
                  and row['qValue'][index].get('qText') not in ('', '-')
                  and len(row['qValue'][index]['qText']) < 255}
        anchors.append((len(values), index, next(iter(names))))
    if not anchors:
        return remaining, 0
    distinct_count, anchor_index, anchor_name = max(anchors)
    if distinct_count < 2:
        return remaining, 0
    anchored_names = {next(iter(names)) for names in remaining if len(names) == 1}
    checks = 0
    for index, names in enumerate(remaining):
        if len(names) <= 1:
            continue
        names.difference_update(anchored_names)
        for name in sorted(names.copy()):
            observed = set()
            for row in rows:
                anchor = row['qValue'][anchor_index].get('qText')
                value = row['qValue'][index].get('qText')
                if (isinstance(anchor, str) and isinstance(value, str)
                        and anchor not in ('', '-') and value not in ('', '-')
                        and len(anchor) < 255 and len(value) < 255):
                    observed.add((anchor, value))
            if not observed:
                continue
            pairs = pair_provider(anchor_name, name)
            if pairs is None:
                continue
            checks += 1
            if not observed.issubset(pairs):
                names.remove(name)
    return remaining, checks


def _unique_order_from_candidates(candidates: list[set[str]]) -> list[str]:
    def find_matching(forbidden=None):
        matched = {}

        def assign(index, seen):
            for name in sorted(candidates[index]):
                if (index, name) == forbidden or name in seen:
                    continue
                seen.add(name)
                if name not in matched or assign(matched[name], seen):
                    matched[name] = index
                    return True
            return False

        if not all(assign(index, set()) for index in range(len(candidates))):
            return None
        return [next(name for name, position in matched.items() if position == index)
                for index in range(len(candidates))]

    order = find_matching()
    if order is None:
        raise ValueError('No field order matches the supplied domains')
    if any(find_matching((index, name)) is not None for index, name in enumerate(order)):
        raise AmbiguousFieldOrderError(candidates)
    return order


def infer_field_order_from_domains(
    table: dict[str, Any], rows: list[dict[str, Any]], field_domains: dict[str, set[str]],
) -> list[str]:
    fields = _data_fields(table)
    names = [field.get('qName', '') for field in fields]
    if not names or len(set(names)) != len(names) or any(not name for name in names):
        raise ValueError('Table fields must have distinct nonempty names')
    if set(names) != set(field_domains):
        raise ValueError('Complete field domains are required for every present field')
    if not rows:
        raise ValueError('Cannot infer field order without rows')
    candidates = [set(names) for _ in names]
    truncated_prefixes = {name: {value[:255] for value in field_domains[name] if len(value) > 255}
                          for name in names}
    for row in rows:
        values = row.get('qValue')
        if not isinstance(values, list) or len(values) != len(names):
            raise ValueError('Engine row width does not match the present fields')
        for index, cell in enumerate(values):
            if not isinstance(cell, dict):
                raise ValueError('Invalid Engine cell')
            text = cell.get('qText')
            if cell.get('qState') == 'N' or text in ('', '-', None):
                continue
            if not isinstance(text, str):
                raise ValueError('Engine cell text must be a string')
            candidates[index].intersection_update(
                name for name in names if text in field_domains[name]
                or (len(text) == 255 and text in truncated_prefixes[name])
            )

    return _unique_order_from_candidates(candidates)


def _cell_value(cell: dict[str, Any], field: dict[str, Any]) -> str:
    if cell.get("qState") == "N":
        return ""
    tags = {str(tag).lower() for tag in field.get("qTags", [])}
    text = str(cell.get("qText") or "")
    if "$numeric" in tags and text.strip() in {"", "-"} and cell.get("qIsNumeric") is not True:
        return ""
    if cell.get("qIsNumeric") is True:
        number = cell.get("qNumber")
        if isinstance(number, (int, float)) and math.isfinite(number):
            if not tags.intersection({"$date", "$timestamp", "$time"}):
                return repr(number)
    return text


def _safe_table_stem(index: int, name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "table"
    return f"{index:02d}_{stem}"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def engine_manifest_to_datasources(manifest: dict[str, Any], export_dir: Path,
                                   *, allow_unverified_field_order: bool = False,
                                   allow_oversized_text: bool = False) -> list[dict[str, Any]]:
    from qlik_export.format_adapter import _is_valid_column_name, _normalize_column_name

    if manifest.get('has_omitted_internal_fields'):
        raise ValueError('Qlik Engine did not expose all internal fields')
    if manifest.get('has_potentially_truncated_text'):
        raise ValueError('Qlik Engine export contains potentially truncated text')
    tables = manifest.get('tables')
    if not isinstance(tables, list) or not tables:
        raise ValueError('Qlik Engine export has no tables')
    root = export_dir.resolve(strict=True)
    datasources = []
    seen_tables = set()
    for table in tables:
        name = table.get('name')
        if not isinstance(name, str) or not name or name.casefold() in seen_tables:
            raise ValueError('Qlik Engine table names must be distinct and nonempty')
        seen_tables.add(name.casefold())
        if table.get('all_rows_exported') is not True:
            raise ValueError(f'Qlik Engine table export is incomplete: {name}')
        if table.get('field_order_verified') is not True and not allow_unverified_field_order:
            raise ValueError(f'Qlik Engine field order is not independently verified: {name}')
        if table.get('potentially_truncated_text_cells'):
            raise ValueError(f'Qlik Engine table contains potentially truncated text: {name}')
        if table.get('powerbi_oversized_text_cells') and not allow_oversized_text:
            raise ValueError(f'Qlik Engine table contains text exceeding the Power BI text limit: {name}')
        if table.get('dual_value_cells') and manifest.get('dual_policy') not in ('text', 'number'):
            raise ValueError(f'Qlik Engine dual-value policy is missing: {name}')
        fields = table.get('fields')
        if not isinstance(fields, list) or not fields:
            raise ValueError(f'Qlik Engine table has no exposed fields: {name}')
        filename = table.get('csv_file')
        if not isinstance(filename, str) or not filename:
            raise ValueError(f'Qlik Engine table has no CSV file: {name}')
        path = (root / filename).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f'Qlik Engine CSV must remain inside the export directory: {name}')
        expected_hash = table.get('csv_sha256')
        if not isinstance(expected_hash, str) or _file_sha256(path) != expected_hash:
            raise ValueError(f'Qlik Engine CSV integrity check failed: {name}')
        columns = []
        seen_fields = set()
        for field in fields:
            field_name = field.get('name') if isinstance(field, dict) else None
            if (not isinstance(field_name, str) or not field_name
                    or field_name.casefold() in seen_fields
                    or _normalize_column_name(field_name) != field_name
                    or not _is_valid_column_name(field_name)):
                raise ValueError(f'Qlik Engine table contains an unsupported or duplicate field: {name}')
            seen_fields.add(field_name.casefold())
            tags = {str(tag).lower() for tag in field.get('tags', [])}
            if '$timestamp' in tags:
                datatype = 'datetime'
            elif '$date' in tags:
                datatype = 'date'
            elif '$time' in tags:
                datatype = 'time'
            elif '$text' in tags and ('$numeric' not in tags or manifest.get('dual_policy') == 'text'):
                datatype = 'string'
            elif '$integer' in tags:
                datatype = 'integer'
            elif '$numeric' in tags:
                datatype = 'real'
            else:
                datatype = 'string'
            columns.append({'name': field_name, 'dataType': datatype, 'dataTypeSource': 'source'})
        with path.open(encoding='utf-8-sig', newline='') as handle:
            header = next(csv.reader(handle), None)
        if header != [column['name'] for column in columns]:
            raise ValueError(f'Qlik Engine CSV header does not match the manifest: {name}')
        datasources.append({'tableName': name, 'connectionType': 'csv',
                            'connection': {'path': str(path), 'delimiter': ',', 'quoteStyle': 'Csv'},
                            'columns': columns})
    return datasources


def capture_field_value_order(client: QlikEngineClient, doc_handle: int,
                              field_name: str, max_values: int = 10000) -> list[dict[str, Any]]:
    if not field_name or max_values < 1:
        raise ValueError("A field name and a positive maximum are required")
    field = client.request(doc_handle, "GetField", {"qFieldName": field_name})
    if field.get("qReturn", {}).get("qHandle") is None:
        raise ValueError(f"Qlik field not found: {field_name!r}")
    quoted = "'" + field_name.replace("'", "''") + "'"
    count_result = client.request(doc_handle, "EvaluateEx", {
        "qExpression": f"FieldValueCount({quoted})"
    }).get("qValue", {})
    count = count_result.get("qNumber")
    if (count_result.get("qIsNumeric") is not True or isinstance(count, bool)
            or not isinstance(count, (int, float)) or not math.isfinite(count)
            or count < 0 or int(count) != count):
        raise ValueError(f"Invalid Qlik field value count for {field_name!r}")
    if count > max_values:
        raise ValueError(f"Qlik field {field_name!r} has {int(count)} values; limit is {max_values}")
    values = []
    for index in range(1, int(count) + 1):
        value = client.request(doc_handle, "EvaluateEx", {
            "qExpression": f"FieldValue({quoted},{index})"
        }).get("qValue", {})
        if not isinstance(value, dict) or not isinstance(value.get("qText"), str):
            raise ValueError(f"Invalid Qlik field value for {field_name!r} at position {index}")
        number = value.get("qNumber")
        numeric = (value.get("qIsNumeric") is True and not isinstance(number, bool)
                   and isinstance(number, (int, float)) and math.isfinite(number))
        if value.get("qIsNumeric") is True and not numeric:
            raise ValueError(f"Invalid Qlik numeric value for {field_name!r} at position {index}")
        values.append({"position": index, "text": value["qText"],
                       "number": number if numeric else None})
    return values


def capture_field_domain(client: QlikEngineClient, doc_handle: int, field_name: str,
                         max_values: int = 100000, page_size: int = 1000) -> set[str]:
    if not field_name or max_values < 1 or page_size < 1:
        raise ValueError('A field name and positive domain limits are required')
    field = client.request(doc_handle, 'GetField', {'qFieldName': field_name})
    if field.get('qReturn', {}).get('qHandle') is None:
        raise ValueError(f'Qlik field not found: {field_name!r}')
    quoted = "'" + field_name.replace("'", "''") + "'"
    value = client.request(doc_handle, 'EvaluateEx', {
        'qExpression': f'FieldValueCount({quoted})',
    }).get('qValue', {})
    count = value.get('qNumber')
    if (value.get('qIsNumeric') is not True or isinstance(count, bool)
            or not isinstance(count, (int, float)) or not math.isfinite(count)
            or count < 0 or int(count) != count):
        raise ValueError(f'Invalid Qlik field value count for {field_name!r}')
    if count > max_values:
        raise ValueError(f'Qlik field {field_name!r} has {int(count)} values; limit is {max_values}')
    properties = {
        'qInfo': {'qType': 'migration-field-domain'},
        'qListObjectDef': {'qDef': {'qFieldDefs': [field_name]}, 'qShowAlternatives': True},
    }
    session = client.request(doc_handle, 'CreateSessionObject', {'qProp': properties}).get('qReturn', {})
    handle, object_id = session.get('qHandle'), session.get('qGenericId')
    if handle is None or not object_id:
        raise ValueError(f'Unable to create Qlik field domain for {field_name!r}')
    try:
        layout = client.request(handle, 'GetLayout').get('qLayout', {}).get('qListObject', {})
        size = layout.get('qSize', {}).get('qcy')
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > max_values + 1:
            raise ValueError(f'Invalid Qlik list size for {field_name!r}')
        element_numbers = set()
        values = set()
        for offset in range(0, size, page_size):
            height = min(page_size, size - offset)
            pages = client.request(handle, 'GetListObjectData', {
                'qPath': '/qListObjectDef',
                'qPages': [{'qTop': offset, 'qLeft': 0, 'qWidth': 1, 'qHeight': height}],
            }).get('qDataPages', [])
            if len(pages) != 1 or len(pages[0].get('qMatrix', [])) != height:
                raise ValueError(f'Incomplete Qlik field domain for {field_name!r}')
            for row in pages[0]['qMatrix']:
                if not isinstance(row, list) or len(row) != 1 or not isinstance(row[0], dict):
                    raise ValueError(f'Invalid Qlik field domain row for {field_name!r}')
                cell = row[0]
                element = cell.get('qElemNumber')
                if not isinstance(element, int) or isinstance(element, bool):
                    raise ValueError(f'Invalid Qlik element number for {field_name!r}')
                if element < 0:
                    continue
                if element in element_numbers or not isinstance(cell.get('qText'), str):
                    raise ValueError(f'Invalid or repeated Qlik field value for {field_name!r}')
                element_numbers.add(element)
                values.add(cell['qText'])
        if len(element_numbers) != int(count):
            raise ValueError(f'Incomplete Qlik field domain for {field_name!r}')
        return values
    finally:
        client.request(doc_handle, 'DestroySessionObject', {'qId': object_id})


def capture_associated_pairs(client: QlikEngineClient, doc_handle: int, first_field: str,
                             second_field: str, max_rows: int = 100000,
                             page_size: int = 1000) -> set[tuple[str, str]]:
    if not first_field or not second_field or max_rows < 1 or not 1 <= page_size <= 5000:
        raise ValueError('Two field names and valid pair-domain limits are required')
    properties = {
        'qInfo': {'qType': 'migration-pair-domain'},
        'qHyperCubeDef': {
            'qDimensions': [{'qDef': {'qFieldDefs': [first_field]}},
                            {'qDef': {'qFieldDefs': [second_field]}}],
            'qMeasures': [], 'qSuppressZero': False, 'qSuppressMissing': False,
        },
    }
    session = client.request(doc_handle, 'CreateSessionObject', {'qProp': properties}).get('qReturn', {})
    handle, object_id = session.get('qHandle'), session.get('qGenericId')
    if handle is None or not object_id:
        raise ValueError('Unable to create Qlik pair domain')
    try:
        cube = client.request(handle, 'GetLayout').get('qLayout', {}).get('qHyperCube', {})
        size = cube.get('qSize', {})
        count = size.get('qcy')
        if (size.get('qcx') != 2 or not isinstance(count, int) or isinstance(count, bool)
                or count < 0 or count > max_rows
                or any(info.get('qError') for info in cube.get('qDimensionInfo', []))):
            raise ValueError('Qlik pair domain is invalid or exceeds the row limit')
        pairs = set()
        for offset in range(0, count, page_size):
            height = min(page_size, count - offset)
            pages = client.request(handle, 'GetHyperCubeData', {
                'qPath': '/qHyperCubeDef',
                'qPages': [{'qTop': offset, 'qLeft': 0, 'qWidth': 2, 'qHeight': height}],
            }).get('qDataPages', [])
            if len(pages) != 1 or len(pages[0].get('qMatrix', [])) != height:
                raise ValueError('Incomplete Qlik pair domain')
            for row in pages[0]['qMatrix']:
                if (not isinstance(row, list) or len(row) != 2
                        or any(not isinstance(cell, dict) for cell in row)):
                    raise ValueError('Invalid Qlik pair row')
                values = [cell.get('qText') for cell in row]
                if any(not isinstance(value, str) for value in values):
                    raise ValueError('Invalid Qlik pair text')
                elements = [cell.get('qElemNumber') for cell in row]
                if any(not isinstance(element, int) or isinstance(element, bool) for element in elements):
                    raise ValueError('Invalid Qlik pair element number')
                if all(element >= 0 for element in elements):
                    pairs.add((values[0], values[1]))
        return pairs
    finally:
        client.request(doc_handle, 'DestroySessionObject', {'qId': object_id})


def propose_field_orders(client: QlikEngineClient, doc_handle: int,
                         tables: list[dict[str, Any]], sample_rows: int = 100,
                         max_domain_values: int = 100000,
                         use_pair_evidence: bool = False,
                         max_pair_rows: int = 100000) -> list[dict[str, Any]]:
    if sample_rows < 1 or max_domain_values < 1:
        raise ValueError('Sample and domain limits must be positive')
    domains: dict[str, set[str]] = {}
    domain_errors: dict[str, str] = {}
    pair_domains: dict[tuple[str, str], set[tuple[str, str]] | None] = {}
    results = []
    for table in tables:
        table_name = str(table.get('qName', ''))
        fields = _data_fields(table)
        names = [field.get('qName', '') for field in fields]
        row_count = int(table.get('qNoOfRows', 0) or 0)
        result: dict[str, Any] = {
            'table': table_name, 'row_count': row_count, 'present_field_count': len(fields),
            'sample_rows_checked': 0, 'candidate_order': None, 'field_order_verified': False,
        }
        if not table_name or row_count < 0:
            result.update(status='unavailable', reason='Invalid table metadata')
        elif not fields and row_count:
            result.update(status='unavailable', reason='No present fields are exposed for a nonempty table')
        elif len(fields) <= 1:
            result.update(status='not_required', candidate_order=names,
                          field_order_verified=True, reason='At most one present field')
        elif row_count == 0:
            result.update(status='unavailable', reason='Empty table has no row evidence')
        else:
            try:
                if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
                    raise ValueError('Table fields must have distinct nonempty names')
                head_count = min(row_count, (sample_rows + 1) // 2)
                tail_count = min(row_count - head_count, sample_rows // 2)
                requests = [(0, head_count)]
                if tail_count:
                    requests.append((row_count - tail_count, tail_count))
                rows = []
                for offset, count in requests:
                    page = client.get_table_page(doc_handle, table_name, offset, count)
                    if len(page) != count:
                        raise ValueError('Incomplete table sample')
                    rows.extend(page)
                result['sample_rows_checked'] = len(rows)
                for name in names:
                    if name in domain_errors:
                        raise ValueError(f'Field domain unavailable: {name}')
                    if name not in domains:
                        try:
                            domains[name] = capture_field_domain(client, doc_handle, name,
                                                                 max_values=max_domain_values)
                        except (ValueError, RuntimeError) as exc:
                            domain_errors[name] = type(exc).__name__
                            raise ValueError(f'Field domain unavailable: {name}') from exc
                try:
                    order = infer_field_order_from_domains(table, rows, {name: domains[name] for name in names})
                except AmbiguousFieldOrderError as exc:
                    if not use_pair_evidence:
                        raise
                    def pair_provider(first, second):
                        key = (first, second)
                        if key not in pair_domains:
                            try:
                                pair_domains[key] = capture_associated_pairs(client, doc_handle, first, second,
                                                                              max_rows=max_pair_rows)
                            except (ValueError, RuntimeError):
                                pair_domains[key] = None
                        return pair_domains[key]
                    refined, checks = refine_field_candidates_with_pairs(rows, exc.candidates, pair_provider)
                    result['association_pair_checks'] = checks
                    order = _unique_order_from_candidates(refined)
                result.update(status='candidate', candidate_order=order,
                              reason='Unique sampled domain match; independent verification required')
            except AmbiguousFieldOrderError as exc:
                result.update(status='ambiguous', reason=str(exc), candidates_by_position=exc.candidates)
            except (ValueError, RuntimeError) as exc:
                result.update(status='unavailable', reason=str(exc))
        results.append(result)
    return results


def count_default_state_selections(client: QlikEngineClient, doc_handle: int) -> int:
    properties = {'qInfo': {'qType': 'migration-selection-state'},
                  'qSelectionObjectDef': {'qStateName': '$'}}
    session = client.request(doc_handle, 'CreateSessionObject', {'qProp': properties}).get('qReturn', {})
    handle, object_id = session.get('qHandle'), session.get('qGenericId')
    if handle is None or not object_id:
        raise ValueError('Unable to inspect Qlik selection state')
    try:
        selections = client.request(handle, 'GetLayout').get('qLayout', {}).get('qSelectionObject', {}).get('qSelections')
        if not isinstance(selections, list):
            raise ValueError('Invalid Qlik selection state')
        return len(selections)
    finally:
        client.request(doc_handle, 'DestroySessionObject', {'qId': object_id})


def analyze_loaded_field_orders(client: QlikEngineClient, doc_name: str,
                                sample_rows: int = 100, max_domain_values: int = 100000,
                                expected_reload: str | None = None,
                                use_pair_evidence: bool = False,
                                max_pair_rows: int = 100000) -> dict[str, Any]:
    handle = client.open_doc(doc_name)
    before = client.request(handle, 'GetAppLayout').get('qLayout', {})
    title = str(before.get('qTitle', ''))
    reload_time = before.get('qLastReloadTime')
    if title.casefold() != Path(doc_name).stem.casefold():
        raise ValueError('Loaded Qlik app title does not match the requested app')
    if expected_reload and reload_time != expected_reload:
        raise ValueError('Loaded Qlik app reload time does not match the extracted source')
    if use_pair_evidence and count_default_state_selections(client, handle):
        raise ValueError('Pair analysis requires no active selections in the default Qlik state')
    tables = client.get_tables(handle)
    results = propose_field_orders(client, handle, tables, sample_rows, max_domain_values,
                                   use_pair_evidence, max_pair_rows)
    if use_pair_evidence and count_default_state_selections(client, handle):
        raise ValueError('Qlik selections changed during pair analysis')
    after = client.request(handle, 'GetAppLayout').get('qLayout', {})
    if after.get('qTitle') != before.get('qTitle') or after.get('qLastReloadTime') != reload_time:
        raise ValueError('Loaded Qlik app changed while analyzing field order')
    return {
        'source_app': doc_name,
        'app_title': title,
        'last_reload_time': reload_time,
        'source_reload_match': bool(expected_reload and reload_time == expected_reload),
        'reload_stability': 'unchanged' if reload_time else 'not_verified',
        'selection_stability': 'no_default_selections_observed_before_and_after' if use_pair_evidence else 'not_verified',
        'method': 'Sampled table values matched against complete Qlik field text domains',
        'sample_limit_per_table': sample_rows,
        'max_distinct_values_per_field': max_domain_values,
        'pair_analysis_enabled': use_pair_evidence,
        'max_associated_pairs': max_pair_rows if use_pair_evidence else None,
        'warning': ('Candidate orders are not independently verified. Text representations, selection state, '
                    'dual values and row-level associations require separate verification before use.'),
        'tables': results,
    }


def column_orders_from_candidates(analysis: dict[str, Any], doc_name: str,
                                  layout: dict[str, Any], tables: list[dict[str, Any]]) -> dict[str, list[str]]:
    if str(analysis.get('source_app', '')).casefold() != doc_name.casefold():
        raise ValueError('Column-order candidates belong to a different Qlik app')
    title = str(layout.get('qTitle', ''))
    reload_time = layout.get('qLastReloadTime')
    if (title.casefold() != Path(doc_name).stem.casefold() or not reload_time
            or reload_time != analysis.get('last_reload_time')):
        raise ValueError('Column-order candidates do not match the loaded Qlik app and reload state')
    entries = analysis.get('tables')
    if not isinstance(entries, list):
        raise ValueError('Column-order candidate report has no table list')
    by_name = {item.get('table'): item for item in entries if isinstance(item, dict)}
    table_names = [table.get('qName') for table in tables]
    if (len(by_name) != len(entries) or len(set(table_names)) != len(table_names)
            or set(by_name) != set(table_names)):
        raise ValueError('Column-order candidates do not cover the current Qlik tables')
    orders = {}
    for table in tables:
        name = table['qName']
        entry = by_name[name]
        if entry.get('status') not in ('candidate', 'not_required'):
            raise ValueError(f'Column-order candidate is unresolved for table {name!r}')
        if entry.get('row_count') != int(table.get('qNoOfRows', 0) or 0):
            raise ValueError(f'Column-order candidate row count changed for table {name!r}')
        order = entry.get('candidate_order')
        _ordered_data_fields(table, order)
        orders[name] = order
    return orders


def export_loaded_app(
    client: QlikEngineClient,
    doc_name: str,
    output_dir: Path,
    page_size: int = 1000,
    column_orders: dict[str, list[str]] | None = None,
    field_value_fields: list[str] | None = None,
    recover_long_text: bool = False,
    max_domain_values: int = 100000,
    dual_policy: str = 'reject',
) -> dict[str, Any]:
    if page_size < 1:
        raise ValueError("page_size must be greater than zero")
    if dual_policy not in ('reject', 'text', 'number'):
        raise ValueError('Dual policy must be reject, text or number')

    doc_handle = client.open_doc(doc_name)
    tables = client.get_tables(doc_handle)
    association_reader = getattr(client, 'get_associations', None)
    associations = association_reader(doc_handle) if callable(association_reader) else None
    ordered_fields = {
        str(table.get("qName", f"Table{index}")): _ordered_data_fields(
            table, (column_orders or {}).get(str(table.get("qName", f"Table{index}")))
        )
        for index, table in enumerate(tables, start=1)
    }
    if len(set(field_value_fields or [])) != len(field_value_fields or []):
        raise ValueError("Duplicate field names requested for FieldValue order capture")
    field_value_orders = {
        field: capture_field_value_order(client, doc_handle, field)
        for field in (field_value_fields or [])
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_tables = []
    full_text_prefixes: dict[str, dict[str, set[str]] | None] = {}

    for table_index, table in enumerate(tables, start=1):
        table_name = str(table.get("qName", f"Table{table_index}"))
        expected_rows = int(table.get("qNoOfRows", 0) or 0)
        all_fields = table.get("qFields", []) or []
        fields = ordered_fields[table_name]
        omitted_fields = [
            {
                "name": field.get("qName", ""),
                "key_type": field.get("qKeyType", ""),
                "reason": "Qlik marks qPresent as false or omits it; GetTableData does not return this internal field",
            }
            for field in all_fields
            if field.get("qPresent") is not True
        ]
        file_name = f"{_safe_table_stem(table_index, table_name)}.csv"
        file_path = output_dir / file_name
        rows_written = 0
        potentially_truncated = {field.get('qName', ''): 0 for field in fields}
        recovered_text = {field.get('qName', ''): 0 for field in fields}
        dual_cells = {field.get('qName', ''): 0 for field in fields}
        oversized_text = {field.get('qName', ''): 0 for field in fields}

        if fields:
            with file_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow([field.get("qName", "") for field in fields])
                offset = 0
                while offset < expected_rows:
                    page = client.get_table_page(
                        doc_handle,
                        table_name,
                        offset,
                        min(page_size, expected_rows - offset),
                    )
                    if not page:
                        break
                    for row in page:
                        values = row.get("qValue", []) or []
                        if len(values) != len(fields):
                            raise ValueError(
                                f"{table_name} at row {offset}: Engine returned "
                                f"{len(values)} values for {len(fields)} present fields"
                            )
                        output_values = []
                        for value, field in zip(values, fields):
                            text = value.get('qText')
                            field_name = field.get('qName', '')
                            replacement = None
                            tags = {str(tag).lower() for tag in field.get('qTags', [])}
                            number = value.get('qNumber')
                            is_numeric = (value.get('qIsNumeric') is True
                                          and isinstance(number, (int, float)) and math.isfinite(number))
                            is_dual = (is_numeric and '$numeric' in tags and '$text' in tags
                                       and not tags.intersection({'$date', '$timestamp', '$time'}))
                            if is_dual:
                                dual_cells[field_name] += 1
                                if dual_policy == 'reject':
                                    raise ValueError(f'Qlik dual values require an explicit policy: {table_name}.{field_name}')
                            emits_numeric_value = (value.get('qIsNumeric') is True
                                                   and isinstance(number, (int, float)) and math.isfinite(number)
                                                   and not tags.intersection({'$date', '$timestamp', '$time'})
                                                   and not (is_dual and dual_policy == 'text'))
                            if (recover_long_text and not emits_numeric_value
                                    and isinstance(text, str) and len(text) == 255):
                                if field_name not in full_text_prefixes:
                                    try:
                                        domain = capture_field_domain(client, doc_handle, field_name,
                                                                      max_values=max_domain_values)
                                        prefixes: dict[str, set[str]] = {}
                                        for item in domain:
                                            if len(item) >= 255:
                                                prefixes.setdefault(item[:255], set()).add(item)
                                        full_text_prefixes[field_name] = prefixes
                                    except (ValueError, RuntimeError):
                                        full_text_prefixes[field_name] = None
                                prefixes = full_text_prefixes[field_name]
                                matches = prefixes.get(text, set()) if prefixes is not None else set()
                                if len(matches) == 1:
                                    replacement = next(iter(matches))
                                    recovered_text[field_name] += 1
                            if isinstance(text, str) and len(text) >= 255 and replacement is None:
                                potentially_truncated[field_name] += 1
                            selected_value = {**value, 'qText': replacement} if replacement is not None else value
                            if is_dual and dual_policy == 'text':
                                output_value = str(selected_value.get('qText') or '')
                            else:
                                output_value = _cell_value(selected_value, field)
                            if (len(output_value) > 16383
                                    and len(output_value.encode('utf-16-le', errors='surrogatepass')) // 2 > 32766):
                                oversized_text[field_name] += 1
                            output_values.append(output_value)
                        writer.writerow(output_values)
                        rows_written += 1
                    offset += len(page)
                    if len(page) < min(page_size, expected_rows - offset + len(page)):
                        break
        else:
            file_path = None

        manifest_tables.append(
            {
                "name": table_name,
                "row_count_reported_by_engine": expected_rows,
                "row_count_exported": rows_written,
                "field_count_reported_by_engine": len(all_fields),
                "field_count_exported": len(fields),
                "field_order_source": "provided" if table_name in (column_orders or {}) else "single_or_empty",
                "field_order_verified": len(fields) <= 1 or expected_rows == 0,
                "fields": [
                    {
                        "name": field.get("qName", ""),
                        "key_type": field.get("qKeyType", ""),
                        "tags": field.get("qTags", []),
                    }
                    for field in fields
                ],
                "omitted_internal_fields": omitted_fields,
                "csv_file": file_name if file_path else None,
                "csv_sha256": _file_sha256(file_path) if file_path else None,
                "all_rows_exported": rows_written == expected_rows,
                "potentially_truncated_text_cells": [
                    {'field': name, 'count': count} for name, count in potentially_truncated.items() if count
                ],
                "domain_matched_long_text_cells": [
                    {'field': name, 'count': count} for name, count in recovered_text.items() if count
                ],
                "dual_value_cells": [
                    {'field': name, 'count': count} for name, count in dual_cells.items() if count
                ],
                "powerbi_oversized_text_cells": [
                    {'field': name, 'count': count} for name, count in oversized_text.items() if count
                ],
            }
        )

    manifest = {
        "source_app": doc_name,
        "method": "Qlik Sense Engine API GetTableData",
        "refresh_time": "Existing app reload state; no reload was triggered by this exporter",
        "table_count": len(manifest_tables),
        "total_engine_rows": sum(table["row_count_reported_by_engine"] for table in manifest_tables),
        "total_exported_rows": sum(table["row_count_exported"] for table in manifest_tables),
        "has_omitted_internal_fields": any(
            table["omitted_internal_fields"] for table in manifest_tables
        ),
        "has_potentially_truncated_text": any(
            table['potentially_truncated_text_cells'] for table in manifest_tables
        ),
        "has_powerbi_oversized_text": any(
            table['powerbi_oversized_text_cells'] for table in manifest_tables
        ),
        "source_associations": associations,
        "source_associations_status": 'captured_unmapped' if associations is not None else 'not_captured',
        "long_text_recovery": (
            'domain_match_requires_field_order_verification' if recover_long_text else 'not_attempted'
        ),
        "dual_policy": dual_policy,
        "field_value_orders": field_value_orders,
        "tables": manifest_tables,
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (output_dir / "README.md").write_text(
        "# Qlik Sense Engine table export\n\n"
        f"App: `{doc_name}`\n\n"
        f"Exported {manifest['total_exported_rows']:,} rows from {manifest['table_count']} tables. "
        "Rows are paged from the app's currently loaded engine state; this script does not reload the app.\n\n"
        "Multicolumn row-value order is supplied by the caller and is not independently verified by this exporter. "
        "Compare it against Qlik before using these CSV files for migration or reconciliation.\n\n"
        "Cells with at least 255 display characters may be truncated by GetTableData; the manifest records their counts. "
        "A matching row count does not prove complete text or geometry values. "
        "Domain-based long-text recovery is only meaningful after the field order is independently verified.\n\n"
        "Qlik dual values need an explicit text-or-number policy. CSV cannot retain both representations.\n\n"
        "Text exceeding 32766 UTF-16 code units may be truncated when loaded into a Power BI model; "
        "affected fields are listed in the manifest.\n\n"
        "Qlik internal fields not marked `qPresent` are listed in `manifest.json` and are not returned by `GetTableData`. "
        "Inspect `all_rows_exported` per table and `omitted_internal_fields` before treating this as a lossless physical-table dump.\n",
        encoding="utf-8",
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("doc_name", help="Qlik Desktop app name from GetDocList, usually the .qvf filename")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--url", default="ws://localhost:4848/app/")
    parser.add_argument("--origin", default="http://localhost:4848")
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--column-order-json", type=Path,
                        help="JSON object mapping each table name to its verified GetTableData field order")
    parser.add_argument("--column-order-candidates", type=Path,
                        help="Unverified candidate report produced by --infer-column-order")
    parser.add_argument("--field-value-order", action="append", default=[], metavar="FIELD",
                        help="Capture Qlik FieldValue order for a field in the export manifest; repeat as needed")
    parser.add_argument("--field-values-only", action="store_true",
                        help="Capture only requested FieldValue orders without exporting table data")
    parser.add_argument("--infer-column-order", action="store_true",
                        help="Analyze sampled rows against complete field domains; do not export table data")
    parser.add_argument("--sample-rows", type=int, default=100,
                        help="Maximum number of table rows sampled for column-order candidates")
    parser.add_argument("--max-domain-values", type=int, default=100000,
                        help="Maximum number of distinct values retrieved for each field")
    parser.add_argument("--pair-evidence", action="store_true",
                        help="Refine ambiguous candidates with Qlik association pairs when no selections are active")
    parser.add_argument("--max-pair-rows", type=int, default=100000,
                        help="Maximum number of distinct associated pairs retrieved per field pair")
    parser.add_argument("--recover-long-text", action="store_true",
                        help="Recover unique 255-character prefixes from complete Qlik field domains")
    parser.add_argument("--dual-policy", choices=('reject', 'text', 'number'), default='reject',
                        help="Policy for mixed text/numeric Qlik dual values (default: reject)")
    args = parser.parse_args()

    if args.field_values_only and not args.field_value_order:
        parser.error("--field-values-only requires at least one --field-value-order")
    if args.field_values_only and args.column_order_json:
        parser.error("--column-order-json is not used with --field-values-only")
    if len(set(args.field_value_order)) != len(args.field_value_order):
        parser.error("duplicate --field-value-order fields are not allowed")
    if args.infer_column_order and (args.field_values_only or args.field_value_order or args.column_order_json
                                    or args.column_order_candidates):
        parser.error('--infer-column-order cannot be combined with field-value or column-order export options')
    if args.column_order_candidates and (args.column_order_json or args.field_values_only):
        parser.error('--column-order-candidates cannot be combined with --column-order-json or --field-values-only')
    if args.pair_evidence and not args.infer_column_order:
        parser.error('--pair-evidence requires --infer-column-order')
    if args.recover_long_text and (args.infer_column_order or args.field_values_only):
        parser.error('--recover-long-text applies only to table data exports')
    if args.sample_rows < 1 or args.max_domain_values < 1 or args.max_pair_rows < 1:
        parser.error('--sample-rows, --max-domain-values and --max-pair-rows must be positive')

    orders = None
    if args.column_order_json:
        orders = json.loads(args.column_order_json.read_text(encoding="utf-8"))
        if not isinstance(orders, dict):
            parser.error("--column-order-json must contain an object of table names to field-name lists")
    with QlikEngineClient(args.url, args.origin) as client:
        if args.infer_column_order:
            analysis = analyze_loaded_field_orders(client, args.doc_name, args.sample_rows, args.max_domain_values,
                                                   use_pair_evidence=args.pair_evidence,
                                                   max_pair_rows=args.max_pair_rows)
            args.output_dir.mkdir(parents=True, exist_ok=True)
            output_path = args.output_dir / 'column_order_candidates.json'
            with output_path.open('x', encoding='utf-8') as handle:
                json.dump(analysis, handle, indent=2, ensure_ascii=False)
            print({'tables': len(analysis['tables']), 'report': str(output_path),
                   'verified': False})
            return
        if args.field_values_only:
            doc_handle = client.open_doc(args.doc_name)
            layout = client.request(doc_handle, "GetAppLayout").get("qLayout", {})
            field_orders = {
                field: capture_field_value_order(client, doc_handle, field)
                for field in args.field_value_order
            }
            args.output_dir.mkdir(parents=True, exist_ok=True)
            output_path = args.output_dir / "field_value_orders.json"
            with output_path.open("x", encoding="utf-8") as handle:
                json.dump({"source_app": args.doc_name,
                           "app_title": layout.get("qTitle", ""),
                           "last_reload_time": layout.get("qLastReloadTime", ""),
                           "captured_at": datetime.now(timezone.utc).isoformat(),
                           "method": "Qlik Sense Engine API FieldValue",
                           "scope": "Loaded app state; recapture after Qlik reload",
                           "field_value_orders": field_orders},
                          handle, indent=2, ensure_ascii=False)
            print({"fields": len(field_orders), "snapshot": str(output_path)})
            return
        candidate_bytes = None
        layout_before = None
        if args.column_order_candidates:
            if args.output_dir.exists():
                raise FileExistsError('Candidate-based export requires a new output directory')
            candidate_bytes = args.column_order_candidates.read_bytes()
            analysis = json.loads(candidate_bytes.decode('utf-8-sig'))
            doc_handle = client.open_doc(args.doc_name)
            layout_before = client.request(doc_handle, 'GetAppLayout').get('qLayout', {})
            if analysis.get('pair_analysis_enabled') and count_default_state_selections(client, doc_handle):
                raise ValueError('Candidate-based export requires no active selections in the default Qlik state')
            orders = column_orders_from_candidates(analysis, args.doc_name, layout_before,
                                                   client.get_tables(doc_handle))
        manifest = export_loaded_app(client, args.doc_name, args.output_dir, args.page_size,
                         orders, args.field_value_order, args.recover_long_text, args.max_domain_values,
                         args.dual_policy)
        if candidate_bytes is not None:
            layout_after = client.request(doc_handle, 'GetAppLayout').get('qLayout', {})
            if (layout_after.get('qTitle') != layout_before.get('qTitle')
                    or layout_after.get('qLastReloadTime') != layout_before.get('qLastReloadTime')):
                raise ValueError('Loaded Qlik app changed while exporting candidate-based data')
            if analysis.get('pair_analysis_enabled') and count_default_state_selections(client, doc_handle):
                raise ValueError('Qlik selections changed during candidate-based export')
            manifest['column_order_candidates'] = {
                'sha256': hashlib.sha256(candidate_bytes).hexdigest(),
                'status': 'unverified',
                'warning': 'Candidate orders require independent verification before data is used.',
            }
            (args.output_dir / 'manifest.json').write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
    print(
        {
            "tables": manifest["table_count"],
            "engine_rows": manifest["total_engine_rows"],
            "exported_rows": manifest["total_exported_rows"],
            "internal_fields_omitted": manifest["has_omitted_internal_fields"],
        }
    )


if __name__ == "__main__":
    main()