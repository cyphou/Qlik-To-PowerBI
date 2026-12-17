import json
import csv
import pytest

from scripts.wire_qvf_engine_data import (
    parse_selected_columns,
    project_rows,
    reconcile_csv_uniqueness,
    rewrite_qvd_partition,
    wire_project,
)


def test_parse_selected_columns_handles_m_escaped_quotes():
    expression = 'Table.SelectColumns(Source, {"Normal", "Display ""Name"""})'
    assert parse_selected_columns(expression) == ["Normal", 'Display "Name"']


def test_rewrite_qvd_partition_adds_csv_header_promotion():
    expression = (
        'let\n    Source = Qvd.Document(File.Contents(DataFolder & "\\\\Sales.qvd"))\n,\n'
        '    SelectedColumns = Table.SelectColumns(Source, {"Sales", "DateKey"})\n,\n'
        'in\n    SelectedColumns'
    )
    result = rewrite_qvd_partition(expression, "Sales.csv")
    assert 'Csv.Document(File.Contents(DataFolder & "\\\\Sales.csv")' in result
    assert 'PromotedHeaders = Table.PromoteHeaders(Source' in result
    assert 'Table.SelectColumns(PromotedHeaders, {"Sales", "DateKey"})' in result


def test_project_rows_blank_fills_only_missing_and_numeric_dash_values():
    result = project_rows(
        {"Sales": "-", "Region": "-"},
        ["Sales", "Region", "DateKey"],
        {"Sales"},
    )
    assert result == {"Sales": "", "Region": "-", "DateKey": ""}


def test_project_rows_supports_explicit_verified_column_alias():
    result = project_rows({"Address Order Number": "200286"},
                          ["Address Order Number", "Order Number"], set(),
                          {"Order Number": "Address Order Number"})
    assert result == {"Address Order Number": "200286", "Order Number": "200286"}


def test_reconcile_uniqueness_rejects_case_collisions_and_blank_keys(tmp_path):
    (tmp_path / 'Budget.csv').write_text('Key,Other\nroadway,A\nROADWAY,B\n,C\n', encoding='utf-8')
    manifest = {'tables': [{'name': 'Budget', 'csv_file': 'Budget.csv',
                            'fields': [{'name': 'Key'}, {'name': 'Other'}]}]}
    profiles = {('Budget', 'Key'): True, ('Budget', 'Other'): True}
    assert reconcile_csv_uniqueness(tmp_path, manifest, profiles) == [
        {'table': 'Budget', 'column': 'Key', 'blank_rows': 1, 'duplicate_rows': 1},
    ]
    assert profiles == {('Budget', 'Key'): False, ('Budget', 'Other'): True}


def test_reconcile_uniqueness_handles_large_csv_fields_and_restores_limit(tmp_path):
    (tmp_path / 'Data.csv').write_text('Key,Payload\nA,' + 'x' * 200000 + '\n', encoding='utf-8')
    manifest = {'tables': [{'name': 'Data', 'csv_file': 'Data.csv',
                            'fields': [{'name': 'Key'}, {'name': 'Payload'}]}]}
    previous = csv.field_size_limit()
    assert reconcile_csv_uniqueness(tmp_path, manifest, {('Data', 'Key'): True}) == []
    assert csv.field_size_limit() == previous


def test_qvd_name_with_tmdl_leading_backslashes_maps_to_table_name():
    qvd_name = r"\\SalesDetails.qvd"
    assert qvd_name.lstrip("\\/").rsplit(".", 1)[0] == "SalesDetails"


def test_wire_rejects_legacy_unverified_field_order_before_writing(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    (export / "manifest.json").write_text(json.dumps({"tables": [{
        "name": "ItemClass", "row_count_exported": 1,
        "fields": [{"name": "Item Class"}, {"name": "Item Class Desc"}],
    }]}), encoding="utf-8")
    project = tmp_path / "project"
    with pytest.raises(ValueError, match="field order has not been independently verified"):
        wire_project(export, project)
    assert not project.exists()


def test_wire_rejects_provided_but_unverified_field_order(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    (export / "manifest.json").write_text(json.dumps({"tables": [{
        "name": "ItemClass", "row_count_exported": 1,
        "fields": [{"name": "Item Class Desc"}, {"name": "Item Class"}],
        "field_order_source": "provided", "field_order_verified": False,
    }]}), encoding="utf-8")
    project = tmp_path / "project"
    with pytest.raises(ValueError, match="field order has not been independently verified"):
        wire_project(export, project)
    assert not project.exists()


def test_wire_rejects_potentially_truncated_values_before_writing(tmp_path):
    export = tmp_path / 'export'
    export.mkdir()
    (export / 'manifest.json').write_text(json.dumps({'tables': [{
        'name': 'Shapes', 'row_count_exported': 1, 'fields': [{'name': 'Shape'}],
        'field_order_verified': True, 'potentially_truncated_text_cells': [{'field': 'Shape', 'count': 1}],
    }]}), encoding='utf-8')
    project = tmp_path / 'project'
    with pytest.raises(ValueError, match='text values may be truncated'):
        wire_project(export, project)
    assert not project.exists()


def test_wire_rejects_oversized_power_bi_text_before_writing(tmp_path):
    export = tmp_path / 'export'
    export.mkdir()
    (export / 'manifest.json').write_text(json.dumps({'tables': [{
        'name': 'Shapes', 'row_count_exported': 1, 'fields': [{'name': 'Shape'}],
        'field_order_verified': True, 'powerbi_oversized_text_cells': [{'field': 'Shape', 'count': 1}],
    }]}), encoding='utf-8')
    project = tmp_path / 'project'
    with pytest.raises(ValueError, match='text exceeds the Power BI text limit'):
        wire_project(export, project)
    assert not project.exists()


def test_wire_updates_auxiliary_power_query_files(tmp_path):
    export = tmp_path / 'export'
    export.mkdir()
    (export / 'manifest.json').write_text(json.dumps({'tables': [{
        'name': 'Sales', 'csv_file': 'Sales.csv', 'row_count_exported': 1,
        'fields': [{'name': 'Amount'}], 'field_order_verified': True,
    }]}), encoding='utf-8')
    (export / 'Sales.csv').write_text('Amount\n10\n', encoding='utf-8')
    project = tmp_path / 'App'
    definition = project / 'App.SemanticModel' / 'definition'
    tables = definition / 'tables'
    expressions = definition / 'expressions'
    tables.mkdir(parents=True)
    expressions.mkdir()
    (definition / 'expressions.tmdl').write_text(
        'expression DataFolder = "old" meta [IsParameterQuery=true]\n', encoding='utf-8')
    query = ('let\n    Source = Qvd.Document(File.Contents(DataFolder & "\\\\Sales.qvd"))\n,\n'
             '    SelectedColumns = Table.SelectColumns(Source, {"Amount"})\nin\n    SelectedColumns')
    (tables / 'Sales.tmdl').write_text(query, encoding='utf-8')
    (expressions / 'Sales.pq').write_text(query, encoding='utf-8')
    result = wire_project(export, project)
    assert result['table_count'] == 1
    assert 'Csv.Document' in (expressions / 'Sales.pq').read_text(encoding='utf-8')
    assert 'Qvd.Document' not in (expressions / 'Sales.pq').read_text(encoding='utf-8')