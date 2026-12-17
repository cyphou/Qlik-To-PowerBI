"""
Tests for qlik_export.format_adapter — the Qlik→generation bridge layer.

Validates input handling, chart-type mapping, data transformation,
and edge-case resilience for the critical path between Qlik extraction
and Power BI project generation.
"""

import pytest
import warnings

from qlik_export.format_adapter import (
    adapt_qlik_for_generation,
    adapt_qlik_to_tableau_format,
    _QLIK_CHART_TYPE_MAP,
)


def test_csv_delimiter_reaches_power_query_generator(minimal_qlik_data):
    from qlik_export.m_query_generator import _gen_m_csv
    minimal_qlik_data['datasources'][0]['connectionType'] = 'csv'
    minimal_qlik_data['datasources'][0]['connection']['delimiter'] = ';'
    source = adapt_qlik_for_generation(minimal_qlik_data)['datasources'][0]
    assert source['connection']['delimiter'] == ';'
    assert 'Delimiter=";"' in _gen_m_csv(source)


def test_source_declared_text_identifier_is_not_inferred_as_numeric(empty_qlik_data):
    from qlik_export.extraction_orchestrator import ExtractionOrchestrator
    extracted = ExtractionOrchestrator()._build_datasources({'datasources': [{
        'name': 'Customers', 'columns': [
            {'name': 'CustomerID', 'dataType': 'string'},
            {'name': 'OrderID'},
        ],
    }]})
    empty_qlik_data['datasources'] = extracted
    columns = adapt_qlik_for_generation(empty_qlik_data)['datasources'][0]['tables'][0]['columns']
    assert columns[0]['datatype'] == 'string'
    assert columns[1]['datatype'] == 'int64'


# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture
def empty_qlik_data():
    """Minimal valid Qlik data with all keys empty."""
    return {
        'datasources': [],
        'dimensions': [],
        'measures': [],
        'visualizations': [],
        'sheets': [],
        'variables': [],
        'loadscript': {},
        'associations': [],
        'bookmarks': [],
        'master_items': [],
        'app_metadata': {},
    }


@pytest.fixture
def minimal_qlik_data():
    """One datasource, one table, one column."""
    return {
        'datasources': [{
            'tableName': 'Sales',
            'connectionType': 'sql',
            'connection': {'server': 'db.example.com', 'database': 'analytics'},
            'columns': [
                {'name': 'Amount', 'dataType': 'numeric'},
                {'name': 'Region', 'dataType': 'string', 'label': 'Sales Region'},
            ],
        }],
        'dimensions': [],
        'measures': [],
        'visualizations': [],
        'sheets': [],
        'variables': [],
        'loadscript': {},
        'associations': [],
        'bookmarks': [],
        'master_items': [],
        'app_metadata': {},
    }


@pytest.fixture
def full_qlik_data():
    """Realistic Qlik data with all object types populated."""
    return {
        'datasources': [
            {
                'tableName': 'Sales',
                'connectionType': 'PostgreSQL',
                'connection': {'server': 'db.co', 'database': 'dw'},
                'columns': [
                    {'name': 'SalesAmount', 'dataType': 'numeric', 'label': 'Sales Amount'},
                    {'name': 'ProductId', 'dataType': 'integer'},
                    {'name': 'OrderDate', 'dataType': 'date'},
                ],
            },
            {
                'tableName': 'Product',
                'connectionType': 'PostgreSQL',
                'connection': {'server': 'db.co', 'database': 'dw'},
                'columns': [
                    {'name': 'ProductId', 'dataType': 'integer'},
                    {'name': 'ProductName', 'dataType': 'string'},
                ],
            },
        ],
        'dimensions': [
            {'name': 'ProductCategory', 'label': 'Product Category', 'field': 'Category'},
            {'name': 'YearMonth', 'label': 'Year-Month',
             'field': "Year(OrderDate) & '-' & Month(OrderDate)", 'is_calculated': True},
        ],
        'measures': [
            {'name': 'Total Sales', 'label': 'Total Sales', 'expression': 'Sum(SalesAmount)'},
            {'name': 'Avg Sales', 'label': 'Average Sales', 'expression': 'Avg(SalesAmount)'},
        ],
        'visualizations': [
            {
                'type': 'barchart',
                'title': 'Sales by Region',
                'dimensions': [{'field': 'Region', 'label': 'Region'}],
                'measures': [{'name': 'Total Sales', 'expression': 'Sum(SalesAmount)'}],
            },
            {
                'type': 'kpi',
                'title': 'Revenue KPI',
                'dimensions': [],
                'measures': [{'name': 'Total Sales'}],
            },
            {
                'type': 'linechart',
                'title': 'Trend',
                'dimensions': [{'field': 'OrderDate'}],
                'measures': [{'name': 'Total Sales'}],
            },
        ],
        'sheets': [
            {'id': 'sheet1', 'title': 'Overview', 'width': 1280, 'height': 720},
        ],
        'variables': [
            {'name': 'vCurrentYear', 'definition': '2024', 'label': 'Current Year'},
            {'name': '$hidden', 'definition': 'x'},
            {'name': '_internal', 'definition': 'y'},
        ],
        'loadscript': {'script': 'LOAD * FROM Sales.qvd (qvd);'},
        'associations': [
            {'table1': 'Sales', 'table2': 'Product',
             'field1': 'ProductId', 'field2': 'ProductId'},
        ],
        'bookmarks': [
            {'name': 'Q1 Filter', 'description': 'First quarter filter'},
        ],
        'master_items': [
            {'name': 'Profit', 'type': 'measure', 'expression': 'Sum(Revenue) - Sum(Cost)'},
        ],
        'app_metadata': {'name': 'SalesApp', 'author': 'analyst'},
    }


# ── Input validation tests ──────────────────────────────────────────

class TestInputValidation:
    """Guard against invalid inputs at the API boundary."""

    def test_none_input_raises_value_error(self):
        with pytest.raises(ValueError, match="must not be None"):
            adapt_qlik_for_generation(None)

    def test_non_dict_input_raises_value_error(self):
        with pytest.raises(ValueError, match="must be a dict"):
            adapt_qlik_for_generation([1, 2, 3])

    def test_string_input_raises_value_error(self):
        with pytest.raises(ValueError, match="must be a dict"):
            adapt_qlik_for_generation("not a dict")

    def test_empty_dict_returns_valid_structure(self):
        result = adapt_qlik_for_generation({})
        assert isinstance(result, dict)
        # All 16 expected keys must be present
        expected_keys = {
            'datasources', 'worksheets', 'dashboards', 'calculations',
            'parameters', 'filters', 'stories', 'actions', 'sets',
            'groups', 'bins', 'hierarchies', 'sort_orders', 'aliases',
            'custom_sql', 'user_filters',
        }
        assert set(result.keys()) == expected_keys

    def test_empty_dict_all_lists_empty(self):
        result = adapt_qlik_for_generation({})
        for key in ('datasources', 'worksheets', 'dashboards', 'calculations',
                     'parameters', 'filters', 'stories', 'custom_sql'):
            assert result[key] == [], f"Expected '{key}' to be empty list"
        assert result['aliases'] == {}


# ── Output structure tests ───────────────────────────────────────────

class TestOutputStructure:
    """Verify the 16-key output contract."""

    def test_full_data_returns_all_keys(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        expected_keys = {
            'datasources', 'worksheets', 'dashboards', 'calculations',
            'parameters', 'filters', 'stories', 'actions', 'sets',
            'groups', 'bins', 'hierarchies', 'sort_orders', 'aliases',
            'custom_sql', 'user_filters',
        }
        assert set(result.keys()) == expected_keys

    def test_empty_qlik_data_returns_valid_structure(self, empty_qlik_data):
        result = adapt_qlik_for_generation(empty_qlik_data)
        assert isinstance(result['datasources'], list)
        assert isinstance(result['worksheets'], list)
        assert isinstance(result['dashboards'], list)
        assert isinstance(result['aliases'], dict)


class TestVariablePromotion:

    def test_variable_measure_promotion_uses_name_when_comment_is_empty(self):
        qlik_data = {
            'datasources': [],
            'dimensions': [],
            'measures': [],
            'visualizations': [],
            'sheets': [],
            'variables': [
                {'name': 'D_E_TO_Reel_P', 'definition': 'Sum(Revenue)', 'comment': ''},
            ],
            'loadscript': {},
            'associations': [],
            'bookmarks': [],
            'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(qlik_data)
        promoted = [c for c in result['calculations'] if c['name'] == 'D_E_TO_Reel_P']
        assert len(promoted) == 1
        assert promoted[0]['caption'] == 'D_E_TO_Reel_P'


# ── Datasource adaptation tests ──────────────────────────────────────

class TestDatasourceAdaptation:

    def test_minimal_datasource(self, minimal_qlik_data):
        result = adapt_qlik_for_generation(minimal_qlik_data)
        assert len(result['datasources']) == 1
        ds = result['datasources'][0]
        assert ds['name'] == 'Sales'
        assert ds['connection']['type'] == 'sql'
        assert len(ds['columns']) == 2

    def test_datasource_column_fields(self, minimal_qlik_data):
        result = adapt_qlik_for_generation(minimal_qlik_data)
        col = result['datasources'][0]['columns'][1]
        assert col['name'] == 'Region'
        assert col['datatype'] == 'string'
        assert col['caption'] == 'Sales Region'
        assert col['role'] == 'dimension'

    def test_datasource_preserves_verified_source_uniqueness(self):
        data = {
            'datasources': [{'tableName': 'CustomerKey', 'connectionType': 'csv',
                             'columns': [{'name': 'CustomerID', 'dataType': 'string',
                                          'dataTypeSource': 'source', 'sourceIsUnique': True}]}],
            'dimensions': [], 'measures': [], 'visualizations': [], 'sheets': [],
            'variables': [], 'loadscript': {}, 'associations': [], 'bookmarks': [],
            'master_items': [], 'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert result['datasources'][0]['columns'][0]['sourceIsUnique'] is True

    def test_qlik_navigation_controls_keep_non_data_visual_types(self):
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [
                {'id': 'nav', 'type': 'sn-nav-menu', 'title': 'Pages',
                 'dimensions': [], 'measures': []},
                {'id': 'filter-toggle', 'type': 'action-button', 'title': 'Filters',
                 'dimensions': [], 'measures': []},
            ],
            'sheets': [], 'variables': [], 'loadscript': {}, 'associations': [],
            'bookmarks': [], 'master_items': [], 'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        by_name = {worksheet['name']: worksheet['chart_type'] for worksheet in result['worksheets']}
        assert by_name == {'Pages': 'pageNavigator', 'Filters': 'actionButton'}

    def test_multiple_datasources(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['datasources']) == 2
        names = [ds['name'] for ds in result['datasources']]
        assert 'Sales' in names
        assert 'Product' in names

    def test_empty_columns_fallback(self):
        """Datasource with no columns should not crash."""
        data = {
            'datasources': [{'tableName': 'Empty', 'columns': []}],
            'dimensions': [], 'measures': [], 'visualizations': [],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert len(result['datasources']) == 1
        assert result['datasources'][0]['columns'] == []

    def test_no_datasource_recovers_from_worksheet_and_measure_hints(self):
        data = {
            'datasources': [],
            'dimensions': [],
            'measures': [{'name': 'Total Sales', 'expression': 'Sum(Amount)'}],
            'visualizations': [{
                'type': 'barchart',
                'title': 'Sales by Region',
                'dimensions': [{'field': 'Region'}],
                'measures': [{'name': 'Total Sales'}],
            }],
            'sheets': [{'id': 's1', 'title': 'Overview'}],
            'variables': [],
            'loadscript': {},
            'associations': [],
            'bookmarks': [],
            'master_items': [],
            'app_metadata': {},
        }

        result = adapt_qlik_for_generation(data)

        assert len(result['datasources']) == 1
        ds = result['datasources'][0]
        assert ds['name'] == 'RecoveredModel'
        assert any(c.get('name') == 'Region' for c in ds.get('columns', []))
        assert any(c.get('name') == 'Total Sales' for c in ds.get('calculations', []))

    def test_missing_columns_key(self):
        """Datasource dict without 'columns' key at all."""
        data = {
            'datasources': [{'tableName': 'NoColKey'}],
            'dimensions': [], 'measures': [], 'visualizations': [],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert len(result['datasources']) == 1
        assert result['datasources'][0]['columns'] == []

    def test_datasource_connection_string_fallback(self):
        """Connection given as a plain string instead of a dict."""
        data = {
            'datasources': [{
                'tableName': 'StrConn',
                'columns': [{'name': 'A'}],
                'connection': 'Server=db;Database=test',
            }],
            'dimensions': [], 'measures': [], 'visualizations': [],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        ds = result['datasources'][0]
        assert ds['connection']['connectionString'] == 'Server=db;Database=test'

    def test_m_query_override_passthrough(self):
        """Pre-built M query should pass through to m_query_overrides."""
        data = {
            'datasources': [{
                'tableName': 'WithM',
                'columns': [{'name': 'A'}],
                'm_query': 'let Source = Sql.Database("server", "db") in Source',
            }],
            'dimensions': [], 'measures': [], 'visualizations': [],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        ds = result['datasources'][0]
        assert 'WithM' in ds.get('m_query_overrides', {})

    def test_datasource_name_fallback_chain(self):
        """Table name resolution: tableName > name > table > default."""
        data = {
            'datasources': [
                {'name': 'ByName', 'columns': []},
                {'table': 'ByTable', 'columns': []},
                {'columns': []},  # no name at all — should get fallback
            ],
            'dimensions': [], 'measures': [], 'visualizations': [],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        names = [ds['name'] for ds in result['datasources']]
        assert 'ByName' in names
        assert 'ByTable' in names


# ── Relationship / association tests ─────────────────────────────────

class TestRelationshipAdaptation:

    def test_associations_become_relationships(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        # Relationship should be injected into one of the datasources
        all_rels = []
        for ds in result['datasources']:
            all_rels.extend(ds.get('relationships', []))
        assert len(all_rels) >= 1
        rel = all_rels[0]
        assert rel['left']['table'] == 'Sales'
        assert rel['right']['table'] == 'Product'
        assert rel['left']['column'] == 'ProductId'

    def test_no_associations_no_relationships(self, minimal_qlik_data):
        result = adapt_qlik_for_generation(minimal_qlik_data)
        for ds in result['datasources']:
            assert ds.get('relationships', []) == []

    def test_association_forwards_join_type(self, full_qlik_data):
        """Association joinType should be forwarded, not hardcoded."""
        # Default (no explicit joinType) → 'inner'
        result = adapt_qlik_for_generation(full_qlik_data)
        all_rels = []
        for ds in result['datasources']:
            all_rels.extend(ds.get('relationships', []))
        if all_rels:
            rel = all_rels[0]
            # Default is 'inner' (Qlik natural associations)
            assert rel['type'] == 'inner'

    def test_explicit_full_join_type_forwarded(self, full_qlik_data):
        """Explicit joinType='full' from Qlik should be forwarded."""
        # Add an explicit full join association
        full_qlik_data['associations'].append({
            'table1': 'Sales', 'field1': 'Region',
            'table2': 'Product', 'field2': 'Region',
            'joinType': 'full',
        })
        result = adapt_qlik_for_generation(full_qlik_data)
        all_rels = []
        for ds in result['datasources']:
            all_rels.extend(ds.get('relationships', []))
        full_rels = [r for r in all_rels if r.get('type') == 'full']
        assert len(full_rels) >= 1


# ── Calculation (measures + dimensions) tests ────────────────────────

class TestCalculationAdaptation:

    def test_measures_become_calculations(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        measure_calcs = [c for c in result['calculations'] if c['role'] == 'measure']
        assert len(measure_calcs) >= 2
        names = {c['name'] for c in measure_calcs}
        assert 'Total Sales' in names
        assert 'Avg Sales' in names

    def test_measure_formula_preserved(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        total = next(c for c in result['calculations'] if c['name'] == 'Total Sales')
        assert total['formula'] == 'Sum(SalesAmount)'

    def test_calculated_dimension_included(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        dim_calcs = [c for c in result['calculations'] if c['role'] == 'dimension']
        names = {c['name'] for c in dim_calcs}
        assert 'YearMonth' in names

    def test_plain_dimension_excluded(self, full_qlik_data):
        """Plain field-reference dimensions should NOT become calculations."""
        result = adapt_qlik_for_generation(full_qlik_data)
        names = {c['name'] for c in result['calculations']}
        assert 'ProductCategory' not in names

    def test_duplicate_names_deduplicated(self):
        """Same measure name appearing twice should only produce one calc."""
        data = {
            'datasources': [],
            'dimensions': [],
            'measures': [
                {'name': 'Revenue', 'expression': 'Sum(Amt)'},
                {'name': 'Revenue', 'expression': 'Sum(Amt)'},
            ],
            'visualizations': [], 'sheets': [], 'variables': [],
            'loadscript': {}, 'associations': [], 'bookmarks': [],
            'master_items': [], 'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        revenue_calcs = [c for c in result['calculations'] if c['name'] == 'Revenue']
        assert len(revenue_calcs) == 1

    def test_master_item_measure(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        names = {c['name'] for c in result['calculations']}
        assert 'Profit' in names

    def test_calculations_injected_into_datasource(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        # Calculations should be nested inside the first datasource
        if result['datasources']:
            ds_calcs = result['datasources'][0].get('calculations', [])
            assert len(ds_calcs) > 0

    def test_no_measures_no_calculations(self, empty_qlik_data):
        result = adapt_qlik_for_generation(empty_qlik_data)
        assert result['calculations'] == []


# ── Visual / worksheet tests ────────────────────────────────────────

class TestWorksheetAdaptation:

    def test_explicit_fixed_color_is_preserved_but_conditional_color_is_not_guessed(self):
        data = {
            'visualizations': [
                {'type': 'scatterplot', 'title': 'Fixed', 'settings': {'color': {
                    'auto': False, 'mode': 'primary', 'paletteColor': {'color': '#2a6f80', 'alpha': 1},
                    'useDimColVal': False, 'useMeasureGradient': False}}},
                {'type': 'barchart', 'title': 'Conditional', 'settings': {'color': {
                    'auto': False, 'mode': 'byExpression', 'colorExpression': "If(x, 'red', 'blue')",
                    'paletteColor': {'color': '#83af9b'}}}},
                {'type': 'barchart', 'title': 'Malformed', 'settings': {'color': {
                    'auto': False, 'mode': 'primary', 'paletteColor': None}}},
            ],
        }
        worksheets = adapt_qlik_for_generation(data)['worksheets']
        assert worksheets[0]['mark_encoding']['color']['palette_colors'] == ['#2a6f80']
        assert 'mark_encoding' not in worksheets[1]
        assert 'mark_encoding' not in worksheets[2]

    def test_visualizations_become_worksheets(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['worksheets']) == 3

    def test_chart_type_mapped(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        bar_ws = next(w for w in result['worksheets'] if w['name'] == 'Sales by Region')
        assert bar_ws['chart_type'] == 'clusteredBarChart'

    def test_kpi_type_mapped(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        kpi_ws = next(w for w in result['worksheets'] if w['name'] == 'Revenue KPI')
        assert kpi_ws['chart_type'] == 'cardVisual'

    def test_worksheet_dimensions_and_measures(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        bar_ws = next(w for w in result['worksheets'] if w['name'] == 'Sales by Region')
        assert len(bar_ws['dimensions']) >= 1
        assert len(bar_ws['measures']) >= 1

    def test_worksheet_fields_combined(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        bar_ws = next(w for w in result['worksheets'] if w['name'] == 'Sales by Region')
        assert len(bar_ws['fields']) >= 2
        roles = {f['role'] for f in bar_ws['fields']}
        assert 'dimension' in roles
        assert 'measure' in roles

    def test_unknown_chart_type_defaults_to_bar(self):
        """Unknown Qlik chart type with 1 dim + 1 measure infers a bar chart.

        Unmapped types are now inferred from the dim × measure shape rather
        than blindly defaulting to a bar chart (roadmap #4). A single-dimension,
        single-measure widget still resolves to clusteredBarChart.
        """
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [{
                'type': 'unknownWidget', 'title': 'Mystery',
                'dimensions': [{'field': 'Region'}],
                'measures': [{'name': 'Sales'}],
            }],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert result['worksheets'][0]['chart_type'] == 'clusteredBarChart'

    def test_visual_with_string_dimensions(self):
        """Dimensions given as plain strings (not dicts)."""
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [{
                'type': 'barchart', 'title': 'Plain',
                'dimensions': ['Region', 'Category'],
                'measures': ['Sales'],
            }],
            'sheets': [], 'variables': [], 'loadscript': {},
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        ws = result['worksheets'][0]
        assert len(ws['dimensions']) == 2
        assert ws['dimensions'][0]['field'] == 'Region'
        assert len(ws['measures']) == 1

    def test_no_visuals_no_worksheets(self, empty_qlik_data):
        result = adapt_qlik_for_generation(empty_qlik_data)
        assert result['worksheets'] == []


# ── Chart type mapping coverage ──────────────────────────────────────

class TestChartTypeMapping:
    """Verify all entries in _QLIK_CHART_TYPE_MAP produce valid PBI types."""

    KNOWN_PBI_TYPES = {
        'clusteredBarChart', 'lineStackedColumnComboChart', 'lineChart',
        'lineClusteredColumnComboChart',
        'pieChart', 'scatterChart', 'tableEx', 'pivotTable', 'card', 'cardVisual',
        'gauge', 'map', 'treemap', 'waterfallChart', 'boxAndWhisker', 'pageNavigator',
        'clusteredColumnChart', 'slicer', 'textbox', 'actionButton',
        'stackedBarChart', 'bulletChart', 'wordCloud', 'funnel',
        'donutChart', 'areaChart', 'stackedColumnChart', 'decompositionTree',
        'kpi', 'ribbonChart', 'sunburst', 'filledMap', 'shapeMap',
        'azureMap', 'image', 'multiRowCard',
    }

    def test_all_mapped_types_are_valid(self):
        for qlik_type, pbi_type in _QLIK_CHART_TYPE_MAP.items():
            assert pbi_type in self.KNOWN_PBI_TYPES, (
                f"Qlik type '{qlik_type}' maps to unknown PBI type '{pbi_type}'"
            )

    def test_map_has_reasonable_coverage(self):
        assert len(_QLIK_CHART_TYPE_MAP) >= 35


# ── Dashboard (sheet) tests ──────────────────────────────────────────

class TestDashboardAdaptation:
    def test_dashboard_scales_explicit_percent_positions(self):
        data = {'sheets': [{'id': 'sheet', 'title': 'Overview', 'width': 1280, 'height': 720}],
                'visualizations': [{'id': 'chart', 'sheetId': 'sheet', 'type': 'barchart',
                                    'position': {'x': 25, 'y': 50, 'width': 75, 'height': 50,
                                                 'unit': 'percent'}}]}
        dashboard = adapt_qlik_for_generation(data)['dashboards'][0]
        assert dashboard['objects'][0]['position'] == {'x': 320, 'y': 360, 'w': 960, 'h': 360}


    def test_sheet_cells_resolve_unique_visual_ids_and_positions(self):
        data = {
            'visualizations': [
                {'id': 'chart-1', 'title': 'Revenue', 'type': 'kpi'},
                {'id': 'chart-2', 'title': 'Orders', 'type': 'barchart'},
                {'id': 'duplicate', 'title': 'Ambiguous 1'},
                {'id': 'duplicate', 'title': 'Ambiguous 2'},
            ],
            'sheets': [
                {'id': 'sheet-1', 'name': 'First', 'cells': [
                    {'name': 'chart-1', 'col': 2, 'row': 1, 'colspan': 3, 'rowspan': 2},
                    {'name': 'duplicate'},
                ]},
                {'id': 'sheet-2', 'name': 'Second', 'cells': [{'name': 'chart-2'}]},
            ],
        }
        dashboards = adapt_qlik_for_generation(data)['dashboards']
        assert [obj['worksheetName'] for obj in dashboards[0]['objects']] == ['Revenue']
        assert dashboards[0]['objects'][0]['position'] == {'x': 800, 'y': 300, 'w': 390, 'h': 200}
        assert [obj['worksheetName'] for obj in dashboards[1]['objects']] == ['Orders']

    def test_sheets_become_dashboards(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['dashboards']) >= 1
        assert result['dashboards'][0]['name'] == 'Overview'

    def test_dashboard_has_size(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        dash = result['dashboards'][0]
        assert 'size' in dash
        assert dash['size']['width'] == 1280
        assert dash['size']['height'] == 720

    def test_no_sheets_creates_fallback_dashboard(self):
        """If no sheets but visuals exist, a fallback dashboard is created."""
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [
                {'type': 'kpi', 'title': 'Rev KPI'},
                {'type': 'barchart', 'title': 'Top Sales'},
            ],
            'sheets': [],
            'variables': [], 'loadscript': {}, 'associations': [],
            'bookmarks': [], 'master_items': [], 'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert len(result['dashboards']) == 1
        assert result['dashboards'][0]['name'] == 'Dashboard'
        assert len(result['dashboards'][0]['objects']) == 2

    def test_no_sheets_no_visuals_no_dashboards(self, empty_qlik_data):
        result = adapt_qlik_for_generation(empty_qlik_data)
        assert result['dashboards'] == []

    def test_dynamic_title_uses_same_stable_visual_reference(self):
        dynamic_title = {
            'qStringExpression': {'qExpr': "='Sales ('&Year&')'"},
        }
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [{
                'id': 'chart-1', 'sheetId': 'sheet-1', 'type': 'barchart',
                'title': dynamic_title,
                'dimensions': [{'field': 'Region'}],
                'measures': [{'name': 'Sales'}],
            }],
            'sheets': [{'id': 'sheet-1', 'title': 'Overview'}],
            'variables': [], 'loadscript': {}, 'associations': [],
            'bookmarks': [], 'master_items': [], 'app_metadata': {},
        }

        result = adapt_qlik_for_generation(data)

        assert result['worksheets'][0]['name'] == 'chart-1'
        assert result['dashboards'][0]['objects'][0]['worksheetName'] == 'chart-1'

    def test_malformed_calculated_dimension_gets_shared_stable_name(self):
        expression = "=if([%Calendar_Prec]='non', date([%Month_Id], 'YYYYMM'))"
        data = {
            'dimensions': [{
                'name': "'",
                'label': "'",
                'field': expression,
                'is_calculated': True,
            }],
            'visualizations': [{
                'id': 'calculated-dimension-chart',
                'type': 'barchart',
                'dimensions': [{'field': expression, 'label': "'"}],
                'measures': [],
            }],
        }

        result = adapt_qlik_for_generation(data)

        calculation = result['calculations'][0]
        dimension = result['worksheets'][0]['dimensions'][0]
        assert calculation['name'].startswith('Calculated Dimension ')
        assert dimension['field'] == calculation['caption']


# ── Synthetic Key Detection ─────────────────────────────────────────

class TestSyntheticKeyDetection:
    """Tests for synthetic key detection in _inject_relationships."""

    def test_syn_table_marked_as_full_join(self):
        """Associations involving $Syn tables should get joinType='full'."""
        from qlik_export.format_adapter import _inject_relationships

        datasources = [
            {'name': 'Orders', 'tables': [{'name': 'Orders'}]},
            {'name': '$Syn 1', 'tables': [{'name': '$Syn 1'}]},
        ]
        associations = [
            {'table1': 'Orders', 'table2': '$Syn 1',
             'field1': 'Key', 'field2': 'Key'},
        ]
        _inject_relationships(datasources, associations)

        rels = datasources[0].get('relationships', [])
        assert len(rels) == 1
        assert rels[0]['type'] == 'full'

    def test_non_syn_table_keeps_inner(self):
        """Normal associations keep joinType='inner'."""
        from qlik_export.format_adapter import _inject_relationships

        datasources = [
            {'name': 'Sales', 'tables': [{'name': 'Sales'}]},
            {'name': 'Products', 'tables': [{'name': 'Products'}]},
        ]
        associations = [
            {'table1': 'Sales', 'table2': 'Products',
             'field1': 'ProdID', 'field2': 'ProdID'},
        ]
        _inject_relationships(datasources, associations)

        rels = datasources[0].get('relationships', [])
        assert len(rels) == 1
        assert rels[0]['type'] == 'inner'

    def test_relationship_does_not_copy_other_table_and_connection(self):
        from qlik_export.format_adapter import _inject_relationships

        datasources = [
            {'name': 'Sales', 'connection': {'type': 'csv', 'path': 'sales.csv'},
             'tables': [{'name': 'Sales', 'columns': [{'name': 'CustomerID'}]}]},
            {'name': 'Customers', 'connection': {'type': 'csv', 'path': 'customers.csv'},
             'tables': [{'name': 'Customers', 'columns': [{'name': 'CustomerID'}]}]},
        ]
        _inject_relationships(datasources, [{
            'table1': 'Sales', 'table2': 'Customers',
            'field1': 'CustomerID', 'field2': 'CustomerID',
        }])

        assert [table['name'] for table in datasources[0]['tables']] == ['Sales']
        assert [table['name'] for table in datasources[1]['tables']] == ['Customers']
        assert datasources[0]['connection']['path'] == 'sales.csv'
        assert datasources[1]['connection']['path'] == 'customers.csv'

    def test_composite_key_flagged(self):
        """Multiple associations between same pair get _composite_key flag."""
        from qlik_export.format_adapter import _inject_relationships

        datasources = [
            {'name': 'A', 'tables': [{'name': 'A'}]},
            {'name': 'B', 'tables': [{'name': 'B'}]},
        ]
        associations = [
            {'table1': 'A', 'table2': 'B', 'field1': 'X', 'field2': 'X'},
            {'table1': 'A', 'table2': 'B', 'field1': 'Y', 'field2': 'Y'},
        ]
        _inject_relationships(datasources, associations)
        assert associations[0].get('_composite_key') is True
        assert associations[1].get('_composite_key') is True


class TestMaterializeAssociationKeys:
    """FK key columns referenced by associations are materialized on tables."""

    def test_missing_fk_column_added(self):
        """An association FK absent from a table's columns is added."""
        from qlik_export.format_adapter import _materialize_association_keys

        datasources = [
            {'name': 'Orders', 'columns': [{'name': 'OrderID', 'datatype': 'integer'}],
             'tables': [{'name': 'Orders',
                         'columns': [{'name': 'OrderID', 'datatype': 'integer'}]}]},
            {'name': 'Products',
             'columns': [{'name': 'ProductID', 'datatype': 'text'}],
             'tables': [{'name': 'Products',
                         'columns': [{'name': 'ProductID', 'datatype': 'text'}]}]},
        ]
        associations = [
            {'table1': 'Orders', 'field1': 'ProductID',
             'table2': 'Products', 'field2': 'ProductID'},
        ]
        _materialize_association_keys(datasources, associations)

        orders_cols = {c['name'] for c in datasources[0]['tables'][0]['columns']}
        assert 'ProductID' in orders_cols, "FK column should be added to Orders"
        # Mirrored into DS-level columns too
        assert 'ProductID' in {c['name'] for c in datasources[0]['columns']}

    def test_existing_column_not_duplicated(self):
        """A field already present is left untouched (no duplicate)."""
        from qlik_export.format_adapter import _materialize_association_keys

        datasources = [
            {'name': 'Orders',
             'columns': [{'name': 'CustomerID', 'datatype': 'integer'}],
             'tables': [{'name': 'Orders',
                         'columns': [{'name': 'CustomerID', 'datatype': 'integer'}]}]},
            {'name': 'Customers',
             'columns': [{'name': 'CustomerID', 'datatype': 'integer'}],
             'tables': [{'name': 'Customers',
                         'columns': [{'name': 'CustomerID', 'datatype': 'integer'}]}]},
        ]
        associations = [
            {'table1': 'Orders', 'field1': 'CustomerID',
             'table2': 'Customers', 'field2': 'CustomerID'},
        ]
        _materialize_association_keys(datasources, associations)

        cols = [c['name'] for c in datasources[0]['tables'][0]['columns']]
        assert cols.count('CustomerID') == 1, "No duplicate FK column"

    def test_added_fk_enables_relationship(self):
        """Materializing the FK lets _inject_relationships form the link."""
        from qlik_export.format_adapter import (
            _materialize_association_keys, _inject_relationships)

        datasources = [
            {'name': 'Orders', 'columns': [{'name': 'OrderID', 'datatype': 'integer'}],
             'tables': [{'name': 'Orders',
                         'columns': [{'name': 'OrderID', 'datatype': 'integer'}]}]},
            {'name': 'Products',
             'columns': [{'name': 'ProductID', 'datatype': 'integer'}],
             'tables': [{'name': 'Products',
                         'columns': [{'name': 'ProductID', 'datatype': 'integer'}]}]},
        ]
        associations = [
            {'table1': 'Orders', 'field1': 'ProductID',
             'table2': 'Products', 'field2': 'ProductID'},
        ]
        _materialize_association_keys(datasources, associations)
        _inject_relationships(datasources, associations)

        orders_cols = {c['name'] for c in datasources[0]['tables'][0]['columns']}
        assert 'ProductID' in orders_cols
        assert len(datasources[0].get('relationships', [])) == 1


# ── Parameter (variable) tests ──────────────────────────────────────

class TestParameterAdaptation:

    def test_variables_become_parameters(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['parameters']) >= 1
        names = {p['name'] for p in result['parameters']}
        assert 'vCurrentYear' in names

    def test_system_variables_excluded(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        names = {p['name'] for p in result['parameters']}
        assert '$hidden' not in names
        assert '_internal' not in names

    def test_parameter_value_preserved(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        param = next(p for p in result['parameters'] if p['name'] == 'vCurrentYear')
        assert param['value'] == '2024'
        assert param['currentValue'] == '2024'


# ── Story (bookmark) tests ──────────────────────────────────────────

class TestStoryAdaptation:

    def test_bookmarks_become_stories(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['stories']) >= 1
        assert result['stories'][0]['name'] == 'Q1 Filter'

    def test_story_has_story_points(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        story = result['stories'][0]
        assert 'story_points' in story
        assert len(story['story_points']) >= 1


# ── Custom SQL (loadscript) tests ────────────────────────────────────

class TestCustomSqlAdaptation:

    def test_loadscript_dict_becomes_custom_sql(self, full_qlik_data):
        result = adapt_qlik_for_generation(full_qlik_data)
        assert len(result['custom_sql']) >= 1
        assert 'LOAD' in result['custom_sql'][0]['query']

    def test_loadscript_string_becomes_custom_sql(self):
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [], 'sheets': [], 'variables': [],
            'loadscript': 'LOAD * FROM data.csv',
            'associations': [], 'bookmarks': [], 'master_items': [],
            'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        assert len(result['custom_sql']) == 1
        assert result['custom_sql'][0]['query'] == 'LOAD * FROM data.csv'

    def test_empty_loadscript_no_custom_sql(self, empty_qlik_data):
        result = adapt_qlik_for_generation(empty_qlik_data)
        assert result['custom_sql'] == []


# ── Deprecated alias test ────────────────────────────────────────────

class TestDeprecatedAlias:

    def test_old_name_emits_deprecation_warning(self, empty_qlik_data):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            adapt_qlik_to_tableau_format(empty_qlik_data)
            assert len(w) == 1
            assert issubclass(w[0].category, DeprecationWarning)
            assert "adapt_qlik_for_generation" in str(w[0].message)

    def test_old_name_still_works(self, full_qlik_data):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            result = adapt_qlik_to_tableau_format(full_qlik_data)
            assert len(result['datasources']) == 2


# ── Expression passthrough tests ─────────────────────────────────────

class TestExpressionPassthrough:

    def test_complex_expression_preserved(self):
        expr = "Sum({<Year={$(vCurrentYear)}>} SalesAmount) / Count(DISTINCT CustomerId)"
        data = {
            'datasources': [], 'dimensions': [],
            'measures': [{'name': 'Complex', 'expression': expr}],
            'visualizations': [], 'sheets': [], 'variables': [],
            'loadscript': {}, 'associations': [], 'bookmarks': [],
            'master_items': [], 'app_metadata': {},
        }
        result = adapt_qlik_for_generation(data)
        calc = next(c for c in result['calculations'] if c['name'] == 'Complex')
        assert calc['formula'] == expr


# == Auto-chart type inference (roadmap #4) ==========================

from qlik_export.format_adapter import _infer_visual_type_from_shape, _adapt_worksheets


class TestInferVisualTypeFromShape:
    def test_no_fields_is_card(self):
        assert _infer_visual_type_from_shape([], []) == "card"

    def test_single_measure_is_card(self):
        assert _infer_visual_type_from_shape([], [{"name": "Sales"}]) == "card"

    def test_two_measures_no_dim_is_scatter(self):
        assert _infer_visual_type_from_shape([], [{"name": "X"}, {"name": "Y"}]) == "scatterChart"

    def test_one_dim_no_measure_is_table(self):
        assert _infer_visual_type_from_shape([{"field": "Region"}], []) == "tableEx"

    def test_one_dim_one_measure_is_bar(self):
        assert _infer_visual_type_from_shape([{"field": "Region"}], [{"name": "Sales"}]) == "clusteredBarChart"

    def test_date_dim_is_line(self):
        assert _infer_visual_type_from_shape([{"field": "OrderDate"}], [{"name": "Sales"}]) == "lineChart"

    def test_french_date_dim_is_line(self):
        assert _infer_visual_type_from_shape([{"field": "Annee"}], [{"name": "CA"}]) == "lineChart"

    def test_trend_title_is_line(self):
        assert _infer_visual_type_from_shape([{"field": "Region"}], [{"name": "S"}], "Sales Trend") == "lineChart"

    def test_one_dim_multi_measure_is_column(self):
        assert _infer_visual_type_from_shape([{"field": "Region"}], [{"name": "A"}, {"name": "B"}]) == "clusteredColumnChart"

    def test_two_dim_one_measure_is_bar(self):
        assert _infer_visual_type_from_shape([{"field": "R"}, {"field": "C"}], [{"name": "S"}]) == "clusteredBarChart"

    def test_high_dim_is_table(self):
        dims = [{"field": "A"}, {"field": "B"}, {"field": "C"}]
        assert _infer_visual_type_from_shape(dims, [{"name": "S"}]) == "tableEx"


class TestAutoChartAdaptation:
    def test_auto_chart_infers_line_for_date(self):
        visuals = [{
            "type": "auto-chart",
            "title": "Revenue",
            "dimensions": [{"field": "OrderDate"}],
            "measures": [{"name": "Revenue", "expression": "Sum(Rev)"}],
        }]
        ws = _adapt_worksheets(visuals)
        assert ws[0]["chart_type"] == "lineChart"

    def test_auto_chart_infers_card_for_single_measure(self):
        visuals = [{
            "type": "auto-chart",
            "title": "Total",
            "dimensions": [],
            "measures": [{"name": "Total", "expression": "Sum(X)"}],
        }]
        ws = _adapt_worksheets(visuals)
        assert ws[0]["chart_type"] == "card"


class TestWorksheetDictCoercion:
    def test_dict_field_value_coerced(self):
        """Binary QVF exports can embed dicts as field values (roadmap #1 fix)."""
        visuals = [{
            "type": "barchart",
            "title": "Chart",
            "dimensions": [{"field": {"qName": "Region"}}],
            "measures": [{"name": {"name": "Sales"}, "expression": "Sum(S)"}],
        }]
        ws = _adapt_worksheets(visuals)
        assert ws[0]["dimensions"][0]["field"] == "Region"
        assert ws[0]["measures"][0]["name"] == "Sales"


# == Column-name normalization + master-item filtering (fidelity) ====

from qlik_export.format_adapter import (
    _normalize_column_name, _is_valid_column_name,
    _strip_leading_eq, _is_plain_field_reference, _adapt_calculations,
)


class TestNormalizeColumnName:
    def test_strips_brackets(self):
        assert _normalize_column_name("[Cost]") == "Cost"
        assert _normalize_column_name("[Customer Number]") == "Customer Number"

    def test_strips_quotes(self):
        assert _normalize_column_name('"Region"') == "Region"

    def test_plain_name_unchanged(self):
        assert _normalize_column_name("Sales") == "Sales"

    def test_dict_coerced(self):
        assert _normalize_column_name({"qName": "Margin"}) == "Margin"


class TestIsValidColumnName:
    def test_rejects_newline_leak(self):
        assert not _is_valid_column_name("Tracking\nLet vX = 1")

    def test_rejects_statement_keyword(self):
        assert not _is_valid_column_name("Let vLastReloadYear = year(now())")
        assert not _is_valid_column_name("SELECT foo")
        assert not _is_valid_column_name("ORDER BY Customer")
        assert not _is_valid_column_name("GROUP BY Customer")

    def test_accepts_order_and_group_business_fields(self):
        assert _is_valid_column_name("Order Number")
        assert _is_valid_column_name("Order Date Header")
        assert _is_valid_column_name("Group Name")

    def test_rejects_semicolon(self):
        assert not _is_valid_column_name("Cost; DROP")

    def test_rejects_unbalanced_bracket(self):
        assert not _is_valid_column_name("Cost]")

    def test_rejects_formula_like_label(self):
        assert not _is_valid_column_name("=if([%Calendar_Prec]='non',date([%Month_Id],'YYYYMM'))")

    def test_accepts_normal(self):
        assert _is_valid_column_name("Customer Number")
        assert _is_valid_column_name("Sales")


class TestStripLeadingEq:
    def test_strips(self):
        assert _strip_leading_eq("=Sum(Sales)") == "Sum(Sales)"

    def test_no_eq_unchanged(self):
        assert _strip_leading_eq("Sum(Sales)") == "Sum(Sales)"


class TestIsPlainFieldReference:
    def test_bare_name_is_plain(self):
        assert _is_plain_field_reference("Region")

    def test_bracketed_is_plain(self):
        assert _is_plain_field_reference("[Invoice Number]")

    def test_function_is_not_plain(self):
        assert not _is_plain_field_reference("Sum(Sales)")

    def test_eq_expr_is_not_plain(self):
        assert not _is_plain_field_reference("=Year([Date])")

    def test_arithmetic_is_not_plain(self):
        assert not _is_plain_field_reference("Sales*Cost")


class TestMasterItemFieldRefFiltering:
    def test_plain_master_dimension_skipped(self):
        """A master dimension that is a plain field ref must not become a measure."""
        master_items = [
            {"name": "Region", "type": "dimension", "field": "Region"},
            {"name": "Sales", "type": "measure", "expression": "Sum(Sales)"},
        ]
        calcs = _adapt_calculations([], [], master_items)
        names = {c["name"] for c in calcs}
        assert "Region" not in names   # plain ref skipped
        assert "Sales" in names        # real measure kept

    def test_calculated_master_dimension_kept(self):
        master_items = [
            {"name": "Year", "type": "dimension", "field": "=Year([Date])"},
        ]
        calcs = _adapt_calculations([], [], master_items)
        assert any(c["name"] == "Year" and "Year(" in c["formula"] for c in calcs)


# == Expression-variable promotion (fidelity) ========================

class TestExpressionVariablePromotion:
    def _run(self, variables):
        data = {
            'datasources': [], 'dimensions': [], 'measures': [],
            'visualizations': [], 'sheets': [], 'variables': variables,
            'loadscript': {}, 'associations': [], 'bookmarks': [],
            'master_items': [], 'app_metadata': {},
        }
        return adapt_qlik_for_generation(data)

    def test_eq_expression_var_promoted_to_measure(self):
        """A '=expr' variable becomes a measure with the '=' stripped."""
        result = self._run([{'name': 'vToday', 'definition': '=date(today())'}])
        calcs = {c['name']: c for c in result['calculations']}
        assert 'vToday' in calcs
        assert calcs['vToday']['role'] == 'measure'
        assert calcs['vToday']['formula'] == 'date(today())'  # '=' stripped

    def test_constant_var_stays_parameter(self):
        """A plain constant variable is NOT promoted to a measure."""
        result = self._run([{'name': 'vFlag', 'definition': '0'}])
        calc_names = {c['name'] for c in result['calculations']}
        assert 'vFlag' not in calc_names
        param_names = {p['name'] for p in result['parameters']}
        assert 'vFlag' in param_names

    def test_agg_var_still_promoted(self):
        """Aggregation variables remain promoted (existing behavior)."""
        result = self._run([{'name': 'vSales', 'definition': 'Sum(Sales)'}])
        calc_names = {c['name'] for c in result['calculations']}
        assert 'vSales' in calc_names
