"""Reconstruct PBIR pages from a validated, model-aware JSON report plan."""

import argparse
import json
import math
import re
import shutil
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from powerbi_import.powerbi_internal_lineage import _parse_tmdl_table
from powerbi_import.visual_generator import create_visual_container


def _quoted_name(name):
    return "'" + name.replace("'", "''") + "'"


def _apply_model_changes(model_dir, plan):
    tables = {path.stem: path for path in model_dir.glob('*.tmdl')}
    for change in plan.get('add_measures', []):
        table_name, name, expression = change['table'], change['name'], change['expression']
        if table_name not in tables:
            raise ValueError(f"Measure {name!r} targets unknown table {table_name!r}")
        path = tables[table_name]
        text = path.read_text(encoding='utf-8-sig')
        escaped = name.replace("'", "''")
        declaration = re.compile(rf"(?m)^\tmeasure '{re.escape(escaped)}'\s*=")
        if declaration.search(text):
            continue
        partition = re.search(r'(?m)^\tpartition\s+', text)
        if not partition:
            raise ValueError(f'No partition found in {path}')
        entry = f"\tmeasure '{escaped}' = {expression}\n"
        if change.get('formatString'):
            entry += f"\t\tformatString: {change['formatString']}\n"
        if change.get('displayFolder'):
            entry += f"\t\tdisplayFolder: {change['displayFolder']}\n"
        entry += f"\t\tlineageTag: {uuid.uuid4()}\n"
        text = text[:partition.start()] + entry + '\n' + text[partition.start():]
        path.write_text(text, encoding='utf-8')

    for change in plan.get('format_overrides', []):
        table_name, name, fmt = change['table'], change['name'], change['formatString']
        if table_name not in tables:
            raise ValueError(f'Format override targets unknown table {table_name!r}')
        path = tables[table_name]
        text = path.read_text(encoding='utf-8-sig')
        lines = text.splitlines(keepends=True)
        changed = False
        for index, line in enumerate(lines):
            declaration = re.match(r"^\tmeasure\s+(.+?)\s*=", line)
            if not declaration:
                continue
            declared_name = declaration.group(1).strip()
            if declared_name.startswith("'") and declared_name.endswith("'"):
                declared_name = declared_name[1:-1].replace("''", "'")
            if declared_name != name:
                continue
            next_index = index + 1
            while next_index < len(lines) and not re.match(r"^\t(?:measure|column|partition|hierarchy)\b", lines[next_index]):
                if lines[next_index].startswith('\t\tformatString:'):
                    lines[next_index] = f'\t\tformatString: {fmt}\n'
                    changed = True
                    break
                next_index += 1
            else:
                lines.insert(index + 1, f'\t\tformatString: {fmt}\n')
                changed = True
            break
        if not changed:
            raise ValueError(f'Measure {table_name}.{name} for format override was not found')
        path.write_text(''.join(lines), encoding='utf-8')

    format_map = {(item['table'], item['name']): item['formatString']
                  for item in plan.get('format_overrides', [])}
    if not format_map:
        return
    for path in tables.values():
        text = path.read_text(encoding='utf-8-sig')
        lines = text.splitlines(keepends=True)
        changed = False
        for index, line in enumerate(lines):
            match = re.match(r"^\tmeasure\s+('(?:[^']|'')+'|[^=]+?)\s*=", line)
            if not match:
                continue
            declared = match.group(1).strip()
            name = declared[1:-1].replace("''", "'") if declared.startswith("'") else declared
            fmt = format_map.get((path.stem, name))
            if fmt is None:
                continue
            next_index = index + 1
            while next_index < len(lines) and not re.match(r"^\t(?:measure|column|partition|hierarchy)\b", lines[next_index]):
                if lines[next_index].startswith('\t\tformatString:'):
                    lines[next_index] = f'\t\tformatString: {fmt}\n'
                    changed = True
                    break
                next_index += 1
            else:
                lines.insert(index + 1, f'\t\tformatString: {fmt}\n')
                changed = True
        if changed:
            path.write_text(''.join(lines), encoding='utf-8')


def _model_inventory(model_dir):
    table_docs = [_parse_tmdl_table(path, model_dir) for path in model_dir.glob('tables/*.tmdl')]
    table_names = {table['name'] for table in table_docs}
    columns = {}
    measures = {}
    for table in table_docs:
        for column in table['columns']:
            columns.setdefault(column['name'], []).append(table['name'])
        for measure in table['measures']:
            measures.setdefault(measure['name'], []).append((table['name'], measure['expression']))
    return table_names, columns, measures


def _resolve_field(field_spec, columns, measure=False):
    if isinstance(field_spec, str):
        table, name = None, field_spec
    else:
        table, name = field_spec.get('table'), field_spec.get('name', field_spec.get('field'))
    if not name:
        raise ValueError(f'Invalid model field reference: {field_spec!r}')
    candidates = columns.get(name, [])
    if table:
        if table not in candidates:
            raise ValueError(f"Column {table}.{name} was not found in the model")
        return {'table': table, 'name': name}
    if len(candidates) != 1:
        raise ValueError(f"Column {name!r} is {'ambiguous' if candidates else 'missing'}; specify its table")
    return {'table': candidates[0], 'name': name}


def _measure_lookup(measure_spec, measures):
    if isinstance(measure_spec, str):
        name, table, label = measure_spec, None, measure_spec
    else:
        name, table = measure_spec.get('name'), measure_spec.get('table')
        label = measure_spec.get('label', name)
    matches = measures.get(name, [])
    if table:
        matches = [item for item in matches if item[0] == table]
    if len(matches) != 1:
        raise ValueError(f"Measure {name!r} is {'ambiguous' if matches else 'missing'}; specify a unique table/name")
    return {'name': name, 'label': label}, matches[0]


def _position(index, count, visual_type, canvas_width, canvas_height, has_cards):
    margin, gap = 20, 16
    if visual_type == 'cardVisual':
        width = (canvas_width - 2 * margin - gap * (count - 1)) / count
        return margin + index * (width + gap), 140, width, 100
    top = 252 if has_cards else 140
    per_row = 3 if count >= 5 else 2 if count > 1 else 1
    rows = max(1, math.ceil(count / per_row))
    available_width = canvas_width - 2 * margin - gap * (per_row - 1)
    width = available_width / per_row
    height = (canvas_height - top - margin - gap * (rows - 1)) / rows
    row, col = divmod(index, per_row)
    return margin + col * (width + gap), top + row * (height + gap), width, height


def _pbir_fill(color):
    return {'solid': {'color': {'expr': {'Literal': {'Value': f"'{color}'"}}}}}


def _apply_visual_style(container, style):
    if not style:
        return
    visual = container['visual']
    vco = visual.setdefault('visualContainerObjects', {})
    if style.get('fill'):
        vco['background'] = [{'properties': {
            'show': {'expr': {'Literal': {'Value': 'true'}}},
            'color': _pbir_fill(style['fill']),
            'transparency': {'expr': {'Literal': {'Value': '0D'}}},
        }}]
        vco['border'] = [{'properties': {'show': {'expr': {'Literal': {'Value': 'false'}}}}}]
        vco['padding'] = [{'properties': {
            side: {'expr': {'Literal': {'Value': '8D'}}}
            for side in ('top', 'bottom', 'left', 'right')
        }}]
        vco['visualHeader'] = [{'properties': {'show': {'expr': {'Literal': {'Value': 'false'}}}}}]
    if visual.get('visualType') == 'cardVisual' and style.get('text'):
        objects = visual.setdefault('objects', {})
        for object_name in ('value', 'label'):
            objects[object_name] = [{'properties': {
                'fontColor': _pbir_fill(style['text']),
            }, 'selector': {'id': 'default'}}]


def _install_theme(report_dir, theme):
    if not theme:
        return None
    report_file = report_dir / 'definition' / 'report.json'
    report = json.loads(report_file.read_text(encoding='utf-8'))
    theme_name = re.sub(r'[^A-Za-z0-9_-]+', '', theme.get('name', 'QlikTheme')) or 'QlikTheme'
    filename = f'{theme_name}-{uuid.uuid4().hex[:8]}.json'
    payload = dict(theme)
    payload['name'] = filename
    resource_dir = report_dir / 'StaticResources' / 'RegisteredResources'
    resource_dir.mkdir(parents=True, exist_ok=True)
    (resource_dir / filename).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    packages = report.setdefault('resourcePackages', [])
    packages = [package for package in packages
                if not (package.get('name') == 'RegisteredResources'
                        and package.get('type') == 'RegisteredResources')]
    packages.append({
        'name': 'RegisteredResources', 'type': 'RegisteredResources',
        'items': [{'name': filename, 'path': filename, 'type': 'CustomTheme'}],
    })
    report['resourcePackages'] = packages
    base_theme = report.get('themeCollection', {}).get('baseTheme', {})
    report.setdefault('themeCollection', {})['customTheme'] = {
        'name': filename,
        'reportVersionAtImport': base_theme.get('reportVersionAtImport', {}),
        'type': 'RegisteredResources',
    }
    report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return filename


def _set_page_style(page_json, style):
    if not style:
        return
    objects = page_json.setdefault('objects', {})
    for key in ('background', 'outspace'):
        color = style.get(key)
        if color:
            objects[key] = [{'properties': {
                'color': _pbir_fill(color),
                'transparency': {'expr': {'Literal': {'Value': '0D'}}},
            }}]
    pane = style.get('filter_pane')
    if pane:
        pane_properties = {}
        available_properties = {}
        applied_properties = {}
        for source, target in (('background', 'backgroundColor'), ('foreground', 'foregroundColor'),
                               ('border', 'borderColor'), ('accent', 'checkboxAndApplyColor'),
                               ('input', 'inputBoxColor')):
            if pane.get(source):
                pane_properties[target] = _pbir_fill(pane[source])
        for source, target in (('input', 'backgroundColor'), ('foreground', 'foregroundColor'),
                               ('border', 'borderColor')):
            if pane.get(source):
                available_properties[target] = _pbir_fill(pane[source])
        for source, target in (('applied', 'backgroundColor'), ('foreground', 'foregroundColor'),
                               ('accent', 'borderColor')):
            if pane.get(source):
                applied_properties[target] = _pbir_fill(pane[source])
        if pane.get('font'):
            font = {'expr': {'Literal': {'Value': f"'{pane['font'].replace(chr(39), chr(39) * 2)}'"}}}
            pane_properties['fontFamily'] = font
            available_properties['fontFamily'] = font
        if pane.get('border'):
            pane_properties['border'] = {'expr': {'Literal': {'Value': 'true'}}}
            available_properties['border'] = {'expr': {'Literal': {'Value': 'true'}}}
        if pane.get('accent'):
            applied_properties['border'] = {'expr': {'Literal': {'Value': 'true'}}}
        if pane_properties:
            objects['outspacePane'] = [{'properties': pane_properties}]
        cards = [{'properties': properties, 'selector': {'id': name}}
                 for name, properties in (('Available', available_properties), ('Applied', applied_properties))
                 if properties]
        if cards:
            objects['filterCard'] = cards


def _build_visual(visual, visual_id, position, columns, measures):
    visual_type = visual['type']
    dimensions = []
    visual_columns = {name: candidates[0] for name, candidates in columns.items() if len(candidates) == 1}
    for item in visual.get('dimensions', []):
        resolved = _resolve_field(item, columns)
        dimensions.append({'field': resolved['name'], 'name': resolved['name'], 'label': item.get('label', resolved['name']) if isinstance(item, dict) else resolved['name']})
        visual_columns[resolved['name']] = resolved['table']
    measure_refs = []
    visual_measures = {}
    for item in visual.get('measures', []):
        ref, model_measure = _measure_lookup(item, measures)
        measure_refs.append(ref)
        visual_measures[ref['name']] = model_measure
    worksheet = {'name': visual['title'], 'visualType': visual_type,
                 'dimensions': dimensions, 'measures': measure_refs}
    if visual_type == 'slicer' and dimensions:
        worksheet['syncGroup'] = visual.get('sync_group', dimensions[0]['field'])
    container = create_visual_container(
        worksheet, visual_id=visual_id,
        x=int(position[0]), y=int(position[1]), width=int(position[2]), height=int(position[3]),
        z_index=visual.get('z', 1), col_table_map=visual_columns,
        measure_lookup=visual_measures,
    )
    container['visual'].pop('vcObjects', None)
    if visual_type == 'slicer':
        objects = container['visual'].setdefault('objects', {})
        objects.setdefault('data', [{}])[0].setdefault('properties', {})['mode'] = {
            'expr': {'Literal': {'Value': "'Dropdown'"}}
        }
    return container


def build(source, destination, plan_path, *, source_qvf=None, preceptor=False):
    source, destination = source.resolve(strict=True), destination.resolve()
    plan_path = plan_path.resolve(strict=True)
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    if plan.get('version') != 1 or not isinstance(plan.get('pages'), list):
        raise ValueError('Report plan must have version 1 and a pages array')
    if destination.exists():
        raise FileExistsError(destination)
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('.pbi', '*.abf'))
    model_root = destination / f'{destination.name}.SemanticModel' / 'definition'
    _apply_model_changes(model_root / 'tables', plan)
    table_names, column_candidates, measures = _model_inventory(model_root)
    page_root = destination / f'{destination.name}.Report' / 'definition' / 'pages'
    report_pages = {}
    for page_dir in page_root.iterdir():
        page_file = page_dir / 'page.json'
        if page_file.is_file():
            page = json.loads(page_file.read_text(encoding='utf-8'))
            report_pages[page['displayName']] = (page_dir, page)

    output_visuals = []
    for page_spec in plan['pages']:
        page_name = page_spec['name']
        if page_name not in report_pages:
            raise ValueError(f'Page {page_name!r} not present in the source PBIP')
        page_dir, page_json = report_pages[page_name]
        _set_page_style(page_json, page_spec.get('style', plan.get('page_style')))
        (page_dir / 'page.json').write_text(
            json.dumps(page_json, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        visuals_dir = page_dir / 'visuals'
        if visuals_dir.exists():
            shutil.rmtree(visuals_dir)
        visuals_dir.mkdir()
        control_specs = []
        if page_spec.get('page_navigator', True):
            control_specs.append({'type': 'pageNavigator', 'title': 'Pages'})
        control_specs.extend(page_spec.get('filters', []))
        visual_specs = list(page_spec.get('visuals', []))
        cards = [item for item in visual_specs if item['type'] == 'cardVisual']
        others = [item for item in visual_specs if item['type'] != 'cardVisual']
        items_per_row = 3 if len(others) >= 5 else 2 if len(others) > 1 else 1
        row_count = max(1, math.ceil(len(others) / items_per_row))
        canvas_width, canvas_height = page_json.get('width', 1280), page_json.get('height', 720)
        card_index = other_index = 0
        for visual in visual_specs:
            visual_type = visual['type']
            if 'position' in visual:
                position = visual['position']
            elif visual_type == 'cardVisual':
                position = _position(card_index, len(cards), visual_type, canvas_width, canvas_height, bool(cards))
                card_index += 1
            else:
                position = _position(other_index, len(others), visual_type, canvas_width, canvas_height, bool(cards))
                other_index += 1
            visual_id = __import__('hashlib').sha256(f"{page_name}|{visual['title']}|{len(output_visuals)}".encode()).hexdigest()[:20]
            container = _build_visual(visual, visual_id, position, column_candidates, measures)
            _apply_visual_style(container, visual.get('style'))
            folder = visuals_dir / visual_id
            folder.mkdir()
            (folder / 'visual.json').write_text(json.dumps(container, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
            output_visuals.append({'page': page_name, 'title': visual['title'], 'visualType': container['visual']['visualType'], 'id': visual_id})

        filters = [item for item in control_specs if item['type'] == 'slicer']
        for control_index, visual in enumerate(control_specs):
            if 'position' in visual:
                position = visual['position']
            elif visual['type'] == 'pageNavigator':
                position = [16, 0, canvas_width - 32, 40]
            else:
                filter_index = filters.index(visual)
                width = (canvas_width - 40 - 12 * (len(filters) - 1)) / max(1, len(filters))
                position = [20 + filter_index * (width + 12), 44, width, 80]
            visual_id = __import__('hashlib').sha256(
                f"{page_name}|{visual['title']}|control|{control_index}".encode()).hexdigest()[:20]
            container = _build_visual(visual, visual_id, position, column_candidates, measures)
            _apply_visual_style(container, visual.get('style'))
            folder = visuals_dir / visual_id
            folder.mkdir()
            (folder / 'visual.json').write_text(
                json.dumps(container, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
            output_visuals.append({'page': page_name, 'title': visual['title'],
                                   'visualType': container['visual']['visualType'], 'id': visual_id})

    theme_file = _install_theme(destination / f'{destination.name}.Report', plan.get('theme'))
    manifest = {
        'plan': plan_path.name,
        'source_project': str(source),
        'source_qvf': str(source_qvf) if source_qvf else None,
        'ai_used': False,
        'ai_reason': 'The report plan uses explicit source fields and measures; ambiguous mappings were not inferred.',
        'theme_file': theme_file,
        'visuals': output_visuals,
    }
    (destination / 'reconstruction_manifest.json').write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
    if preceptor:
        if not source_qvf:
            raise ValueError('--preceptor requires --source-qvf for extraction context')
        from qlik_export.extraction_orchestrator import ExtractionOrchestrator
        from powerbi_import.preceptor import run_preceptor_review
        with TemporaryDirectory(prefix='qlik-preceptor-') as temp:
            ExtractionOrchestrator().extract_and_write(str(Path(source_qvf).resolve(strict=True)), temp)
            run_preceptor_review(str(destination), temp,
                                 output_path=str(destination / 'preceptor_review.json'),
                                 screenshots_dir=str(destination / 'evidence'), quiet=True)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='Generated PBIP project folder')
    parser.add_argument('plan', type=Path, help='Validated, model-aware JSON page plan')
    parser.add_argument('destination', type=Path, help='New output directory; must not exist')
    parser.add_argument('--source-qvf', type=Path)
    parser.add_argument('--preceptor', action='store_true')
    args = parser.parse_args()
    result = build(args.source, args.destination, args.plan,
                   source_qvf=args.source_qvf, preceptor=args.preceptor)
    print(json.dumps({'destination': str(args.destination), 'visual_count': len(result['visuals']),
                      'preceptor': bool(args.preceptor), 'ai_used': False}, indent=2))


if __name__ == '__main__':
    main()