"""Opt-in evidence is based on observed CLI outcomes, not promotion assumptions."""
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import migrate
from powerbi_import.evidence import EvidenceManifest
from powerbi_import.validator import ArtifactValidator

ROOT = Path(__file__).resolve().parents[1]


def invoke(monkeypatch, capsys, tmp_path, extra=(), generation=True, validation=None):
    out = tmp_path / 'output'
    args = ['migrate.py', str(tmp_path / 'private-client.json'), '--output-dir', str(out),
            '--skip-extraction', '--no-ensure-open', '--evidence-manifest', '--json', *extra]
    monkeypatch.setattr(sys, 'argv', args)
    validation = validation or {'valid': True, 'errors': [], 'warnings': [], 'files_checked': 2}
    with patch.object(migrate, 'run_generation', return_value=generation), \
         patch.object(migrate, 'run_migration_report', return_value=None), \
         patch.object(ArtifactValidator, 'validate_project', return_value=validation), \
         patch.object(ArtifactValidator, 'post_check', return_value={'valid': True, 'checks': {}}):
        code = migrate.main()
    return code, json.loads(capsys.readouterr().out), out


def statuses(result):
    return {r['step']: r['status'] for r in result['evidence']['records']}


def test_success_manifest_is_strict_private_and_readiness_blocked(monkeypatch, capsys, tmp_path):
    code, result, out = invoke(monkeypatch, capsys, tmp_path)
    assert code == 0
    path = out / result['evidence_manifest']
    data = path.read_text(encoding='utf-8')
    assert EvidenceManifest.from_json(data).to_dict() == result['evidence']
    assert 'private-client' not in data and str(tmp_path) not in data
    assert statuses(result)['generation'] == 'passed'
    assert statuses(result)['static_validation'] == 'passed'
    assert statuses(result)['guard'] == 'not_run'
    assert all(statuses(result)[step] == 'not_run' for step in
               ('desktop_open', 'refresh', 'semantic_execution', 'value_parity', 'visual_parity', 'deployment'))
    assert not result['evidence']['artifacts']
    assert all(record['reference'] is None for record in result['evidence']['records'])
    assert all(not readiness['ready'] for readiness in result['readiness'].values())


def test_generation_failure_does_not_invent_validation(monkeypatch, capsys, tmp_path):
    code, result, out = invoke(monkeypatch, capsys, tmp_path, generation=False)
    assert code != 0 and result['status'] == 'error'
    assert statuses(result)['generation'] == 'failed'
    assert statuses(result)['static_validation'] == 'not_run'
    assert (out / result['evidence_manifest']).is_file()


def test_validation_failure_is_observed(monkeypatch, capsys, tmp_path):
    code, result, _ = invoke(monkeypatch, capsys, tmp_path,
                             validation={'valid': False, 'errors': ['private-client'], 'warnings': []})
    assert code != 0
    assert statuses(result)['static_validation'] == 'failed'
    assert 'private-client' not in json.dumps(result['evidence'])


def test_validation_with_no_checked_files_is_inconclusive(monkeypatch, capsys, tmp_path):
    _, result, _ = invoke(monkeypatch, capsys, tmp_path,
                          validation={'valid': True, 'files_checked': 0})
    assert statuses(result)['static_validation'] == 'error'


@pytest.mark.parametrize('which', ['generation', 'validation'])
def test_unexpected_error_is_recorded_without_exception_text(monkeypatch, capsys, tmp_path, which):
    out = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(tmp_path / 'secret.json'),
                                     '--output-dir', str(out), '--skip-extraction',
                                     '--no-ensure-open', '--evidence-manifest', '--json'])
    generation = RuntimeError('private generation error') if which == 'generation' else None
    validation = RuntimeError('private validation error') if which == 'validation' else None
    with patch.object(migrate, 'run_generation', return_value=True, side_effect=generation), \
         patch.object(ArtifactValidator, 'validate_project', side_effect=validation), \
         patch.object(ArtifactValidator, 'post_check', return_value={'valid': True, 'checks': {}}), \
         patch.object(migrate, 'run_migration_report', return_value=None):
        code = migrate.main()
    result = json.loads(capsys.readouterr().out)
    assert code != 0
    assert statuses(result)['generation' if which == 'generation' else 'static_validation'] == 'error'
    assert 'private' not in json.dumps(result['evidence'])
    assert (out / result['evidence_manifest']).is_file()


def test_qa_partial_steps_do_not_become_a_pass(monkeypatch, capsys, tmp_path):
    from powerbi_import import qa_pipeline
    with patch.object(qa_pipeline, 'run_qa_pipeline', return_value={
        'overall_status': 'pass', 'steps': {'validation': {'status': 'error'}}}):
        _, result, _ = invoke(monkeypatch, capsys, tmp_path, extra=['--qa'])
    assert statuses(result)['qa'] == 'error'


@pytest.mark.parametrize(('validation_status', 'expected'), [('pass', 'passed'), ('fail', 'failed')])
def test_qa_uses_individual_step_results(monkeypatch, capsys, tmp_path, validation_status, expected):
    from powerbi_import import qa_pipeline
    steps = {name: {'status': 'pass'} for name in ('validation', 'autofix', 'governance', 'comparison')}
    steps['validation'] = {'status': validation_status, 'files_checked': 2}
    with patch.object(qa_pipeline, 'run_qa_pipeline', return_value={'overall_status': 'pass', 'steps': steps}):
        _, result, _ = invoke(monkeypatch, capsys, tmp_path, extra=['--qa'])
    assert statuses(result)['qa'] == expected


def test_multiple_runs_do_not_overwrite_evidence(monkeypatch, capsys, tmp_path):
    _, first, out = invoke(monkeypatch, capsys, tmp_path)
    _, second, _ = invoke(monkeypatch, capsys, tmp_path)
    assert first['evidence_manifest'] != second['evidence_manifest']
    assert (out / first['evidence_manifest']).is_file()
    assert (out / second['evidence_manifest']).is_file()


def test_guard_failure_writes_manifest_before_early_return(monkeypatch, capsys, tmp_path):
    from powerbi_import import openability_guard
    out = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(tmp_path / 'secret.json'),
                                     '--output-dir', str(out), '--skip-extraction',
                                     '--evidence-manifest', '--json'])
    with patch.object(migrate, 'run_generation', return_value=True), \
         patch.object(ArtifactValidator, 'validate_project', return_value={
             'valid': True, 'files_checked': 1}), \
         patch.object(ArtifactValidator, 'post_check', return_value={'valid': True, 'checks': {}}), \
         patch.object(migrate, 'run_migration_report', return_value=None), \
         patch.object(openability_guard, 'ensure_openable', return_value={'openable': False}):
        code = migrate.main()
    result = json.loads(capsys.readouterr().out)
    assert code != 0 and statuses(result)['guard'] == 'failed'
    assert statuses(result)['desktop_open'] == 'not_run'
    assert (out / result['evidence_manifest']).is_file()


def test_abbreviated_option_also_writes_manifest(tmp_path):
    out = tmp_path / 'out'
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(tmp_path / 'missing.qvf'),
                          '--output-dir', str(out), '--evidence-m', '--json'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    result = json.loads(run.stdout)
    assert run.returncode != 0 and (out / result['evidence_manifest']).is_file()


def test_dry_run_does_not_write_manifest(monkeypatch, capsys, tmp_path):
    code, result, out = invoke(monkeypatch, capsys, tmp_path, extra=['--dry-run'])
    assert code == 0 and result['evidence_manifest'] is None
    assert not out.exists()
    assert all(status == 'not_run' for status in statuses(result).values())


def test_absent_option_preserves_legacy_cli_output(tmp_path):
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(tmp_path / 'missing.qvf'),
                          '--output-dir', str(tmp_path / 'out')], cwd=ROOT, capture_output=True, text=True)
    assert run.returncode != 0
    assert not list(tmp_path.rglob('evidence-*.json'))


def test_missing_source_cli_json_writes_manifest(tmp_path):
    out = tmp_path / 'out'
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(tmp_path / 'secret.qvf'),
                          '--output-dir', str(out), '--evidence-manifest', '--json'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    assert run.returncode != 0
    result = json.loads(run.stdout)
    assert all(status == 'not_run' for status in statuses(result).values())
    assert EvidenceManifest.from_json((out / result['evidence_manifest']).read_text(encoding='utf-8'))
    assert 'secret.qvf' not in run.stdout


def test_write_error_is_reported_as_json(monkeypatch, capsys, tmp_path):
    out = tmp_path / 'occupied'
    out.write_text('existing')
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(tmp_path / 'missing.qvf'), '--output-dir', str(out),
                                     '--evidence-manifest', '--json'])
    assert migrate.main() != 0
    result = json.loads(capsys.readouterr().out)
    assert result['evidence_error'] == 'manifest_write_failed'
    assert out.read_text() == 'existing'


def test_batch_config_is_rejected_without_writing(tmp_path):
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), '--batch-config', str(tmp_path / 'config.json'),
                          '--evidence-manifest'], cwd=ROOT, capture_output=True, text=True)
    assert run.returncode != 0 and 'directory batch' in run.stderr
    assert not list(tmp_path.rglob('evidence-*.json'))
