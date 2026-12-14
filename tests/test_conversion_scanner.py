"""Conservative lexical inventory; these tests do not establish parity."""

import json
from pathlib import Path

import pytest

from qlik_export.conversion_registry import RULES
from qlik_export.conversion_scanner import scan_intermediate, scan_intermediate_directory
from qlik_export.extraction_orchestrator import ExtractionOrchestrator, INTERMEDIATE_FILES
from powerbi_import.comparison_report import generate_comparison_report


@pytest.fixture
def empty_intermediate():
    return {
        filename[:-5]: {} if filename in ("app_metadata.json", "loadscript.json") else []
        for filename in INTERMEDIATE_FILES
    }


def test_extraction_to_eleven_files_and_structured_diagnostics(tmp_path):
    source = tmp_path / "source.json"
    source.write_text(json.dumps({
        "measures": [
            {"name": "Scoped", "expression": "Sum({<Year={2024}>} Sales)"},
            {"name": "Grouped", "expression": "Aggr(Sum(Sales), Customer)"},
            {"name": "Not supported", "expression": "Skew(Sales) + Hash128(Customer)"},
        ],
        "visualizations": [{"measures": [{"expression": "Evaluate(vFormula)"}]}],
    }), encoding="utf-8")
    directory = tmp_path / "intermediate"
    extractor = ExtractionOrchestrator(str(directory))
    extractor.extract_and_write(str(source))
    assert all((directory / filename).is_file() for filename in INTERMEDIATE_FILES)

    result = scan_intermediate_directory(directory)
    assert result["scan_status"] == "partial"
    assert result["input_issues"] == []
    assert len(result["files_checked"]) == 11
    by_feature = {entry["feature"]: entry for entry in result["diagnostics"]}
    assert set(by_feature) == {"set_analysis", "aggr", "skew", "hash128", "evaluate"}
    assert by_feature["set_analysis"]["source"]["pointer"] == "/0/expression"
    assert by_feature["set_analysis"]["category"] == "approximated"
    assert by_feature["aggr"]["category"] == "approximated"
    assert by_feature["skew"]["category"] == "unsupported"
    assert by_feature["evaluate"]["source"]["file"] == "visualizations.json"
    assert all(d["target"] is None and d["assumptions"] and d["remediation"]
               for d in result["diagnostics"])
    assert set(result["checks"].values()) == {"not_run"}
    assert json.loads(json.dumps(result)) == result


def test_extracted_sheet_hypercube_sort_and_calculation_conditions(tmp_path):
    # Shape observed in extracted sheet cells and copied to visual settings.
    source = tmp_path / "engine-sheet.json"
    source.write_text(json.dumps({
        "sheets": [{"cells": [{
            "name": "chart", "type": "table",
            "dimensions": [{"field": "Region"}],
            "properties": {"qHyperCubeDef": {
                "qDimensions": [{"qDef": {
                    "qFieldDefs": ["Region"],
                    "qSortCriterias": [{"qExpression": {"qv": "=Aggr(Sum(X), Region)"}}],
                }, "qCalcCond": {"qv": "=Skew(X)"}}],
                "qMeasures": [],
                "qCalcCondition": {"qCond": {"qv": "=Above(Sum(X))"},
                                   "qMsg": {"qv": "Hash128(X)"}},
                "qTitle": {"qv": "Peek(X)"},
                "qSortCriterias": [{"qExpression": {"qv": "Previous(X)"}}],
            }},
        }]}],
    }), encoding="utf-8")
    directory = tmp_path / "extracted"
    ExtractionOrchestrator(str(directory)).extract_and_write(str(source))
    sheets = json.loads((directory / "sheets.json").read_text(encoding="utf-8"))
    visuals = json.loads((directory / "visualizations.json").read_text(encoding="utf-8"))
    assert sheets[0]["cells"][0]["properties"]["qHyperCubeDef"] == visuals[0]["settings"]["qHyperCubeDef"]

    result = scan_intermediate_directory(directory)
    found = [(d["source"]["file"], d["feature"], d["source"]["pointer"])
             for d in result["diagnostics"]]
    for filename, base in (("visualizations.json", "/0/settings"),
                           ("sheets.json", "/0/cells/0/properties")):
        assert (filename, "aggr", base + "/qHyperCubeDef/qDimensions/0/qDef/qSortCriterias/0/qExpression/qv") in found
        assert (filename, "skew", base + "/qHyperCubeDef/qDimensions/0/qCalcCond/qv") in found
        assert (filename, "above", base + "/qHyperCubeDef/qCalcCondition/qCond/qv") in found
    assert len(found) == 6
    assert all(d["classification_scope"] == "potential_conversion_risk" and d["target"] is None
               for d in result["diagnostics"])
    assert all(any("visual behavior is not established" in a for a in d["assumptions"])
               for d in result["diagnostics"])
    for diagnostic in result["diagnostics"]:
        value = visuals if diagnostic["source"]["file"] == "visualizations.json" else sheets
        for component in diagnostic["source"]["pointer"].split("/")[1:]:
            value = value[int(component)] if isinstance(value, list) else value[component]
        start, end = diagnostic["source"]["start"], diagnostic["source"]["end"]
        assert value[start:end].lower().startswith(diagnostic["feature"])


def test_real_example_master_measures_through_public_extraction(tmp_path):
    source = (Path(__file__).resolve().parents[1] / "examples" / "qlik" / "test_samples"
              / "medium" / "medium_hr_analytics.json")
    directory = tmp_path / "extracted"
    ExtractionOrchestrator(str(directory)).extract_and_write(str(source))
    measures = json.loads((directory / "measures.json").read_text(encoding="utf-8"))
    assert measures[2]["expression"] == "Count({<Status={'Left'}>} EmployeeID) / Count(EmployeeID)"
    result = scan_intermediate_directory(directory)
    assert any(d["feature"] == "set_analysis" and d["source"]["file"] == "measures.json"
               and d["source"]["pointer"] == "/2/expression" for d in result["diagnostics"])
    assert result["checks"]["value_parity"] == "not_run"


@pytest.mark.parametrize("tail", [
    {"qCalcCond": {"qv": "=Peek(X)"}},
    {"qCalcCondition": {"qCond": {"qv": "=Peek(X)"}}},
    {"qMeasures": [{"qCalcCondition": {"qCond": {"qv": "=Peek(X)"}}}]},
    {"qMeasures": [{"qDef": {"qSortCriterias": [{"qExpression": {"qv": "=Peek(X)"}}]}}]},
])
def test_selected_hypercube_qv_shapes_and_redacted_unknown_ancestor(empty_intermediate, tail):
    secret = "private-name-and-token"
    empty_intermediate["visualizations"] = [{secret: {"settings": {"qHyperCubeDef": tail}}}]
    result = scan_intermediate(empty_intermediate)
    assert [d["feature"] for d in result["diagnostics"]] == ["peek"]
    assert result["diagnostics"][0]["source"]["pointer"] is None
    assert secret not in json.dumps(result)


def test_qlik_qv_context_is_not_a_generic_expression_field(empty_intermediate):
    empty_intermediate["visualizations"] = [{"settings": {"qHyperCubeDef": {
        "qDimensions": [{"qDef": {"qFieldDefs": ["Region"],
            "qSortCriterias": [{"qExpression": {"qv": "'Aggr(X,Y)' // Skew(X)"}}]}},
            {"qCalcCond": {"qv": 42}}],
        "qCalcCondition": {"qCond": {"qv": "[Above(X)]"}, "qMsg": {"qv": "Skew(X)"}},
        "qTitle": {"qv": "Aggr(X,Y)"},
    }}, "private-key": {"qExpression": {"qv": "Peek(X)"}}}]
    assert scan_intermediate(empty_intermediate)["diagnostics"] == []


def test_comments_literals_field_names_and_unselected_fields_do_not_trigger(empty_intermediate):
    data = empty_intermediate
    data["measures"] = [{
        "name": "Aggr(Sum(Sales), Region)",
        "expression": "'Aggr(x,y)' & \"Skew(x)\" & [Hash128(x)] // Evaluate(x)\n"
                      "/* Sum({<Year={2024}>} x) */ Sum(Sales)",
    }]
    data["loadscript"] = {"script": "// LOAD Aggr(x,y) FROM data.qvd;\nSET x = 'Peek(x)';"}
    data["app_metadata"] = {"expression": "Aggr(x,y)"}
    result = scan_intermediate(data)
    assert result["scan_status"] == "partial"
    assert result["diagnostics"] == []
    assert any("not analyzed" in item for item in result["limitations"])


def test_each_occurrence_offsets_and_sensitive_pointer_redaction(empty_intermediate):
    expr = "AGGR(Sum(X), Y) + aggr(Sum(X), Y) + Sum({$<Year={2024}>} X)"
    empty_intermediate["visualizations"] = [{"a/b~c": {"expression": expr}}]
    diagnostics = scan_intermediate(empty_intermediate)["diagnostics"]
    assert [d["feature"] for d in diagnostics] == ["aggr", "aggr", "set_analysis"]
    for diagnostic in diagnostics:
        source = diagnostic["source"]
        assert source["pointer"] is None
        assert expr[source["start"]:source["end"]].lower().startswith(
            "{" if diagnostic["feature"] == "set_analysis" else "aggr"
        )


def test_dimension_variable_master_fields_and_duplicate_occurrences(empty_intermediate):
    data = empty_intermediate
    data["dimensions"] = [{"field": "Aggr(Sum(X),Y)", "fields": ["Skew(X)"]}]
    data["variables"] = [{"definition": "Hash160(X)"}]
    data["master_items"] = [{"definition": "Hash256(X)"}, {"definition": "Hash256(X)"}]
    diagnostics = scan_intermediate(data)["diagnostics"]
    assert [d["feature"] for d in diagnostics] == ["aggr", "skew", "hash160", "hash256", "hash256"]
    assert diagnostics[1]["source"]["pointer"] == "/0/fields/0"


def test_partial_missing_invalid_and_unreadable_inputs_are_not_silent(tmp_path, empty_intermediate):
    for filename in INTERMEDIATE_FILES:
        (tmp_path / filename).write_text(json.dumps(empty_intermediate[filename[:-5]]), encoding="utf-8")
    (tmp_path / "measures.json").write_text("{broken", encoding="utf-8")
    (tmp_path / "dimensions.json").unlink()
    (tmp_path / "variables.json").write_text("{}", encoding="utf-8")
    (tmp_path / "sheets.json").unlink()
    (tmp_path / "sheets.json").mkdir()

    result = scan_intermediate_directory(tmp_path)
    assert result["scan_status"] == "partial"
    assert {issue["file"]: issue["code"] for issue in result["input_issues"]} == {
        "dimensions.json": "missing", "measures.json": "invalid_json",
        "variables.json": "invalid_top_level_type", "sheets.json": "unreadable",
    }
    assert result["diagnostics"] == []
    assert result["checks"]["value_parity"] == "not_run"


def test_non_dict_input_is_rejected_and_registry_does_not_claim_exactness():
    with pytest.raises(TypeError):
        scan_intermediate([])
    assert {rule.category for rule in RULES.values()} == {"approximated", "unsupported"}


@pytest.mark.parametrize("expression", [
    "Sum({1} Sales)", "Sum({$} Sales)", "Sum({Bookmark<Year={2024}>} Sales)",
])
def test_set_identifier_variants_are_only_potential_risks(empty_intermediate, expression):
    empty_intermediate["measures"] = [{"expression": expression}]
    diagnostics = scan_intermediate(empty_intermediate)["diagnostics"]
    assert len(diagnostics) == 1
    assert diagnostics[0]["feature"] == "set_analysis"
    assert diagnostics[0]["classification_scope"] == "potential_conversion_risk"


def test_inter_record_and_qvd_detection_is_scoped_and_secret_free(empty_intermediate):
    secret = "SecretToken-abc123"
    empty_intermediate["measures"] = [{"expression":
        "RangeSum(Above(Sum(Sales), 1)) + Below(X) + Previous(X) + Peek(X) "
        "+ 'Above(X)' + [Peek(X)] // Previous(X)"}]
    empty_intermediate["datasources"] = [
        {"connectionType": "QVD", "connection": {"path": secret + ".qvd"}},
        {"connectionType": "csv", "connection": {"path": secret + ".qvd"}},
    ]
    empty_intermediate["loadscript"] = {"script": (
        "// FROM [ignored.qvd] Previous(x)\n"
        "LET x = 'FROM fake.qvd';\n"
        f"LOAD Previous(X), Peek('X') FROM [lib://{secret}/data.qvd] (qvd);\n"
        "LOAD * FROM [other.csv];"
    )}
    result = scan_intermediate(empty_intermediate)
    features = [d["feature"] for d in result["diagnostics"]]
    assert features.count("qvd") == 2
    assert features.count("previous") == 2
    assert features.count("peek") == 2
    assert all(features.count(f) == 1 for f in ("rangesum", "above", "below"))
    assert secret not in json.dumps(result)
    assert all(d["category"] != "exact" and d["target"] is None for d in result["diagnostics"])


@pytest.mark.parametrize("source", ["data.qvd", "[lib://private/data.qvd]", "'data.qvd'", '"data.qvd"'])
def test_literal_qvd_script_sources(empty_intermediate, source):
    empty_intermediate["loadscript"] = {"script": f"LOAD * FROM {source} (qvd);"}
    assert [d["feature"] for d in scan_intermediate(empty_intermediate)["diagnostics"]] == ["qvd"]


def test_dynamic_qvd_source_is_not_reported_as_literal(empty_intermediate):
    empty_intermediate["loadscript"] = {"script": "LOAD * FROM [lib://$(vPath)/data.qvd] (qvd);"}
    assert not scan_intermediate(empty_intermediate)["diagnostics"]


def test_limits_report_omission_instead_of_clean_result(empty_intermediate, monkeypatch):
    import qlik_export.conversion_scanner as scanner
    monkeypatch.setattr(scanner, "_MAX_TEXT", 10)
    empty_intermediate["measures"] = [{"expression": "Peek(SecretValue)"}]
    result = scan_intermediate(empty_intermediate)
    assert result["scan_status"] == "partial"
    assert {issue["code"] for issue in result["input_issues"]} == {"text_limit_exceeded"}
    assert not result["diagnostics"]


def test_traversal_and_diagnostic_limits_are_reported(empty_intermediate, monkeypatch):
    import qlik_export.conversion_scanner as scanner
    monkeypatch.setattr(scanner, "_MAX_DIAGNOSTICS", 1)
    empty_intermediate["measures"] = [{"expression": "Peek(X) + Previous(X)"}]
    result = scan_intermediate(empty_intermediate)
    assert len(result["diagnostics"]) == 1
    assert "diagnostic_limit_exceeded" in {i["code"] for i in result["input_issues"]}
    monkeypatch.setattr(scanner, "_MAX_DEPTH", 2)
    empty_intermediate["visualizations"] = [{"objects": [{"expression": "Peek(X)"}]}]
    result = scan_intermediate(empty_intermediate)
    assert "traversal_limit_exceeded" in {i["code"] for i in result["input_issues"]}


def test_directory_file_limit_is_explicit_and_never_leaks_contents(tmp_path, monkeypatch):
    import qlik_export.conversion_scanner as scanner
    monkeypatch.setattr(scanner, "_MAX_FILE_BYTES", 8)
    (tmp_path / "measures.json").write_text('"secret-credential"', encoding="utf-8")
    result = scan_intermediate_directory(tmp_path)
    assert {i["file"]: i["code"] for i in result["input_issues"]}["measures.json"] == "file_limit_exceeded"
    assert "secret-credential" not in json.dumps(result)


def test_public_api_and_comparison_report_include_safe_partial_summary(tmp_path, empty_intermediate):
    from qlik_export import scan_intermediate as public_scan

    secret = "secret-token-never-render"
    empty_intermediate["measures"] = [{"expression": f"Peek('{secret}')"}]
    assert public_scan(empty_intermediate)["scan_status"] == "partial"
    extract = tmp_path / "extract"
    extract.mkdir()
    for filename in INTERMEDIATE_FILES:
        (extract / filename).write_text(json.dumps(empty_intermediate[filename[:-5]]), encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    report = tmp_path / "comparison.html"
    generate_comparison_report(str(extract), str(project), str(report), include_lineage=False)
    html = report.read_text(encoding="utf-8")
    assert "Qlik conversion risk inventory" in html
    assert "Partial lexical inventory: 1 occurrences" in html
    assert "peek" in html and "value parity were not verified" in html
    assert secret not in html


def test_comparison_loads_qlik_visualizations_and_pbir_visuals(tmp_path):
    from powerbi_import.comparison_report import _compare_worksheets, _load_extracted, _load_pbip

    extract = tmp_path / 'extract'
    extract.mkdir()
    (extract / 'visualizations.json').write_text(json.dumps([
        {'name': 'Sales', 'type': 'barchart', 'dimensions': [{'field': 'Region'}],
         'measures': [{'expression': 'Sum(Amount)'}]},
    ]), encoding='utf-8')
    (extract / 'measures.json').write_text(json.dumps([
        {'name': 'Revenue', 'expression': 'Sum(Amount)'},
    ]), encoding='utf-8')
    (extract / 'datasources.json').write_text(json.dumps([
        {'name': 'Sales', 'tableName': 'Sales', 'connectionType': 'csv',
         'columns': [{'name': 'Region'}, {'name': 'Amount'}]},
    ]), encoding='utf-8')
    page = tmp_path / 'project' / 'Report' / 'definition' / 'pages' / 'Page1'
    visual = page / 'visuals' / 'Visual1'
    visual.mkdir(parents=True)
    (page / 'page.json').write_text('{}', encoding='utf-8')
    (visual / 'visual.json').write_text(json.dumps({'visual': {'visualType': 'card'}}),
                                         encoding='utf-8')

    data = _load_extracted(str(extract))
    pbip = _load_pbip(str(tmp_path / 'project'))
    comparisons = _compare_worksheets(data, pbip)
    assert len(pbip['pages']) == 1
    assert len(pbip['visuals']) == 1
    assert len(comparisons) == 1
    assert comparisons[0]['source']['mark_type'] == 'barchart'
    assert comparisons[0]['source']['field_count'] == 2
    assert comparisons[0]['status'] == 'warn'
    report = tmp_path / 'comparison.html'
    generate_comparison_report(str(extract), str(tmp_path / 'project'), str(report),
                               include_lineage=False)
    html = report.read_text(encoding='utf-8')
    assert '<h3>Source Visuals</h3><div class="val">1</div>' in html
    assert '<h3>Power BI Visuals</h3><div class="val">1</div>' in html
    assert '<h3>Matched Visuals</h3><div class="val">0/1</div>' in html
    assert '<h3>Calculations</h3><div class="val">1</div>' in html
    assert 'Revenue' in html
    assert '<td>Sales</td><td>csv</td><td>1</td><td>2</td>' in html
    assert 'unmatched does not necessarily mean missing' in html


def test_comparison_matches_only_unambiguous_existing_visual_ids():
    from powerbi_import.comparison_report import _compare_worksheets

    extracted = {'worksheets': [{'name': 'Sales'}, {'name': 'Costs'}, {'name': 'Missing'}]}
    pbip = {
        'visuals': [{'data': {'name': 'visual1', 'visual': {'visualType': 'card'}}},
                    {'data': {'name': 'visual2', 'visual': {'visualType': 'tableEx'}}}],
        'source_visual_map': [
            {'source_name': 'Sales', 'visual_id': 'visual1'},
            {'source_name': 'Costs', 'visual_id': 'visual2'},
            {'source_name': 'Costs', 'visual_id': 'visual1'},
            {'source_name': 'Missing', 'visual_id': 'not-present'},
        ],
    }
    comparisons = _compare_worksheets(extracted, pbip)
    assert [item['status'] for item in comparisons] == ['warn', 'warn', 'warn']
    pbip['source_visual_map'] = [pbip['source_visual_map'][0]]
    comparisons = _compare_worksheets(extracted, pbip)
    assert comparisons[0]['status'] == 'pass'
    assert comparisons[0]['powerbi']['visual_type'] == 'card'
    assert all(item['status'] == 'warn' for item in comparisons[1:])


def test_static_source_table_coverage_does_not_claim_data_parity(tmp_path):
    from powerbi_import.comparison_report import _compare_table_coverage

    tables = tmp_path / 'App.SemanticModel' / 'definition' / 'tables'
    tables.mkdir(parents=True)
    (tables / 'Sales.tmdl').write_text(
        'table Sales\n\tcolumn Amount\n\t\tsourceColumn: Amount\n'
        '\tpartition Sales = m\n\t\tsource = let Source = #table({}, {}) in Source\n',
        encoding='utf-8',
    )
    extracted = {'datasources': [
        {'name': 'Sales', 'tableName': 'Sales', 'columns': [{'name': 'Amount'}, {'name': 'Missing'}]},
        {'name': 'Other', 'tableName': 'Other', 'columns': [{'name': 'Id'}]},
    ]}
    coverage = _compare_table_coverage(extracted, str(tmp_path))
    assert coverage[0] == {'name': 'Sales', 'status': 'declared', 'columns': 2, 'declared': 1}
    assert coverage[1] == {'name': 'Other', 'status': 'unresolved', 'columns': 1, 'declared': None}
    extracted['datasources'].append({'name': 'Duplicate', 'tableName': 'Sales', 'columns': []})
    assert _compare_table_coverage(extracted, str(tmp_path))[0]['status'] == 'unresolved'


def test_comparison_scan_failure_is_visible_without_exception_contents(tmp_path, monkeypatch):
    import qlik_export
    def fail(_):
        raise RuntimeError("secret-credential")
    monkeypatch.setattr(qlik_export, "scan_intermediate_directory", fail)
    project = tmp_path / "project"
    project.mkdir()
    report = tmp_path / "comparison.html"
    generate_comparison_report(str(tmp_path / "extract"), str(project), str(report), include_lineage=False)
    html = report.read_text(encoding="utf-8")
    assert "lexical scan could not be completed" in html
    assert "secret-credential" not in html