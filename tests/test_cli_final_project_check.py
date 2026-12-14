"""Final-check CLI tests: every source and output is under tmp_path."""
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import migrate
from powerbi_import.final_project_check import Stage, check_final_project
from powerbi_import.pbip_generator import PowerBIProjectGenerator


ROOT = Path(__file__).resolve().parents[1]


def make_app(path, table='Sales', column='Amount'):
    path.write_text(json.dumps({
        'qTitle': table,
        'datasources': [{'connectionType': 'csv', 'connectionString': table + '.csv',
                         'tableName': table, 'columns': [{'name': column, 'dataType': 'text'}]}],
    }), encoding='utf-8')


def cli(source, out, *options):
    return subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source),
                           '--output-dir', str(out), *options], cwd=ROOT,
                          capture_output=True, text=True, encoding='utf-8')


def generated(out, name):
    objects = {'datasources': [{'name': 'Sales', 'tables': [{'name': 'Orders',
               'columns': [{'name': 'Amount', 'dataType': 'double'}]}]}],
               'worksheets': [], 'dashboards': []}
    return Path(PowerBIProjectGenerator(str(out)).generate_project(name, objects))


@pytest.fixture
def mocked_pipeline(monkeypatch, tmp_path):
    source = tmp_path / 'input.json'
    make_app(source)
    out = tmp_path / 'out'
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    def generate(report_name, output_dir, **kwargs):
        generated(output_dir, report_name)
        return True
    monkeypatch.setattr(migrate, 'run_generation', generate)
    monkeypatch.setattr(migrate, 'run_migration_report', lambda **k: None)
    monkeypatch.setattr(migrate, 'export_security_csv', lambda *a, **k: None)
    monkeypatch.setattr(migrate, 'export_embedded_images', lambda *a, **k: None)
    monkeypatch.setattr(migrate, 'export_power_query_folder', lambda *a, **k: None)
    from powerbi_import.validator import ArtifactValidator
    monkeypatch.setattr(ArtifactValidator, 'validate_project', lambda *a: {'valid': True})
    monkeypatch.setattr(ArtifactValidator, 'post_check', lambda *a: {'valid': True, 'checks': {}})
    monkeypatch.setattr('generate_report.generate_dashboard', lambda **k: None)
    return source, out


def in_process(monkeypatch, capsys, source, out, *options):
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--output-dir', str(out), *options])
    code = migrate.main()
    text = capsys.readouterr().out
    return code, json.loads(text) if '--json' in options else text


def test_real_cli_synthetic_generated_project_and_json(tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    make_app(source)
    run = cli(source, out, '--final-project-check', '--json', '--no-ensure-open', '--no-compare')
    payload = json.loads(run.stdout)
    assert run.returncode == 0, (payload, run.stderr)
    check = payload['final_project_check']
    assert payload['status'] == 'success' and payload['exit_code'] == 0
    assert check['status'] == 'passed' and check['stability']['status'] == 'passed'
    assert check['desktop_open']['status'] == 'not_run'
    assert list((out / 'app').glob('*.pbip'))


def test_real_batch_isolation_and_failed_extraction(tmp_path):
    sources, out = tmp_path / 'sources', tmp_path / 'out'
    sources.mkdir()
    make_app(sources / 'one.json', 'TableAlpha', 'OnlyAlpha')
    make_app(sources / 'two.json', 'TableBeta', 'OnlyBeta')
    (sources / 'bad.json').write_text('{bad', encoding='utf-8')
    run = cli(sources, out, '--final-project-check', '--json', '--workers', '2', '--no-ensure-open')
    payload = json.loads(run.stdout)
    assert run.returncode == 7 and payload['status'] == 'error'
    results = payload['results']
    assert results['bad']['final_project_check']['status'] == 'not_run'
    for name in ('one', 'two'):
        assert results[name]['success'] and results[name]['final_project_check']['status'] == 'passed'
        tables = '\n'.join(p.read_text(encoding='utf-8') for p in (out / name).rglob('*.tmdl'))
        assert ('OnlyAlpha' in tables) == (name == 'one')
        assert ('OnlyBeta' in tables) == (name == 'two')


def test_batch_check_exception_isolated_after_guard_and_report(monkeypatch, capsys, tmp_path):
    sources, out = tmp_path / 'sources', tmp_path / 'out'
    sources.mkdir()
    for name in ('bad', 'good'):
        make_app(sources / (name + '.json'))
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    def generate(report_name, output_dir, **kwargs):
        generated(output_dir, report_name)
        return True
    def guard(project, *a):
        (Path(project) / 'guard-marker.json').write_text('{}', encoding='utf-8')
        return True, None
    def report(report_name, output_dir):
        (Path(output_dir) / report_name / 'report-marker.json').write_text('{}', encoding='utf-8')
        return None
    monkeypatch.setattr(migrate, 'run_generation', generate)
    monkeypatch.setattr(migrate, '_batch_openability', guard)
    monkeypatch.setattr(migrate, 'run_migration_report', report)
    monkeypatch.setattr(migrate, 'export_security_csv', lambda *a: None)
    def check(project):
        root = Path(project)
        assert (root / 'guard-marker.json').exists() and (root / 'report-marker.json').exists()
        if root.name == 'bad':
            raise RuntimeError('SECRET')
        return check_final_project(root)
    monkeypatch.setattr('powerbi_import.final_project_check.check_final_project', check)
    code, payload = in_process(monkeypatch, capsys, sources, out, '--json', '--final-project-check', '--workers', '2')
    assert code == 7
    assert payload['results']['bad']['final_project_check']['status'] == 'error'
    assert not payload['results']['bad']['success']
    assert payload['results']['good']['success']
    assert payload['results']['good']['final_project_check']['status'] == 'passed'
    assert 'SECRET' not in json.dumps(payload)


def test_order_after_qa_schema_connection_and_manifest(monkeypatch, capsys, mocked_pipeline):
    source, out = mocked_pipeline
    events = []
    def qa(project, *a, **k):
        events.append('qa')
        (Path(project) / 'qa-marker.json').write_text('{}', encoding='utf-8')
        return {}
    def schema(definition):
        events.append('schema')
        (Path(definition).parents[1] / 'schema-marker.json').write_text('{}', encoding='utf-8')
        return [SimpleNamespace(errors=[], repairs=[], to_dict=lambda: {'valid': True})]
    def rewrite(project, rules):
        events.append('connection')
        (Path(project) / 'connection-marker.json').write_text('{}', encoding='utf-8')
        return {'rewritten': 1}
    rules = source.parent / 'rules.json'
    rules.write_text('{}', encoding='utf-8')
    monkeypatch.setattr('powerbi_import.qa_pipeline.run_qa_pipeline', qa)
    monkeypatch.setattr('powerbi_import.schema_validator.validate_report_dir', schema)
    monkeypatch.setattr('powerbi_import.connection_rewriter.rewrite_connections', rewrite)
    def check(project):
        events.append('check')
        root = Path(project)
        assert all((root / name).exists() for name in ('qa-marker.json', 'schema-marker.json',
                                                        'connection-marker.json', 'manifest.json'))
        return check_final_project(root)
    monkeypatch.setattr('powerbi_import.final_project_check.check_final_project', check)
    code, payload = in_process(monkeypatch, capsys, source, out, '--json', '--final-project-check',
                               '--no-ensure-open', '--no-compare', '--qa', '--schema-validate',
                               '--connection-map', str(rules), '--manifest', 'enabled')
    assert events == ['qa', 'schema', 'connection', 'check']
    assert code == 0 and payload['final_project_check']['status'] == 'passed'


@pytest.mark.parametrize('kind', ['failed', 'error', 'incomplete', 'exception'])
def test_check_failure_closed(monkeypatch, capsys, mocked_pipeline, kind):
    source, out = mocked_pipeline
    def check(project):
        if kind == 'exception':
            raise RuntimeError('SECRET')
        real = check_final_project(project)
        if kind == 'incomplete':
            return replace(real, structure=Stage('not_run', 'missing'))
        return replace(real, status=kind, structure=Stage(kind, 'synthetic_failure'))
    monkeypatch.setattr('powerbi_import.final_project_check.check_final_project', check)
    code, payload = in_process(monkeypatch, capsys, source, out, '--json', '--final-project-check',
                               '--no-ensure-open', '--no-compare')
    assert code == 5 and payload['status'] == 'error'
    assert payload['final_project_check']['status'] == ('error' if kind in ('incomplete', 'exception') else kind)
    assert 'SECRET' not in json.dumps(payload)


def test_actual_corruption_after_mutation_fails(monkeypatch, capsys, mocked_pipeline):
    source, out = mocked_pipeline
    rules = source.parent / 'rules.json'
    rules.write_text('{}', encoding='utf-8')
    def corrupt(project, rules):
        report = next(Path(project).glob('*.Report/definition/report.json'))
        report.write_text('{broken', encoding='utf-8')
        return {'rewritten': 1}
    monkeypatch.setattr('powerbi_import.connection_rewriter.rewrite_connections', corrupt)
    code, payload = in_process(monkeypatch, capsys, source, out, '--json', '--final-project-check',
                               '--no-ensure-open', '--no-compare', '--connection-map', str(rules))
    assert code == 5 and payload['final_project_check']['json_integrity']['status'] == 'failed'


@pytest.mark.parametrize('batch', [False, True])
def test_dry_run_never_claims_success(tmp_path, batch):
    sources = tmp_path / 'sources'
    sources.mkdir()
    source = sources / 'app.json'
    make_app(source)
    out = tmp_path / 'out'
    run = cli(sources if batch else source, out, '--final-project-check', '--json', '--dry-run')
    payload = json.loads(run.stdout)
    check = payload['results']['app']['final_project_check'] if batch else payload['final_project_check']
    assert run.returncode != 0 and payload['status'] == 'error' and check['status'] == 'not_run'
    assert check['structure']['reason'] == 'dry_run' and not out.exists()


@pytest.mark.parametrize('option', [('--deploy', 'workspace'), ('--workspace', 'workspace'),
    ('--output-format', 'fabric'), ('--batch-config', 'config.json'), ('--assess',),
    ('--plugins', 'x.Y'), ('--skip-extraction',), ('--config', 'config.json'),
    ('--force-deployment',), ('--incremental', 'x')])
def test_unsupported_modes_rejected_before_writes(tmp_path, option):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    make_app(source)
    run = cli(source, out, '--final-project-check', *option)
    assert run.returncode != 0 and '--final-project-check' in run.stderr
    assert not out.exists()


def test_early_failure_and_existing_project_are_not_run(tmp_path):
    out = tmp_path / 'out'
    run = cli(tmp_path / 'missing.json', out, '--final-project-check', '--json')
    assert run.returncode != 0 and json.loads(run.stdout)['final_project_check']['status'] == 'not_run'
    source = tmp_path / 'app.json'
    make_app(source)
    existing = out / 'app'
    existing.mkdir(parents=True)
    marker = existing / 'keep.txt'
    marker.write_text('keep', encoding='utf-8')
    run = cli(source, out, '--final-project-check', '--json')
    assert run.returncode != 0 and json.loads(run.stdout)['final_project_check']['structure']['reason'] == 'project_already_exists'
    assert marker.read_text(encoding='utf-8') == 'keep'


def test_guard_early_failure_keeps_json_diagnostic(monkeypatch, capsys, mocked_pipeline):
    source, out = mocked_pipeline
    monkeypatch.setattr('powerbi_import.openability_guard.ensure_openable',
                        lambda *a, **k: {'openable': False})
    code, payload = in_process(monkeypatch, capsys, source, out, '--json', '--final-project-check', '--no-compare')
    assert code == 4 and payload['ensure_open']['openable'] is False
    assert payload['final_project_check']['status'] == 'not_run'


@pytest.mark.parametrize('option', [('--qa',), ('--batch-recursive',), ('--skip-extraction',),
                                   ('--deploy', 'workspace'), ('--plugins', 'x.Y')])
def test_batch_unsupported_options_rejected(tmp_path, option):
    sources = tmp_path / 'sources'
    sources.mkdir()
    make_app(sources / 'app.json')
    out = tmp_path / 'out'
    run = cli(sources, out, '--final-project-check', *option)
    assert run.returncode != 0 and '--final-project-check' in run.stderr and not out.exists()


def test_batch_duplicates_and_nested_output_are_rejected(tmp_path):
    sources = tmp_path / 'sources'
    sources.mkdir()
    make_app(sources / 'app.json')
    (sources / 'app.qvf').write_bytes(b'invalid')
    run = cli(sources, tmp_path / 'out', '--final-project-check', '--json')
    assert run.returncode != 0 and json.loads(run.stdout)['error'] == 'duplicate_batch_input'
    run = cli(sources, sources / 'out', '--final-project-check')
    assert run.returncode != 0 and 'output outside' in run.stderr


def test_text_and_default_do_not_implicitly_check(monkeypatch, capsys, mocked_pipeline):
    source, out = mocked_pipeline
    with patch.object(migrate, '_run_final_project_check', side_effect=AssertionError('unexpected')):
        code, text = in_process(monkeypatch, capsys, source, out, '--no-ensure-open', '--no-compare')
    assert code == 0 and 'Final project check' not in text
    out2 = source.parent / 'out2'
    code, text = in_process(monkeypatch, capsys, source, out2, '--final-project-check', '--no-ensure-open', '--no-compare')
    assert code == 0 and 'Final project check: passed' in text


def test_default_generation_does_not_create_final_context(monkeypatch, tmp_path):
    class Importer:
        def __init__(self):
            pass
        def import_all(self, **kwargs):
            generated(kwargs['output_dir'], kwargs['report_name'])
    monkeypatch.setattr('powerbi_import.import_to_powerbi.PowerBIImporter', Importer)
    monkeypatch.setattr(migrate, '_stats', migrate.MigrationStats())
    token = migrate._final_check_context.set(None)
    try:
        assert migrate.run_generation(report_name='app', output_dir=str(tmp_path)) is True
        assert migrate._final_check_context.get() is None
    finally:
        migrate._final_check_context.reset(token)


def test_independent_of_evidence_readiness(tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    make_app(source)
    run = cli(source, out, '--final-project-check', '--evidence-manifest', '--evidence-verify',
              '--json', '--no-ensure-open', '--no-compare')
    payload = json.loads(run.stdout)
    assert run.returncode == 0, (payload, run.stderr)
    assert payload['final_project_check']['status'] == 'passed'
    assert all(not value['ready'] for value in payload['readiness'].values())
    assert all(not value['ready'] for value in payload['readiness_verified'].values())


def test_batch_with_evidence_keeps_separate_results(tmp_path):
    sources, out = tmp_path / 'sources', tmp_path / 'out'
    sources.mkdir()
    make_app(sources / 'app.json')
    run = cli(sources, out, '--final-project-check', '--evidence-manifest', '--json', '--no-ensure-open')
    payload = json.loads(run.stdout)
    assert run.returncode == 0, (payload, run.stderr)
    result = payload['results']['app']
    assert result['final_project_check']['status'] == 'passed'
    assert result['evidence_manifest'] and all(not item['ready'] for item in result['readiness'].values())