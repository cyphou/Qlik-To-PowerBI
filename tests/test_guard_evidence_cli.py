"""Guard return observations are not proof of final project or promotion."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import migrate
from powerbi_import.evidence import EvidenceManifest
from powerbi_import.evidence_integrity import verify_referenced_artifacts
from powerbi_import.validator import ArtifactValidator

ROOT = Path(__file__).resolve().parents[1]


def run_single(monkeypatch, capsys, tmp_path, result, *options):
    out = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(tmp_path / 'SecretClient.json'),
        '--output-dir', str(out), '--skip-extraction', '--evidence-manifest', '--json', *options])
    with patch.object(migrate, 'run_generation', return_value=True), \
         patch.object(migrate, 'run_migration_report', return_value=None), \
         patch.object(ArtifactValidator, 'validate_project', return_value={'valid': True, 'files_checked': 1}), \
         patch.object(ArtifactValidator, 'post_check', return_value={'valid': True, 'checks': {}}), \
         patch('powerbi_import.openability.check_openability', return_value=SimpleNamespace(
             openable=True, to_dict=lambda: {'openable': True})), \
         patch('powerbi_import.openability_guard.ensure_openable', side_effect=result if isinstance(result, Exception) else None,
               return_value=None if isinstance(result, Exception) else result):
        code = migrate.main()
    return code, json.loads(capsys.readouterr().out), out


def record(result, step):
    return next(r for r in result['evidence']['records'] if r['step'] == step)


@pytest.mark.parametrize(('value', 'status'), [(True, 'passed'), (False, 'failed')])
def test_guard_observation_is_private_scoped_and_hashed(monkeypatch, capsys, tmp_path, value, status):
    code, result, out = run_single(monkeypatch, capsys, tmp_path,
        {'openable': value, 'sensitive': 'SecretClient', 'path': str(tmp_path)}, '--evidence-verify')
    assert (code == 0) == value
    manifest = EvidenceManifest.from_json((out / result['evidence_manifest']).read_text(encoding='utf-8'))
    guard = record(result, 'guard')
    assert guard['status'] == status and guard['reference']
    assert all(record(result, step)['reference'] is None for step in
               ('generation', 'static_validation', 'qa', 'desktop_open', 'refresh'))
    artifact = next(a for a in manifest.artifacts if a.path == guard['reference'])
    content = (out / artifact.path).read_bytes()
    observation = json.loads(content)
    assert observation == {'schema_version': '1.0', 'input_id': manifest.input_id,
        'kind': 'guard_return_observation', 'step': 'guard', 'status': status,
        'reason': guard['reason'],
        'scope': 'return_value_only_not_final_project_or_desktop_validation'}
    assert artifact.sha256 == hashlib.sha256(content).hexdigest()
    assert verify_referenced_artifacts(manifest, out.absolute())[0].verified
    assert 'SecretClient' not in content.decode() and str(tmp_path) not in content.decode()
    assert 'SecretClient' not in manifest.to_json() and str(tmp_path) not in manifest.to_json()
    if os.name != 'nt':
        assert (out / artifact.path).stat().st_mode & 0o077 == 0
    assert all(not x['ready'] for x in result['readiness'].values())
    assert all(not x['ready'] for x in result['readiness_verified'].values())


@pytest.mark.parametrize('guard_result', [{}, {'openable': 'yes'}, RuntimeError('SecretClient')])
def test_inconclusive_or_error_does_not_create_observation(monkeypatch, capsys, tmp_path, guard_result):
    _, result, out = run_single(monkeypatch, capsys, tmp_path, guard_result, '--evidence-verify')
    assert record(result, 'guard')['status'] == 'error'
    assert record(result, 'guard')['reference'] is None
    assert not list(out.glob('guard-observation-*.json'))


def test_tampering_is_detected_by_opt_in_and_does_not_promote(monkeypatch, capsys, tmp_path):
    original = migrate._write_guard_observation
    def tamper(state):
        artifact = original(state)
        (Path(state['output_dir']) / artifact[0]).write_bytes(b'tampered')
        return artifact
    monkeypatch.setattr(migrate, '_write_guard_observation', tamper)
    _, result, _ = run_single(monkeypatch, capsys, tmp_path, {'openable': True}, '--evidence-verify')
    for env in result['readiness_verified'].values():
        check = next(c for c in env['checks'] if c['step'] == 'guard')
        assert not check['acceptable'] and check['reason'] == 'digest_mismatch'
        assert not env['ready']
    assert next(c for c in result['readiness']['dev']['checks'] if c['step'] == 'guard')['acceptable']


def test_dry_run_and_absent_opt_in_do_not_write_guard(monkeypatch, capsys, tmp_path):
    _, result, out = run_single(monkeypatch, capsys, tmp_path, {'openable': True}, '--dry-run', '--evidence-verify')
    assert not out.exists() and result['evidence_manifest'] is None
    assert record(result, 'guard')['reference'] is None
    assert all(not r['ready'] for r in result['readiness_verified'].values())
    _, result, out = run_single(monkeypatch, capsys, tmp_path, {'openable': True})
    assert 'readiness_verified' not in result and list(out.glob('guard-observation-*.json'))


def test_guard_collision_and_manifest_collision_do_not_overwrite(monkeypatch, capsys, tmp_path):
    class FixedId:
        hex = 'a' * 32
    monkeypatch.setattr(migrate.uuid, 'uuid4', lambda: FixedId())
    out = tmp_path / 'out'
    out.mkdir()
    guard = out / ('guard-observation-' + FixedId.hex + '.json')
    manifest = out / ('evidence-' + FixedId.hex + '.json')
    guard.write_text('keep guard')
    code, result, _ = run_single(monkeypatch, capsys, tmp_path, {'openable': True})
    assert code != 0 and result['evidence_error'] == 'manifest_write_failed'
    assert guard.read_text() == 'keep guard' and not manifest.exists()
    guard.unlink()
    manifest.write_text('keep manifest')
    code, result, _ = run_single(monkeypatch, capsys, tmp_path, {'openable': True})
    assert code != 0 and result['evidence_error'] == 'manifest_write_failed'
    assert manifest.read_text() == 'keep manifest' and not guard.exists()


def test_observation_write_failure_does_not_publish_manifest(monkeypatch, capsys, tmp_path):
    real_open = migrate.os.open
    def fail(path, flags, *args, **kwargs):
        if 'guard-observation-' in str(path):
            raise OSError('SecretClient')
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(migrate.os, 'open', fail)
    code, result, out = run_single(monkeypatch, capsys, tmp_path, {'openable': True}, '--evidence-verify')
    assert code != 0 and result['evidence_error'] == 'manifest_write_failed'
    assert 'SecretClient' not in json.dumps(result) and not list(out.glob('evidence-*.json'))


def test_observation_uses_exclusive_private_creation_and_cleans_partial_write(monkeypatch, tmp_path):
    state = {'input_id': 'a' * 32, 'output_dir': str(tmp_path),
             'observations': {'guard': ('passed', 'guard_returned_openable')}}
    real_open, real_fdopen = os.open, os.fdopen
    calls = []
    def checked_open(path, flags, mode=0o777, *args, **kwargs):
        calls.append((flags, mode))
        return real_open(path, flags, mode, *args, **kwargs)
    class BrokenStream:
        def __init__(self, fd, mode):
            self.stream = real_fdopen(fd, mode)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def write(self, content):
            self.stream.write(content[:10])
            raise OSError('private')
    monkeypatch.setattr(migrate.os, 'open', checked_open)
    monkeypatch.setattr(migrate.os, 'fdopen', BrokenStream)
    with pytest.raises(OSError):
        migrate._write_guard_observation(state)
    assert len(calls) == 1 and calls[0][1] == 0o600
    assert calls[0][0] & os.O_CREAT and calls[0][0] & os.O_EXCL
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('workers', [1, 2])
def test_batch_observations_are_isolated(monkeypatch, capsys, tmp_path, workers):
    source, out = tmp_path / 'input', tmp_path / 'out'
    source.mkdir()
    for name in ('one', 'two'):
        (source / (name + '.json')).write_text('{}', encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(source), '--output-dir', str(out),
        '--evidence-manifest', '--evidence-verify', '--json', '--workers', str(workers)])
    monkeypatch.setattr(migrate, 'run_extraction', lambda *a, **k: True)
    monkeypatch.setattr(migrate, 'run_generation', lambda **k: True)
    monkeypatch.setattr(migrate, 'run_migration_report', lambda **k: None)
    monkeypatch.setattr('powerbi_import.openability.check_openability', lambda *a, **k: SimpleNamespace(openable=True))
    monkeypatch.setattr('powerbi_import.openability_guard.ensure_openable', lambda path, **k: {
        'openable': path.endswith('one'), 'secret': 'SecretClient'})
    assert migrate.main() != 0
    results = json.loads(capsys.readouterr().out)['results']
    assert results['one']['success'] and not results['two']['success']
    assert record(results['one'], 'guard')['status'] == 'passed'
    assert record(results['two'], 'guard')['status'] == 'failed'
    assert record(results['one'], 'guard')['reference'] != record(results['two'], 'guard')['reference']
    for result in results.values():
        observation = json.loads((out / record(result, 'guard')['reference']).read_text(encoding='utf-8'))
        assert observation['input_id'] == result['evidence']['input_id']
        assert 'SecretClient' not in json.dumps(observation)
        assert all(not x['ready'] for x in result['readiness_verified'].values())
    assert migrate._evidence_context.get() is None


def test_verify_requires_manifest_without_side_effects(tmp_path):
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(tmp_path / 'missing.json'),
                          '--output-dir', str(tmp_path / 'out'), '--evidence-verify'],
                         cwd=ROOT, capture_output=True, text=True)
    assert run.returncode != 0 and 'requires --evidence-manifest' in run.stderr
    assert not (tmp_path / 'out').exists()


def test_real_migration_observes_guard_without_native_runtime(tmp_path):
    source, out = tmp_path / 'client.json', tmp_path / 'out'
    source.write_text(json.dumps({'qTitle': 'SecretClient', 'datasources': [{
        'connectionType': 'csv', 'connectionString': 'SecretPath.csv',
        'tableName': 'SecretTable', 'columns': [{'name': 'SecretColumn', 'dataType': 'text'}],
    }]}), encoding='utf-8')
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source),
        '--output-dir', str(out), '--evidence-manifest', '--evidence-verify',
        '--conversion-diagnostics', '--json'], cwd=ROOT, capture_output=True,
        text=True, encoding='utf-8')
    result = json.loads(run.stdout)
    assert run.returncode == 0, (run.stdout, run.stderr)
    guard = record(result, 'guard')
    assert guard['status'] == 'passed' and guard['reference']
    manifest = EvidenceManifest.from_json((out / result['evidence_manifest']).read_text(encoding='utf-8'))
    assert len(manifest.artifacts) == 2
    assert verify_referenced_artifacts(manifest, out.absolute())[0].verified
    content = (out / guard['reference']).read_text(encoding='utf-8')
    assert not any(secret in content for secret in ('SecretClient', 'SecretPath', 'SecretTable', 'SecretColumn', str(tmp_path)))
    assert record(result, 'desktop_open')['status'] == 'not_run'
    assert all(not x['ready'] for x in result['readiness_verified'].values())