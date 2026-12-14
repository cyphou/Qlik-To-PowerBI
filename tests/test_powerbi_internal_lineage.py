"""Tests for static Power BI internal lineage artifacts."""

import json

from powerbi_import.powerbi_internal_lineage import (
    build_powerbi_lineage_graph,
    write_powerbi_lineage_artifacts,
)


def _project(tmp_path):
    table_dir = tmp_path / 'Sales.SemanticModel' / 'definition' / 'tables'
    table_dir.mkdir(parents=True)
    (table_dir / 'Orders.tmdl').write_text(
        "table Orders\n"
        "\tcolumn Amount\n\t\tdataType: double\n\t\tsourceColumn: Amount\n"
        "\tmeasure 'Net Sales' = SUM('Orders'[Amount]) + \"DAX_SECRET\"\n"
        "\tpartition Orders = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet\n\t\t\t\tCredential = "M_SECRET",\n'
        '\t\t\t\tSource = #table(type table [Amount = number], {{42}})\n'
        '\t\t\tin\n\t\t\t\tSource\n', encoding='utf-8'
    )
    page = tmp_path / 'Sales.Report' / 'definition' / 'pages' / 'Page1'
    visual = page / 'visuals' / 'visual1'
    visual.mkdir(parents=True)
    (page / 'page.json').write_text(json.dumps({'name': 'Page1', 'displayName': 'Sales'}),
                                    encoding='utf-8')
    (visual / 'visual.json').write_text(json.dumps({
        'name': 'visual1', 'visual': {'visualType': 'card', 'query': {'queryState': {
            'Values': {'projections': [{'field': {'Measure': {
                'Expression': {'SourceRef': {'Entity': 'Orders'}}, 'Property': 'Net Sales'
            }}}]}
        }}}
    }), encoding='utf-8')
    return tmp_path


def test_static_graph_links_m_dax_and_visual_without_secret_values(tmp_path):
    project = _project(tmp_path)
    graph = build_powerbi_lineage_graph(project)
    assert graph['runtime_status'] == 'not_run'
    assert {'m_origin', 'depends_on', 'projects'} <= {edge['type'] for edge in graph['edges']}
    serialized = json.dumps(graph)
    assert 'M_SECRET' not in serialized
    assert 'DAX_SECRET' not in serialized
    assert graph == build_powerbi_lineage_graph(project)


def test_lineage_report_writes_deterministic_json_and_html(tmp_path):
    project = _project(tmp_path)
    json_path, html_path = write_powerbi_lineage_artifacts(project)
    first_json, first_html = json_path.read_bytes(), html_path.read_bytes()
    write_powerbi_lineage_artifacts(project)
    assert json_path.read_bytes() == first_json
    assert html_path.read_bytes() == first_html
    assert json.loads(first_json)['runtime_status'] == 'not_run'
    assert b'M_SECRET' not in first_html and b'DAX_SECRET' not in first_html


def test_migration_writes_lineage_only_for_complete_project(tmp_path):
    from migrate import _write_internal_lineage_if_available

    incomplete = tmp_path / 'incomplete'
    (incomplete / 'Only.SemanticModel').mkdir(parents=True)
    assert _write_internal_lineage_if_available(str(incomplete)) is None
    project = _project(tmp_path / 'project')
    paths = _write_internal_lineage_if_available(str(project))
    assert paths is not None
    assert all(path.is_file() for path in paths)


def test_batch_validation_writes_internal_lineage(tmp_path):
    from migrate import _batch_openability

    project = _project(tmp_path / 'project')
    ok, detail = _batch_openability(str(project), ensure_open=False)
    assert ok and detail is None
    assert (project / 'powerbi_lineage.json').is_file()
    assert (project / 'powerbi_lineage.html').is_file()