"""
Format adapter: Qlik extraction → generation-layer converted_objects.

Transforms the 11 Qlik intermediate JSON files into the dict structure
expected by the shared ``powerbi_import/`` generation layer (TMDL + PBIP).

Mapping overview
================
Qlik intermediate file      →  ``converted_objects`` key
─────────────────────────   ────────────────────────────────────
datasources.json             →  datasources (restructured)
visualizations.json          →  worksheets
sheets.json                  →  dashboards
measures.json                →  calculations (role=measure) + datasources[].calculations
dimensions.json              →  calculations (role=dimension) + datasources[].calculations
variables.json               →  parameters
associations.json            →  datasources[].relationships
bookmarks.json               →  stories
loadscript.json              →  custom_sql (+ m_query_overrides)
master_items.json            →  (merged into calculations)
app_metadata.json            →  (metadata only)
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Dict, List, Optional

from qlik_export.qlik_model_converter import _infer_column_datatype

logger = logging.getLogger(__name__)


def _first_non_empty(*values: Any) -> str:
    """Return the first non-empty string-ish value, else empty string."""
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


# ── Visual type mapping (Qlik → PBI chart_type) ────────────────────

_QLIK_CHART_TYPE_MAP = {
    'barchart': 'clusteredBarChart',
    'bar': 'clusteredBarChart',
    'combochart': 'lineStackedColumnComboChart',
    'combo': 'lineStackedColumnComboChart',
    'linechart': 'lineChart',
    'line': 'lineChart',
    'piechart': 'pieChart',
    'pie': 'pieChart',
    'scatterplot': 'scatterChart',
    'scatter': 'scatterChart',
    'table': 'tableEx',
    'straight table': 'tableEx',
    'pivot-table': 'pivotTable',
    'pivot table': 'pivotTable',
    'pivottable': 'pivotTable',
    'kpi': 'cardVisual',
    'gauge': 'gauge',
    'map': 'azureMap',
    'treemap': 'treemap',
    'waterfallchart': 'waterfallChart',
    'waterfall': 'waterfallChart',
    'boxplot': 'boxAndWhisker',
    'distributionplot': 'scatterChart',
    'histogram': 'clusteredColumnChart',
    'filterpane': 'slicer',
    'listbox': 'slicer',
    'text-image': 'textbox',
    'container': 'actionButton',
    'action-button': 'actionButton',
    'sn-nav-menu': 'pageNavigator',
    'mekko': 'stackedBarChart',
    'mekkochart': 'stackedBarChart',
    'bullet': 'bulletChart',
    'bulletchart': 'bulletChart',
    'wordcloud': 'wordCloud',
    'qlik-word-cloud': 'wordCloud',
    'funnelchart': 'funnel',
    'funnel': 'funnel',
    'donut': 'donutChart',
    'donutchart': 'donutChart',
    'areachart': 'areaChart',
    'area': 'areaChart',
    'stackedbarchart': 'stackedBarChart',
    'columnchart': 'clusteredColumnChart',
    'column': 'clusteredColumnChart',
    'stackedcolumnchart': 'stackedColumnChart',
    'sankey': 'decompositionTree',
    'networkgraph': 'decompositionTree',
    'heatmap': 'tableEx',
    # ── Additional Qlik-specific types ────────────────────────
    'straight table': 'tableEx',
    'straighttable': 'tableEx',
    'nl-insights': 'card',
    'qlik-barline-chart': 'lineClusteredColumnComboChart',
    'qlik-smart-table': 'tableEx',
    'text': 'textbox',
    'image': 'image',
    'grid': 'tableEx',
    'sparkline': 'lineChart',
    'semicircle': 'donutChart',
    'ring': 'donutChart',
    'button': 'actionButton',
    'tabcontainer': 'actionButton',
    'ribbon': 'ribbonChart',
    'ribbonchart': 'ribbonChart',
    'sunburst': 'sunburst',
    'decompositiontree': 'decompositionTree',
    'treemap': 'treemap',
    'choropleth': 'azureMap',
    'polygon': 'azureMap',
    'shapemap': 'shapeMap',
    'geojson': 'shapeMap',
    'geodata': 'shapeMap',
    'azuremap': 'azureMap',
    'makepoint': 'azureMap',
}


# ── Column-name normalization ───────────────────────────────────────

# Statement keywords that indicate a leaked/malformed column name.
_STATEMENT_TOKENS = re.compile(
    r'^(let|set|load|select|from|where|group\s+by|order\s+by|store|drop|call|sub|'
    r'trace|if|for|next|exit|section)\b',
    re.IGNORECASE,
)


def _normalize_column_name(name) -> str:
    """Strip SQL/Qlik brackets and surrounding whitespace from a column name.

    Binary QVF load scripts emit bracketed identifiers (``[Cost]``,
    ``[Customer Number]``) that must not appear in TMDL column names.
    """
    if not isinstance(name, str):
        if isinstance(name, dict):
            name = name.get('name') or name.get('qName') or ''
        else:
            name = str(name) if name is not None else ''
    n = name.strip()
    # Strip one layer of surrounding [ ] or " "
    if len(n) >= 2 and n[0] == '[' and n[-1] == ']':
        n = n[1:-1].strip()
    elif len(n) >= 2 and n[0] == '"' and n[-1] == '"':
        n = n[1:-1].strip()
    return n


def _is_valid_column_name(name: str) -> bool:
    """Reject malformed column names (statement leaks, newlines, empties)."""
    if not name or '\n' in name or '\r' in name:
        return False
    # Formula-like labels leaked from sparse metadata are not physical columns.
    if name.lstrip().startswith('='):
        return False
    if _STATEMENT_TOKENS.match(name):
        return False
    # A name that still contains an unbalanced bracket or ';' is a leak
    if ';' in name or name.count('[') != name.count(']'):
        return False
    return True


def _calculated_dimension_name(candidate: Any, formula: str) -> str:
    """Return a stable semantic name for a calculated Qlik dimension."""
    name = _normalize_column_name(candidate)
    if _is_valid_column_name(name) and re.search(r'\w', name):
        return name
    digest = hashlib.sha256(formula.encode('utf-8')).hexdigest()[:8]
    return f'Calculated Dimension {digest}'


def adapt_qlik_for_generation(qlik_data: Dict[str, Any]) -> Dict[str, Any]:
    """Transform Qlik extraction output to generation-layer format.

    Args:
        qlik_data: Dict with 11 Qlik intermediate keys
                   (datasources, dimensions, measures, visualizations,
                    sheets, variables, loadscript, associations,
                    bookmarks, master_items, app_metadata)

    Returns:
        Dict matching the ``converted_objects`` contract expected by
        ``powerbi_import/pbip_generator.py`` and ``powerbi_import/tmdl_generator.py``.

    Raises:
        ValueError: If *qlik_data* is ``None`` or not a ``dict``.
    """
    # ── Input validation ────────────────────────────────────
    if qlik_data is None:
        raise ValueError("qlik_data must not be None")
    if not isinstance(qlik_data, dict):
        raise ValueError(f"qlik_data must be a dict, got {type(qlik_data).__name__}")

    # ── Source data ──────────────────────────────────────────
    qlik_datasources  = qlik_data.get('datasources', [])
    qlik_dimensions   = qlik_data.get('dimensions', [])
    qlik_measures     = qlik_data.get('measures', [])
    qlik_visuals      = qlik_data.get('visualizations', [])
    qlik_sheets       = qlik_data.get('sheets', [])
    qlik_variables    = qlik_data.get('variables', [])
    qlik_loadscript   = qlik_data.get('loadscript', {})
    qlik_associations = qlik_data.get('associations', [])
    qlik_bookmarks    = qlik_data.get('bookmarks', [])
    qlik_master_items = qlik_data.get('master_items', [])
    qlik_app_meta     = qlik_data.get('app_metadata', {})

    # ── Build adapted structures ────────────────────────────
    datasources   = _adapt_datasources(qlik_datasources, qlik_associations, qlik_loadscript)
    calculations  = _adapt_calculations(qlik_measures, qlik_dimensions, qlik_master_items)
    calculated_dimension_names = {
        str(calc.get('formula', '')).strip(): calc.get('caption', calc.get('name', ''))
        for calc in calculations
        if calc.get('role') == 'dimension' and calc.get('formula')
    }
    worksheets    = _adapt_worksheets(qlik_visuals, calculated_dimension_names)
    dashboards    = _adapt_dashboards(qlik_sheets, qlik_visuals)
    parameters    = _adapt_parameters(qlik_variables)
    stories       = _adapt_stories(qlik_bookmarks)
    custom_sql    = _adapt_custom_sql(qlik_loadscript)
    # 3.1 — Preserve app/sheet visual language in a generic theme contract.
    theme_data = _extract_theme_data(qlik_app_meta, qlik_sheets, qlik_visuals)
    if theme_data and dashboards:
        dashboards[0]['theme'] = theme_data

    # 3.2 — Promote variables that hold expressions to measures.
    # Two signals mark an expression variable (vs a constant parameter):
    #   * a leading '=' (Qlik dynamic-expression syntax), or
    #   * an aggregation function call.
    _AGG_PATTERN = re.compile(
        r'\b(Sum|Avg|Count|Min|Max|Median|Stdev|Only|CountDistinct|'
        r'Date|Now|Today|Year|Month|Day|If|Only|Concat|Aggr)\s*\(',
        re.IGNORECASE,
    )
    promoted: list[Dict] = []
    remaining_params: list[Dict] = []
    for p in parameters:
        val = p.get('value', '')
        is_expr_var = isinstance(val, str) and val.strip().startswith('=')
        if val and (is_expr_var or _AGG_PATTERN.search(val)):
            calc_name = _first_non_empty(p.get('name'), p.get('caption'))
            calc_caption = _first_non_empty(p.get('caption'), p.get('displayName'), calc_name)
            promoted.append({
                'name': calc_name,
                'caption': calc_caption,
                'formula': _strip_leading_eq(val),
                'role': 'measure',
                'datatype': 'double',
                'original_type': 'qlik_variable_measure',
            })
        else:
            remaining_params.append(p)
    calculations.extend(promoted)
    parameters = remaining_params

    # 3.3 — Parse Section Access from load script → user_filters (RLS)
    user_filters = _parse_section_access(qlik_loadscript)

    # 3.3b — Recovery path for sparse exports: synthesize a minimal datasource
    # from worksheet/calculation hints so generation can proceed.
    if not datasources:
        datasources = _build_fallback_datasource_from_semantic_hints(
            worksheets, calculations, parameters
        )

    # Inject calculations into datasources (Tableau format nests them)
    _inject_calculations_into_datasources(datasources, calculations)

    # 3.4 — Extract navigation actions (drillTo, goToSheet) from visuals
    actions = _extract_navigation_actions(qlik_visuals)

    result = {
        'datasources':  datasources,
        'worksheets':   worksheets,
        'dashboards':   dashboards,
        'calculations': calculations,
        'parameters':   parameters,
        'filters':      [],
        'stories':      stories,
        'actions':      actions,
        'sets':         [],
        'groups':       [],
        'bins':         [],
        'hierarchies':  [],
        'sort_orders':  [],
        'aliases':      {},
        'custom_sql':   custom_sql,
        'user_filters': user_filters,
    }

    logger.info(
        "Qlik→PBI format adapted: %d datasources, %d worksheets, "
        "%d dashboards, %d calculations, %d parameters",
        len(datasources), len(worksheets), len(dashboards),
        len(calculations), len(parameters),
    )

    return result


# Backward-compat alias (deprecated — use adapt_qlik_for_generation)
def adapt_qlik_to_tableau_format(qlik_data: Dict[str, Any]) -> Dict[str, Any]:
    """Deprecated — use :func:`adapt_qlik_for_generation`."""
    import warnings
    warnings.warn(
        "adapt_qlik_to_tableau_format is deprecated, "
        "use adapt_qlik_for_generation instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return adapt_qlik_for_generation(qlik_data)


# ── Datasources ─────────────────────────────────────────────────────

def _adapt_datasources(
    qlik_ds: List[Dict],
    qlik_assoc: List[Dict],
    qlik_loadscript: Any,
) -> List[Dict]:
    """Convert Qlik datasources → generation-layer datasource format."""
    if not qlik_ds:
        logger.warning("No datasources found in Qlik data")
        return []

    datasources = []
    for ds in qlik_ds:
        table_name = ds.get('tableName', ds.get('name', ds.get('table', 'Table')))
        if not table_name:
            table_name = f'Table_{len(datasources) + 1}'
            logger.warning("Datasource missing name — defaulting to '%s'", table_name)
        conn_type  = (ds.get('connectionType', '')
                      or ds.get('type', '')
                      or ds.get('sourceType', '')).lower()

        # Build connection dict
        raw_conn = ds.get('connection', {})
        if isinstance(raw_conn, str):
            raw_conn = {'connectionString': raw_conn}

        connection = {
            'type': conn_type,
        }
        # Forward standard keys
        for key in ('server', 'database', 'schema', 'path', 'filename',
                     'host', 'port', 'connectionString', 'url', 'delimiter', 'quoteStyle'):
            if raw_conn.get(key):
                connection[key] = raw_conn[key]

        # Build columns
        raw_columns = ds.get('columns', [])
        if not raw_columns:
            logger.warning("Empty columns in datasource '%s' — using fallback", table_name)
        columns = []
        seen_col_names = set()
        for col in raw_columns:
            col_name = _normalize_column_name(col.get('name', ''))
            # Drop malformed / leaked names (empty, statement fragments, newlines)
            if not col_name or not _is_valid_column_name(col_name):
                continue
            if col_name.lower() in seen_col_names:
                continue
            seen_col_names.add(col_name.lower())
            col_type = (col.get('dataType', '')
                        or col.get('type', '')
                        or 'string').lower()
            # Infer type from column name when source has no explicit type
            if col_type in ('string', 'text') and col.get('dataTypeSource') != 'source':
                col_type = _infer_column_datatype(col_name)
            columns.append({
                'name': col_name,
                'datatype': col_type,
                'caption': col.get('label', col.get('caption', col_name)),
                'role': 'dimension',
                'hidden': col.get('hidden', False),
                'description': col.get('comment', col.get('description', '')),
                'default_format': col.get('formatString', col.get('format', '')),
                     **({'sourceIsUnique': col['sourceIsUnique']}
                         if isinstance(col.get('sourceIsUnique'), bool) else {}),
            })

        # Table entry
        table_entry = {
            'name': table_name,
            'columns': columns,
        }

        # M query override from load script or pre-built M
        m_overrides = {}
        m_query = ds.get('m_query', ds.get('mQuery', ''))
        if m_query:
            m_overrides[table_name] = m_query

        adapted_ds = {
            'name': table_name,
            'connection': connection,
            'tables': [table_entry],
            'columns': columns,            # DS-level columns (inherited)
            'calculations': [],            # Populated later
            'relationships': [],           # Populated from associations
        }
        if m_overrides:
            adapted_ds['m_query_overrides'] = m_overrides

        datasources.append(adapted_ds)

    # ── Materialize FK key columns referenced by associations ──
    _materialize_association_keys(datasources, qlik_assoc)

    # ── Inject relationships from associations ──────────────
    _inject_relationships(datasources, qlik_assoc)

    return datasources


def _materialize_association_keys(datasources: List[Dict], associations: List[Dict]):
    """Ensure FK key columns referenced by associations exist on both tables.

    Qlik associations can reference key fields (e.g. ``Orders.ProductID``) that
    the source datasource column list omits — the load script materializes them
    at reload time, but the static column metadata does not list them. Without
    the column the relationship is dropped during TMDL validation, leaving the
    dimension table (e.g. Products) unlinked in the model. This adds the missing
    key column (hidden) so the relationship survives, inferring its data type
    from the matching key column on the other table.
    """
    if not associations:
        return

    # Map table name → (table_entry, datasource) for column injection
    table_entries: Dict[str, tuple] = {}
    for ds in datasources:
        for t in ds.get('tables', []):
            table_entries.setdefault(t.get('name', ''), (t, ds))

    # Datatype lookup from existing columns: (table, col_lower) → datatype
    dtype_lookup: Dict[tuple, str] = {}
    for tname, (t, _ds) in table_entries.items():
        for c in t.get('columns', []):
            dtype_lookup[(tname, c.get('name', '').lower())] = c.get('datatype', '')

    def ensure_column(table_name, field, other_table, other_field):
        entry = table_entries.get(table_name)
        if not entry or not field:
            return
        t, ds = entry
        existing = {c.get('name', '').lower() for c in t.get('columns', [])}
        if field.lower() in existing:
            return
        # Infer datatype from the counterpart key column, else from the name
        dtype = dtype_lookup.get((other_table, (other_field or '').lower()), '')
        if not dtype:
            dtype = _infer_column_datatype(field)
        new_col = {
            'name': field,
            'datatype': dtype,
            'caption': field,
            'role': 'dimension',
            'hidden': True,            # FK key column — hide from report view
            'description': 'Foreign key (auto-added from association)',
            'default_format': '',
        }
        t.setdefault('columns', []).append(new_col)
        dtype_lookup[(table_name, field.lower())] = dtype
        # Mirror into DS-level columns so paths reading ds['columns'] also see it
        ds_cols = ds.get('columns')
        if isinstance(ds_cols, list):
            ds_existing = {c.get('name', '').lower() for c in ds_cols}
            if field.lower() not in ds_existing:
                ds_cols.append(dict(new_col))

    for assoc in associations:
        table1 = assoc.get('table1', assoc.get('fromTable', ''))
        table2 = assoc.get('table2', assoc.get('toTable', ''))
        field1 = assoc.get('field1', assoc.get('fromField', assoc.get('fromColumn', '')))
        field2 = assoc.get('field2', assoc.get('toField', assoc.get('toColumn', '')))
        ensure_column(table1, field1, table2, field2)
        ensure_column(table2, field2, table1, field1)


def _inject_relationships(datasources: List[Dict], associations: List[Dict]):
    """Convert Qlik associations → Tableau relationship format inside datasources.

    Detects Qlik synthetic keys (tables prefixed with ``$Syn``) and composite
    key associations (multiple fields between the same table pair) and marks
    them with ``joinType='full'`` so downstream M2M detection picks them up.
    """
    if not associations:
        return

    ds_map = {ds['name']: ds for ds in datasources}

    # Detect synthetic key tables ($Syn, $SyntheticKey, etc.)
    syn_tables = set()
    for ds in datasources:
        for t in ds.get('tables', []):
            tname = t.get('name', '')
            if tname.startswith('$Syn') or tname.startswith('$syn'):
                syn_tables.add(tname)

    # Group associations by table pair to detect composite keys
    pair_assocs: Dict[tuple, List[Dict]] = {}
    for assoc in associations:
        table1 = assoc.get('table1', assoc.get('fromTable', ''))
        table2 = assoc.get('table2', assoc.get('toTable', ''))
        pair_key = (min(table1, table2), max(table1, table2))
        pair_assocs.setdefault(pair_key, []).append(assoc)

    for assoc in associations:
        table1 = assoc.get('table1', assoc.get('fromTable', ''))
        table2 = assoc.get('table2', assoc.get('toTable', ''))
        field1 = assoc.get('field1', assoc.get('fromField', assoc.get('fromColumn', '')))
        field2 = assoc.get('field2', assoc.get('toField', assoc.get('toColumn', '')))

        # Forward join type from Qlik association metadata (default: inner)
        # Qlik associations are natural inner joins; 'full' indicates a
        # synthetic key or explicit many-to-many relationship.
        join_type = assoc.get('joinType', assoc.get('type', 'inner'))

        # Mark synthetic key relationships as full join (M2M)
        if table1 in syn_tables or table2 in syn_tables:
            join_type = 'full'

        # Mark composite key associations (multiple fields between same pair)
        pair_key = (min(table1, table2), max(table1, table2))
        if len(pair_assocs.get(pair_key, [])) > 1:
            assoc['_composite_key'] = True

        rel = {
            'left': {'table': table1, 'column': field1},
            'right': {'table': table2, 'column': field2},
            'type': join_type,
        }

        # Add to the first matching datasource
        target_ds = ds_map.get(table1) or ds_map.get(table2)
        if target_ds:
            target_ds.setdefault('relationships', []).append(rel)
        else:
            # No matching datasource — attach to first
            if datasources:
                datasources[0].setdefault('relationships', []).append(rel)


# ── Calculations ────────────────────────────────────────────────────

def _strip_leading_eq(expr: str) -> str:
    """Strip Qlik's leading ``=`` from master-item expressions (``=Sum(x)``)."""
    if isinstance(expr, str):
        e = expr.strip()
        if e.startswith('='):
            return e[1:].strip()
        return e
    return expr


def _is_plain_field_reference(expr: str) -> bool:
    """True when *expr* is just a bare/bracketed field name, not a calculation.

    Master dimensions frequently reference an existing physical column
    (``Region``, ``[Invoice Number]``). Turning those into measures/calcs
    produces invalid DAX like ``measure Region = Region``. Such references
    map to columns that already exist, so they must be skipped.
    """
    if not isinstance(expr, str):
        return False
    e = expr.strip()
    if not e or e.startswith('='):
        return False
    inner = e
    if inner.startswith('[') and inner.endswith(']'):
        inner = inner[1:-1]
    if '(' in inner:
        return False
    # Strong calculation signals (arithmetic / concatenation) outside brackets.
    if re.search(r'[+*/&]', inner):
        return False
    return True


def _adapt_calculations(
    qlik_measures: List[Dict],
    qlik_dimensions: List[Dict],
    qlik_master_items: List[Dict],
) -> List[Dict]:
    """Convert Qlik measures + calculated dimensions → Tableau calculations."""
    calculations = []
    seen_names = set()

    # Measures → calculations (role=measure)
    for m in qlik_measures:
        name = m.get('name', m.get('label', ''))
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        calculations.append({
            'name': name,
            'caption': m.get('label', m.get('name', name)),
            'formula': _strip_leading_eq(m.get('expression', m.get('definition', ''))),
            'role': 'measure',
            'datatype': m.get('dataType', 'real'),
            'original_type': 'qlik_measure',
        })

    # Dimensions → calculations (only calculated ones with expressions)
    for d in qlik_dimensions:
        field = _strip_leading_eq(d.get('field', d.get('definition', '')))
        name = _calculated_dimension_name(
            d.get('name') or d.get('label', ''),
            field,
        )
        caption = _calculated_dimension_name(d.get('label') or name, field)

        # Only include as a calculation if it has an expression
        # (not just a plain field reference)
        is_calculated = d.get('is_calculated', False)
        if not is_calculated and field:
            # Heuristic: if the field contains function calls, it's calculated
            is_calculated = bool(re.search(r'[A-Za-z]+\s*\(', field))

        if not name or name in seen_names:
            continue

        if is_calculated:
            seen_names.add(name)
            calculations.append({
                'name': name,
                'caption': caption,
                'formula': field,
                'role': 'dimension',
                'datatype': d.get('dataType', 'string'),
                'original_type': 'qlik_dimension_calculated',
            })

    # Master items (any that weren't already captured)
    for mi in qlik_master_items:
        mi_type = mi.get('type', 'measure')
        expr = _strip_leading_eq(mi.get('expression', mi.get('definition', mi.get('field', ''))))
        if not expr:
            continue
        raw_name = mi.get('name') or mi.get('label', '')
        name = (
            _calculated_dimension_name(raw_name, expr)
            if mi_type == 'dimension'
            else raw_name
        )
        caption = (
            _calculated_dimension_name(mi.get('label') or name, expr)
            if mi_type == 'dimension'
            else mi.get('label', name)
        )
        if not name or name in seen_names:
            continue
        # Skip plain field references (they map to existing physical columns;
        # turning them into measures yields invalid ``measure X = X`` DAX).
        if _is_plain_field_reference(expr):
            continue
        seen_names.add(name)
        calculations.append({
            'name': name,
            'caption': caption,
            'formula': expr,
            'role': 'measure' if mi_type == 'measure' else 'dimension',
            'datatype': mi.get('dataType', 'string'),
            'original_type': f'qlik_master_{mi_type}',
        })

    return calculations


def _inject_calculations_into_datasources(
    datasources: List[Dict],
    calculations: List[Dict],
):
    """Inject calculations into datasource dicts (Tableau nests them inside DS)."""
    if not datasources or not calculations:
        return

    # All calculations go into the first datasource (main datasource)
    # matching how Tableau routes unrouted calcs to the global main DS
    main_ds = datasources[0]
    for calc in calculations:
        main_ds.setdefault('calculations', []).append({
            'name': calc['name'],
            'caption': calc.get('caption', calc['name']),
            'formula': calc.get('formula', ''),
            'role': calc.get('role', 'measure'),
            'datatype': calc.get('datatype', 'string'),
        })


def _build_fallback_datasource_from_semantic_hints(
    worksheets: List[Dict],
    calculations: List[Dict],
    parameters: List[Dict],
) -> List[Dict]:
    """Build a minimal datasource when extraction produced no physical tables.

    Some Qlik exports (especially sparse/binary variants) can still carry
    rich worksheet and calculation metadata while the datasource payload is
    empty. In this case we recover a thin model with inferred columns so the
    PBIP/TMDL generation phase does not abort.
    """
    if not worksheets and not calculations and not parameters:
        return []

    inferred_names = []
    seen = set()

    for ws in worksheets:
        for dim in ws.get('dimensions', []):
            raw_name = _normalize_column_name(dim.get('field', dim.get('name', '')))
            if not raw_name or not _is_valid_column_name(raw_name):
                continue
            key = raw_name.lower()
            if key in seen:
                continue
            seen.add(key)
            inferred_names.append(raw_name)

    columns = [
        {
            'name': col_name,
            'datatype': _infer_column_datatype(col_name),
            'caption': col_name,
            'role': 'dimension',
            'hidden': False,
            'description': 'Recovered from worksheet metadata',
            'default_format': '',
        }
        for col_name in inferred_names
    ]

    if not columns:
        columns.append({
            'name': '__SyntheticKey',
            'datatype': 'whole',
            'caption': '__SyntheticKey',
            'role': 'dimension',
            'hidden': True,
            'description': 'Synthetic key for sparse datasource recovery',
            'default_format': '',
        })

    table_name = 'RecoveredModel'
    logger.warning(
        "No datasources found; synthesizing fallback datasource '%s' with %d columns",
        table_name,
        len(columns),
    )

    return [{
        'name': table_name,
        'connection': {'type': 'recovered'},
        'isRecoveredFallback': True,
        'tables': [{'name': table_name, 'columns': list(columns)}],
        'columns': list(columns),
        'calculations': [],
        'relationships': [],
    }]


# ── Worksheets (from Qlik visualizations) ───────────────────────────

def _infer_visual_type_from_shape(dimensions: List[Dict], measures: List[Dict],
                                  title: str = '') -> str:
    """Infer a Power BI visual type from the dimension × measure shape.

    Qlik ``auto-chart`` objects (and unmapped types) adapt their rendering to
    the data at runtime. Rather than always defaulting to a clustered bar
    chart, pick a visual that matches the field cardinality, mirroring what
    Qlik's auto-chart would most likely have shown.

    Heuristics (dims, measures):
      (0, 0) → card              (nothing to bind)
      (0, 1) → card              single KPI value
      (0, 2) → scatterChart      two measures, no category
      (0, 3+)→ scatterChart      x/y/size
      (1, 0) → tableEx           just a list of categories
      (1, 1) → lineChart if date-like dim else clusteredBarChart
      (1, 2) → lineClusteredColumnComboChart if date else clusteredColumnChart
      (1, 3+)→ lineChart if date else clusteredColumnChart
      (2, 1) → clusteredBarChart (grouped)
      (2, 2+)→ clusteredColumnChart
      (3+, *)→ tableEx           high-dim → table
    """
    n_dim = len(dimensions)
    n_mea = len(measures)

    def _is_date_dim() -> bool:
        title_l = (title or '').lower()
        if 'trend' in title_l or 'over time' in title_l or 'par mois' in title_l:
            return True
        for d in dimensions:
            f = (d.get('field') or d.get('name') or '').lower()
            if any(tok in f for tok in ('date', 'year', 'annee', 'année', 'month',
                                        'mois', 'quarter', 'trimestre', 'week', 'day', 'jour', 'time')):
                return True
        return False

    if n_dim == 0:
        if n_mea <= 1:
            return 'card'
        return 'scatterChart'  # 2+ measures, no category
    if n_dim == 1:
        if n_mea == 0:
            return 'tableEx'
        if _is_date_dim():
            return 'lineChart'
        if n_mea == 1:
            return 'clusteredBarChart'
        return 'clusteredColumnChart'
    if n_dim == 2:
        if n_mea <= 1:
            return 'clusteredBarChart'
        return 'clusteredColumnChart'
    # 3+ dimensions → tabular presentation
    return 'tableEx'


def _visual_reference_name(viz: Dict, index: int) -> str:
    """Return the stable name shared by worksheet and dashboard records."""
    for key in ('title', 'name', 'id'):
        value = viz.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return f'Visual_{index}'


def _adapt_worksheets(
    qlik_visuals: List[Dict],
    calculated_dimension_names: Optional[Dict[str, str]] = None,
) -> List[Dict]:
    """Convert Qlik visualizations → Tableau worksheet format."""
    worksheets = []
    calculated_dimension_names = calculated_dimension_names or {}

    def _as_field_str(value) -> str:
        """Coerce a dim/measure field value to a plain string.

        Binary Qlik exports can embed dicts (e.g. a nested qDef) where a
        field name is expected. Downstream consumers hash/regex these values,
        so normalize at this adapter boundary to a single source of truth.
        """
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for k in ('field', 'name', 'qName', 'label', 'title', 'qDef'):
                v = value.get(k)
                if isinstance(v, str) and v:
                    return v
                if isinstance(v, list) and v and isinstance(v[0], str):
                    return v[0]
            return ''
        if isinstance(value, (list, tuple)) and value:
            return _as_field_str(value[0])
        return str(value) if value is not None else ''

    for viz in qlik_visuals:
        qlik_type = (viz.get('type', '')
                     or viz.get('visualType', '')
                     or viz.get('chart_type', '')).lower()
        pbi_type = _QLIK_CHART_TYPE_MAP.get(qlik_type)
        # Defer the fallback decision until dim/measure shape is known so we
        # can infer a sensible visual for 'auto-chart' and unmapped types.
        _needs_inference = pbi_type is None

        name = _visual_reference_name(viz, len(worksheets))

        # Build dimensions list
        dimensions = []
        for dim in viz.get('dimensions', []):
            if isinstance(dim, str):
                dim_field = dim
                dim_label = dim
            else:
                dim_field = _as_field_str(dim.get('field', dim.get('name', dim.get('label', ''))))
                dim_label = _as_field_str(dim.get('label', dim.get('name', dim_field))) or dim_field
            expression_key = _strip_leading_eq(dim_field).strip()
            if expression_key in calculated_dimension_names:
                dim_field = calculated_dimension_names[expression_key]
                if not _is_valid_column_name(dim_label) or not re.search(r'\w', dim_label):
                    dim_label = dim_field
            if dim_field:
                dimensions.append({
                    'field': dim_field,
                    'name': dim_field,
                    'label': dim_label,
                })

        # Build measures list
        measures = []
        for meas in viz.get('measures', []):
            if isinstance(meas, str):
                m_name = meas
                m_expr = ''
                m_label = meas
            else:
                m_name = _as_field_str(meas.get('name', meas.get('label', '')))
                m_expr = _as_field_str(meas.get('expression', meas.get('definition', '')))
                m_label = _as_field_str(meas.get('label', meas.get('name', m_name))) or m_name
            if m_name:
                measures.append({
                    'name': m_name,
                    'label': m_label,
                    'expression': m_expr,
                })

        # Infer a sensible visual type for 'auto-chart' / unmapped types
        # from the dimension × measure shape instead of always defaulting
        # to a bar chart.
        if _needs_inference:
            pbi_type = _infer_visual_type_from_shape(dimensions, measures, name)
            if qlik_type and qlik_type != 'auto-chart':
                logger.warning("Unmapped Qlik chart type '%s' → inferred '%s' from data shape",
                               qlik_type, pbi_type)

        # Build fields list (combined dims + measures for the legacy path)
        fields = []
        for d in dimensions:
            fields.append({
                'name': d.get('field', d.get('name', '')),
                'role': 'dimension',
                'shelf': 'rows',
            })
        for m in measures:
            fields.append({
                'name': m.get('name', ''),
                'role': 'measure',
                'shelf': 'columns',
            })

        # Bounds / position (passed through for layout)
        bounds = viz.get('bounds', {})
        col = viz.get('col', 0)
        row = viz.get('row', 0)
        colspan = viz.get('colspan', 6)
        rowspan = viz.get('rowspan', 4)

        worksheet = {
            'name': name,
            'chart_type': pbi_type,
            'mark_type': qlik_type,
            'visualType': pbi_type,
            'fields': fields,
            'dimensions': dimensions,
            'measures': measures,
            'dataFields': [],
            'filters': _extract_visual_filters(viz),
            'sort_orders': _extract_sort_orders(viz),
            'subtitle': viz.get('subtitle', ''),
        }
        formatting = _extract_formatting(viz)
        if formatting:
            worksheet['formatting'] = formatting

        settings = viz.get('settings', {})
        color = settings.get('color', {}) if isinstance(settings, dict) else {}
        if isinstance(color, dict):
            palette = color.get('paletteColor', {})
            fixed_color = palette.get('color') if isinstance(palette, dict) else None
            if (isinstance(palette, dict) and color.get('auto') is False and color.get('mode') == 'primary'
                    and not color.get('colorExpression') and not color.get('useDimColVal')
                    and not color.get('useMeasureGradient') and palette.get('alpha', 1) == 1
                    and isinstance(fixed_color, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', fixed_color)):
                worksheet['mark_encoding'] = {'color': {'palette': 'fixed', 'palette_colors': [fixed_color]}}
            elif color.get('colorExpression'):
                logger.warning("Visual '%s' uses a Qlik color expression that was not converted", name)

        # Slicer-specific configuration from Qlik filter panes
        if qlik_type in ('filterpane', 'listbox'):
            worksheet['slicer_config'] = _extract_slicer_config(viz)

        # 3a — Tooltip page references (viz-in-tooltip)
        tooltip_viz = viz.get('tooltip', {})
        if isinstance(tooltip_viz, dict) and tooltip_viz.get('type') == 'visualization':
            worksheet.setdefault('tooltips', []).append({
                'type': 'viz_in_tooltip',
                'worksheet': tooltip_viz.get('visualization', tooltip_viz.get('id', '')),
            })

        # 3b — Alternate state (qStateName)
        state_name = viz.get('qStateName', viz.get('stateName', ''))
        if state_name and state_name != '$':
            worksheet['alternate_state'] = state_name

        # 3c — Conditional formatting icon rules
        cond_fmt = viz.get('conditionalFormatting', viz.get('conditional_formatting', []))
        icon_rules = []
        for rule in (cond_fmt if isinstance(cond_fmt, list) else []):
            if isinstance(rule, dict) and rule.get('type') in ('icon', 'iconSet', 'icon_set'):
                icon_rules.append(rule)
        if icon_rules:
            worksheet['icon_rules'] = icon_rules

        # Carry layout info (used by dashboard objects)
        if bounds:
            worksheet['_bounds'] = bounds
        worksheet['_col'] = col
        worksheet['_row'] = row
        worksheet['_colspan'] = colspan
        worksheet['_rowspan'] = rowspan

        worksheets.append(worksheet)

    return worksheets


# ── Per-visual filters ────────────────────────────────────────────────

def _extract_visual_filters(viz: Dict) -> List[Dict]:
    """Extract visual-level dimension limits / filters from a Qlik visualization.

    Qlik visuals may have:
      - ``qHyperCubeDef.qDimensions[].qOtherLimit`` (limit values shown)
      - ``qHyperCubeDef.qStateCounts`` (for limit enforcement)
      - ``qFilters`` or ``filters`` nested lists
    """
    filters: List[Dict] = []

    # Explicit filter definitions on the visual
    for f in viz.get('filters', []):
        field = f if isinstance(f, str) else f.get('field', f.get('name', ''))
        values = [] if isinstance(f, str) else f.get('values', [])
        exclude = False if isinstance(f, str) else f.get('exclude', False)
        ftype = 'categorical' if isinstance(f, str) else f.get('type', 'categorical')
        if field:
            entry: Dict = {'field': field, 'type': ftype, 'exclude': exclude}
            if values:
                entry['values'] = values
            if not isinstance(f, str):
                if f.get('min') is not None:
                    entry['min'] = f['min']
                if f.get('max') is not None:
                    entry['max'] = f['max']
            filters.append(entry)

    # Qlik dimension "other" limits → top-N filters
    for dim in viz.get('dimensions', []):
        if isinstance(dim, dict):
            other_limit = dim.get('qOtherLimit', dim.get('otherLimit', {}))
            if isinstance(other_limit, dict) and other_limit.get('qOtherMode', 0) != 0:
                limit_n = other_limit.get('qOtherLimitNo', 10)
                dim_field = dim.get('field', dim.get('name', ''))
                if dim_field:
                    filters.append({
                        'field': dim_field,
                        'type': 'topN',
                        'topN': limit_n,
                    })

    return filters


def _extract_sort_orders(viz: Dict) -> List[Dict]:
    """Extract sort orders from a Qlik visualization definition.

    Qlik sort criteria can appear as:
      - ``qHyperCubeDef.qInterColumnSortOrder`` (column indices)
      - ``qSortCriterias`` on individual dimensions
      - ``sortOrder`` / ``sort`` explicit property
    """
    sort_orders: List[Dict] = []

    # Direct sort specification
    for s in viz.get('sort_orders', viz.get('sort', [])):
        if isinstance(s, dict):
            sort_orders.append({
                'field': s.get('field', s.get('column', '')),
                'direction': s.get('direction', s.get('order', 'ascending')),
            })
        elif isinstance(s, str):
            sort_orders.append({'field': s, 'direction': 'ascending'})

    # Fallback: infer from dimension sort criteria
    if not sort_orders:
        for dim in viz.get('dimensions', []):
            if isinstance(dim, dict):
                sort_crit = dim.get('qSortCriterias', dim.get('sortCriteria', []))
                if sort_crit:
                    direction = 'ascending'
                    if isinstance(sort_crit, list) and sort_crit:
                        first = sort_crit[0] if isinstance(sort_crit[0], dict) else {}
                        if first.get('qSortByNumeric', 0) == -1 or first.get('qSortByLoadOrder', 0) == -1:
                            direction = 'descending'
                    dim_field = dim.get('field', dim.get('name', ''))
                    if dim_field:
                        sort_orders.append({'field': dim_field, 'direction': direction})

    return sort_orders


def _extract_slicer_config(viz: Dict) -> Dict:
    """Extract slicer configuration from a Qlik filter pane / listbox.

    Returns a dict with Power BI slicer properties:
      - mode: 'Basic' or 'Dropdown'
      - singleSelect: bool
      - search_enabled: bool
      - orientation: 'Vertical' or 'Horizontal'
    """
    props = viz.get('properties', viz.get('props', {}))
    qlik_type = (viz.get('type', '') or '').lower()

    # Detect dropdown vs list
    show_mode = props.get('listLayout', props.get('showMode', ''))
    is_dropdown = (show_mode == 'dropdown' or qlik_type == 'dropdown')

    # Single select
    single_select = props.get('singleSelect', props.get('qListObjectDef', {}).get('qSingleSelect', False))

    # Search
    search_enabled = props.get('searchEnabled', True)

    # Date range detection
    is_date_range = False
    for dim in viz.get('dimensions', []):
        if isinstance(dim, dict):
            field_name = (dim.get('field', '') or '').lower()
            if any(kw in field_name for kw in ('date', 'time', 'year', 'month')):
                is_date_range = True
                break

    return {
        'mode': 'Dropdown' if is_dropdown else 'Basic',
        'singleSelect': bool(single_select),
        'search_enabled': bool(search_enabled),
        'is_date_range': is_date_range,
    }


# ── Dashboards (from Qlik sheets) ──────────────────────────────────

def _adapt_dashboards(
    qlik_sheets: List[Dict],
    qlik_visuals: List[Dict],
) -> List[Dict]:
    """Convert Qlik sheets → Tableau dashboard format."""
    if not qlik_sheets:
        # If no explicit sheets, create a single dashboard from all visuals
        if qlik_visuals:
            objects = []
            for i, viz in enumerate(qlik_visuals):
                name = _visual_reference_name(viz, i)
                bounds = viz.get('bounds', {})
                objects.append({
                    'type': 'worksheetReference',
                    'worksheetName': name,
                    'position': {
                        'x': bounds.get('x', (i % 3) * 400),
                        'y': bounds.get('y', (i // 3) * 300),
                        'w': bounds.get('width', bounds.get('w', 400)),
                        'h': bounds.get('height', bounds.get('h', 300)),
                    },
                })
            return [{
                'name': 'Dashboard',
                'size': {'width': 1280, 'height': 720},
                'objects': objects,
            }]
        return []

    # Build visual lookup by sheet
    visual_by_sheet: Dict[str, List[Dict]] = {}
    visuals_by_id: Dict[str, List[Dict]] = {}
    for viz in qlik_visuals:
        sheet_id = viz.get('sheetId', viz.get('sheet', ''))
        if sheet_id:
            visual_by_sheet.setdefault(sheet_id, []).append(viz)
        visual_id = viz.get('id') or viz.get('qInfo', {}).get('qId')
        if isinstance(visual_id, str) and visual_id:
            visuals_by_id.setdefault(visual_id, []).append(viz)

    dashboards = []
    for sheet in qlik_sheets:
        sheet_id = sheet.get('id', sheet.get('qInfo', {}).get('qId', ''))
        sheet_name = sheet.get('title', sheet.get('name', f'Sheet_{len(dashboards)}'))

        # Size
        width = sheet.get('width', 1280)
        height = sheet.get('height', 720)

        # Visuals on this sheet
        sheet_visuals = list(visual_by_sheet.get(sheet_id, []))
        included_visuals = {id(viz) for viz in sheet_visuals}
        for cell in sheet.get('cells', []) or []:
            if not isinstance(cell, dict):
                continue
            cell_id = cell.get('name') or cell.get('id')
            candidates = visuals_by_id.get(cell_id, []) if isinstance(cell_id, str) else []
            if len(candidates) != 1:
                continue
            viz = candidates[0]
            assigned_sheet = viz.get('sheetId', viz.get('sheet', ''))
            if id(viz) in included_visuals or (assigned_sheet and assigned_sheet != sheet_id):
                continue
            included_visuals.add(id(viz))
            positioned_viz = dict(viz)
            for key in ('bounds', 'col', 'row', 'colspan', 'rowspan'):
                if key in cell:
                    positioned_viz[key] = cell[key]
            sheet_visuals.append(positioned_viz)

        # If no visuals matched by sheetId, try matching all visuals
        # for the first sheet (common in exports)
        if not sheet_visuals and len(qlik_sheets) == 1:
            sheet_visuals = qlik_visuals

        # Build dashboard objects (worksheet references)
        objects = []
        for i, viz in enumerate(sheet_visuals):
            viz_name = _visual_reference_name(viz, i)
            bounds = viz.get('position') or viz.get('bounds') or {}
            if bounds.get('unit') == 'percent':
                bounds = {key: bounds[key] * scale / 100
                          for key, scale in (('x', width), ('y', height),
                                             ('width', width), ('height', height))}

            # Compute position from bounds or grid
            x = bounds.get('x', viz.get('col', (i % 3)) * 400)
            y = bounds.get('y', viz.get('row', (i // 3)) * 300)
            w = bounds.get('width', bounds.get('w', viz.get('colspan', 6) * 130))
            h = bounds.get('height', bounds.get('h', viz.get('rowspan', 4) * 100))

            objects.append({
                'type': 'worksheetReference',
                'worksheetName': viz_name,
                'position': {'x': x, 'y': y, 'w': w, 'h': h},
            })

        # 3d — Background image from sheet metadata
        bg_image = sheet.get('backgroundImage', sheet.get('background_image', {}))
        if not bg_image:
            bg_image = sheet.get('properties', {}).get('backgroundImage', {})

        db_entry = {
            'name': sheet_name,
            'size': {'width': width, 'height': height},
            'objects': objects,
        }
        sheet_formatting = _extract_formatting(sheet)
        if sheet_formatting:
            db_entry['formatting'] = sheet_formatting
            if sheet_formatting.get('background_color'):
                db_entry['backgroundColor'] = sheet_formatting['background_color']
        if bg_image and isinstance(bg_image, dict) and bg_image.get('url'):
            db_entry['backgroundImage'] = {
                'url': bg_image['url'],
                'transparency': bg_image.get('transparency', 0),
            }

        dashboards.append(db_entry)

    return dashboards


def _color_value(value: Any) -> str:
    """Return a usable color from common Qlik color representations."""
    if isinstance(value, str):
        value = value.strip()
        return value if re.fullmatch(r'#[0-9a-fA-F]{3,8}', value) else ''
    if isinstance(value, dict):
        for key in ('color', 'qColor', 'paletteColor', 'defaultColor'):
            candidate = _color_value(value.get(key))
            if candidate:
                return candidate
    return ''


def _extract_formatting(source: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize Qlik style metadata without depending on a specific app."""
    if not isinstance(source, dict):
        return {}
    props = source.get('properties', source.get('settings', source))
    if not isinstance(props, dict):
        return {}
    result: Dict[str, Any] = {}

    background = props.get('background', props.get('bgColor', {}))
    background_color = _color_value(background)
    if background_color:
        result['background_color'] = background_color
    pane = props.get('pane', {})
    pane_color = _color_value(pane.get('background-color')) if isinstance(pane, dict) else ''
    if pane_color:
        result['pane'] = {'background-color': pane_color}

    font = props.get('font', props.get('textStyle', {}))
    if isinstance(font, dict):
        font_result = {}
        family = font.get('fontFamily', font.get('family', font.get('fontFace', '')))
        size = font.get('fontSize', font.get('size', ''))
        color = _color_value(font.get('color', font.get('fontColor', {})))
        if family:
            font_result['family'] = str(family)
        if size not in ('', None):
            font_result['size'] = size
        if color:
            font_result['color'] = color
        if font_result:
            result['font'] = font_result

    for source_key, target_key in (('header', 'header_style'),
                                   ('columnHeaders', 'header_style'),
                                   ('worksheet', 'worksheet_style')):
        style = props.get(source_key)
        if isinstance(style, dict):
            normalized = {}
            color = _color_value(style.get('color', style.get('fontColor', {})))
            band = _color_value(style.get('bandColor', style.get('band-color', {})))
            if color:
                normalized['font-color'] = color
            if band:
                normalized['band-color'] = band
            if style.get('fontSize', style.get('font-size')) is not None:
                normalized['font-size'] = style.get('fontSize', style.get('font-size'))
            if style.get('fontWeight', style.get('font-weight')):
                normalized['font-weight'] = style.get('fontWeight', style.get('font-weight'))
            if normalized:
                result[target_key] = normalized
                break
    return result


def _extract_theme_data(app_meta: Dict[str, Any], sheets: List[Dict], visuals: List[Dict]) -> Dict[str, Any]:
    """Build a theme from explicit metadata, with generic visual fallbacks."""
    theme = app_meta.get('theme', {}) if isinstance(app_meta, dict) else {}
    if not isinstance(theme, dict):
        theme = {}
    colors = theme.get('colors', app_meta.get('colors', []) if isinstance(app_meta, dict) else [])
    if not isinstance(colors, list):
        colors = []
    font_family = theme.get('font_family', theme.get('fontFamily', ''))
    background = _color_value(theme.get('background', theme.get('backgroundColor', {})))
    foreground = _color_value(theme.get('foreground', theme.get('foregroundColor', {})))
    for item in list(sheets) + list(visuals):
        formatting = _extract_formatting(item)
        color = formatting.get('background_color')
        if color and color not in colors:
            colors.append(color)
        if not font_family:
            font_family = formatting.get('font', {}).get('family', '')
    result = {}
    if colors:
        result['colors'] = colors
    if font_family:
        result['font_family'] = font_family
    if background:
        result['background'] = background
    if foreground:
        result['foreground'] = foreground
    return result


# ── Navigation actions (drillTo, goToSheet, URL) ───────────────────

def _extract_navigation_actions(qlik_visuals: List[Dict]) -> List[Dict]:
    """Extract navigation actions from Qlik visualizations.

    Qlik buttons and visuals can have navigation actions:
      - ``navigation.action = "goToSheet"`` → sheet-navigate
      - ``navigation.action = "goToSheetById"`` → sheet-navigate
      - ``navigation.action = "goToURL"`` → url
      - ``actions`` list with ``actionType: "drillTo"`` or ``"nextSheet"``
    """
    actions: List[Dict] = []

    for viz in qlik_visuals:
        viz_name = viz.get('title', viz.get('name', viz.get('id', '')))

        # 1. Qlik navigation property (buttons, containers)
        nav = viz.get('navigation', {})
        if isinstance(nav, dict) and nav.get('action'):
            nav_action = nav['action']
            if nav_action in ('goToSheet', 'goToSheetById'):
                target_sheet = nav.get('sheet', nav.get('sheetId', ''))
                if target_sheet:
                    actions.append({
                        'type': 'sheet-navigate',
                        'target_worksheet': target_sheet,
                        'source_worksheet': viz_name,
                    })
            elif nav_action == 'goToURL':
                url = nav.get('url', '')
                if url:
                    actions.append({
                        'type': 'url',
                        'url': url,
                        'source_worksheet': viz_name,
                    })

        # 2. Qlik actions list (newer format)
        for act in viz.get('actions', []):
            if not isinstance(act, dict):
                continue
            act_type = act.get('actionType', act.get('type', ''))
            if act_type == 'drillTo':
                target = act.get('sheet', act.get('target', ''))
                field = act.get('field', act.get('bookmark', ''))
                if target:
                    actions.append({
                        'type': 'filter',
                        'target_worksheet': target,
                        'field': field,
                        'source_worksheet': viz_name,
                    })
            elif act_type in ('nextSheet', 'prevSheet', 'goToSheet'):
                target = act.get('sheet', act.get('target', ''))
                if target:
                    actions.append({
                        'type': 'sheet-navigate',
                        'target_worksheet': target,
                        'source_worksheet': viz_name,
                    })

    return actions


# ── Parameters (from Qlik variables) ───────────────────────────────

def _adapt_parameters(qlik_variables: List[Dict]) -> List[Dict]:
    """Convert Qlik variables → Tableau parameter format."""
    parameters = []
    for v in qlik_variables:
        name = v.get('name', '')
        definition = v.get('definition', v.get('value', ''))
        if not name:
            continue

        # Skip system variables (start with special chars)
        if name.startswith('$') or name.startswith('_'):
            continue

        caption = _first_non_empty(v.get('label'), v.get('comment'), name)
        parameters.append({
            'name': name,
            'caption': caption,
            'displayName': _first_non_empty(v.get('label'), name),
            'value': definition,
            'currentValue': definition,
            'datatype': 'string',   # Qlik variables are untyped
        })

    return parameters


# ── Stories (from Qlik bookmarks) ───────────────────────────────────

def _adapt_stories(qlik_bookmarks: List[Dict]) -> List[Dict]:
    """Convert Qlik bookmarks → Tableau story format with selection state."""
    stories = []
    for bm in qlik_bookmarks:
        name = bm.get('name', bm.get('title', ''))
        if not name:
            continue

        # Extract selection state from bookmark
        selections = bm.get('selections', bm.get('qBookmark', {}).get('qStateData', []))
        filters_state = []
        for sel in (selections if isinstance(selections, list) else []):
            field = sel.get('fieldName', sel.get('field', ''))
            values = sel.get('selectedValues', sel.get('values', []))
            if field:
                filters_state.append({
                    'field': field,
                    'values': values,
                })

        story_point = {
            'caption': name,
            'worksheet': '',
            'filters_state': filters_state if filters_state else None,
            'captured_sheet': bm.get('sheetId', bm.get('sheet', '')),
        }

        stories.append({
            'name': name,
            'caption': bm.get('description', name),
            'story_points': [story_point],
        })
    return stories


# ── Custom SQL (from Qlik load script) ──────────────────────────────

def _adapt_custom_sql(qlik_loadscript: Any) -> List[Dict]:
    """Convert Qlik load script → custom_sql entries."""
    if not qlik_loadscript:
        return []

    script_text = ''
    if isinstance(qlik_loadscript, dict):
        script_text = qlik_loadscript.get('script', '')
    elif isinstance(qlik_loadscript, str):
        script_text = qlik_loadscript

    if not script_text:
        return []

    return [{
        'name': 'QlikLoadScript',
        'query': script_text,
        'tables': [],
    }]


# ── Section Access → RLS user_filters ────────────────────────────────

def _parse_section_access(qlik_loadscript: Any) -> List[Dict]:
    """Parse Qlik SECTION ACCESS block into RLS user_filter dicts.

    Returns a list of dicts, each with:
      - name: role name
      - filter_expression: DAX filter (e.g., USERPRINCIPALNAME() = "user@domain")
      - tables: list of table names this role applies to (empty = all)
      - type: 'user_filter' or 'calculated_security'
      - omit_fields: list of fields hidden from this user (OMIT column)
      - reduce_field: field name that restricts visible rows
      - reduce_values: values for the reduce field
    """
    if not qlik_loadscript:
        return []

    script_text = ''
    if isinstance(qlik_loadscript, dict):
        script_text = qlik_loadscript.get('script', qlik_loadscript.get('content', ''))
    elif isinstance(qlik_loadscript, str):
        script_text = qlik_loadscript

    if not script_text:
        return []

    # Find SECTION ACCESS block
    sa_match = re.search(
        r'SECTION\s+ACCESS\s*;(.*?)(?:SECTION\s+APPLICATION\s*;|\Z)',
        script_text,
        re.IGNORECASE | re.DOTALL,
    )
    if not sa_match:
        return []

    sa_block = sa_match.group(1)
    roles: List[Dict] = []

    # Parse LOAD ... INLINE [...] inside section access
    inline_match = re.search(
        r'LOAD\s+.*?INLINE\s*\[(.*?)\]',
        sa_block,
        re.IGNORECASE | re.DOTALL,
    )
    if not inline_match:
        return []

    lines = inline_match.group(1).strip().split('\n')
    if len(lines) < 2:
        return []

    # First line is header
    headers = [h.strip().upper() for h in lines[0].split(',')]
    userid_idx = None
    ntname_idx = None
    omit_idx = None
    reduce_idx = None
    for i, h in enumerate(headers):
        if h in ('USERID', 'USER'):
            userid_idx = i
        elif h in ('NTNAME',):
            ntname_idx = i
        elif h == 'OMIT':
            omit_idx = i
        elif h == 'REDUCTION':
            reduce_idx = i

    user_col_idx = userid_idx if userid_idx is not None else ntname_idx
    if user_col_idx is None:
        return []

    for line in lines[1:]:
        parts = [p.strip() for p in line.split(',')]
        if len(parts) <= user_col_idx:
            continue
        user_val = parts[user_col_idx].strip().strip('"').strip("'")
        if not user_val:
            continue

        # Wildcard * means "all users" → TRUE() filter
        if user_val == '*':
            filter_expr = 'TRUE()'
            role_name = 'RLS_AllUsers'
        else:
            filter_expr = f'USERPRINCIPALNAME() = "{user_val}"'
            role_name = f'RLS_{user_val.split("@")[0]}'

        role = {
            'name': role_name,
            'filter_expression': filter_expr,
            'tables': [],
            'type': 'user_filter',
        }

        # Parse OMIT field — columns to hide from this user
        if omit_idx is not None and len(parts) > omit_idx:
            omit_val = parts[omit_idx].strip().strip('"').strip("'")
            if omit_val:
                role['omit_fields'] = [f.strip() for f in omit_val.split(';') if f.strip()]

        # Parse REDUCTION field — rows to restrict
        if reduce_idx is not None and len(parts) > reduce_idx:
            reduce_val = parts[reduce_idx].strip().strip('"').strip("'")
            if reduce_val:
                role['reduce_values'] = [v.strip() for v in reduce_val.split(';') if v.strip()]

        roles.append(role)

    if roles:
        logger.info("Parsed %d RLS roles from Section Access", len(roles))
    return roles
