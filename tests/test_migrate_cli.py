"""
Tests for migrate.py CLI — the user-facing entry point.

Uses subprocess to test the actual CLI argument parsing and exit codes,
plus direct-import tests for helper functions.
"""

import os
import sys
import json
import subprocess
import tempfile
import shutil
import pytest
from unittest.mock import patch, MagicMock
from pathlib import Path

# Ensure project root is importable
_project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_project_root))

import migrate
from migrate import (
    ExitCode,
    MigrationStats,
    _load_json,
    main,
    setup_logging,
)


# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture
def tmp_dir(tmp_path):
    """Provide a temporary directory that gets cleaned up."""
    return tmp_path


@pytest.fixture
def fake_qvf(tmp_dir):
    """Create a fake .qvf file (just needs to exist)."""
    p = tmp_dir / "test_app.qvf"
    p.write_bytes(b"PK\x03\x04fake_qvf_content")
    return str(p)


@pytest.fixture
def fake_json_export(tmp_dir):
    """Create a fake .json export file."""
    p = tmp_dir / "test_export.json"
    p.write_text(json.dumps({"app_metadata": {"name": "Test"}}), encoding="utf-8")
    return str(p)


@pytest.fixture
def valid_json_file(tmp_dir):
    """Create a valid JSON intermediate file."""
    p = tmp_dir / "datasources.json"
    p.write_text(json.dumps([{"tableName": "T1", "columns": []}]), encoding="utf-8")
    return str(p)


@pytest.fixture
def corrupt_json_file(tmp_dir):
    """Create a corrupt JSON file."""
    p = tmp_dir / "corrupt.json"
    p.write_text("{ not valid json }", encoding="utf-8")
    return str(p)


# ── ExitCode enum tests ─────────────────────────────────────────────

def test_migration_report_records_engine_csv_risks(tmp_path, monkeypatch):
    project = tmp_path / 'App'
    project.mkdir()
    (project / 'qvf_engine_wiring_manifest.json').write_text(json.dumps({
        'unverified_field_order_tables': ['Sales'],
        'csv_uniqueness_conflicts': [{'table': 'Sales', 'column': 'Key', 'blank_rows': 0, 'duplicate_rows': 1}],
        'tables': [{'table': 'Sales', 'rows': 7, 'blank_filled_columns': ['DateKey'],
                    'column_aliases': {'Order Number': 'Address Order Number'}}],
    }), encoding='utf-8')
    (project / 'relationship_cardinality_evidence.json').write_text(json.dumps({'relationships': [{
        'from_table': 'Sales', 'from_column': 'Key', 'to_table': 'Budget3', 'to_column': 'Key',
        'from_cardinality': 'many', 'to_cardinality': 'many',
        'from_source_unique_nonblank': False, 'to_source_unique_nonblank': False,
        'active': True, 'filter_direction': 'oneDirection',
    }]}), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path / 'missing'))
    monkeypatch.setattr(migrate, '_build_calc_map_from_tmdl', lambda *args: {})
    summary = migrate.run_migration_report('App', str(tmp_path))
    assert summary['approximate'] == 2 and summary['unsupported'] == 1
    result = json.loads(next(tmp_path.glob('migration_report_App_*.json')).read_text(encoding='utf-8'))
    note = next(item['note'] for item in result['items'] if item['category'] == 'data_snapshot')
    assert '7 rows' in note and 'unverified' in note and 'DateKey' in note
    assert 'Order Number <- Address Order Number' in note
    assert 'refresh and value equivalence not verified' in note
    assert any('case-insensitive duplicate' in item.get('note', '') for item in result['items'])
    assert any('many to many' in item.get('note', '') for item in result['items'])
    assert sum(item['status'] == 'skipped' for item in result['items']) == 2


def test_migration_report_records_actual_failed_refresh(tmp_path, monkeypatch):
    project = tmp_path / 'App'
    project.mkdir()
    (project / 'runtime_evidence.json').write_text(json.dumps({
        'refresh': {'status': 'failed', 'detail': 'Invalid measure'},
    }), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path / 'missing'))
    monkeypatch.setattr(migrate, '_build_calc_map_from_tmdl', lambda *args: {})
    summary = migrate.run_migration_report('App', str(tmp_path))
    assert summary['unsupported'] == 1 and summary['skipped'] == 1
    result = json.loads(next(tmp_path.glob('migration_report_App_*.json')).read_text(encoding='utf-8'))
    refresh = next(item for item in result['items'] if item['name'] == 'Power BI refresh')
    assert refresh['status'] == 'unsupported' and 'Invalid measure' in refresh['note']


def test_migration_report_records_unmapped_qlik_associations(tmp_path, monkeypatch):
    project = tmp_path / 'App'
    project.mkdir()
    (project / 'qvf_engine_wiring_manifest.json').write_text(json.dumps({
        'field_order_source': 'sampled_engine_candidates',
        'unverified_field_order_tables': ['Sales'],
        'tables': [{'table': 'Sales', 'rows': 2, 'blank_filled_columns': [], 'column_aliases': {}}],
        'source_associations': [{'fields': ['CustomerID'], 'tables': ['Sales', 'Customers']}],
    }), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path / 'missing'))
    monkeypatch.setattr(migrate, '_build_calc_map_from_tmdl', lambda *args: {})
    migrate.run_migration_report('App', str(tmp_path))
    report = json.loads(next(tmp_path.glob('migration_report_App_*.json')).read_text(encoding='utf-8'))
    snapshot = next(item for item in report['items'] if item['category'] == 'data_snapshot')
    association = next(item for item in report['items'] if item['category'] == 'relationship')
    assert 'unverified Engine-domain candidate' in snapshot['note']
    assert association['status'] == 'approximate'
    assert 'not automatically translated' in association['note']


def test_migration_report_flags_oversized_text(tmp_path, monkeypatch):
    project = tmp_path / 'App'
    project.mkdir()
    (project / 'qvf_engine_wiring_manifest.json').write_text(json.dumps({
        'tables': [], 'powerbi_oversized_text_tables': ['Regions'],
    }), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path / 'missing'))
    monkeypatch.setattr(migrate, '_build_calc_map_from_tmdl', lambda *args: {})
    migrate.run_migration_report('App', str(tmp_path))
    report = json.loads(next(tmp_path.glob('migration_report_App_*.json')).read_text(encoding='utf-8'))
    issue = next(item for item in report['items'] if item['category'] == 'data_quality')
    assert issue['name'] == 'Regions' and issue['status'] == 'unsupported'
    assert 'truncated' in issue['note']


def test_migration_report_distinguishes_open_failure_from_unrun_refresh(tmp_path, monkeypatch):
    project = tmp_path / 'App'
    project.mkdir()
    (project / 'runtime_evidence.json').write_text(json.dumps({
        'open': {'status': 'failed', 'detail': 'Duplicate column'},
        'refresh': {'status': 'not_run', 'detail': 'The project did not open.'},
    }), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path / 'missing'))
    monkeypatch.setattr(migrate, '_build_calc_map_from_tmdl', lambda *args: {})
    migrate.run_migration_report('App', str(tmp_path))
    result = json.loads(next(tmp_path.glob('migration_report_App_*.json')).read_text(encoding='utf-8'))
    items = {item['name']: item for item in result['items']}
    assert items['Power BI Desktop opening']['status'] == 'unsupported'
    assert 'Duplicate column' in items['Power BI Desktop opening']['note']
    assert items['Power BI refresh']['status'] == 'skipped'
    assert items['Power BI refresh']['note'] == 'The project did not open.'


def test_automatic_engine_csv_export_and_wiring(tmp_path, monkeypatch):
    import qlik_export.qvf_engine_export as engine
    import scripts.wire_qvf_engine_data as wiring

    project = tmp_path / 'App'
    project.mkdir()
    (tmp_path / 'app_metadata.json').write_text(json.dumps({
        'name': 'App', 'modified_date': '2023-01-01',
    }), encoding='utf-8')
    (tmp_path / 'datasources.json').write_text(json.dumps([
        {'tableName': 'Sales', 'columns': [{'name': 'B'}, {'name': 'A'}]},
    ]), encoding='utf-8')
    (tmp_path / 'variables.json').write_text(json.dumps([
        {'name': 'maptype', 'definition': "FieldValue('maptype', 1)"},
    ]), encoding='utf-8')
    client = MagicMock()
    client.open_doc.return_value = 1
    client.request.return_value = {'qLayout': {'qTitle': 'App', 'qLastReloadTime': '2023-01-01'}}
    client.get_tables.return_value = [{'qName': 'Sales', 'qFields': [
        {'qName': 'A', 'qPresent': True}, {'qName': 'B', 'qPresent': True},
    ]}]
    client_context = MagicMock()
    client_context.__enter__.return_value = client
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path))
    monkeypatch.setattr(engine, 'QlikEngineClient', lambda *args, **kwargs: client_context)
    def fake_export(client_arg, doc_name, output_dir, **kwargs):
        output_dir.mkdir()
        return {'tables': [{'name': 'Sales', 'all_rows_exported': True}]}
    export = MagicMock(side_effect=fake_export)
    wire = MagicMock(return_value={'table_count': 1})
    monkeypatch.setattr(engine, 'export_loaded_app', export)
    monkeypatch.setattr(engine, 'capture_field_value_order', lambda *args: [
        {'position': 1, 'text': 'roadmap', 'number': None},
    ])
    monkeypatch.setattr(wiring, 'wire_project', wire)
    aliases = {'Sales': {'Key': 'Other'}}
    migrate.run_qlik_engine_csv('App.qvf', 'App', str(tmp_path), aliases)
    assert export.call_args.kwargs['column_orders'] == {'Sales': ['B', 'A']}
    manifest = json.loads((project / 'qlik_engine_export' / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['field_value_orders']['maptype'][0]['text'] == 'roadmap'
    wire.assert_called_once_with(project / 'qlik_engine_export', project, aliases,
                                 allow_unverified_field_order=False)
    wire.reset_mock()
    migrate.run_qlik_engine_csv('App.qvf', 'App', str(tmp_path), aliases,
                                prepared={'csv_uniqueness_conflicts': []},
                                allow_unverified_field_order=True)
    wire.assert_called_once_with(project / 'qlik_engine_export', project, aliases,
                                 allow_unverified_field_order=True)
    client.request.return_value['qLayout']['qLastReloadTime'] = 'different'
    with pytest.raises(ValueError, match='identity or reload'):
        migrate._export_qlik_engine_csv('App.qvf', project / 'other_export')
    assert export.call_count == 1


def test_engine_uniqueness_profiles_nonnull_and_missing_fields(tmp_path, monkeypatch):
    import qlik_export.qvf_engine_export as engine

    (tmp_path / 'app_metadata.json').write_text(json.dumps({
        'name': 'App', 'modified_date': '2023-01-01',
    }), encoding='utf-8')
    client = MagicMock()
    client.open_doc.return_value = 1
    client.request.return_value = {'qLayout': {'qTitle': 'App', 'qLastReloadTime': '2023-01-01'}}
    client.get_tables.return_value = [{'qName': 'Budget3', 'qFields': [
        {'qName': 'BudKey', 'qPresent': True, 'qnRows': 3, 'qnNonNulls': 3, 'qnPresentDistinctValues': 2},
        {'qName': 'Unique', 'qPresent': True, 'qnRows': 3, 'qnNonNulls': 3, 'qnPresentDistinctValues': 3},
        {'qName': 'Nullable', 'qPresent': True, 'qnRows': 3, 'qnNonNulls': 2, 'qnPresentDistinctValues': 2},
        {'qName': 'Missing'},
    ]}]
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path))
    monkeypatch.setattr(engine, 'QlikEngineClient', lambda *args, **kwargs: context)
    profiles = migrate.get_qlik_engine_source_uniqueness('App.qvf', {'Budget3': {'Missing': 'Unique'}})
    assert profiles == {('Budget3', 'BudKey'): False, ('Budget3', 'Unique'): True,
                        ('Budget3', 'Nullable'): False, ('Budget3', 'Missing'): True}


def test_engine_field_order_analysis_records_source_hash(tmp_path, monkeypatch):
    import hashlib
    import qlik_export.qvf_engine_export as engine
    source = tmp_path / 'App.qvf'
    source.write_bytes(b'qlik-source')
    (tmp_path / 'app_metadata.json').write_text(json.dumps({
        'name': 'App', 'modified_date': 'reload',
    }), encoding='utf-8')
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path))
    context = MagicMock()
    context.__enter__.return_value = MagicMock()
    monkeypatch.setattr(engine, 'QlikEngineClient', lambda *args, **kwargs: context)
    monkeypatch.setattr(engine, 'analyze_loaded_field_orders', lambda *args, **kwargs: {
        'app_title': 'App', 'tables': [{'status': 'candidate', 'field_order_verified': False}],
    })
    output = tmp_path / 'output'
    result = migrate.analyze_qlik_engine_field_order(str(source), str(output), pair_evidence=True)
    report = json.loads(Path(result['report']).read_text(encoding='utf-8'))
    assert report['source_qvf_sha256'] == hashlib.sha256(b'qlik-source').hexdigest()
    assert result['candidate_tables'] == 1 and result['verified'] is False
    with pytest.raises(FileExistsError):
        migrate.analyze_qlik_engine_field_order(str(source), str(output))


def test_direct_engine_sources_refuse_unverified_order_without_explicit_opt_in(tmp_path):
    project = tmp_path / 'App'
    project.mkdir()
    prepared = {'source_datasources': [{'tableName': 'Sales'}], 'csv_uniqueness_conflicts': [],
                'engine_manifest': {'tables': [{'name': 'Sales', 'row_count_exported': 1,
                                                'field_order_verified': False}]}}
    with pytest.raises(ValueError, match='not been independently verified'):
        migrate.run_qlik_engine_csv('App.qvf', 'App', str(tmp_path), prepared=prepared)
    assert not (project / 'qvf_engine_wiring_manifest.json').exists()


def test_prepare_direct_engine_sources_from_generic_snapshot(tmp_path, monkeypatch):
    from qlik_export.qvf_engine_export import export_loaded_app
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'Orders', 'qNoOfRows': 1, 'qFields': [
                {'qName': 'Region', 'qPresent': True, 'qTags': ['$text']},
                {'qName': 'Amount', 'qPresent': True, 'qTags': ['$numeric']},
            ]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'North'}, {'qText': '42', 'qNumber': 42, 'qIsNumeric': True}]}]
    monkeypatch.setattr(migrate, '_intermediate_dir', lambda: str(tmp_path))
    (tmp_path / 'datasources.json').write_text('[]', encoding='utf-8')
    monkeypatch.setattr(migrate, 'get_qlik_engine_source_uniqueness', lambda *args: {})
    monkeypatch.setattr(migrate, '_export_qlik_engine_csv',
                        lambda source, export: export_loaded_app(
                            Client(), 'App.qvf', export, column_orders={'Orders': ['Region', 'Amount']}))
    prepared = migrate.prepare_qlik_engine_csv('App.qvf', 'App', str(tmp_path),
                                               allow_unverified_field_order=True)
    assert prepared['source_datasources'][0]['tableName'] == 'Orders'
    assert prepared['source_datasources'][0]['connection']['quoteStyle'] == 'Csv'
    result = migrate.run_qlik_engine_csv('App.qvf', 'App', str(tmp_path), prepared=prepared,
                                         allow_unverified_field_order=True)
    assert result['mode'] == 'direct_engine_csv'
    assert result['unverified_field_order_tables'] == ['Orders']


@pytest.mark.parametrize('aliases', [None, {'First': {'Key': 'Source'}, 'Second': {'Key': 'Source'}}])
def test_prepare_engine_csv_processes_all_aliases(tmp_path, monkeypatch, aliases):
    import scripts.wire_qvf_engine_data as wiring
    profiles = {('First', 'Source'): True, ('Second', 'Source'): True}
    monkeypatch.setattr(migrate, 'get_qlik_engine_source_uniqueness', lambda *args: profiles)
    monkeypatch.setattr(migrate, '_export_qlik_engine_csv', lambda *args: {'tables': []})
    monkeypatch.setattr(wiring, 'reconcile_csv_uniqueness', lambda *args: [])
    result = migrate.prepare_qlik_engine_csv('App.qvf', 'App', str(tmp_path), aliases)
    assert result['csv_uniqueness_conflicts'] == []
    if aliases:
        assert profiles[('First', 'Key')] is True
        assert profiles[('Second', 'Key')] is True


class TestExitCodes:

    def test_success_is_zero(self):
        assert ExitCode.SUCCESS == 0

    def test_all_codes_are_integers(self):
        for code in ExitCode:
            assert isinstance(int(code), int)

    def test_distinct_values(self):
        values = [int(c) for c in ExitCode]
        assert len(values) == len(set(values)), "Exit codes must be unique"


# ── MigrationStats tests ────────────────────────────────────────────

class TestMigrationStats:

    def test_default_values(self):
        stats = MigrationStats()
        assert stats.datasources == 0
        assert stats.app_name == ""
        assert stats.warnings == []

    def test_to_dict(self):
        stats = MigrationStats()
        stats.app_name = "TestApp"
        stats.datasources = 5
        d = stats.to_dict()
        assert d['app_name'] == "TestApp"
        assert d['datasources'] == 5


# ── _load_json tests ────────────────────────────────────────────────

class TestLoadJson:

    def test_load_valid_json(self, valid_json_file):
        result = _load_json(valid_json_file)
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]['tableName'] == 'T1'

    def test_load_nonexistent_returns_empty(self, tmp_dir):
        result = _load_json(str(tmp_dir / "does_not_exist.json"))
        assert result == []

    def test_load_corrupt_json_returns_empty(self, corrupt_json_file):
        """Corrupt JSON should log error and return empty list (not crash)."""
        result = _load_json(corrupt_json_file)
        assert result == []


# ── setup_logging tests ─────────────────────────────────────────────

class TestSetupLogging:

    def test_verbose_sets_debug(self):
        """setup_logging(verbose=True) should not crash."""
        setup_logging(verbose=True)

    def test_quiet_sets_error(self):
        setup_logging(quiet=True)

    def test_default_sets_info(self):
        setup_logging()


# ── CLI argument parsing (via subprocess) ────────────────────────────

class TestCLIParsing:
    """Test CLI flag parsing via argparse."""

    def _run_cli(self, *args, timeout=30):
        """Run migrate.py as subprocess and return (returncode, stdout, stderr)."""
        cmd = [sys.executable, str(_project_root / "migrate.py")] + list(args)
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            cwd=str(_project_root), encoding='utf-8', errors='replace',
        )
        return result.returncode, result.stdout, result.stderr

    def test_help_flag_exits_zero(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert rc == 0
        assert "migrate" in stdout.lower() or "qlik" in stdout.lower()

    def test_no_args_exits_error(self):
        """Running without arguments should error (qlik_file required)."""
        rc, stdout, stderr = self._run_cli()
        assert rc != 0

    def test_missing_file_exits_error(self):
        rc, stdout, stderr = self._run_cli("nonexistent_file.qvf")
        # Should fail during extraction (file not found)
        assert rc != 0

    def test_invalid_extension_is_accepted(self, tmp_dir):
        """Any file extension is accepted by the parser (extraction may fail)."""
        p = tmp_dir / "test.xlsx"
        p.write_text("fake")
        rc, stdout, stderr = self._run_cli(str(p))
        # Parser accepts it; extraction will fail
        assert rc != 0

    def test_validate_flag_accepted(self):
        """--validate flag should be accepted by argparse."""
        rc, stdout, stderr = self._run_cli("--help")
        assert "--validate" in stdout

    def test_batch_config_flag_accepted(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert "--batch-config" in stdout

    def test_migration_manifest_flag_accepted(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert "--migration-manifest" in stdout

    def test_dry_run_flag_accepted(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert "--dry-run" in stdout

    def test_assess_flag_accepted(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert "--assess" in stdout

    def test_gate_flag_accepted(self):
        rc, stdout, stderr = self._run_cli("--help")
        assert "--gate" in stdout


# ── Argument handling via main() with mocks ──────────────────────────

class TestMainWithMocks:
    """Test main() logic paths with mocked extraction/generation."""

    def test_planned_reconstruction_requires_both_inputs(self, fake_qvf):
        with patch('sys.argv', ['migrate.py', fake_qvf, '--reconstruction-plan', 'plan.json']):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2

    @pytest.mark.parametrize('option', ['--reconstruction-plan', '--reconstruction-p'])
    def test_planned_reconstruction_uses_isolated_intermediate(self, fake_qvf, option):
        from migrate import _intermediate_dir
        root = str(Path(__file__).resolve().parents[1] / 'qlik_export')
        seen = []
        with patch('migrate._main', side_effect=lambda: seen.append(_intermediate_dir()) or ExitCode.SUCCESS), \
             patch('sys.argv', ['migrate.py', fake_qvf, option, 'plan.json']):
            assert main() == ExitCode.SUCCESS
        assert seen and seen[0] != root
        assert not Path(seen[0]).exists()

    def test_engine_csv_uses_isolated_intermediate(self, fake_qvf):
        from migrate import _intermediate_dir
        root = str(Path(__file__).resolve().parents[1] / 'qlik_export')
        seen = []
        with patch('migrate._main', side_effect=lambda: seen.append(_intermediate_dir()) or ExitCode.SUCCESS), \
             patch('sys.argv', ['migrate.py', fake_qvf, '--qlik-engine-csv']):
            assert main() == ExitCode.SUCCESS
        assert seen and seen[0] != root
        assert not Path(seen[0]).exists()

    def test_field_order_analysis_stops_before_generation(self, fake_qvf, tmp_path):
        output = tmp_path / 'analysis'
        analysis = {'report': str(output / 'candidates.json'), 'tables': 1,
                    'candidate_tables': 1, 'verified': False}
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.analyze_qlik_engine_field_order', return_value=analysis) as analyze, \
             patch('migrate.run_generation') as generate, \
             patch('sys.argv', ['migrate.py', fake_qvf, '--output-dir', str(output),
                                '--qlik-analyze-field-order', '--qlik-pair-evidence']):
            assert main() == ExitCode.SUCCESS
        assert analyze.call_args.kwargs['pair_evidence'] is True
        generate.assert_not_called()

    @pytest.mark.parametrize('arguments', [
        ['--qlik-pair-evidence'],
        ['--qlik-allow-oversized-text'],
        ['--qlik-analyze-field-order', '--qlik-engine-csv'],
        ['--qlik-analyze-field-order', '--qlik-order-sample-rows', '0'],
    ])
    def test_engine_analysis_rejects_unsafe_options(self, fake_qvf, tmp_path, arguments):
        output = tmp_path / 'analysis'
        with patch('sys.argv', ['migrate.py', fake_qvf, '--output-dir', str(output), *arguments]):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2
        assert not output.exists()

    def test_planned_reconstruction_rejects_output_inside_base(self, fake_qvf, tmp_path):
        base = tmp_path / 'test_app'
        (base / 'test_app.SemanticModel').mkdir(parents=True)
        (base / 'test_app.Report').mkdir()
        (base / 'test_app.pbip').write_text('{}', encoding='utf-8')
        plan = tmp_path / 'plan.json'
        plan.write_text('{}', encoding='utf-8')
        with patch('sys.argv', ['migrate.py', fake_qvf, '--reconstruction-plan', str(plan),
                                '--reconstruction-base', str(base), '--output-dir', str(base / 'output')]):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2
        assert not (base / 'output').exists()

    @pytest.mark.parametrize('option', ['--wizard', '--assess', '--preflight', '--server-test', '--validate-data'])
    def test_planned_reconstruction_rejects_competing_modes(self, fake_qvf, tmp_path, option):
        plan = tmp_path / 'plan.json'
        plan.write_text('{}', encoding='utf-8')
        base = tmp_path / 'test_app'
        base.mkdir()
        output = tmp_path / 'output'
        with patch('sys.argv', ['migrate.py', fake_qvf, '--reconstruction-plan', str(plan),
                                '--reconstruction-base', str(base), '--output-dir', str(output), option]):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2
        assert not output.exists()

    @pytest.mark.parametrize('merge_flag', ['--shared-model', '--merge'])
    def test_merge_dry_run_never_builds_project(self, tmp_path, merge_flag):
        first = tmp_path / 'first.json'
        second = tmp_path / 'second.json'
        first.write_text(json.dumps({'app_metadata': {'name': 'First'}}), encoding='utf-8')
        second.write_text(json.dumps({'app_metadata': {'name': 'Second'}}), encoding='utf-8')
        output = tmp_path / 'output'
        with patch('powerbi_import.shared_model.SharedModelBuilder.build') as build, \
             patch('sys.argv', ['migrate.py', merge_flag, str(first), str(second),
                                '--output-dir', str(output), '--dry-run']):
            assert main() == ExitCode.SUCCESS
        build.assert_not_called()
        assert not output.exists()

    @pytest.mark.parametrize('option', ['--force-merge', '--strict-merge'])
    def test_unimplemented_merge_options_fail_explicitly(self, fake_qvf, option):
        with patch('sys.argv', ['migrate.py', '--shared-model', fake_qvf, fake_qvf, option]):
            assert main() == ExitCode.GENERAL_ERROR

    def test_artifact_exports_are_not_claimed_as_security_or_review_evidence(self, fake_qvf):
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 100}), \
             patch('migrate.export_security_csv', return_value={'csv_path': 'security.csv', 'row_count': 0}), \
             patch('migrate.export_embedded_images', return_value={'csv_path': 'images.csv', 'row_count': 1, 'decoded_images': 0}), \
             patch('migrate.export_power_query_folder', return_value={'folder': 'queries', 'query_files': 1}), \
             patch('migrate._evaluate_quality_gate', return_value={'passed': True}) as gate, \
             patch('powerbi_import.validator.ArtifactValidator.validate_project',
                   return_value={'valid': True, 'errors': [], 'warnings': [], 'files_checked': 0}), \
             patch('powerbi_import.validator.ArtifactValidator.post_check',
                   return_value={'valid': True, 'errors': [], 'warnings': [], 'checks': {}}), \
             patch('sys.argv', ['migrate.py', fake_qvf, '--gate', 'prod', '--no-ensure-open', '--no-compare']):
            main()
        metrics = gate.call_args.kwargs['extra_metrics']
        assert metrics['rls_audit_passed'] is False
        assert metrics['images_reviewed'] is False
        assert metrics['m_queries_reviewed'] is False

    def test_engine_csv_runs_after_query_export_and_before_report(self, fake_qvf):
        steps = []
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.prepare_qlik_engine_csv', return_value={
                 'source_uniqueness': {('Budget3', 'BudKey'): False}, 'csv_uniqueness_conflicts': []}), \
             patch('migrate.export_security_csv', return_value=None), \
             patch('migrate.export_embedded_images', return_value=None), \
             patch('migrate.export_power_query_folder', side_effect=lambda *args: steps.append('queries')), \
             patch('migrate.run_qlik_engine_csv', side_effect=lambda *args, **kwargs: steps.append('csv') or {'table_count': 1}), \
             patch('migrate.run_migration_report', side_effect=lambda **kwargs: steps.append('report')), \
             patch('powerbi_import.validator.ArtifactValidator.validate_project',
                   return_value={'valid': True, 'errors': [], 'warnings': [], 'files_checked': 0}), \
             patch('powerbi_import.validator.ArtifactValidator.post_check',
                   return_value={'valid': True, 'errors': [], 'warnings': [], 'checks': {}}), \
             patch('sys.argv', ['migrate.py', fake_qvf, '--qlik-engine-csv', '--no-ensure-open', '--no-compare']):
            assert main() == ExitCode.SUCCESS
        assert steps == ['queries', 'csv', 'report']

    def test_dry_run_skips_generation(self, fake_qvf):
        """--dry-run should skip actual generation."""
        with patch('migrate.run_extraction', return_value=True) as mock_ext, \
             patch('migrate.run_generation') as mock_gen, \
             patch('migrate.run_migration_report', return_value=None):
            test_args = ['migrate.py', fake_qvf, '--dry-run']
            with patch('sys.argv', test_args):
                result = main()
            mock_ext.assert_called_once()
            mock_gen.assert_not_called()
            assert result == ExitCode.SUCCESS

    def test_skip_extraction_flag(self, fake_qvf):
        """--skip-extraction should bypass extraction step."""
        with patch('migrate.run_generation', return_value=True) as mock_gen, \
             patch('migrate.run_extraction') as mock_ext, \
             patch('migrate.run_migration_report', return_value=None):
            test_args = ['migrate.py', fake_qvf, '--skip-extraction']
            with patch('sys.argv', test_args):
                result = main()
            mock_ext.assert_not_called()
            mock_gen.assert_called_once()

    def test_extraction_failure_aborts(self, fake_qvf):
        """If extraction fails, generation should not run."""
        with patch('migrate.run_extraction', return_value=False), \
             patch('migrate.run_generation') as mock_gen:
            test_args = ['migrate.py', fake_qvf]
            with patch('sys.argv', test_args):
                result = main()
            mock_gen.assert_not_called()
            assert result == ExitCode.EXTRACTION_FAILED

    def test_quiet_mode(self, fake_qvf):
        """--quiet should not crash."""
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 100}), \
             patch(
                 'powerbi_import.validator.ArtifactValidator.validate_project',
                 return_value={
                     'valid': True, 'errors': [], 'warnings': [], 'files_checked': 0,
                 },
             ), \
             patch(
                 'powerbi_import.validator.ArtifactValidator.post_check',
                 return_value={
                     'valid': True, 'errors': [], 'warnings': [], 'checks': {},
                 },
             ):
            test_args = ['migrate.py', fake_qvf, '--quiet', '--no-ensure-open']
            with patch('sys.argv', test_args):
                result = main()
            assert result == ExitCode.SUCCESS

    def test_output_dir_forwarded(self, fake_qvf, tmp_dir):
        """--output-dir should be forwarded to run_generation."""
        out = str(tmp_dir / "custom_out")
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True) as mock_gen, \
             patch('migrate.run_migration_report', return_value=None):
            test_args = ['migrate.py', fake_qvf, '--output-dir', out]
            with patch('sys.argv', test_args):
                main()
            # Check output_dir was passed to run_generation
            call_kwargs = mock_gen.call_args
            assert call_kwargs[1].get('output_dir') == out or call_kwargs.kwargs.get('output_dir') == out

    def test_prod_gate_blocks_without_force(self, fake_qvf):
        """A failing prod gate should block completion by default."""
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 70}), \
             patch('migrate._evaluate_quality_gate', return_value={
                 'passed': False,
                 'blocked_reasons': ['Fidelity too low'],
                 'warnings': [],
                 'report_json': None,
             }):
            test_args = [
                'migrate.py', fake_qvf, '--gate', 'prod', '--no-ensure-open',
            ]
            with patch('sys.argv', test_args):
                result = main()
            assert result == ExitCode.GENERAL_ERROR

    def test_prod_gate_can_be_overridden(self, fake_qvf):
        """--force-deployment allows continuation when gate fails."""
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 70}), \
             patch(
                 'powerbi_import.validator.ArtifactValidator.validate_project',
                 return_value={
                     'valid': True, 'errors': [], 'warnings': [], 'files_checked': 0,
                 },
             ), \
             patch(
                 'powerbi_import.validator.ArtifactValidator.post_check',
                 return_value={
                     'valid': True, 'errors': [], 'warnings': [], 'checks': {},
                 },
             ), \
             patch('migrate._evaluate_quality_gate', return_value={
                 'passed': False,
                 'blocked_reasons': ['Fidelity too low'],
                 'warnings': [],
                 'report_json': None,
             }):
            test_args = [
                'migrate.py', fake_qvf, '--gate', 'prod', '--force-deployment',
                '--no-ensure-open',
            ]
            with patch('sys.argv', test_args):
                result = main()
            assert result == ExitCode.SUCCESS

    def test_test_gate_blocks_without_force(self, fake_qvf):
        """A failing test gate should now block completion by default."""
        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 70}), \
             patch('migrate._evaluate_quality_gate', return_value={
                 'passed': False,
                 'blocked_reasons': ['Fidelity too low'],
                 'warnings': [],
                 'report_json': None,
             }):
            test_args = [
                'migrate.py', fake_qvf, '--gate', 'test', '--no-ensure-open',
            ]
            with patch('sys.argv', test_args):
                result = main()
            assert result == ExitCode.GENERAL_ERROR


class TestQvwResolution:

    def test_resolve_qvw_to_sibling_json(self, tmp_dir):
        qvw = tmp_dir / "legacy_app.qvw"
        qvw.write_text("fake", encoding="utf-8")
        sibling_json = tmp_dir / "legacy_app.json"
        sibling_json.write_text("{}", encoding="utf-8")

        resolved, msg, unresolved = migrate._resolve_qvw_input(str(qvw))
        assert resolved == str(sibling_json)
        assert unresolved is False
        assert "Using converted sibling" in msg

    def test_resolve_qvw_without_sibling_is_unresolved(self, tmp_dir):
        qvw = tmp_dir / "legacy_only.qvw"
        qvw.write_text("fake", encoding="utf-8")

        resolved, msg, unresolved = migrate._resolve_qvw_input(str(qvw))
        assert resolved == str(qvw)
        assert unresolved is True
        assert "requires prior conversion" in msg

    def test_main_unresolved_qvw_exits_file_not_found(self, tmp_dir):
        qvw = tmp_dir / "legacy_only.qvw"
        qvw.write_text("fake", encoding="utf-8")

        test_args = ['migrate.py', str(qvw)]
        with patch('sys.argv', test_args):
            result = main()

        assert result == ExitCode.FILE_NOT_FOUND


# ── Batch migration tests ───────────────────────────────────────────

class TestBatchMigration:

    def test_batch_empty_dir(self, tmp_dir):
        """Batch with no .qvf/.json files should error."""
        from migrate import run_batch_migration
        result = run_batch_migration(str(tmp_dir))
        assert result == ExitCode.GENERAL_ERROR

    def test_batch_nonexistent_dir(self, tmp_dir):
        from migrate import run_batch_migration
        result = run_batch_migration(str(tmp_dir / "nope"))
        assert result == ExitCode.GENERAL_ERROR

    def test_collect_batch_inputs_includes_qvw(self, tmp_dir):
        (tmp_dir / "legacy_only.qvw").write_text("dummy", encoding="utf-8")

        files = migrate._collect_batch_inputs(str(tmp_dir))
        assert len(files) == 1
        assert files[0].endswith("legacy_only.qvw")

    def test_collect_batch_inputs_prefers_json_then_qvf_then_qvw(self, tmp_dir):
        (tmp_dir / "app.qvw").write_text("dummy", encoding="utf-8")
        (tmp_dir / "app.qvf").write_text("dummy", encoding="utf-8")
        (tmp_dir / "app.json").write_text("{}", encoding="utf-8")

        files = migrate._collect_batch_inputs(str(tmp_dir))
        assert len(files) == 1
        assert files[0].endswith("app.json")

    def test_batch_config_invalid_json(self, tmp_dir):
        """Batch config with invalid JSON should error."""
        p = tmp_dir / "bad_config.json"
        p.write_text("not json", encoding="utf-8")
        from migrate import _run_batch_config
        import argparse
        args = argparse.Namespace(
            batch_config=str(p),
            skip_extraction=False,
            output_dir=None,
            calendar_start=None,
            calendar_end=None,
            culture=None,
        )
        result = _run_batch_config(args)
        assert result == ExitCode.GENERAL_ERROR

    def test_manifest_invalid_json(self, tmp_dir):
        """Migration manifest with invalid JSON should error."""
        p = tmp_dir / "bad_manifest.json"
        p.write_text("not json", encoding="utf-8")
        from migrate import _run_migration_manifest
        import argparse
        args = argparse.Namespace(
            migration_manifest=str(p),
            skip_extraction=False,
            output_dir=None,
            calendar_start=None,
            calendar_end=None,
            culture=None,
            paginated=False,
            mode='import',
            output_format='pbip',
            bridge_tables='none',
            sample_data=None,
        )
        result = _run_migration_manifest(args)
        assert result == ExitCode.GENERAL_ERROR

    def test_manifest_with_profile_runs(self, tmp_dir):
        """Manifest profiles/defaults/entry overrides should run without error."""
        qvf = tmp_dir / "sales.qvf"
        qvf.write_bytes(b"PK\x03\x04fake_qvf_content")

        cfg = tmp_dir / "rules.json"
        cfg.write_text('{"strict": true}', encoding='utf-8')
        tr = tmp_dir / "steps.m"
        tr.write_text("let Source = 1 in Source\n", encoding='utf-8')

        manifest = tmp_dir / "manifest.json"
        manifest.write_text(json.dumps({
            "defaults": {
                "output_dir": str(tmp_dir / "out"),
                "skip_extraction": False,
            },
            "profiles": {
                "strict": {
                    "culture": "fr-FR",
                    "bridge_tables": "auto",
                }
            },
            "entries": [{
                "file": "sales.qvf",
                "profile": "strict",
                "config_files": ["rules.json"],
                "transform_files": ["steps.m"],
            }]
        }), encoding="utf-8")

        from migrate import _run_migration_manifest
        import argparse
        args = argparse.Namespace(
            migration_manifest=str(manifest),
            skip_extraction=False,
            output_dir=None,
            calendar_start=None,
            calendar_end=None,
            culture=None,
            paginated=False,
            mode='import',
            output_format='pbip',
            bridge_tables='none',
            sample_data=None,
            ensure_open=False,
        )

        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 99}):
            result = _run_migration_manifest(args)

        assert result == ExitCode.SUCCESS


# ── DAX optimizer default / opt-out tests ────────────────────────────

class TestDaxOptimizerFlags:
    """Test that --optimize-dax / --no-optimize-dax are parsed correctly."""

    def _get_help_text(self):
        result = subprocess.run(
            [sys.executable, str(_project_root / 'migrate.py'), '--help'],
            capture_output=True, text=True, timeout=30,
        )
        return result.stdout

    def test_optimize_dax_in_help(self):
        """--optimize-dax should appear in help output."""
        assert '--optimize-dax' in self._get_help_text()

    def test_no_optimize_dax_in_help(self):
        """--no-optimize-dax should appear in help output."""
        assert '--no-optimize-dax' in self._get_help_text()

    def test_optimize_dax_enabled_by_default(self):
        """DAX optimizer runs by default — enabled by default help text."""
        help_text = self._get_help_text()
        # The flag description mentions 'enabled by default'
        assert 'enabled by default' in help_text


class TestNewCLIFlags:
    """Test that new CLI flags are accepted and parsed correctly."""

    def _get_help_text(self):
        result = subprocess.run(
            [sys.executable, str(_project_root / 'migrate.py'), '--help'],
            capture_output=True, text=True, timeout=30,
        )
        return result.stdout

    def test_post_check_in_help(self):
        assert '--post-check' in self._get_help_text()

    def test_time_intelligence_in_help(self):
        assert '--time-intelligence' in self._get_help_text()

    def test_sla_config_in_help(self):
        assert '--sla-config' in self._get_help_text()

    def test_jsonl_log_in_help(self):
        assert '--jsonl-log' in self._get_help_text()

    def test_post_check_description(self):
        """Post-check help should mention comprehensive."""
        help_text = self._get_help_text()
        assert 'comprehensive' in help_text.lower() or 'post-migration' in help_text.lower()


class TestGovernanceWiring:
    """Test that --governance uses GovernanceEngine (not GovernanceAuditor)."""

    def test_migrate_py_imports_governance_engine(self):
        """Verify governance block imports GovernanceEngine, not GovernanceAuditor."""
        import inspect
        source = inspect.getsource(migrate)
        # Should contain GovernanceEngine in governance block
        assert 'GovernanceEngine' in source
        # GovernanceAuditor should not appear anywhere
        assert 'GovernanceAuditor' not in source

    def test_governance_config_flag_accepted(self):
        result = subprocess.run(
            [sys.executable, str(_project_root / 'migrate.py'), '--help'],
            capture_output=True, text=True, timeout=30,
        )
        assert '--governance-config' in result.stdout


class TestMonitoringWiring:
    """Test that --monitor uses MigrationMonitor (not export_metrics)."""

    def test_migrate_py_uses_migration_monitor(self):
        """Verify monitoring block uses MigrationMonitor class."""
        import inspect
        source = inspect.getsource(migrate)
        assert 'MigrationMonitor' in source
        # Old broken export_metrics should not appear
        assert 'export_metrics' not in source

    def test_migration_monitor_class_exists(self):
        from powerbi_import.monitoring import MigrationMonitor
        monitor = MigrationMonitor(backend='json')
        assert monitor.backend_name == 'json'


class TestBatchParallel:
    """Test batch migration parallel workers support."""

    def test_run_batch_accepts_workers_param(self):
        """run_batch_migration should accept workers keyword."""
        import inspect
        sig = inspect.signature(migrate.run_batch_migration)
        assert 'workers' in sig.parameters

    def test_batch_empty_dir_with_workers(self, tmp_dir):
        """Batch with workers on empty dir should still error."""
        result = migrate.run_batch_migration(str(tmp_dir), workers=2)
        assert result == ExitCode.GENERAL_ERROR

    def test_workers_flag_in_help(self):
        result = subprocess.run(
            [sys.executable, str(_project_root / 'migrate.py'), '--help'],
            capture_output=True, text=True, timeout=30,
        )
        assert '--workers' in result.stdout

    def test_parallel_batch_gate_uses_artifact_metrics(self, tmp_dir):
        qvf = tmp_dir / "app1.qvf"
        qvf.write_bytes(b"PK\x03\x04fake_qvf_content")

        with patch('migrate.run_extraction', return_value=True), \
             patch('migrate.run_generation', return_value=True), \
             patch('migrate.run_migration_report', return_value={'fidelity_score': 95}), \
             patch('migrate.export_security_csv', return_value={'path': 'security.csv'}), \
             patch('migrate._inventory_images_if_extracted', return_value={'row_count': 3}), \
             patch('migrate._inventory_power_queries_if_extracted', return_value={'query_files': 4}), \
             patch('migrate._evaluate_quality_gate', return_value={'passed': True}) as gate_mock:
            result = migrate.run_batch_migration(str(tmp_dir), workers=2, gate='test', ensure_open=False)

        assert result == ExitCode.SUCCESS
        assert gate_mock.called
        kwargs = gate_mock.call_args.kwargs
        assert kwargs['extra_metrics']['rls_audit_passed'] is True
        assert kwargs['extra_metrics']['image_count'] == 3
        assert kwargs['extra_metrics']['m_query_count'] == 4
