"""Regression tests for required static validators and CLI openability checks."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import migrate
from powerbi_import import autoheal, openability, openability_guard


def make_project(root):
    project = root / 'App'
    definition = project / 'App.SemanticModel' / 'definition'
    definition.mkdir(parents=True)
    report = project / 'App.Report'
    report.mkdir()
    (report / 'definition.pbir').write_text('{}', encoding='utf-8')
    table = definition / 'model.tmdl'
    table.write_text(
        "table T\n\tmeasure Bad = CountD([A]))\n"
        "\tpartition P = m\n\t\tsource =\n"
        "\t\t\t\tlet\n\t\t\t\t    Source = #table({}, {}),\n"
        "\t\t\t\tin\n\t\t\t\t    Source\n", encoding='utf-8')
    return project, table


def snapshot(project):
    return {p.relative_to(project): p.read_bytes() for p in project.rglob('*') if p.is_file()}


@pytest.mark.parametrize('module', ['openability', 'autoheal', 'openability_guard'])
@pytest.mark.parametrize('dependency', ['dax_validator', 'm_validator'])
def test_validator_import_failure_in_fresh_process(tmp_path, module, dependency):
    project, _ = make_project(tmp_path)
    original = snapshot(project)
    # Separate interpreters exercise each module's own import fallback, without
    # contaminating modules already imported by the rest of the test suite.
    script = r'''
import builtins, importlib, json, sys
module, dependency, project = sys.argv[1:]
real_import = builtins.__import__
def blocked(name, *args, **kwargs):
    if name == 'powerbi_import.' + dependency:
        raise ImportError('secret-token')
    return real_import(name, *args, **kwargs)
builtins.__import__ = blocked
mod = importlib.import_module('powerbi_import.' + module)
try:
    if module == 'openability':
        report = mod.check_openability(project)
        result = {'success': report.openable, 'diagnostic': report.blocking_issues}
    elif module == 'autoheal':
        report = mod.AutoHealer().heal_project(project)
        result = {'success': report.clean, 'diagnostic': report.to_dict()['remaining_errors']}
    else:
        report = mod.ensure_openable(project)
        result = {'success': report['openable'], 'diagnostic': report}
except Exception as exc:
    result = {'success': False, 'diagnostic': str(exc)}
print(json.dumps(result))
'''
    proc = subprocess.run([sys.executable, '-c', script, module, dependency, str(project)],
                          capture_output=True, text=True, check=True)
    result = json.loads(proc.stdout)
    assert result['success'] is False
    assert 'validator_unavailable:' in str(result['diagnostic'])
    assert 'secret-token' not in str(result['diagnostic'])
    assert snapshot(project) == original


@pytest.mark.parametrize('module', [openability, autoheal, openability_guard])
@pytest.mark.parametrize('name', ['validate_dax_expression', 'validate_m_query'])
def test_validator_execution_failure_is_blocking_and_does_not_mutate(tmp_path, monkeypatch, module, name):
    project, _ = make_project(tmp_path)
    original = snapshot(project)
    def broken(_):
        raise RuntimeError('secret-token')
    monkeypatch.setattr(module, name, broken)
    if module is openability:
        result = module.check_openability(str(project))
        assert not result.openable
        diagnostic = result.blocking_issues
    elif module is autoheal:
        result = module.AutoHealer().heal_project(str(project))
        assert not result.clean and not result.changed
        diagnostic = result.to_dict()['remaining_errors']
    else:
        with pytest.raises(openability.ValidatorUnavailableError) as error:
            module.ensure_openable(str(project))
        diagnostic = str(error.value)
    assert 'validator_unavailable:' in str(diagnostic)
    assert 'RuntimeError' in str(diagnostic)
    assert 'secret-token' not in str(diagnostic)
    assert snapshot(project) == original


def test_late_validator_failure_does_not_commit_earlier_files(tmp_path, monkeypatch):
    project, table = make_project(tmp_path)
    other = table.with_name('other.tmdl')
    other.write_text('table X\n\tmeasure X = CountD([X]))\n', encoding='utf-8')
    original = snapshot(project)
    real = autoheal.validate_dax_expression
    def broken_on_repair(expr):
        if 'DISTINCTCOUNT' in expr:
            raise RuntimeError('secret-token')
        return real(expr)
    monkeypatch.setattr(autoheal, 'validate_dax_expression', broken_on_repair)
    report = autoheal.AutoHealer(rewrite_policy='aggressive').heal_project(str(project))
    assert not report.clean and not report.changed
    assert snapshot(project) == original


def test_guard_fallback_late_exception_is_atomic(tmp_path, monkeypatch):
    project, table = make_project(tmp_path)
    table.with_name('other.tmdl').write_text('table X\n\tmeasure X = CountD([X]))\n', encoding='utf-8')
    original = snapshot(project)
    count = 0
    real = openability_guard.validate_dax_expression
    def broken(expr):
        nonlocal count
        count += 1
        if count == 3:
            raise RuntimeError('secret-token')
        return real(expr)
    monkeypatch.setattr(openability_guard, 'validate_dax_expression', broken)
    with pytest.raises(openability.ValidatorUnavailableError):
        openability_guard._apply_tmdl_safety_fallback(str(project))
    assert snapshot(project) == original


def test_guard_discards_staged_autoheal_when_fallback_errors(tmp_path, monkeypatch):
    project, _ = make_project(tmp_path)
    original = snapshot(project)
    def broken(_):
        raise openability.ValidatorUnavailableError('validator_unavailable: M execution (RuntimeError)')
    monkeypatch.setattr(openability_guard, '_apply_tmdl_safety_fallback', broken)
    with pytest.raises(openability.ValidatorUnavailableError):
        openability_guard.ensure_openable(str(project))
    assert snapshot(project) == original


def test_custom_autoheal_source_observes_staged_repairs(tmp_path):
    project, _ = make_project(tmp_path)
    seen = []
    class CustomSource:
        def collect(self, path):
            text = (Path(path) / 'App.SemanticModel' / 'definition' / 'model.tmdl').read_text(encoding='utf-8')
            seen.append(text)
            return []
    report = autoheal.AutoHealer(error_source=CustomSource()).heal_project(str(project))
    assert report.clean and report.changed
    assert 'Source = #table({}, {}),\n' not in seen[0]


def test_valid_and_invalid_expressions_keep_existing_contract(tmp_path):
    project, table = make_project(tmp_path)
    report = openability.check_openability(str(project))
    assert not report.openable
    assert any('[dax]' in issue for issue in report.blocking_issues)
    assert any('[power_query]' in issue for issue in report.blocking_issues)
    table.write_text('table T\n\tmeasure Good = 1\n\tpartition P = m\n\t\tsource =\n'
                     '\t\t\t\tlet\n\t\t\t\t    Source = #table({}, {})\n'
                     '\t\t\t\tin\n\t\t\t\t    Source\n', encoding='utf-8')
    assert openability.check_openability(str(project)).openable
    assert autoheal.AutoHealer().heal_project(str(project)).clean
    result = openability_guard.ensure_openable(project)
    assert result['openable'] and result['project_dir'] == str(project)


def test_guard_fallback_is_visible(tmp_path):
    project, _ = make_project(tmp_path)
    result = openability_guard.ensure_openable(str(project), rewrite_policy='conservative')
    assert result['openable']
    assert result['stage'] == 'safety_fallback'
    assert result['safety_fallback']['measure_fixes'] == 1


def test_batch_reports_destructive_fallback(monkeypatch, caplog):
    monkeypatch.setattr(openability_guard, 'ensure_openable', lambda *a, **k: {
        'openable': True, 'safety_fallback': {'measure_fixes': 1, 'partition_fixes': 1}})
    ok, _ = migrate._batch_openability('unused')
    assert ok
    assert 'BLANK()' in caplog.text and 'empty tables' in caplog.text
    assert 'equivalence is not guaranteed' in caplog.text


def prepare_cli(monkeypatch, tmp_path):
    source = tmp_path / 'App.qvf'
    source.write_bytes(b'fake')
    project, _ = make_project(tmp_path / 'out')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(migrate, 'run_generation', lambda **kwargs: True)
    monkeypatch.setattr(migrate, 'run_migration_report', lambda **kwargs: {'fidelity_score': 100})
    from powerbi_import.validator import ArtifactValidator
    monkeypatch.setattr(ArtifactValidator, 'validate_project', lambda *a, **k: {
        'valid': True, 'errors': [], 'warnings': [], 'files_checked': 0})
    monkeypatch.setattr(ArtifactValidator, 'post_check', lambda *a, **k: {
        'valid': True, 'errors': [], 'warnings': [], 'checks': {}})
    return source, project


@pytest.mark.parametrize('json_mode', [False, True])
def test_single_cli_guard_exception_fails(tmp_path, monkeypatch, capsys, json_mode):
    source, project = prepare_cli(monkeypatch, tmp_path)
    original = snapshot(project)
    def broken(*args, **kwargs):
        raise RuntimeError('secret-token')
    monkeypatch.setattr(openability_guard, 'ensure_openable', broken)
    args = ['migrate.py', str(source), '--skip-extraction', '--output-dir', str(project.parent)]
    if json_mode:
        args.append('--json')
    monkeypatch.setattr(sys, 'argv', args)
    assert migrate.main() == migrate.ExitCode.VALIDATION_FAILED
    captured = capsys.readouterr()
    assert 'secret-token' not in captured.out + captured.err
    assert 'validation_error: RuntimeError' in captured.out + captured.err
    assert all((project / path).read_bytes() == data for path, data in original.items())


@pytest.mark.parametrize('name', ['validate_dax_expression', 'validate_m_query'])
def test_single_cli_real_unavailable_validator_blocks(tmp_path, monkeypatch, capsys, name):
    source, project = prepare_cli(monkeypatch, tmp_path)
    original = snapshot(project)
    def broken(_):
        raise RuntimeError('secret-token')
    monkeypatch.setattr(openability, name, broken)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--skip-extraction',
                                    '--output-dir', str(project.parent), '--json'])
    assert migrate.main() != migrate.ExitCode.SUCCESS
    output = capsys.readouterr().out
    assert 'validator_unavailable:' in output
    assert 'secret-token' not in output
    assert all((project / path).read_bytes() == data for path, data in original.items())


def test_cli_process_exit_code_for_guard_exception(tmp_path):
    source = tmp_path / 'App.qvf'
    source.write_bytes(b'fake')
    project, _ = make_project(tmp_path / 'out')
    script = r'''
import sys
from unittest.mock import patch
import migrate
def broken(*args, **kwargs):
    raise RuntimeError('secret-token')
sys.argv = ['migrate.py', sys.argv[1], '--skip-extraction', '--output-dir', sys.argv[2], '--json']
with patch('migrate.run_generation', return_value=True), \
     patch('migrate.run_migration_report', return_value={'fidelity_score': 100}), \
     patch('powerbi_import.openability_guard.ensure_openable', side_effect=broken):
    sys.exit(migrate.main())
'''
    proc = subprocess.run([sys.executable, '-c', script, str(source), str(project.parent)],
                          cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == migrate.ExitCode.VALIDATION_FAILED
    assert 'validation_error: RuntimeError' in proc.stdout
    assert 'secret-token' not in proc.stdout + proc.stderr


@pytest.mark.parametrize('option,target', [('--verify-open', 'check_openability'), ('--autoheal', 'heal_project')])
def test_explicit_checks_fail_even_with_guard_disabled(tmp_path, monkeypatch, option, target):
    source, project = prepare_cli(monkeypatch, tmp_path)
    def broken(*args, **kwargs):
        raise RuntimeError('secret-token')
    if target == 'check_openability':
        monkeypatch.setattr(openability, target, broken)
    else:
        monkeypatch.setattr(autoheal.AutoHealer, target, broken)
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--skip-extraction',
                                    '--output-dir', str(project.parent), '--no-ensure-open', option])
    assert migrate.main() == migrate.ExitCode.VALIDATION_FAILED


def test_disabled_guard_does_not_call_validation(tmp_path, monkeypatch):
    source, project = prepare_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(openability_guard, 'ensure_openable', lambda *a, **k: pytest.fail('guard called'))
    monkeypatch.setattr(openability, 'check_openability', lambda *a, **k: pytest.fail('preflight called'))
    monkeypatch.setattr(sys, 'argv', ['migrate.py', str(source), '--skip-extraction',
                                    '--output-dir', str(project.parent), '--no-ensure-open'])
    assert migrate.main() == migrate.ExitCode.SUCCESS


@pytest.mark.parametrize('mode', ['batch', 'batch-parallel', 'batch-config', 'manifest'])
def test_batch_required_guard_failure_and_opt_out(tmp_path, monkeypatch, mode):
    source, project = prepare_cli(monkeypatch, tmp_path)
    original = snapshot(project)
    def broken(*args, **kwargs):
        raise RuntimeError('secret-token')
    monkeypatch.setattr(openability_guard, 'ensure_openable', broken)
    common = ['--skip-extraction', '--output-dir', str(project.parent)]
    if mode.startswith('batch') and mode != 'batch-config':
        input_dir = tmp_path / 'inputs'
        input_dir.mkdir()
        (input_dir / source.name).write_bytes(b'fake')
        args = ['--batch', str(input_dir)]
        if mode == 'batch-parallel':
            args += ['--workers', '2']
    else:
        config = tmp_path / 'config.json'
        entry = {'file': str(source)}
        config.write_text(json.dumps([entry] if mode == 'batch-config' else {'entries': [entry]}), encoding='utf-8')
        args = ['--batch-config' if mode == 'batch-config' else '--migration-manifest', str(config)]
    monkeypatch.setattr(sys, 'argv', ['migrate.py', *args, *common])
    assert migrate.main() == migrate.ExitCode.BATCH_PARTIAL_FAIL
    assert snapshot(project) == original
    # Opt-out avoids importing/calling the guard and must not fail the run.
    monkeypatch.setattr(sys, 'argv', ['migrate.py', *args, *common, '--no-ensure-open'])
    assert migrate.main() == migrate.ExitCode.SUCCESS


@pytest.mark.parametrize('mode', ['batch', 'batch-config', 'manifest'])
def test_batch_dry_run_does_not_generate_or_validate(tmp_path, monkeypatch, mode):
    source, project = prepare_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(migrate, 'run_generation', lambda **kwargs: pytest.fail('generation called'))
    monkeypatch.setattr(openability_guard, 'ensure_openable', lambda *a, **k: pytest.fail('guard called'))
    if mode == 'batch':
        input_dir = tmp_path / 'inputs'
        input_dir.mkdir()
        (input_dir / source.name).write_bytes(b'fake')
        args = ['--batch', str(input_dir)]
    else:
        config = tmp_path / 'config.json'
        entry = {'file': str(source)}
        config.write_text(json.dumps([entry] if mode == 'batch-config' else {'entries': [entry]}), encoding='utf-8')
        args = ['--batch-config' if mode == 'batch-config' else '--migration-manifest', str(config)]
    monkeypatch.setattr(sys, 'argv', ['migrate.py', *args, '--skip-extraction', '--dry-run'])
    assert migrate.main() == migrate.ExitCode.SUCCESS
