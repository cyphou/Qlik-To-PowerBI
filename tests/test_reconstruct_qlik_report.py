import json

import pytest

from scripts.reconstruct_qlik_report import _measure_lookup, _resolve_field, _set_page_style, build


def test_ambiguous_column_requires_an_explicit_table():
    with pytest.raises(ValueError, match='ambiguous'):
        _resolve_field('Region', {'Region': ['North', 'South']})


def test_measure_lookup_keeps_model_identity_and_presentation_label():
    reference, model_measure = _measure_lookup(
        {'name': 'Total Revenue', 'label': 'Revenue'},
        {'Total Revenue': [('Sales', 'SUM(Sales[Revenue])')]},
    )
    assert reference == {'name': 'Total Revenue', 'label': 'Revenue'}
    assert model_measure == ('Sales', 'SUM(Sales[Revenue])')


def test_partial_filter_style_does_not_inject_hcm_defaults():
    page = {}
    _set_page_style(page, {'filter_pane': {'foreground': '#123456'}})
    pane_properties = page['objects']['outspacePane'][0]['properties']
    assert set(pane_properties) == {'foregroundColor'}
    for card in page['objects']['filterCard']:
        assert set(card['properties']) == {'foregroundColor'}


def test_generic_engine_builds_a_new_pbip_from_any_model_plan(tmp_path):
    source = tmp_path / 'Sales'
    semantic = source / 'Sales.SemanticModel' / 'definition'
    tables = semantic / 'tables'
    tables.mkdir(parents=True)
    (source / 'Sales.pbip').write_text('{}', encoding='utf-8')
    report = source / 'Sales.Report' / 'definition' / 'pages' / 'ReportSection'
    (report / 'visuals').mkdir(parents=True)
    report_definition = source / 'Sales.Report' / 'definition' / 'report.json'
    report_definition.parent.mkdir(parents=True, exist_ok=True)
    report_definition.write_text(json.dumps({
        'themeCollection': {'baseTheme': {'name': 'CY24SU06', 'reportVersionAtImport': {'report': '2.0'}, 'type': 'SharedResources'}},
        'resourcePackages': [],
    }), encoding='utf-8')
    (report / 'page.json').write_text(json.dumps({
        'name': 'ReportSection', 'displayName': 'Revenue', 'width': 1280, 'height': 720,
    }), encoding='utf-8')
    (tables / 'Sales.tmdl').write_text(
        'table Sales\n'
        '\tcolumn Region\n\t\tdataType: string\n\t\tsourceColumn: Region\n\n'
        '\tcolumn Revenue\n\t\tdataType: double\n\t\tsourceColumn: Revenue\n\n'
        '\tmeasure Total Revenue = SUM(Sales[Revenue])\n\t\tlineageTag: 11111111-1111-1111-1111-111111111111\n\n'
        '\tpartition Sales = m\n\t\tmode: import\n\t\tsource =\n\t\t\t\tlet\n\t\t\t\t    Source = #table(type table [Region = text, Revenue = number], {}),\n\t\t\t\t    Typed = Source\n\t\t\t\tin\n\t\t\t\t    Typed\n',
        encoding='utf-8',
    )
    plan = tmp_path / 'sales_plan.json'
    plan.write_text(json.dumps({
        'version': 1,
        'measure_table': 'Sales',
        'theme': {'name': 'TestTheme', 'dataColors': ['#123456'],
              'background': '#101010', 'foreground': '#FFFFFF'},
        'page_style': {
            'background': '#101010', 'outspace': '#101010',
            'filter_pane': {'background': '#202020', 'foreground': '#FFFFFF', 'font': 'Source Sans Pro'},
        },
        'pages': [{
            'name': 'Revenue',
            'page_navigator': False,
            'filters': [{'type': 'slicer', 'title': 'Region',
                         'dimensions': [{'table': 'Sales', 'field': 'Region'}]}],
            'visuals': [
                {'type': 'cardVisual', 'title': 'Revenue',
                 'style': {'fill': '#123456', 'text': '#FFFFFF'},
                 'measures': [{'name': 'Total Revenue', 'label': 'Net Revenue'}]},
                {'type': 'clusteredBarChart', 'title': 'Revenue by Region',
                 'dimensions': [{'table': 'Sales', 'field': 'Region'}],
                 'measures': ['Total Revenue']},
            ],
        }],
    }), encoding='utf-8')

    destination = tmp_path / 'output' / 'Sales'
    manifest = build(source, destination, plan)
    assert len(manifest['visuals']) == 3
    assert manifest['ai_used'] is False
    assert 'employee_detail_rows_in_report' not in manifest
    assert (destination / 'reconstruction_manifest.json').is_file()
    assert (source / 'Sales.Report' / 'definition' / 'pages' / 'ReportSection' / 'visuals').exists()
    report_json = json.loads((destination / 'Sales.Report' / 'definition' / 'report.json').read_text())
    theme_name = report_json['themeCollection']['customTheme']['name']
    theme_path = destination / 'Sales.Report' / 'StaticResources' / 'RegisteredResources' / theme_name
    assert theme_path.is_file()
    assert json.loads(theme_path.read_text())['dataColors'] == ['#123456']
    page_json = json.loads((destination / 'Sales.Report' / 'definition' / 'pages' / 'ReportSection' / 'page.json').read_text())
    assert 'background' in page_json['objects'] and 'outspace' in page_json['objects']
    assert page_json['objects']['outspacePane'][0]['properties']['backgroundColor']['solid']['color']['expr']['Literal']['Value'] == "'#202020'"
    visual_files = list((destination / 'Sales.Report' / 'definition' / 'pages' / 'ReportSection' / 'visuals').glob('*/visual.json'))
    card = next(json.loads(path.read_text()) for path in visual_files
                if json.loads(path.read_text())['visual']['visualType'] == 'cardVisual')
    assert card['visual']['visualContainerObjects']['background'][0]['properties']['color']['solid']['color']['expr']['Literal']['Value'] == "'#123456'"
    assert card['visual']['objects']['value'][0]['properties']['fontColor']['solid']['color']['expr']['Literal']['Value'] == "'#FFFFFF'"