"""Opt-in scanner persistence: isolated extraction, privacy and failure handling."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import migrate
from powerbi_import.evidence import EvidenceManifest
from powerbi_import.validator import ArtifactValidator

ROOT = Path(__file__).resolve().parents[1]


def app(path, expression):
    path.write_text(json.dumps({
        'qTitle': 'SensitiveCustomer',
        'datasources': [{'connectionType': 'csv', 'connectionString': 'SecretPath.csv',
                         'tableName': 'SensitiveCustomer', 'columns': [{'name': 'SecretColumn'}]}],
        'measures': [{'name': 'SecretMeasure', 'expression': expression}],
    }), encoding='utf-8')


def single(monkeypatch, capsys, source, out, *options):
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--output-dir', str(out),
                                     '--evidence-manifest', '--conversion-diagnostics',
                                     '--json', '--no-ensure-open', *options])
    with patch.object(migrate, 'run_generation', return_value=True), \
            patch.object(migrate, 'run_migration_report', return_value=None), \
            patch.object(ArtifactValidator, 'validate_project', return_value={'valid': True, 'files_checked': 1}), \
            patch.object(ArtifactValidator, 'post_check', return_value={'valid': True, 'checks': {}}):
        code = migrate.main()
    return code, json.loads(capsys.readouterr().out)


def batch(source, out, *options):
    return subprocess.run([sys.executable, str(ROOT / 'migrate.py'), '--batch', str(source),
                           '--output-dir', str(out), '--evidence-manifest',
                           '--conversion-diagnostics', '--json', '--no-ensure-open', *options],
                          cwd=ROOT, capture_output=True, text=True, encoding='utf-8')


def assert_scan(out, result, feature):
    status = result['conversion_diagnostics']
    assert status['status'] == 'partial' and status['reason'] == 'lexical_scan'
    path = out / status['artifact']
    contents = path.read_bytes()
    scan = json.loads(contents)
    assert scan['scan_status'] == 'partial'
    assert feature in {d['feature'] for d in scan['diagnostics']}
    assert set(scan['checks'].values()) == {'not_run'}
    manifest_bytes = (out / result['evidence_manifest']).read_bytes()
    manifest = EvidenceManifest.from_json(manifest_bytes.decode('utf-8'))
    assert manifest.to_dict() == result['evidence']
    assert manifest.artifacts[0].path == path.name
    assert manifest.artifacts[0].sha256 == hashlib.sha256(contents).hexdigest()
    assert 'conversion_scan_partial' in manifest.limitations
    for secret in ('SensitiveCustomer', 'SecretColumn', 'SecretMeasure', 'SecretPath', 'PrivateValue', str(out.parent)):
        assert secret not in contents.decode('utf-8')
        assert secret not in manifest_bytes.decode('utf-8')
    if os.name != 'nt':
        assert path.stat().st_mode & 0o077 == 0
    return scan


def test_single_real_extraction_isolated_and_persisted(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'private-app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    dirs = []
    real_scan = migrate._scan_conversion_diagnostics
    def scan():
        dirs.append(Path(migrate._intermediate_dir()))
        assert (dirs[-1] / 'measures.json').exists()
        real_scan()
    monkeypatch.setattr(migrate, '_scan_conversion_diagnostics', scan)
    code, result = single(monkeypatch, capsys, source, out)
    assert code == 0
    assert_scan(out, result, 'skew')
    assert not dirs[0].exists()
    assert migrate._evidence_context.get() is None


def test_single_real_generation_uses_isolated_extraction(tmp_path):
    source, out = tmp_path / 'real.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source),
                          '--output-dir', str(out), '--evidence-manifest', '--conversion-diagnostics',
                          '--json', '--no-ensure-open'], cwd=ROOT, capture_output=True,
                         text=True, encoding='utf-8')
    result = json.loads(run.stdout)
    assert run.returncode == 0, (run.stdout, run.stderr)
    assert_scan(out, result, 'skew')
    models = list((out / 'real').rglob('*.tmdl'))
    assert models and any('SensitiveCustomer' in p.read_text(encoding='utf-8') for p in models)


def test_generation_failure_does_not_discard_successful_scan(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--output-dir', str(out),
                                     '--evidence-manifest', '--conversion-diagnostics', '--json',
                                     '--no-ensure-open'])
    with patch.object(migrate, 'run_generation', return_value=False):
        code = migrate.main()
    result = json.loads(capsys.readouterr().out)
    assert code != 0
    assert_scan(out, result, 'skew')
    assert next(r['status'] for r in result['evidence']['records'] if r['step'] == 'generation') == 'failed'


def test_cleanup_failure_is_reported_after_persistence(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    original = migrate.tempfile.TemporaryDirectory
    class CleanupFailure:
        def __init__(self, **kwargs):
            self.temp = original(**kwargs)
            self.name = self.temp.name
        def cleanup(self):
            self.temp.cleanup()
            raise OSError('secret cleanup exception')
    monkeypatch.setattr(migrate.tempfile, 'TemporaryDirectory', CleanupFailure)
    code, result = single(monkeypatch, capsys, source, out)
    assert code != 0 and result['cleanup_error'] == 'intermediate_directory_error'
    assert 'secret cleanup exception' not in json.dumps(result)
    assert_scan(out, result, 'skew')


@pytest.mark.parametrize('workers', [1, 2])
def test_batch_isolated_and_per_app_diagnostics(tmp_path, workers):
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    app(source / 'first.json', 'Skew(PrivateValue)')
    app(source / 'second.json', 'Hash256(PrivateValue)')
    run = batch(source, out, '--workers', str(workers))
    assert run.returncode == 0, (run.stdout, run.stderr)
    results = json.loads(run.stdout)['results']
    first = assert_scan(out, results['first'], 'skew')
    second = assert_scan(out, results['second'], 'hash256')
    assert 'hash256' not in {d['feature'] for d in first['diagnostics']}
    assert 'skew' not in {d['feature'] for d in second['diagnostics']}
    assert results['first']['conversion_diagnostics']['artifact'] != results['second']['conversion_diagnostics']['artifact']


def test_failed_extraction_not_scanned_in_batch(tmp_path):
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    app(source / 'good.json', 'Skew(PrivateValue)')
    (source / 'bad.json').write_text('{invalid', encoding='utf-8')
    run = batch(source, out, '--workers', '2')
    results = json.loads(run.stdout)['results']
    assert run.returncode != 0
    assert results['bad']['conversion_diagnostics'] == {'status': 'not_run', 'reason': 'extraction_not_completed', 'artifact': None}
    assert 'conversion_scan_not_run' in results['bad']['evidence']['limitations']
    assert not results['bad']['evidence']['artifacts']
    assert_scan(out, results['good'], 'skew')


def test_missing_or_malformed_intermediates_remain_partial(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    original = migrate.run_extraction
    def incomplete(*args, **kwargs):
        result = original(*args, **kwargs)
        folder = Path(migrate._intermediate_dir())
        (folder / 'variables.json').unlink()
        (folder / 'dimensions.json').write_text('{secret', encoding='utf-8')
        return result
    monkeypatch.setattr(migrate, 'run_extraction', incomplete)
    code, result = single(monkeypatch, capsys, source, out)
    assert code == 0
    scan = assert_scan(out, result, 'skew')
    issues = {i['file']: i['code'] for i in scan['input_issues']}
    assert issues['variables.json'] == 'missing' and issues['dimensions.json'] == 'invalid_json'


def test_scanner_exception_is_detectable_and_private(monkeypatch, capsys, tmp_path):
    import qlik_export.conversion_scanner as scanner
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    def fail(_):
        raise OSError('SensitiveCustomer PrivateValue')
    monkeypatch.setattr(scanner, 'scan_intermediate_directory', fail)
    code, result = single(monkeypatch, capsys, source, out)
    assert code != 0
    assert result['conversion_diagnostics'] == {'status': 'error', 'reason': 'scanner_error', 'artifact': None}
    assert 'conversion_scan_error' in result['evidence']['limitations']
    assert 'SensitiveCustomer' not in json.dumps(result)
    assert not list(out.glob('conversion-diagnostics-*.json'))


def test_dry_run_and_skip(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    code, result = single(monkeypatch, capsys, source, out, '--dry-run')
    assert code == 0 and not out.exists()
    assert result['conversion_diagnostics'] == {'status': 'not_run', 'reason': 'dry_run', 'artifact': None}
    assert 'conversion_scan_not_run' in result['evidence']['limitations']
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source), '--output-dir', str(out),
                          '--evidence-manifest', '--conversion-diagnostics', '--skip-extraction', '--json'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    assert run.returncode != 0 and '--skip-extraction' in run.stderr and not out.exists()


def test_collision_and_write_error_are_detectable(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    out.mkdir()
    class FixedId:
        hex = 'a' * 32
    monkeypatch.setattr(migrate.uuid, 'uuid4', lambda: FixedId())
    existing = out / ('conversion-diagnostics-' + FixedId.hex + '.json')
    existing.write_text('keep', encoding='utf-8')
    code, result = single(monkeypatch, capsys, source, out)
    assert code != 0 and result['conversion_diagnostics']['reason'] == 'diagnostics_write_failed'
    assert existing.read_text(encoding='utf-8') == 'keep'
    assert not list(out.glob('evidence-*.json'))


@pytest.mark.parametrize('failure', ['guard_error', 'guard_collision', 'manifest_collision', 'manifest_write'])
@pytest.mark.parametrize('batch_mode', [False, True])
def test_post_diagnostics_failure_rolls_back_without_overwriting(
        monkeypatch, capsys, tmp_path, failure, batch_mode):
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    app(source / 'app.json', 'Skew(PrivateValue)')
    out.mkdir()
    class FixedId:
        hex = 'b' * 32
    monkeypatch.setattr(migrate.uuid, 'uuid4', lambda: FixedId())
    diagnostic = out / ('conversion-diagnostics-' + FixedId.hex + '.json')
    guard = out / ('guard-observation-' + FixedId.hex + '.json')
    manifest = out / ('evidence-' + FixedId.hex + '.json')
    existing = guard if failure == 'guard_collision' else manifest if failure == 'manifest_collision' else None
    if existing:
        existing.write_bytes(b'preexisting')

    real_guard = migrate._write_guard_observation
    def write_guard(state):
        assert diagnostic.exists(), 'fault must occur after diagnostics were written'
        state['observations']['guard'] = ('passed', 'guard_returned_openable')
        if failure == 'guard_error':
            raise OSError('injected guard failure')
        return real_guard(state)
    monkeypatch.setattr(migrate, '_write_guard_observation', write_guard)
    if failure == 'manifest_write':
        real_open = open
        class BrokenManifest:
            def __init__(self, path, *args, **kwargs):
                self.stream = real_open(path, *args, **kwargs)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stream.close()
            def write(self, content):
                assert diagnostic.exists() and guard.exists()
                self.stream.write(content[:10])
                raise OSError('injected manifest failure')
        def fail_manifest(path, mode='r', *args, **kwargs):
            if Path(path) == manifest and mode == 'x':
                return BrokenManifest(path, mode, *args, **kwargs)
            return real_open(path, mode, *args, **kwargs)
        monkeypatch.setattr(migrate, 'open', fail_manifest, raising=False)

    if batch_mode:
        monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(source), '--output-dir', str(out),
                                         '--evidence-manifest', '--evidence-verify', '--conversion-diagnostics',
                                         '--json', '--no-ensure-open', '--workers', '1'])
        with patch.object(migrate, 'run_generation', return_value=True), \
             patch.object(migrate, 'run_migration_report', return_value=None):
            code = migrate.main()
        result = json.loads(capsys.readouterr().out)['results']['app']
        assert result['success'] is False
    else:
        code, result = single(monkeypatch, capsys, source / 'app.json', out, '--evidence-verify')
    assert code != 0 and result['evidence_error'] == 'manifest_write_failed'
    assert not diagnostic.exists()
    assert result['conversion_diagnostics'] == {
        'status': 'error', 'reason': 'evidence_write_failed', 'artifact': None}
    assert 'readiness_verified' not in result and 'evidence' not in result
    for path in (guard, manifest):
        if path == existing:
            assert path.read_bytes() == b'preexisting'
        else:
            assert not path.exists()


def test_manifest_failure_invalidates_internal_verified_readiness(tmp_path):
    state = {'input_id': 'c' * 32, 'output_dir': str(tmp_path), 'dry_run': False,
             'observations': {}, 'verify_evidence': True, 'conversion_enabled': True,
             'conversion_data': {'scan_status': 'partial'},
             'conversion': {'status': 'partial', 'reason': 'lexical_scan', 'artifact': None}}
    manifest = tmp_path / ('evidence-' + state['input_id'] + '.json')
    manifest.write_bytes(b'preexisting')
    with pytest.raises(FileExistsError):
        migrate._finish_evidence(state)
    assert 'readiness_verified' not in state
    assert state['conversion'] == {'status': 'error', 'reason': 'evidence_write_failed', 'artifact': None}
    assert manifest.read_bytes() == b'preexisting'
    assert not list(tmp_path.glob('conversion-diagnostics-*.json'))


def test_failed_diagnostics_cleanup_is_reported(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    real_unlink = os.unlink
    def fail_cleanup(path, *args, **kwargs):
        if 'conversion-diagnostics-' in str(path):
            raise PermissionError('private failure')
        return real_unlink(path, *args, **kwargs)
    def fail_guard(state):
        assert list(out.glob('conversion-diagnostics-*.json'))
        raise OSError('private failure')
    monkeypatch.setattr(migrate.os, 'unlink', fail_cleanup)
    monkeypatch.setattr(migrate, '_write_guard_observation', fail_guard)
    code, result = single(monkeypatch, capsys, source, out, '--evidence-verify')
    assert code != 0 and result['evidence_error'] == 'manifest_write_failed'
    assert result['conversion_diagnostics'] == {
        'status': 'error', 'reason': 'evidence_cleanup_failed', 'artifact': None}
    assert len(list(out.glob('conversion-diagnostics-*.json'))) == 1
    assert not list(out.glob('evidence-*.json'))
    assert 'readiness_verified' not in result and 'private failure' not in json.dumps(result)


def test_existing_project_is_not_modified(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    (out / 'app').mkdir(parents=True)
    marker = out / 'app' / 'marker'
    marker.write_text('keep', encoding='utf-8')
    code, result = single(monkeypatch, capsys, source, out)
    assert code != 0 and marker.read_text() == 'keep'
    assert result['conversion_diagnostics']['reason'] == 'project_already_exists'
    assert result['conversion_diagnostics']['status'] == 'not_run'


def test_repeated_runs_unique_and_opt_in_required(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    _, first = single(monkeypatch, capsys, source, out)
    _, second = single(monkeypatch, capsys, source, out)
    assert first['conversion_diagnostics']['artifact'] != second['conversion_diagnostics']['artifact']
    assert (out / first['conversion_diagnostics']['artifact']).exists()
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source), '--conversion-diagnostics'],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    assert run.returncode != 0 and 'requires --evidence-manifest' in run.stderr


def test_batch_dry_run_and_unsupported_modes(tmp_path):
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    app(source / 'app.json', 'Skew(PrivateValue)')
    run = batch(source, out, '--dry-run')
    result = json.loads(run.stdout)['results']['app']
    assert run.returncode == 0 and not out.exists()
    assert result['conversion_diagnostics']['status'] == 'not_run'
    for flag in ('--skip-extraction', '--batch-recursive'):
        run = batch(source, out, flag)
        assert run.returncode != 0 and not out.exists()
    run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), '--batch-config', str(source / 'config.json'),
                          '--evidence-manifest', '--conversion-diagnostics', '--output-dir', str(out)],
                         cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    assert run.returncode != 0 and not out.exists()


def test_exclusive_private_creation_flags(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'out'
    app(source, 'Skew(PrivateValue)')
    calls = []
    real_open = os.open
    def checked_open(path, flags, mode=0o777, *args, **kwargs):
        if str(path).endswith('.json') and 'conversion-diagnostics-' in str(path):
            calls.append((flags, mode))
        return real_open(path, flags, mode, *args, **kwargs)
    monkeypatch.setattr(migrate.os, 'open', checked_open)
    code, result = single(monkeypatch, capsys, source, out)
    assert code == 0 and result['conversion_diagnostics']['status'] == 'partial'
    assert len(calls) == 1 and calls[0][1] == 0o600
    assert calls[0][0] & os.O_EXCL and calls[0][0] & os.O_CREAT


def test_missing_source_has_not_run_manifest(monkeypatch, capsys, tmp_path):
    code, result = single(monkeypatch, capsys, tmp_path / 'missing.json', tmp_path / 'out')
    assert code != 0
    assert result['conversion_diagnostics']['status'] == 'not_run'
    assert result['conversion_diagnostics']['artifact'] is None
    assert 'conversion_scan_not_run' in result['evidence']['limitations']


def test_scan_failure_in_one_worker_does_not_contaminate_other(monkeypatch, capsys, tmp_path):
    import qlik_export.conversion_scanner as scanner
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    app(source / 'first.json', 'Skew(PrivateValue)')
    app(source / 'second.json', 'Hash256(PrivateValue)')
    original = scanner.scan_intermediate_directory
    def scan(directory):
        if 'Skew(' in (Path(directory) / 'measures.json').read_text(encoding='utf-8'):
            raise OSError('SensitiveCustomer')
        return original(directory)
    monkeypatch.setattr(scanner, 'scan_intermediate_directory', scan)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(source), '--output-dir', str(out),
                                     '--evidence-manifest', '--conversion-diagnostics', '--json',
                                     '--no-ensure-open', '--workers', '2'])
    with patch.object(migrate, 'run_generation', return_value=True), \
         patch.object(migrate, 'run_migration_report', return_value=None):
        code = migrate.main()
    results = json.loads(capsys.readouterr().out)['results']
    assert code != 0 and results['first']['conversion_diagnostics']['status'] == 'error'
    assert results['first']['error'] == 'migration_error'
    assert 'conversion_scan_error' in results['first']['evidence']['limitations']
    assert_scan(out, results['second'], 'hash256')
    assert migrate._evidence_context.get() is None


def test_batch_persists_before_temporary_extraction_cleanup(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'sources', tmp_path / 'out'
    source.mkdir()
    for name, expr in [('first', 'Skew(PrivateValue)'), ('second', 'Hash256(PrivateValue)')]:
        app(source / (name + '.json'), expr)
    dirs = []
    original = migrate._write_conversion_diagnostics
    def write(state):
        directory = Path(state['intermediate_dir'])
        assert (directory / 'measures.json').exists()
        artifact = original(state)
        assert artifact and (out / artifact[0]).exists() and directory.exists()
        dirs.append(directory)
        return artifact
    monkeypatch.setattr(migrate, '_write_conversion_diagnostics', write)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', '--batch', str(source), '--output-dir', str(out),
                                     '--evidence-manifest', '--conversion-diagnostics', '--json',
                                     '--no-ensure-open', '--workers', '2'])
    with patch.object(migrate, 'run_generation', return_value=True), \
         patch.object(migrate, 'run_migration_report', return_value=None):
        code = migrate.main()
    results = json.loads(capsys.readouterr().out)['results']
    assert code == 0 and len(set(dirs)) == 2 and all(not d.exists() for d in dirs)
    assert_scan(out, results['first'], 'skew')
    assert_scan(out, results['second'], 'hash256')


def test_output_write_failure_and_unsupported_dry_run_options(monkeypatch, capsys, tmp_path):
    source, out = tmp_path / 'app.json', tmp_path / 'occupied'
    app(source, 'Skew(PrivateValue)')
    out.write_text('keep', encoding='utf-8')
    code, result = single(monkeypatch, capsys, source, out)
    assert code != 0 and result['conversion_diagnostics']['reason'] == 'diagnostics_write_failed'
    assert out.read_text() == 'keep'
    for options in (['--dry-run', '--log-file', str(tmp_path / 'log')], ['--qa']):
        run = subprocess.run([sys.executable, str(ROOT / 'migrate.py'), str(source),
                              '--output-dir', str(tmp_path / 'unused'), '--evidence-manifest',
                              '--conversion-diagnostics', *options], cwd=ROOT, capture_output=True,
                             text=True, encoding='utf-8')
        assert run.returncode != 0 and not (tmp_path / 'unused').exists()
    assert not (tmp_path / 'log').exists()
