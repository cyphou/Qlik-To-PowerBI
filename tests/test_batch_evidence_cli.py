"""Opt-in batch evidence: real synthetic inputs and fail-closed paths."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import migrate
from powerbi_import.evidence import EvidenceManifest

ROOT = Path(__file__).resolve().parents[1]


def make_app(path, table, column):
    path.write_text(json.dumps({
        'qTitle': table,
        'datasources': [{'connectionType': 'csv', 'connectionString': table + '.csv',
                         'tableName': table, 'columns': [{'name': column, 'dataType': 'text'}]}],
    }), encoding='utf-8')


def invoke(batch, out, *options):
    return subprocess.run([sys.executable, str(ROOT / 'migrate.py'), '--batch', str(batch),
                           '--output-dir', str(out), '--evidence-manifest', '--json', *options],
                          cwd=ROOT, capture_output=True, text=True, encoding='utf-8')


def records(result):
    return {entry['step']: entry['status'] for entry in result['evidence']['records']}


@pytest.mark.parametrize('workers', [1, 2])
def test_real_batch_has_separate_intermediates_and_manifests(tmp_path, workers):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    make_app(batch / 'two.json', 'TableBeta', 'OnlyBeta')
    run = invoke(batch, out, '--workers', str(workers), '--no-ensure-open')
    assert run.returncode == 0, (run.stdout, run.stderr)
    results = json.loads(run.stdout)['results']
    assert set(results) == {'one', 'two'}
    assert len({r['evidence']['input_id'] for r in results.values()}) == 2
    for name, result in results.items():
        assert result['success'] and records(result)['generation'] == 'passed'
        assert records(result)['static_validation'] == 'not_run'
        assert records(result)['guard'] == 'not_run'
        assert all(not x['ready'] for x in result['readiness'].values())
        assert EvidenceManifest.from_json((out / result['evidence_manifest']).read_text(encoding='utf-8')).to_dict() == result['evidence']
        assert not result['evidence']['artifacts']
        assert all(r['reference'] is None for r in result['evidence']['records'])
        assert str(tmp_path) not in json.dumps(result['evidence'])
        tables = '\n'.join(p.read_text(encoding='utf-8') for p in (out / name).rglob('*.tmdl'))
        assert ('OnlyAlpha' in tables) == (name == 'one')
        assert ('OnlyBeta' in tables) == (name == 'two')


def test_real_failed_extraction_isolated_and_not_bypassed(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    (batch / 'bad.json').write_text('{not json', encoding='utf-8')
    make_app(batch / 'good.json', 'GoodTable', 'OnlyGood')
    run = invoke(batch, out, '--workers', '2', '--no-ensure-open')
    assert run.returncode != 0
    results = json.loads(run.stdout)['results']
    assert not results['bad']['success'] and results['good']['success']
    assert records(results['bad'])['generation'] == 'not_run'
    assert records(results['good'])['generation'] == 'passed'
    assert len(list(out.glob('evidence-*.json'))) == 2


def test_real_generation_failure_is_not_reported_as_success(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    (batch / 'empty.json').write_text('{}', encoding='utf-8')
    run = invoke(batch, out, '--no-ensure-open')
    result = json.loads(run.stdout)['results']['empty']
    assert run.returncode != 0 and not result['success']
    assert records(result)['generation'] == 'failed'
    assert records(result)['guard'] == 'not_run'
    assert (out / result['evidence_manifest']).is_file()


def test_dry_run_is_preview_no_write_or_generation(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    (batch / 'bad.json').write_text('{invalid', encoding='utf-8')
    run = invoke(batch, out, '--dry-run', '--workers', '2')
    assert run.returncode != 0
    results = json.loads(run.stdout)['results']
    assert not out.exists()
    assert results['one']['success'] and results['one']['dry_run']
    assert not results['bad']['success'] and results['bad']['error'] == 'extraction'
    assert all(r['evidence_manifest'] is None for r in results.values())
    assert all(set(records(r).values()) == {'not_run'} for r in results.values())


def test_existing_project_is_not_reused(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    (out / 'one').mkdir(parents=True)
    marker = out / 'one' / 'untouched.txt'
    marker.write_text('old', encoding='utf-8')
    run = invoke(batch, out, '--no-ensure-open')
    result = json.loads(run.stdout)['results']['one']
    assert run.returncode != 0 and result['error'] == 'project_already_exists'
    assert records(result)['generation'] == 'not_run' and marker.read_text() == 'old'


def test_duplicate_stems_fail_before_running(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    (batch / 'one.qvf').write_bytes(b'bad')
    run = invoke(batch, out)
    result = json.loads(run.stdout)
    assert run.returncode != 0 and result['error'] == 'duplicate_batch_input'
    assert result['results'] == {} and not out.exists()


@pytest.mark.parametrize('option', ['--skip-extraction', '--batch-recursive', '--force-deployment',
                                    '--qa', '--validate', '--post-check', '--paginated'])
def test_unsafe_variants_are_rejected(tmp_path, option):
    batch = tmp_path / 'sources'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    run = invoke(batch, tmp_path / 'out', option)
    assert run.returncode != 0 and ('rejects' in run.stderr or 'does not support' in run.stderr)
    assert not (tmp_path / 'out').exists()


def test_output_inside_input_is_rejected(tmp_path):
    batch = tmp_path / 'sources'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    run = invoke(batch, batch / 'output')
    assert run.returncode != 0 and 'output outside' in run.stderr
    assert not (batch / 'output').exists()


def test_ambiguous_json_abbreviation_is_rejected(tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), '--batch', str(batch),
                          '--output-dir', str(out), '--evidence-manifest', '--jso', '--dry-run'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    assert run.returncode != 0 and 'ambiguous option' in run.stderr
    assert not out.exists()


def test_gate_failure_is_not_overridden(monkeypatch, capsys, tmp_path):
    batch = tmp_path / 'sources'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(batch), '--output-dir', str(tmp_path / 'out'),
                                     '--evidence-manifest', '--json', '--gate', 'prod', '--no-ensure-open'])
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    monkeypatch.setattr(migrate, 'run_generation', lambda **k: True)
    monkeypatch.setattr(migrate, 'run_migration_report', lambda **k: None)
    monkeypatch.setattr(migrate, '_evaluate_quality_gate', lambda **k: {'passed': False})
    assert migrate.main() != 0
    result = json.loads(capsys.readouterr().out)['results']['one']
    assert not result['success'] and result['quality_gate']['passed'] is False
    assert records(result)['generation'] == 'passed'


def test_manifest_write_failure_fails_batch_and_preserves_input(tmp_path):
    batch = tmp_path / 'sources'
    batch.mkdir()
    make_app(batch / 'one.json', 'TableAlpha', 'OnlyAlpha')
    out = tmp_path / 'occupied'
    out.write_text('keep', encoding='utf-8')
    run = invoke(batch, out, '--no-ensure-open')
    result = json.loads(run.stdout)['results']['one']
    assert run.returncode != 0 and not result['success']
    assert result['evidence_error'] == 'manifest_write_failed'
    assert result['evidence_manifest'] is None and out.read_text() == 'keep'


def test_guard_failure_and_unexpected_generation_are_isolated(monkeypatch, capsys, tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    for name in ('one', 'two'):
        make_app(batch / (name + '.json'), name, name)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(batch), '--output-dir', str(out),
                                     '--evidence-manifest', '--json', '--workers', '2'])
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    def generation(report_name, **kwargs):
        if report_name == 'one':
            raise RuntimeError('private exception')
        return True
    monkeypatch.setattr(migrate, 'run_generation', generation)
    from powerbi_import import openability_guard
    monkeypatch.setattr(openability_guard, 'ensure_openable', lambda *a, **k: {'openable': False})
    assert migrate.main() != 0
    results = json.loads(capsys.readouterr().out)['results']
    assert records(results['one'])['generation'] == 'error'
    assert records(results['one'])['guard'] == 'not_run'
    assert records(results['two'])['generation'] == 'passed'
    assert records(results['two'])['guard'] == 'failed'
    assert not any(r['success'] for r in results.values())
    assert 'private exception' not in json.dumps(results)
    assert migrate._evidence_context.get() is None


def test_write_failure_for_one_app_does_not_hide_other_result(monkeypatch, capsys, tmp_path):
    batch, out = tmp_path / 'sources', tmp_path / 'out'
    batch.mkdir()
    for name in ('one', 'two'):
        make_app(batch / (name + '.json'), name, name)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(batch), '--output-dir', str(out),
                                     '--evidence-manifest', '--json', '--workers', '2', '--no-ensure-open'])
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    monkeypatch.setattr(migrate, 'run_generation', lambda **k: True)
    monkeypatch.setattr(migrate, 'run_migration_report', lambda **k: None)
    finish = migrate._finish_evidence
    count = 0
    import threading
    lock = threading.Lock()
    def finish_one_failure(state):
        nonlocal count
        with lock:
            count += 1
            fail = count == 1
        if fail:
            raise OSError('private')
        return finish(state)
    monkeypatch.setattr(migrate, '_finish_evidence', finish_one_failure)
    assert migrate.main() != 0
    results = list(json.loads(capsys.readouterr().out)['results'].values())
    assert sum(r['success'] for r in results) == 1
    failed = next(r for r in results if not r['success'])
    succeeded = next(r for r in results if r['success'])
    assert failed['evidence_error'] == 'manifest_write_failed'
    assert failed['evidence_manifest'] is None
    assert (out / succeeded['evidence_manifest']).is_file()
    assert migrate._evidence_context.get() is None
