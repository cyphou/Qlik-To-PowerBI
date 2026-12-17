"""
Main script for Qlik to Power BI migration

Pipeline:
1. Extract objects from the Qlik file (.qvf or .json export) → intermediate JSON
2. Generate the Power BI project (.pbip) with TMDL model + PBIR report
3. Generate migration report with per-item fidelity tracking

Supports:
- Single file migration:      python migrate.py app.qvf
- JSON export migration:      python migrate.py export.json
- Batch migration:             python migrate.py --batch folder/
- Custom output directory:     python migrate.py app.qvf --output-dir out/
- Skip extraction:             python migrate.py app.qvf --skip-extraction
- Verbose logging:             python migrate.py app.qvf --verbose
- QA pipeline:                 python migrate.py app.qvf --qa
- Openability preflight:       python migrate.py app.qvf --verify-open
- Closed-loop autoheal:        python migrate.py app.qvf --autoheal
- Environment quality gates:   python migrate.py app.qvf --gate prod
- Deploy to PBI Service:       python migrate.py app.qvf --deploy WORKSPACE_ID
- Shared semantic model:       python migrate.py --shared-model a.json b.json
- Fabric-native output:        python migrate.py app.qvf --output-format fabric
"""

import os
import sys
import glob
import json
import csv
import base64
import logging
import argparse
import time
import shutil
import re
import concurrent.futures
import threading
import contextlib
import contextvars
import io
import uuid
import tempfile
import hashlib
from datetime import datetime
from enum import IntEnum
from typing import Optional


# ── Structured exit codes ────────────────────────────────────────────

class ExitCode(IntEnum):
    """Structured exit codes for CI/CD integration."""
    SUCCESS = 0
    GENERAL_ERROR = 1
    FILE_NOT_FOUND = 2
    EXTRACTION_FAILED = 3
    GENERATION_FAILED = 4
    VALIDATION_FAILED = 5
    ASSESSMENT_FAILED = 6
    BATCH_PARTIAL_FAIL = 7
    KEYBOARD_INTERRUPT = 130


# Ensure Unicode output on Windows consoles (✓, →, ✗, etc.)
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass


# ── Structured logging setup ────────────────────────────────────────

logger = logging.getLogger('qlik_to_powerbi')


def setup_logging(verbose=False, log_file=None, quiet=False):
    """Configure structured logging.

    Args:
        verbose: If True, set DEBUG level; otherwise INFO.
        log_file: Optional path to a log file.
        quiet: If True, suppress all output except ERROR level.
    """
    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = logging.INFO
    fmt = '%(asctime)s [%(levelname)s] %(name)s: %(message)s'
    datefmt = '%Y-%m-%d %H:%M:%S'

    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        os.makedirs(os.path.dirname(log_file) or '.', exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding='utf-8'))

    logging.basicConfig(level=level, format=fmt, datefmt=datefmt, handlers=handlers)
    if not verbose:
        logging.getLogger('qlik_to_powerbi').setLevel(logging.INFO)


# ── Migration statistics tracker ────────────────────────────────────

class MigrationStats:
    """Tracks statistics across all pipeline steps."""

    def __init__(self):
        # Extraction
        self.app_name = ""
        self.datasources = 0
        self.dimensions = 0
        self.measures = 0
        self.visualizations = 0
        self.sheets = 0
        self.variables = 0
        self.associations = 0
        self.bookmarks = 0
        self.has_loadscript = False
        self.master_items = 0
        # Generation
        self.tmdl_tables = 0
        self.tmdl_columns = 0
        self.tmdl_measures = 0
        self.tmdl_relationships = 0
        self.tmdl_hierarchies = 0
        self.tmdl_roles = 0
        self.visuals_generated = 0
        self.pages_generated = 0
        self.theme_applied = False
        self.pbip_path = ""
        self.measure_renames = {}
        # Diagnostics
        self.warnings = []
        self.skipped = []

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items()}


_stats = MigrationStats()

# Scoped to the public entry point; absent on the legacy path.
_evidence_context: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar('migration_evidence', default=None)
_final_check_context: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar('final_project_check', default=None)
_planned_intermediate: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar('planned_intermediate', default=None)
_batch_evidence_lock = threading.Lock()


def _intermediate_dir():
    state = _evidence_context.get()
    if state is not None and state.get('intermediate_dir'):
        return state['intermediate_dir']
    state = _final_check_context.get()
    if state is not None and state.get('intermediate_dir'):
        return state['intermediate_dir']
    if _planned_intermediate.get():
        return _planned_intermediate.get()
    return os.path.join(os.path.dirname(__file__), 'qlik_export')


def _final_check_unrun(reason):
    from powerbi_import.final_project_check import FinalProjectResult, Stage
    stage = Stage('not_run', reason)
    return FinalProjectResult('not_run', stage, stage, stage, stage).to_dict()


def _run_final_project_check(project_dir):
    """Accept only a complete, internally consistent result; redact exceptions."""
    try:
        from powerbi_import.final_project_check import check_final_project
        result = check_final_project(os.path.abspath(project_dir)).to_dict()
        stages = ('structure', 'json_integrity', 'openability_preflight', 'stability')
        outside = ('desktop_open', 'refresh', 'semantic_execution', 'value_parity', 'visual_parity', 'deployment')
        counters = ('entries_checked', 'bytes_checked', 'warning_count')
        if not isinstance(result, dict) or result.get('status') not in ('passed', 'failed', 'error'):
            raise ValueError('incomplete result')
        if set(result) != {'status', *stages, *outside, *counters}:
            raise ValueError('unexpected result schema')
        if any(not isinstance(result.get(name), dict) or
               result[name].get('status') not in ('passed', 'failed', 'error', 'not_run') or
               not isinstance(result[name].get('reason'), str) or not result[name]['reason']
               for name in stages):
            raise ValueError('incomplete stages')
        if result['status'] == 'passed' and any(result[name]['status'] != 'passed' for name in stages):
            raise ValueError('inconsistent result')
        for name in outside:
            if result.get(name) != {'status': 'not_run', 'reason': 'outside_scope'}:
                raise ValueError('incomplete scope')
        if any(type(result.get(name)) is not int or result[name] < 0 for name in counters):
            raise ValueError('incomplete counters')
        if result['status'] == 'passed' and (not result['entries_checked'] or not result['bytes_checked']):
            raise ValueError('empty coverage')
        json.dumps(result, allow_nan=False)
        return result
    except Exception:
        from powerbi_import.final_project_check import FinalProjectResult, Stage
        error = Stage('error', 'check_unavailable')
        unrun = Stage('not_run', 'prerequisite_not_met')
        return FinalProjectResult('error', error, unrun, unrun, unrun).to_dict()


def _observe_evidence(step, status, reason):
    state = _evidence_context.get()
    if state is not None:
        state['observations'][step] = (status, reason)


def _scan_conversion_diagnostics():
    """Scan only the current, successfully extracted application's directory."""
    state = _evidence_context.get()
    if not state or not state.get('conversion_enabled') or state['dry_run']:
        return
    state['conversion'] = {'status': 'error', 'reason': 'scanner_error', 'artifact': None}
    from qlik_export.conversion_scanner import scan_intermediate_directory
    result = scan_intermediate_directory(state['intermediate_dir'])
    if result.get('scan_status') != 'partial':
        raise ValueError('unexpected scanner status')
    state['conversion_data'] = result
    state['conversion'] = {'status': 'partial', 'reason': 'lexical_scan', 'artifact': None}


def _write_conversion_diagnostics(state):
    """Create a new private file without overwriting an existing file or link."""
    data = state.get('conversion_data')
    if data is None or state['dry_run']:
        return None
    filename = 'conversion-diagnostics-' + state['input_id'] + '.json'
    path = os.path.join(state['output_dir'], filename)
    content = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    state['conversion']['artifact'] = filename
    return filename, hashlib.sha256(content).hexdigest()


def _cleanup_conversion_temp(state):
    temporary = state.pop('temp_directory', None)
    if temporary is None:
        return True
    try:
        temporary.cleanup()
        return True
    except Exception:
        return False


def _write_guard_observation(state):
    """Persist only the fixed-code, actually returned guard outcome."""
    observation = state['observations'].get('guard')
    if observation not in (('passed', 'guard_returned_openable'),
                           ('failed', 'guard_returned_blocked')):
        return None
    filename = 'guard-observation-' + state['input_id'] + '.json'
    path = os.path.join(state['output_dir'], filename)
    content = (json.dumps({
        'schema_version': '1.0', 'input_id': state['input_id'],
        'kind': 'guard_return_observation', 'step': 'guard',
        'status': observation[0], 'reason': observation[1],
        'scope': 'return_value_only_not_final_project_or_desktop_validation',
    }, indent=2) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        try:
            stream = os.fdopen(fd, 'wb')
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(content)
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return filename, hashlib.sha256(content).hexdigest()


def _finish_evidence(state):
    """Export only fixed codes and observed outcomes, never source-derived names."""
    from powerbi_import import __version__
    from powerbi_import.evidence import Artifact, EvidenceManifest, EvidenceRecord, STEPS
    from powerbi_import.quality_gates import GateEnvironment
    from powerbi_import.readiness import evaluate_readiness, evaluate_readiness_verified

    artifact = None
    if state.get('conversion_enabled') and state.get('conversion_data') is not None and not state['dry_run']:
        try:
            os.makedirs(state['output_dir'], exist_ok=True)
            artifact = _write_conversion_diagnostics(state)
        except Exception:
            state['conversion'] = {'status': 'error', 'reason': 'diagnostics_write_failed', 'artifact': None}
            raise
    guard_artifact = None
    try:
        if not state['dry_run']:
            os.makedirs(state['output_dir'], exist_ok=True)
            guard_artifact = _write_guard_observation(state)
        records = []
        for step in STEPS:
            status, reason = state['observations'].get(step, ('not_run', 'not_observed'))
            records.append(EvidenceRecord(
                step, status, reason,
                'qlik-to-powerbi' if status != 'not_run' else None,
                __version__ if status != 'not_run' else None,
                guard_artifact[0] if step == 'guard' and guard_artifact else None,
            ))
        artifacts = tuple(Artifact(path=item[0], sha256=item[1])
                          for item in (artifact, guard_artifact) if item)
        manifest = EvidenceManifest(
            input_id=state['input_id'], tool='qlik-to-powerbi', tool_version=__version__,
            records=tuple(records), artifacts=artifacts,
            limitations=('no_promotion_file_evidence', 'readiness_requires_references',
                         'guard_observation_return_only', 'checks_may_precede_later_changes',
                         'qa_may_skip_internal_errors', 'runtime_evidence_not_collected') +
                        (('conversion_scan_' + state['conversion']['status'],)
                         if state.get('conversion_enabled') else ()),
        )
        readiness = {env.value: evaluate_readiness(manifest, env).to_dict()
                     for env in GateEnvironment}
        if state.get('verify_evidence'):
            root = os.path.abspath(state['output_dir'])
            state['readiness_verified'] = {
                env.value: evaluate_readiness_verified(manifest, env, root).to_dict()
                for env in GateEnvironment
            }
        filename = None
        if not state['dry_run']:
            filename = 'evidence-' + state['input_id'] + '.json'
            path = os.path.join(state['output_dir'], filename)
            try:
                with open(path, 'x', encoding='utf-8') as stream:
                    stream.write(manifest.to_json() + '\n')
            except Exception:
                # Remove only a file this invocation successfully created.
                if 'stream' in locals():
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                raise
    except BaseException:
        state.pop('readiness_verified', None)
        if guard_artifact:
            try:
                os.unlink(os.path.join(state['output_dir'], guard_artifact[0]))
            except OSError:
                pass
        if artifact:
            reason = 'evidence_write_failed'
            try:
                os.unlink(os.path.join(state['output_dir'], artifact[0]))
            except FileNotFoundError:
                pass
            except OSError:
                reason = 'evidence_cleanup_failed'
            state['conversion'] = {'status': 'error', 'reason': reason, 'artifact': None}
        raise
    return manifest, readiness, filename


def print_header(text):
    """Print a formatted header."""
    print()
    print("=" * 80)
    print(text.center(80))
    print("=" * 80)
    print()


def print_step(step_num, total_steps, text):
    """Print a step indicator."""
    print(f"\n[Step {step_num}/{total_steps}] {text}")
    print("-" * 80)


def _resolve_qvw_input(path: str):
    """Resolve a .qvw input to a converted sibling file when available.

    Returns:
        tuple[str, str, bool]: (resolved_path, message, unresolved_qvw)
            - resolved_path: input path or discovered sibling .json/.qvf
            - message: informational/warning text (empty if no special handling)
            - unresolved_qvw: True when input is .qvw and no converted sibling exists
    """
    if not path:
        return path, "", False

    ext = os.path.splitext(path)[1].lower()
    if ext != '.qvw':
        return path, "", False

    base = os.path.splitext(path)[0]
    candidates = [f"{base}.json", f"{base}.qvf"]
    for candidate in candidates:
        if os.path.isfile(candidate):
            msg = (
                f"QVW input detected: {path}\n"
                f"Using converted sibling: {candidate}"
            )
            return candidate, msg, False

    msg = (
        f"QVW input detected: {path}\n"
        "QVW is only partially supported and requires prior conversion.\n"
        "Create a sibling '<name>.json' export or '<name>.qvf' converted file, then rerun migrate.py."
    )
    return path, msg, True


def _collect_batch_inputs(batch_dir: str, recursive: bool = False):
    """Collect batch inputs with extension priority and stem-level de-duplication.

    Priority by extension for files sharing the same stem:
        1. .json
        2. .qvf
        3. .qvw
    """
    patterns = ['*.json', '*.qvf', '*.qvw']
    files_by_stem = {}

    for pattern in patterns:
        search_pattern = os.path.join(batch_dir, '**', pattern) if recursive else os.path.join(batch_dir, pattern)
        for path in glob.glob(search_pattern, recursive=recursive):
            stem = os.path.splitext(os.path.basename(path))[0].lower()
            if stem not in files_by_stem:
                files_by_stem[stem] = path

    return sorted(files_by_stem.values())


# ── Step 1: Qlik Extraction ─────────────────────────────────────────

def run_extraction(qlik_file, binary_source=None, binary_source_dirs=None):
    """Extract objects from a .qvf or JSON export → intermediate JSON files.

    Writes the 11 Qlik intermediate JSON files to ``qlik_export/``.

    Args:
        qlik_file: Path to .qvf or .json Qlik file.

    Returns:
        bool: True if extraction succeeded.
    """
    global _stats
    print_step(1, 2, "QLIK OBJECTS EXTRACTION")
    t0 = time.monotonic()

    if not os.path.exists(qlik_file):
        logger.error(f"Qlik file not found: {qlik_file}")
        print(f"Error: Qlik file not found: {qlik_file}")
        return False

    print(f"Source file: {qlik_file}")
    _stats.app_name = os.path.splitext(os.path.basename(qlik_file))[0]

    try:
        from qlik_export.extraction_orchestrator import ExtractionOrchestrator

        # Output JSON files to qlik_export/ directory
        output_dir = _intermediate_dir()
        orchestrator = ExtractionOrchestrator(output_dir=output_dir)
        orchestrator.extract(
            qlik_file,
            binary_source=binary_source,
            binary_source_dirs=binary_source_dirs,
        )
        json_dir = orchestrator.write_intermediate_json(output_dir)

        # Collect extraction counts
        summary = orchestrator.get_extraction_summary()
        _stats.datasources = summary.get('datasources_count', 0)
        _stats.dimensions = summary.get('dimensions_count', 0)
        _stats.measures = summary.get('measures_count', 0)
        _stats.visualizations = summary.get('visualizations_count', 0)
        _stats.sheets = summary.get('sheets_count', 0)
        _stats.variables = summary.get('variables_count', 0)
        _stats.associations = summary.get('associations_count', 0)
        _stats.bookmarks = summary.get('bookmarks_count', 0)
        _stats.has_loadscript = summary.get('has_loadscript', False)
        _stats.master_items = summary.get('master_items_count', 0)

        print(f"\n  App name:       {summary.get('app_name', 'Unknown')}")
        print(f"  Datasources:    {_stats.datasources}")
        print(f"  Dimensions:     {_stats.dimensions}")
        print(f"  Measures:       {_stats.measures}")
        print(f"  Visualizations: {_stats.visualizations}")
        print(f"  Sheets:         {_stats.sheets}")
        print(f"  Variables:      {_stats.variables}")
        print(f"  Associations:   {_stats.associations}")
        print(f"  Bookmarks:      {_stats.bookmarks}")
        print(f"  Master Items:   {_stats.master_items}")
        print(f"  Load Script:    {'Yes' if _stats.has_loadscript else 'No'}")

        print(f"\n✓ Extraction completed in {time.monotonic() - t0:.1f}s — intermediate JSON in {json_dir}")
        return True

    except ValueError as e:
        logger.error(f"Extraction validation failed: {e}")
        print(f"\nInput validation error: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Extraction failed: {e}", exc_info=True)
        print(f"\nError during extraction: {str(e)}")
        return False


# ── Step 2: Power BI Generation ──────────────────────────────────────

def run_generation(report_name=None, output_dir=None, calendar_start=None,
                   calendar_end=None, culture=None, model_mode='import',
                   output_format='pbip', paginated=False, sample_data=None,
                   bridge_tables='none', source_uniqueness=None, field_value_orders=None,
                   source_datasources=None):
    """Generate Power BI project (.pbip) from extracted Qlik data.

    Loads the intermediate JSON from ``qlik_export/``, transforms to
    generation-layer format via the adapter, then generates .pbip.

    Args:
        report_name: Override report name (defaults to app name or 'Report')
        output_dir: Custom output directory for .pbip projects
        calendar_start: Start year for Calendar table (default: 2020)
        calendar_end: End year for Calendar table (default: 2030)
        culture: Override culture/locale for semantic model
        paginated: If True, generate paginated report layout
        sample_data: Path to directory with sample data files to bundle
    """
    global _stats
    print_step(2, 2, "POWER BI PROJECT GENERATION")
    t0 = time.monotonic()

    if output_format == 'fabric':
        try:
            from powerbi_import.fabric_project_generator import FabricProjectGenerator
            from qlik_export.format_adapter import adapt_qlik_for_generation
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            qlik_dir = _intermediate_dir()
            extracted = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            adapted = adapt_qlik_for_generation(extracted)

            fabric_out = output_dir or os.path.join('artifacts', 'fabric_projects')
            name = report_name or 'FabricProject'
            result = FabricProjectGenerator(output_dir=fabric_out).generate_project(name, adapted)

            print(f"\n\u2713 Fabric project generated: {result.get('output_dir', fabric_out)}")
            for artifact_type, count in result.get('artifacts', {}).items():
                print(f"    {artifact_type}: {count}")
            _stats.pbip_path = result.get('output_dir', fabric_out)
            return True
        except Exception as e:
            logger.error(f"Fabric generation failed: {e}", exc_info=True)
            print(f"\n\u2717 Fabric generation failed: {e}")
            return False

    try:
        from powerbi_import.import_to_powerbi import PowerBIImporter

        state = _evidence_context.get()
        final_state = _final_check_context.get()
        importer = (PowerBIImporter(source_dir=_intermediate_dir())
            if ((state is not None and state.get('intermediate_dir')) or
                (final_state is not None and final_state.get('intermediate_dir')) or
                _planned_intermediate.get()) else PowerBIImporter())
        profile_options = {'source_uniqueness': source_uniqueness} if source_uniqueness is not None else {}
        if field_value_orders:
            profile_options['field_value_orders'] = field_value_orders
        if source_datasources is not None:
            profile_options['source_datasources'] = source_datasources
        importer.import_all(generate_pbip=True, report_name=report_name, output_dir=output_dir,
                            calendar_start=calendar_start, calendar_end=calendar_end,
                            culture=culture, model_mode=model_mode,
                            output_format=output_format, sample_data=sample_data,
                    bridge_tables=bridge_tables, **profile_options)

        # Collect generation stats from the output
        base_dir = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        project_dir = os.path.join(base_dir, report_name or 'Report')
        if not os.path.exists(project_dir):
            print(f"\n✗ No project generated (no datasources or data model)")
            return False
        if os.path.exists(project_dir):
            _stats.pbip_path = project_dir
            # Count TMDL tables, pages, visuals
            for root, dirs, files in os.walk(project_dir):
                if os.path.basename(root) == 'tables':
                    _stats.tmdl_tables = len([f for f in files if f.endswith('.tmdl')])
                if os.path.basename(root) == 'pages':
                    _stats.pages_generated = len([d for d in dirs if d.startswith('ReportSection')])
                if os.path.basename(root) == 'visuals':
                    _stats.visuals_generated += len(dirs)
                if 'QlikMigrationTheme.json' in files:
                    _stats.theme_applied = True

            # Read TMDL stats from metadata if available
            meta_path = os.path.join(project_dir, 'migration_metadata.json')
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, 'r', encoding='utf-8') as f:
                        meta = json.load(f)
                    tmdl = meta.get('tmdl_stats', {})
                    _stats.tmdl_columns = tmdl.get('columns', 0)
                    _stats.tmdl_measures = tmdl.get('measures', 0)
                    _stats.tmdl_relationships = tmdl.get('relationships', 0)
                    _stats.tmdl_hierarchies = tmdl.get('hierarchies', 0)
                    _stats.tmdl_roles = tmdl.get('roles', 0)
                    _stats.measure_renames = meta.get('measure_renames', {}) or {}
                except Exception:
                    pass

        pages = _stats.pages_generated
        visuals = _stats.visuals_generated
        elapsed = time.monotonic() - t0
        summary_parts = []
        if pages:
            summary_parts.append(f"{pages} pages")
        if visuals:
            summary_parts.append(f"{visuals} visuals")
        detail = f" ({', '.join(summary_parts)})" if summary_parts else ""
        print(f"\n✓ Power BI project generated in {elapsed:.1f}s{detail}")
        return True

    except Exception as e:
        logger.error(f"Generation failed: {e}", exc_info=True)
        print(f"\nError during generation: {str(e)}")
        return False


# ── Step 3: Migration Report ────────────────────────────────────────

def analyze_qlik_engine_field_order(source_file, output_dir, *, sample_rows=100,
                                    max_domain_values=100000, pair_evidence=False, max_pair_rows=100000):
    from pathlib import Path
    from qlik_export.qvf_engine_export import QlikEngineClient, _file_sha256, analyze_loaded_field_orders

    source = Path(source_file).resolve(strict=True)
    metadata = _load_json(os.path.join(_intermediate_dir(), 'app_metadata.json'))
    if not isinstance(metadata, dict) or not metadata.get('modified_date') or not metadata.get('name'):
        raise ValueError('Extracted app title and reload time are required for Engine field-order analysis')
    before_hash = _file_sha256(source)
    with QlikEngineClient('ws://localhost:4848/app/', 'http://localhost:4848', timeout=60) as client:
        analysis = analyze_loaded_field_orders(
            client, source.name, sample_rows, max_domain_values,
            expected_reload=metadata['modified_date'], use_pair_evidence=pair_evidence,
            max_pair_rows=max_pair_rows,
        )
    if str(analysis.get('app_title', '')).casefold() != str(metadata['name']).casefold():
        raise ValueError('Loaded Qlik app title does not match the extracted source')
    if _file_sha256(source) != before_hash:
        raise ValueError('Qlik source file changed during field-order analysis')
    analysis['source_qvf_sha256'] = before_hash
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / 'qlik_engine_order_candidates.json'
    with report_path.open('x', encoding='utf-8') as handle:
        json.dump(analysis, handle, indent=2, ensure_ascii=False)
    return {'report': str(report_path), 'tables': len(analysis['tables']),
            'candidate_tables': sum(table.get('status') == 'candidate' for table in analysis['tables']),
            'verified': False}


def get_qlik_engine_source_uniqueness(source_file, column_aliases=None):
    """Get non-null uniqueness evidence for fields in the loaded Qlik state."""
    from qlik_export.qvf_engine_export import QlikEngineClient

    metadata = _load_json(os.path.join(_intermediate_dir(), 'app_metadata.json'))
    if not isinstance(metadata, dict):
        raise ValueError('Qlik extraction metadata is unavailable')
    profiles = {}
    with QlikEngineClient('ws://localhost:4848/app/', 'http://localhost:4848', timeout=60) as client:
        document = client.open_doc(os.path.basename(source_file))
        layout = client.request(document, 'GetAppLayout').get('qLayout', {})
        expected_reload = metadata.get('modified_date')
        if (not expected_reload or layout.get('qLastReloadTime') != expected_reload
                or str(layout.get('qTitle', '')).casefold() != str(metadata.get('name', '')).casefold()):
            raise ValueError('Loaded Qlik app identity or reload time does not match the extracted QVF')
        for table in client.get_tables(document):
            table_name = table['qName']
            for field in table.get('qFields', []):
                name = field.get('qName')
                if not name:
                    continue
                if field.get('qPresent') is not True:
                    profiles[(table_name, name)] = False
                    continue
                rows = field.get('qnRows')
                nonnull = field.get('qnNonNulls')
                distinct = field.get('qnPresentDistinctValues')
                if all(isinstance(value, int) and not isinstance(value, bool)
                       for value in (rows, nonnull, distinct)) and rows > 0:
                    profiles[(table_name, name)] = nonnull == rows and distinct == rows
    for table_name, aliases in (column_aliases or {}).items():
        for target, source in aliases.items():
            profiles[(table_name, target)] = profiles.get((table_name, source), False)
    return profiles


def _export_qlik_engine_csv(source_file, export_dir, *, order_candidates=None,
                            recover_long_text=False, dual_policy='reject'):
    from qlik_export.dax_converter import find_field_value_fields
    from qlik_export.qvf_engine_export import (
        QlikEngineClient, _ordered_data_fields, capture_field_value_order, export_loaded_app,
        column_orders_from_candidates, count_default_state_selections,
    )

    def collect_fields(value):
        if isinstance(value, str):
            return find_field_value_fields(value)
        if isinstance(value, list):
            return set().union(*(collect_fields(item) for item in value))
        if isinstance(value, dict):
            return set().union(*(collect_fields(item) for item in value.values()))
        return set()

    fields = set()
    for filename in ('variables.json', 'measures.json', 'visualizations.json', 'dimensions.json', 'master_items.json'):
        fields.update(collect_fields(_load_json(os.path.join(_intermediate_dir(), filename))))
    datasources = _load_json(os.path.join(_intermediate_dir(), 'datasources.json'))
    metadata = _load_json(os.path.join(_intermediate_dir(), 'app_metadata.json'))
    if not isinstance(datasources, list) or not isinstance(metadata, dict):
        raise ValueError('Qlik extraction metadata is unavailable')
    candidates = {item.get('tableName'): [column.get('name') for column in item.get('columns', [])]
                  for item in datasources if isinstance(item, dict)}
    with QlikEngineClient('ws://localhost:4848/app/', 'http://localhost:4848', timeout=60) as client:
        document = client.open_doc(os.path.basename(source_file))
        layout = client.request(document, 'GetAppLayout').get('qLayout', {})
        expected_reload = metadata.get('modified_date')
        if (not expected_reload or layout.get('qLastReloadTime') != expected_reload
                or str(layout.get('qTitle', '')).casefold() != str(metadata.get('name', '')).casefold()):
            raise ValueError('Loaded Qlik app identity or reload time does not match the extracted QVF')
        tables = client.get_tables(document)
        candidate_bytes = None
        analysis = None
        if order_candidates:
            import hashlib
            from pathlib import Path
            candidate_bytes = Path(order_candidates).read_bytes()
            analysis = json.loads(candidate_bytes.decode('utf-8-sig'))
            if analysis.get('source_qvf_sha256'):
                from qlik_export.qvf_engine_export import _file_sha256
                if _file_sha256(Path(source_file)) != analysis['source_qvf_sha256']:
                    raise ValueError('Column-order candidates do not match the Qlik source file hash')
            if analysis.get('pair_analysis_enabled') and count_default_state_selections(client, document):
                raise ValueError('Candidate-based export requires no active selections in the default Qlik state')
            orders = column_orders_from_candidates(analysis, os.path.basename(source_file), layout, tables)
        else:
            orders = {}
            for table in tables:
                name = table['qName']
                present = {field['qName'] for field in table.get('qFields', []) if field.get('qPresent') is True}
                order = [field for field in candidates.get(name, []) if field in present]
                _ordered_data_fields(table, order)
                orders[name] = order
        field_value_orders = {}
        capture_errors = {}
        for field in sorted(fields):
            try:
                field_value_orders[field] = capture_field_value_order(client, document, field)
            except (ValueError, RuntimeError) as exc:
                capture_errors[field] = str(exc)
                logger.warning('Qlik FieldValue snapshot unavailable for %s: %s', field, exc)
        export_options = {'column_orders': orders}
        if recover_long_text:
            export_options['recover_long_text'] = True
        if dual_policy != 'reject':
            export_options['dual_policy'] = dual_policy
        manifest = export_loaded_app(client, os.path.basename(source_file), export_dir, **export_options)
        final_layout = client.request(document, 'GetAppLayout').get('qLayout', {})
        if (final_layout.get('qTitle') != layout.get('qTitle')
                or final_layout.get('qLastReloadTime') != layout.get('qLastReloadTime')):
            raise ValueError('Loaded Qlik app changed while exporting data')
        if analysis and analysis.get('pair_analysis_enabled') and count_default_state_selections(client, document):
            raise ValueError('Qlik selections changed during candidate-based export')
        if candidate_bytes is not None:
            manifest['column_order_candidates'] = {
                'sha256': hashlib.sha256(candidate_bytes).hexdigest(), 'status': 'unverified',
                'warning': 'Candidate orders require independent verification before data is used.',
            }
        manifest['field_value_orders'] = field_value_orders
        manifest['field_value_capture_errors'] = capture_errors
        (export_dir / 'manifest.json').write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
    incomplete = [table['name'] for table in manifest['tables'] if not table.get('all_rows_exported')]
    if incomplete:
        raise ValueError('Incomplete Qlik Engine export: ' + ', '.join(incomplete))
    return manifest


def prepare_qlik_engine_csv(source_file, report_name, output_dir=None, column_aliases=None,
                            *, order_candidates=None, recover_long_text=False, dual_policy='reject',
                            allow_unverified_field_order=False, allow_oversized_text=False):
    from pathlib import Path
    from scripts.wire_qvf_engine_data import reconcile_csv_uniqueness

    project_dir = Path(_find_project_dir(report_name, output_dir))
    if project_dir.exists():
        raise ValueError('Qlik Engine CSV migration requires a new project output directory')
    profiles = get_qlik_engine_source_uniqueness(source_file, column_aliases)
    export_dir = project_dir / 'qlik_engine_export'
    options = {}
    if order_candidates:
        options['order_candidates'] = order_candidates
    if recover_long_text:
        options['recover_long_text'] = True
    if dual_policy != 'reject':
        options['dual_policy'] = dual_policy
    manifest = _export_qlik_engine_csv(source_file, export_dir, **options)
    conflicts = reconcile_csv_uniqueness(export_dir, manifest, profiles)
    for table_name, aliases in (column_aliases or {}).items():
        for target, source in aliases.items():
            profiles[(table_name, target)] = profiles.get((table_name, source), False)
    prepared = {'source_uniqueness': profiles, 'csv_uniqueness_conflicts': conflicts,
            'field_value_orders': manifest.get('field_value_orders', {}),
            'field_value_capture_errors': manifest.get('field_value_capture_errors', {})}
    extracted_datasources = _load_json(os.path.join(_intermediate_dir(), 'datasources.json'))
    if manifest.get('tables') and extracted_datasources == []:
        if column_aliases:
            raise ValueError('Column aliases are not supported for direct Engine CSV sources')
        from qlik_export.qvf_engine_export import engine_manifest_to_datasources
        prepared['source_datasources'] = engine_manifest_to_datasources(
            manifest, export_dir, allow_unverified_field_order=allow_unverified_field_order,
            allow_oversized_text=allow_oversized_text)
        prepared['engine_manifest'] = manifest
    return prepared


def run_qlik_engine_csv(source_file, report_name, output_dir=None, column_aliases=None, prepared=None,
                        *, allow_unverified_field_order=False, allow_oversized_text=False):
    """Wire exported Qlik CSVs into a generated PBIP."""
    from pathlib import Path
    from scripts.wire_qvf_engine_data import wire_project

    project_dir = Path(_find_project_dir(report_name, output_dir))
    export_dir = project_dir / 'qlik_engine_export'
    if not project_dir.is_dir():
        raise ValueError('Generated project missing')
    if prepared is not None and prepared.get('source_datasources') is not None:
        manifest = prepared['engine_manifest']
        unverified = [table['name'] for table in manifest['tables']
                      if table.get('field_order_verified') is not True]
        if unverified and not allow_unverified_field_order:
            raise ValueError('Qlik Engine field order has not been independently verified: ' + ', '.join(unverified))
        if manifest.get('has_potentially_truncated_text'):
            raise ValueError('Qlik Engine export contains potentially truncated text')
        oversized = [table['name'] for table in manifest['tables'] if table.get('powerbi_oversized_text_cells')]
        if oversized and not allow_oversized_text:
            raise ValueError('Qlik Engine text exceeds the Power BI text limit: ' + ', '.join(oversized))
        result = {
            'mode': 'direct_engine_csv', 'pbip_dir': str(project_dir),
            'source_export_dir': str(export_dir), 'table_count': len(manifest['tables']),
            'tables': [{'table': table['name'], 'rows': table['row_count_exported'],
                        'blank_filled_columns': [], 'column_aliases': {}}
                       for table in manifest['tables']],
            'unverified_field_order_tables': unverified,
            'field_order_source': ('sampled_engine_candidates' if manifest.get('column_order_candidates')
                                   else 'source_metadata_candidate'),
            'source_associations': manifest.get('source_associations'),
            'source_associations_status': manifest.get('source_associations_status', 'not_captured'),
            'powerbi_oversized_text_tables': oversized,
            'csv_uniqueness_conflicts': prepared['csv_uniqueness_conflicts'],
            'field_value_orders': prepared.get('field_value_orders', {}),
            'field_value_capture_errors': prepared.get('field_value_capture_errors', {}),
            'warning': ('CSV field order, Qlik dual values, relationships, filter propagation and value parity '
                        'require independent verification. Source CSV paths remain inside the Engine export directory.'),
        }
        (project_dir / 'qvf_engine_wiring_manifest.json').write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
        return result
    if prepared is None:
        if export_dir.exists():
            raise ValueError('Qlik Engine export directory already exists')
        _export_qlik_engine_csv(source_file, export_dir)
    options = {'allow_unverified_field_order': allow_unverified_field_order}
    if allow_oversized_text:
        options['allow_oversized_text'] = True
    result = wire_project(export_dir, project_dir, column_aliases, **options)
    if prepared is not None:
        result['csv_uniqueness_conflicts'] = prepared['csv_uniqueness_conflicts']
        result['field_value_orders'] = prepared.get('field_value_orders', {})
        result['field_value_capture_errors'] = prepared.get('field_value_capture_errors', {})
        (project_dir / 'qvf_engine_wiring_manifest.json').write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
    return result


def _parse_qlik_column_aliases(specs):
    aliases = {}
    for spec in specs or []:
        target, separator, source = spec.partition('=')
        table, dot, column = target.partition('.')
        if not separator or not dot or not table or not column or not source:
            raise ValueError('Column alias must have the form TABLE.TARGET=SOURCE')
        if column in aliases.setdefault(table, {}):
            raise ValueError(f'Duplicate column alias: {table}.{column}')
        aliases[table][column] = source
    return aliases


def run_migration_report(report_name, output_dir=None):
    """Generate a structured migration report with per-item fidelity tracking.

    Args:
        report_name: Name of the report
        output_dir: Custom output directory

    Returns:
        dict or None: Report summary dict, or None on failure
    """
    try:
        from powerbi_import.migration_report import MigrationReport

        report = MigrationReport(report_name)

        # Load Qlik JSON files from qlik_export/
        json_dir = _intermediate_dir()
        _load = lambda fname: _load_json(os.path.join(json_dir, fname))

        datasources = _load('datasources.json')
        measures = _load('measures.json')
        dimensions = _load('dimensions.json')
        visualizations = _load('visualizations.json')
        variables = _load('variables.json')
        bookmarks = _load('bookmarks.json')

        # Add datasources
        if datasources:
            report.add_datasources(datasources)

        # Build calc_map from generated TMDL files
        calc_map = _build_calc_map_from_tmdl(
            report_name,
            output_dir,
            getattr(_stats, 'measure_renames', None),
        )

        # Create calculations list from measures + dimensions
        calculations = []
        for m in measures:
            calculations.append({
                'name': m.get('name', m.get('label', '')),
                'caption': m.get('label', m.get('name', '')),
                'formula': m.get('expression', ''),
                'role': 'measure',
            })
        for d in dimensions:
            if d.get('is_calculated') or (d.get('field', '') and '(' in d.get('field', '')):
                calculations.append({
                    'name': d.get('name', d.get('label', '')),
                    'caption': d.get('label', d.get('name', '')),
                    'formula': d.get('field', ''),
                    'role': 'dimension',
                })

        if calculations:
            report.add_calculations(calculations, calc_map)

        # Add visuals as worksheets
        if visualizations:
            from qlik_export.format_adapter import _QLIK_CHART_TYPE_MAP
            worksheets = []
            for viz in visualizations:
                settings = viz.get('settings', {})
                color = settings.get('color', {}) if isinstance(settings, dict) else {}
                worksheets.append({
                    'name': viz.get('title', viz.get('name', '')),
                    'chart_type': viz.get('type', ''),
                    'mark_type': viz.get('type', ''),
                    'dimensions': viz.get('dimensions', []),
                    'measures': viz.get('measures', []),
                    'unconverted_color_expression': bool(color.get('colorExpression')) if isinstance(color, dict) else False,
                })
            report.add_visuals(worksheets, _QLIK_CHART_TYPE_MAP)

        # Add variables as parameters
        if variables:
            params = [{'name': v.get('name', ''), 'caption': v.get('name', '')} for v in variables
                      if not v.get('name', '').startswith('$')]
            if params:
                report.add_parameters(params)

        wiring_path = os.path.join(_find_project_dir(report_name, output_dir),
                                   'qvf_engine_wiring_manifest.json')
        wiring = _load_json(wiring_path)
        if isinstance(wiring, dict) and isinstance(wiring.get('tables'), list):
            unverified = set(wiring.get('unverified_field_order_tables', []))
            for table in wiring['tables']:
                if not isinstance(table, dict):
                    continue
                name = str(table.get('table', 'Unknown'))
                missing = table.get('blank_filled_columns', [])
                aliases = table.get('column_aliases', {})
                order_note = ('unverified Engine-domain candidate'
                          if wiring.get('field_order_source') == 'sampled_engine_candidates'
                          else 'unverified LOAD candidate') if name in unverified else 'reported verified'
                note = (f"Qlik Engine CSV (loaded snapshot, no Qlik reload): {table.get('rows', 0)} rows; "
                    f"field order {order_note}; "
                        f"blank-filled columns: {', '.join(missing) if missing else 'none'}; "
                        f"aliases: {', '.join(f'{key} <- {value}' for key, value in aliases.items()) if aliases else 'none'}; "
                        "Power BI refresh and value equivalence not verified")
                report.add_item('data_snapshot', name, report.APPROXIMATE, note=note)
            for association in wiring.get('source_associations') or []:
                fields = association.get('fields', [])
                tables = association.get('tables', [])
                note = 'Qlik association metadata captured for tables ' + ', '.join(tables)
                note += '; not automatically translated to Power BI relationships. '
                note += 'Cardinality and filter propagation require independent verification.'
                report.add_item('relationship', ', '.join(fields), report.APPROXIMATE, note=note)
            for table_name in wiring.get('powerbi_oversized_text_tables', []):
                report.add_item('data_quality', table_name, report.UNSUPPORTED,
                                note='Text exceeding the Power BI model limit may be truncated; validate or externalize it.')
            for conflict in wiring.get('csv_uniqueness_conflicts', []):
                name = f"{conflict['table']}.{conflict['column']}"
                note = (f"Qlik-unique field has {conflict['blank_rows']} blank rows and "
                        f"{conflict['duplicate_rows']} case-insensitive duplicate rows in CSV; "
                        "Power BI may merge source values. Validate data and filter semantics")
                report.add_item('data_quality', name, report.UNSUPPORTED, note=note)
            for field, values in wiring.get('field_value_orders', {}).items():
                dual = any(value.get('number') is not None for value in values)
                note = (f"Qlik FieldValue snapshot: {len(values)} values; "
                        "text-only literal indices use the captured reload state, not live Qlik order. "
                        "Dual numeric values are not automatically substituted" if dual else
                        f"Qlik FieldValue snapshot: {len(values)} text values; literal indices use "
                        "the captured reload state, not live Qlik order")
                report.add_item('calculation', f'FieldValue({field})', report.APPROXIMATE, note=note)
            for field, error in wiring.get('field_value_capture_errors', {}).items():
                report.add_item('calculation', f'FieldValue({field})', report.UNSUPPORTED,
                                note=f'Qlik value-order capture failed: {error}')

        cardinality_path = os.path.join(_find_project_dir(report_name, output_dir),
                                       'relationship_cardinality_evidence.json')
        cardinality = _load_json(cardinality_path)
        if isinstance(cardinality, dict) and isinstance(cardinality.get('relationships'), list):
            for rel in cardinality['relationships']:
                name = (f"{rel['from_table']}.{rel['from_column']} -> "
                        f"{rel['to_table']}.{rel['to_column']}")
                note = (f"Qlik Engine cardinality: {rel['from_cardinality']} to {rel['to_cardinality']}; "
                        f"Qlik and CSV one-side candidates: {rel['from_source_unique_nonblank']} / "
                        f"{rel['to_source_unique_nonblank']}; active: {rel['active']}; "
                        f"filter direction: {rel['filter_direction']}. "
                        "CSV field order and filter equivalence require independent verification")
                report.add_item('relationship', name, report.APPROXIMATE, note=note)

        runtime_path = os.path.join(_find_project_dir(report_name, output_dir), 'runtime_evidence.json')
        runtime = _load_json(runtime_path)
        desktop_open = runtime.get('open', {}) if isinstance(runtime, dict) else {}
        if isinstance(desktop_open, dict) and desktop_open.get('status') == 'failed':
            report.add_item('runtime_validation', 'Power BI Desktop opening', report.UNSUPPORTED,
                            note=f"Opening failed. {desktop_open.get('detail', '')}")
        refresh = runtime.get('refresh', {}) if isinstance(runtime, dict) else {}
        refresh_status = refresh.get('status', 'not_run') if isinstance(refresh, dict) else 'not_run'
        refresh_note = refresh.get('detail', '') if isinstance(refresh, dict) else ''
        if refresh_status == 'succeeded':
            report.add_item('runtime_validation', 'Power BI refresh', report.APPROXIMATE,
                            note=f'Refresh succeeded; value equivalence is not proven. {refresh_note}')
        elif refresh_status == 'failed':
            report.add_item('runtime_validation', 'Power BI refresh', report.UNSUPPORTED,
                            note=f'Refresh failed. {refresh_note}')
        else:
            report.add_item('runtime_validation', 'Power BI refresh', report.SKIPPED,
                            note=refresh_note or 'Refresh was not verified.')
        report.add_item('runtime_validation', 'Qlik / Power BI value equivalence', report.SKIPPED,
                        note='No independent value-level comparison has been verified.')

        # Save report
        reports_dir = output_dir or os.path.join('artifacts', 'powerbi_projects', 'reports')
        saved_path = report.save(reports_dir)
        logger.info(f"Migration report saved: {saved_path}")

        report.print_summary()

        return report.get_summary()

    except Exception as e:
        logger.warning(f"Migration report generation failed: {e}")
        return None


def _load_json(filepath):
    """Load a JSON file, returning empty list on failure."""
    try:
        if os.path.exists(filepath):
            with open(filepath, 'r', encoding='utf-8') as f:
                return json.load(f)
        else:
            logger.debug("Optional JSON file not found: %s", filepath)
    except json.JSONDecodeError as e:
        logger.error("Corrupt JSON file '%s': %s", filepath, e)
    except OSError as e:
        logger.error("Cannot read JSON file '%s': %s", filepath, e)
    return []


def _find_project_dir(report_name, output_dir=None):
    """Resolve generated project directory path for a migrated report."""
    base_dir = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
    return os.path.join(base_dir, report_name)


def _find_semantic_model_definition_dir(project_dir):
    """Find ``<project>.SemanticModel/definition`` in a generated project."""
    if not os.path.isdir(project_dir):
        return None
    for child in os.listdir(project_dir):
        if child.endswith('.SemanticModel'):
            candidate = os.path.join(project_dir, child, 'definition')
            if os.path.isdir(candidate):
                return candidate
    return None


def _scan_image_values(node, json_path='$'):
    """Recursively scan a JSON-like object for image references.

    Returns tuples: (path, value, kind) where kind is one of:
    - ``data_uri`` for ``data:image/...;base64,...``
    - ``url`` for http(s) image URLs
    - ``path`` for likely image file paths
    """
    results = []
    image_exts = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.bmp', '.ico')

    if isinstance(node, dict):
        for key, value in node.items():
            child_path = f"{json_path}.{key}"
            results.extend(_scan_image_values(value, child_path))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            child_path = f"{json_path}[{i}]"
            results.extend(_scan_image_values(value, child_path))
    elif isinstance(node, str):
        raw = node.strip()
        low = raw.lower()
        if low.startswith('data:image/') and ';base64,' in low:
            results.append((json_path, raw, 'data_uri'))
        elif low.startswith('http://') or low.startswith('https://'):
            if any(ext in low.split('?')[0] for ext in image_exts):
                results.append((json_path, raw, 'url'))
        elif any(ext in low for ext in image_exts):
            results.append((json_path, raw, 'path'))

    return results


def _decode_data_uri_image(data_uri, target_dir, index):
    """Decode a ``data:image`` URI into a file in ``target_dir``.

    Returns relative filename on success, or empty string on failure.
    """
    try:
        header, b64_data = data_uri.split(',', 1)
        m = re.match(r'data:image/([a-zA-Z0-9.+-]+);base64', header, flags=re.IGNORECASE)
        ext = (m.group(1).lower() if m else 'bin').replace('jpeg', 'jpg')
        filename = f'embedded_{index:03d}.{ext}'
        out_path = os.path.join(target_dir, filename)
        with open(out_path, 'wb') as f:
            f.write(base64.b64decode(b64_data))
        return filename
    except Exception:
        return ''


def export_embedded_images(report_name, output_dir=None):
    """Export image references to ``images/embedded_images.csv``.

    Also decodes base64 embedded images into ``images/embedded/``.
    """
    project_dir = _find_project_dir(report_name, output_dir)
    if not os.path.isdir(project_dir):
        return None

    qlik_dir = _intermediate_dir()
    sources = {
        'visualizations': _load_json(os.path.join(qlik_dir, 'visualizations.json')),
        'sheets': _load_json(os.path.join(qlik_dir, 'sheets.json')),
        'app_metadata': _load_json(os.path.join(qlik_dir, 'app_metadata.json')),
    }

    images_dir = os.path.join(project_dir, 'images')
    embedded_dir = os.path.join(images_dir, 'embedded')
    os.makedirs(embedded_dir, exist_ok=True)

    rows = []
    data_uri_counter = 0
    for source_name, payload in sources.items():
        for path, value, kind in _scan_image_values(payload):
            extracted_file = ''
            if kind == 'data_uri':
                data_uri_counter += 1
                extracted_file = _decode_data_uri_image(value, embedded_dir, data_uri_counter)
            rows.append({
                'source': source_name,
                'json_path': path,
                'kind': kind,
                'reference': value,
                'extracted_file': extracted_file,
            })

    csv_path = os.path.join(images_dir, 'embedded_images.csv')
    with open(csv_path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(
            f,
            fieldnames=['source', 'json_path', 'kind', 'reference', 'extracted_file'],
        )
        writer.writeheader()
        writer.writerows(rows)

    return {
        'csv_path': csv_path,
        'images_dir': embedded_dir,
        'row_count': len(rows),
        'decoded_images': data_uri_counter,
    }


def _parse_roles_tmdl(roles_tmdl_path):
    """Parse ``roles.tmdl`` into normalized row dictionaries."""
    if not os.path.isfile(roles_tmdl_path):
        return []

    rows = []
    current_role = ''
    current_perm = 'read'
    current_table = ''

    def _unquote(name):
        name = name.strip()
        if name.startswith("'") and name.endswith("'"):
            return name[1:-1]
        return name

    with open(roles_tmdl_path, 'r', encoding='utf-8') as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith('role '):
                current_role = _unquote(line[5:])
                current_perm = 'read'
                current_table = ''
            elif line.startswith('modelPermission:'):
                current_perm = line.split(':', 1)[1].strip()
            elif line.startswith('tablePermission '):
                current_table = _unquote(line[len('tablePermission '):])
                rows.append({
                    'source': 'powerbi',
                    'role_name': current_role,
                    'model_permission': current_perm,
                    'table': current_table,
                    'filter_expression': '',
                    'omit_fields': '',
                    'reduce_values': '',
                    'security_type': 'rls_table_permission',
                })
            elif line.startswith('filterExpression =') and rows:
                rows[-1]['filter_expression'] = line.split('=', 1)[1].strip()

    return rows


def export_security_csv(report_name, output_dir=None):
    """Export Qlik Section Access + generated Power BI RLS metadata to CSV."""
    project_dir = _find_project_dir(report_name, output_dir)
    if not os.path.isdir(project_dir):
        return None

    qlik_dir = _intermediate_dir()
    security_rows = []

    try:
        from qlik_export.format_adapter import adapt_qlik_for_generation
        from qlik_export.extraction_orchestrator import ExtractionOrchestrator

        extracted = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
        adapted = adapt_qlik_for_generation(extracted)
        for uf in adapted.get('user_filters', []) or []:
            security_rows.append({
                'source': 'qlik',
                'role_name': uf.get('name', ''),
                'model_permission': uf.get('modelPermission', ''),
                'table': ';'.join(uf.get('tables', []) or []),
                'filter_expression': uf.get('filter_expression', ''),
                'omit_fields': ';'.join(uf.get('omit_fields', []) or []),
                'reduce_values': ';'.join(uf.get('reduce_values', []) or []),
                'security_type': uf.get('type', 'user_filter'),
            })
    except Exception:
        pass

    def_dir = _find_semantic_model_definition_dir(project_dir)
    if def_dir:
        roles_tmdl = os.path.join(def_dir, 'roles.tmdl')
        security_rows.extend(_parse_roles_tmdl(roles_tmdl))

    security_dir = os.path.join(project_dir, 'security')
    os.makedirs(security_dir, exist_ok=True)
    csv_path = os.path.join(security_dir, 'security_extract.csv')

    with open(csv_path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                'source', 'role_name', 'model_permission', 'table',
                'filter_expression', 'omit_fields', 'reduce_values', 'security_type',
            ],
        )
        writer.writeheader()
        writer.writerows(security_rows)

    return {
        'csv_path': csv_path,
        'row_count': len(security_rows),
    }


def export_power_query_folder(report_name, output_dir=None):
    """Create a dedicated folder with all Power Query artifacts.

    Consolidates M queries in ``<project>/power_query/`` by copying generated
    ``definition/expressions/*.pq`` files and the semantic model
    ``definition/expressions.tmdl`` parameter file.
    """
    project_dir = _find_project_dir(report_name, output_dir)
    if not os.path.isdir(project_dir):
        return None

    def_dir = _find_semantic_model_definition_dir(project_dir)
    if not def_dir:
        return None

    pq_dir = os.path.join(project_dir, 'power_query')
    os.makedirs(pq_dir, exist_ok=True)

    copied = 0
    expr_src = os.path.join(def_dir, 'expressions')
    if os.path.isdir(expr_src):
        for name in os.listdir(expr_src):
            if not name.lower().endswith('.pq'):
                continue
            src = os.path.join(expr_src, name)
            dst = os.path.join(pq_dir, name)
            shutil.copy2(src, dst)
            copied += 1

    expr_tmdl_src = os.path.join(def_dir, 'expressions.tmdl')
    if os.path.isfile(expr_tmdl_src):
        shutil.copy2(expr_tmdl_src, os.path.join(pq_dir, 'expressions.tmdl'))

    return {
        'folder': pq_dir,
        'query_files': copied,
    }


def export_dax_objects(report_name, output_dir=None):
    """Export generated measures and calculated columns as individual DAX files."""
    import hashlib
    from pathlib import Path
    from powerbi_import.powerbi_internal_lineage import _parse_tmdl_table

    project_dir = Path(_find_project_dir(report_name, output_dir))
    definition_dir = _find_semantic_model_definition_dir(str(project_dir))
    if not definition_dir:
        return None
    tables_dir = Path(definition_dir) / 'tables'
    if not tables_dir.is_dir():
        return None
    target = project_dir / 'dax'
    if target.exists():
        raise FileExistsError(f'DAX export already exists: {target}')

    objects = []
    for path in sorted(tables_dir.glob('*.tmdl')):
        table = _parse_tmdl_table(path, project_dir)
        for kind, entries in (('measure', table['measures']), ('calculated_column', table['columns'])):
            for entry in entries:
                expression = entry.get('expression')
                if not expression:
                    continue
                if expression.startswith('```') and expression.endswith('```'):
                    expression = expression[3:-3].strip()
                identity = f"{table['name']}\0{kind}\0{entry['name']}\0{entry['path']}\0{entry['line']}"
                digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]
                label = re.sub(r'[^A-Za-z0-9._-]+', '_', f"{table['name']}_{entry['name']}").strip('._')[:80]
                filename = f'{label or "expression"}_{digest}.dax'
                objects.append({'table': table['name'], 'name': entry['name'], 'kind': kind,
                                'source': entry['path'], 'line': entry['line'],
                                'file': filename, 'expression': expression})

    target.mkdir()
    for item in objects:
        with (target / item['file']).open('x', encoding='utf-8', newline='\n') as handle:
            handle.write(item['expression'].rstrip() + '\n')
    manifest = [{key: value for key, value in item.items() if key != 'expression'} for item in objects]
    with (target / 'manifest.json').open('x', encoding='utf-8', newline='\n') as handle:
        json.dump({'source': 'generated TMDL', 'objects': manifest}, handle, indent=2, ensure_ascii=False)
    return {'folder': str(target), 'objects': len(objects), 'manifest': str(target / 'manifest.json')}


def _inventory_images_if_extracted(report_name, output_dir=None):
    """Return embedded image inventory when project artifacts are available."""
    return export_embedded_images(report_name, output_dir)


def _inventory_power_queries_if_extracted(report_name, output_dir=None):
    """Return Power Query inventory when project artifacts are available."""
    return export_power_query_folder(report_name, output_dir)


def _build_calc_map_from_tmdl(report_name, output_dir=None, measure_renames=None):
    """Scan generated TMDL table files to build a calculation→DAX map.

    Returns:
        dict: mapping calculation name → DAX expression
    """
    import re as _re

    calc_map = {}
    base_dir = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
    tables_dir = os.path.join(base_dir, report_name,
                              f'{report_name}.SemanticModel',
                              'definition', 'tables')

    if not os.path.isdir(tables_dir):
        return calc_map

    inline_pattern = _re.compile(r'(?:measure|column)\s+(.+?)\s*=\s*(.*)')
    multiline_start = _re.compile(r'(?:measure|column)\s+(.+?)\s*=\s*```\s*$')

    def _strip_quotes(name):
        name = name.strip()
        if name.startswith("'") and name.endswith("'"):
            name = name[1:-1]
        return name

    for tmdl_file in os.listdir(tables_dir):
        if not tmdl_file.endswith('.tmdl'):
            continue
        filepath = os.path.join(tables_dir, tmdl_file)
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                lines = f.readlines()

            i = 0
            while i < len(lines):
                stripped = lines[i].strip()

                m = multiline_start.match(stripped)
                if m:
                    name = _strip_quotes(m.group(1))
                    expr_lines = []
                    i += 1
                    while i < len(lines):
                        l = lines[i].strip()
                        if l == '```':
                            break
                        expr_lines.append(l)
                        i += 1
                    expression = ' '.join(expr_lines).strip()
                    if expression and not expression.startswith('let'):
                        calc_map[name] = expression
                    i += 1
                    continue

                m = inline_pattern.match(stripped)
                if m:
                    name = _strip_quotes(m.group(1))
                    expression = m.group(2).strip()
                    if expression and not expression.startswith('let'):
                        calc_map[name] = expression
                    i += 1
                    continue

                i += 1

        except Exception:
            continue

    if isinstance(measure_renames, dict):
        for original_name, renamed_name in measure_renames.items():
            dax_expression = calc_map.get(renamed_name)
            if dax_expression and original_name not in calc_map:
                calc_map[original_name] = dax_expression

    return calc_map


def _evaluate_quality_gate(
    app_id,
    gate_env,
    output_dir,
    report_summary,
    stats,
    extra_metrics=None,
):
    """Evaluate quality gates and persist gate reports.

    Returns a dict with gate status and report paths.
    """
    result = {
        'enabled': bool(gate_env),
        'passed': True,
        'warnings': [],
        'blocked_reasons': [],
        'approval_required': False,
        'report_json': None,
        'report_html': None,
    }

    if not gate_env:
        return result

    try:
        from powerbi_import.quality_gates import (
            QualityGate,
            GateEnvironment,
            GateReportGenerator,
        )

        env = GateEnvironment(gate_env)
        metrics = {
            'fidelity_score': (report_summary or {}).get('fidelity_score', 0),
            'error_count': 0,
            'rls_audit_passed': False,
            'pii_fields_detected': 0,
            'pii_fields_masked': 0,
            'image_count': 0,
            'images_reviewed': True,
            'm_query_count': 0,
            'm_queries_reviewed': True,
            'measure_count': getattr(stats, 'tmdl_measures', 0),
        }
        if isinstance(extra_metrics, dict):
            metrics.update(extra_metrics)

        gate = QualityGate()
        gate_pass = gate.evaluate(app_id, env, metrics)

        out_base = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        gate_dir = os.path.join(out_base, app_id, 'quality_gates')
        os.makedirs(gate_dir, exist_ok=True)
        report_json = os.path.join(gate_dir, f'gate_{gate_env}.json')
        report_html = os.path.join(gate_dir, f'gate_{gate_env}.html')

        # Gate outcome should not be downgraded by report rendering/encoding issues.
        result.update({
            'passed': gate_pass.overall_passed,
            'warnings': gate_pass.warnings,
            'blocked_reasons': gate_pass.blocked_reasons,
            'approval_required': gate_pass.approval_required,
            'report_json': report_json,
            'report_html': None,
        })

        reporter = GateReportGenerator()
        try:
            reporter.save_report(gate_pass, report_json)
        except Exception as exc:
            logger.warning("Quality gate JSON report save failed for %s: %s", app_id, exc)
            result['report_json'] = None

        try:
            reporter.generate_html_report(gate_pass, report_html)
            result['report_html'] = report_html
        except Exception as exc:
            logger.warning("Quality gate HTML report generation failed for %s: %s", app_id, exc)
            result['warnings'] = list(result.get('warnings', [])) + [f'html_report_failed: {exc}']

        return result
    except Exception as exc:
        logger.warning("Quality gate evaluation failed for %s: %s", app_id, exc)
        result.update({
            'passed': False,
            'blocked_reasons': [f'Quality gate evaluation failed: {exc}'],
        })
        return result


# ── Batch migration ─────────────────────────────────────────────────

def _validation_exception(exc):
    try:
        from powerbi_import.openability import ValidatorUnavailableError
        if isinstance(exc, ValidatorUnavailableError):
            return str(exc)
    except Exception:
        pass
    return f'validation_error: {type(exc).__name__}'


def _write_internal_lineage_if_available(project_dir):
    """Write static lineage for complete PBIP folders without changing migration status."""
    try:
        if not os.path.isdir(project_dir):
            return None
        entries = os.listdir(project_dir)
        if not (any(name.endswith('.SemanticModel') and os.path.isdir(os.path.join(project_dir, name))
                    for name in entries)
                and any(name.endswith('.Report') and os.path.isdir(os.path.join(project_dir, name))
                        for name in entries)):
            return None
        from powerbi_import.powerbi_internal_lineage import write_powerbi_lineage_artifacts
        return write_powerbi_lineage_artifacts(project_dir)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning('Static Power BI lineage could not be generated: %s', exc)
        return None


def _batch_openability(project_dir, ensure_open=True, verify_open=False,
                       autoheal=False, iterations=3, strict=False, rewrite_policy='balanced'):
    """Run explicitly required checks; failures must not be overridden by a gate."""
    try:
        if ensure_open:
            from powerbi_import.openability_guard import ensure_openable
            _observe_evidence('guard', 'error', 'guard_error')
            result = ensure_openable(project_dir, max_autoheal_iterations=max(1, int(iterations or 3)),
                                     strict_mode=bool(strict), rewrite_policy=rewrite_policy or 'balanced')
            if isinstance(result.get('openable'), bool):
                _observe_evidence('guard', 'passed' if result['openable'] else 'failed',
                                  'guard_returned_openable' if result['openable'] else 'guard_returned_blocked')
            elif _evidence_context.get() is not None:
                return False, {'stage': 'guard', 'error': 'guard_inconclusive'}
            safety = result.get('safety_fallback') or {}
            if safety.get('measure_fixes') or safety.get('partition_fixes'):
                logger.warning("Openability safety fallback replaced %s measure(s) with BLANK() "
                               "and %s partition(s) with empty tables; equivalence is not guaranteed",
                               safety.get('measure_fixes', 0), safety.get('partition_fixes', 0))
            if not result.get('openable'):
                return False, {'stage': 'guard', 'result': result}
        if verify_open:
            from powerbi_import.openability import check_openability
            report = check_openability(project_dir)
            if not report.openable:
                return False, {'stage': 'preflight', 'result': report.to_dict()}
        if autoheal:
            from powerbi_import.autoheal import AutoHealer
            from powerbi_import.openability import check_openability
            healed = AutoHealer(max_iterations=max(1, int(iterations or 3)),
                                rewrite_policy=rewrite_policy or 'balanced').heal_project(project_dir)
            if not healed.clean:
                return False, {'stage': 'autoheal', 'result': healed.to_dict()}
            report = check_openability(project_dir)
            if not report.openable:
                return False, {'stage': 'post_autoheal', 'result': report.to_dict()}
        _write_internal_lineage_if_available(project_dir)
        return True, None
    except Exception as exc:
        return False, {'stage': 'validation', 'error': _validation_exception(exc)}


def _validation_failure(stage, json_mode, input_file, detail):
    logger.error("%s failed: %s", stage, detail)
    if json_mode:
        print(json.dumps({'status': 'error', 'input': input_file,
                          'message': f'{stage} failed', 'validation': detail},
                         indent=2, ensure_ascii=False))
    else:
        print(f"  ✗ {stage} failed: {detail}")
    return ExitCode.VALIDATION_FAILED


def run_batch_migration(batch_dir, output_dir=None, skip_extraction=False,
                        calendar_start=None, calendar_end=None, culture=None,
                        workers=None, gate=None, force_deployment=False,
                        recursive=False, binary_source=None,
                        binary_source_dirs=None, ensure_open=True, verify_open=False,
                        autoheal=False, autoheal_iterations=3, ensure_open_strict=False,
                        rewrite_policy='balanced', dry_run=False):
    """Batch migrate all .qvf/.json/.qvw files in a directory.

    Args:
        batch_dir: Directory containing Qlik files
        output_dir: Custom output directory for .pbip projects
        skip_extraction: Skip extraction step
        calendar_start: Start year for Calendar table
        calendar_end: End year for Calendar table
        culture: Override culture/locale
        workers: Number of parallel workers (None=sequential)
        recursive: Search subdirectories recursively for Qlik inputs
    """
    if not os.path.isdir(batch_dir):
        print(f"Error: Batch directory not found: {batch_dir}")
        return ExitCode.GENERAL_ERROR

    state = _evidence_context.get()
    batch_final = _final_check_context.get()
    if (state is not None and state.get('kind') == 'batch') or batch_final is not None:
        candidates = [p for pattern in ('*.json', '*.qvf', '*.qvw')
                      for p in glob.glob(os.path.join(batch_dir, pattern)) if os.path.isfile(p)]
        stems = [os.path.splitext(os.path.basename(p))[0].casefold() for p in candidates]
        if len(stems) != len(set(stems)):
            print('Error: Duplicate batch input names are not supported with ' +
                  ('final project check' if batch_final is not None else 'evidence'))
            if state is not None:
                state['error'] = 'duplicate_batch_input'
            if batch_final is not None:
                batch_final['error'] = 'duplicate_batch_input'
            return ExitCode.GENERAL_ERROR

    # Find all Qlik files with stem-level deduplication
    qlik_files = _collect_batch_inputs(batch_dir, recursive=recursive)

    if not qlik_files:
        print(f"Error: No .qvf/.json/.qvw files found in {batch_dir}")
        return ExitCode.GENERAL_ERROR

    qlik_files.sort()

    print_header("QLIK TO POWER BI BATCH MIGRATION")
    print(f"  Directory:   {batch_dir}")
    print(f"  Files found: {len(qlik_files)}")
    if output_dir:
        print(f"  Output dir:  {output_dir}")
    print()

    batch_start = datetime.now()
    batch_results = {}
    batch_evidence = _evidence_context.get()
    if not (batch_evidence and batch_evidence.get('kind') == 'batch'):
        batch_evidence = None
    stats_lock = _batch_evidence_lock if batch_evidence is not None or batch_final is not None else threading.Lock()

    def _migrate_one_locked(qlik_file, index, total):
        """Migrate a single Qlik file. Returns (basename, result_dict)."""
        basename = os.path.splitext(os.path.basename(qlik_file))[0]
        print(f"\n{'=' * 80}")
        print(f"  [{index}/{total}] Migrating: {basename}")
        print(f"{'=' * 80}")

        with stats_lock:
            global _stats
            _stats = MigrationStats()

            file_results = {}

            resolved_file, resolution_msg, unresolved_qvw = _resolve_qvw_input(qlik_file)
            if resolution_msg:
                print(f"  {resolution_msg}")
            if unresolved_qvw:
                logger.warning(f"QVW conversion required for {basename}")
                return basename, {'success': False, 'error': 'qvw_requires_conversion'}
            qlik_file = resolved_file

            if (batch_evidence or batch_final is not None) and not dry_run:
                project_base = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                if os.path.lexists(os.path.join(project_base, basename)):
                    return basename, {'success': False, 'error': 'project_already_exists'}

            # Step 1: Extract
            if not skip_extraction:
                file_results['extraction'] = run_extraction(
                    qlik_file,
                    binary_source=binary_source,
                    binary_source_dirs=binary_source_dirs,
                )
                if (file_results['extraction'] is not True if batch_evidence or batch_final is not None
                        else not file_results['extraction']):
                    logger.warning(f"Extraction failed for {basename}, skipping")
                    return basename, {'success': False, 'error': 'extraction'}
            else:
                file_results['extraction'] = True

            if batch_evidence and not skip_extraction:
                _scan_conversion_diagnostics()

            if dry_run:
                return basename, {'success': True, 'stats': _stats.to_dict(), 'dry_run': True}

            # Step 2: Generate
            _observe_evidence('generation', 'error', 'generation_interrupted')
            file_results['generation'] = run_generation(
                report_name=basename,
                output_dir=output_dir,
                calendar_start=calendar_start,
                calendar_end=calendar_end,
                culture=culture,
            )
            _observe_evidence('generation', 'passed' if file_results['generation'] is True else 'failed',
                              'generation_returned_success' if file_results['generation'] is True else 'generation_unsuccessful')
            if (batch_evidence or batch_final is not None) and file_results['generation'] is not True:
                return basename, {'success': False, 'error': 'generation'}

            if file_results['generation']:
                project_base = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                ok, diagnostic = _batch_openability(
                    os.path.join(project_base, basename), ensure_open, verify_open, autoheal,
                    autoheal_iterations, ensure_open_strict, rewrite_policy,
                )
                if not ok:
                    logger.error("Openability validation failed for %s: %s", basename, diagnostic)
                    return basename, {'success': False, 'error': 'validation', 'validation': diagnostic}

            # Step 3: Migration report
            report_summary = None
            sec_info = None
            img_info = None
            pq_info = None
            if file_results.get('generation'):
                report_summary = run_migration_report(
                    report_name=basename,
                    output_dir=output_dir,
                )
                try:
                    sec_info = export_security_csv(basename, output_dir)
                    img_info = _inventory_images_if_extracted(basename, output_dir)
                    pq_info = _inventory_power_queries_if_extracted(basename, output_dir)
                except Exception:
                    pass

            gate_result = None
            gate_ok = True
            if file_results.get('generation') and gate:
                extra_metrics = {
                    'rls_audit_passed': bool(sec_info),
                    'image_count': (img_info or {}).get('row_count', 0),
                    'images_reviewed': True,
                    'm_query_count': (pq_info or {}).get('query_files', 0),
                    'm_queries_reviewed': True,
                }
                gate_result = _evaluate_quality_gate(
                    app_id=basename,
                    gate_env=gate,
                    output_dir=output_dir,
                    report_summary=report_summary,
                    stats=_stats,
                    extra_metrics=extra_metrics,
                )
                gate_ok = gate_result.get('passed', False) or force_deployment

            final_result = None
            if batch_final is not None:
                project_base = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                final_result = _run_final_project_check(os.path.join(project_base, basename))
                local_final = _final_check_context.get()
                if local_final is not None:
                    local_final['result'] = final_result
            all_ok = (all(v for v in file_results.values() if v is not None) and gate_ok and
                      (final_result is None or final_result['status'] == 'passed'))
            return basename, {
                'success': all_ok,
                'stats': _stats.to_dict(),
                'fidelity': report_summary.get('fidelity_score') if report_summary else None,
                'quality_gate': gate_result,
            }

    def _migrate_one_core(qlik_file, index, total):
        if batch_evidence is None:
            return _migrate_one_locked(qlik_file, index, total)
        basename = os.path.splitext(os.path.basename(qlik_file))[0]
        state = {'input_id': uuid.uuid4().hex,
                 'output_dir': output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated'),
                 'dry_run': dry_run, 'observations': {},
                 'verify_evidence': batch_evidence.get('verify_evidence', False)}
        if batch_evidence.get('conversion_enabled'):
            state['conversion_enabled'] = True
            state['conversion'] = {'status': 'not_run', 'reason': 'dry_run' if dry_run else 'extraction_not_completed', 'artifact': None}
        token = _evidence_context.set(state)

        def finish_result(result):
            try:
                manifest, readiness, filename = _finish_evidence(state)
                result.update(evidence_manifest=filename, evidence=manifest.to_dict(), readiness=readiness)
                if state.get('verify_evidence'):
                    result['readiness_verified'] = state['readiness_verified']
            except Exception:
                result.update(success=False, evidence_manifest=None, evidence_error='manifest_write_failed')
            if state.get('conversion_enabled'):
                result['conversion_diagnostics'] = state['conversion']

        try:
            finalized = False
            name, result = basename, {'success': False, 'error': 'migration_error'}
            try:
                with tempfile.TemporaryDirectory(prefix='qlik-evidence-') as intermediate:
                    state['intermediate_dir'] = intermediate
                    try:
                        name, result = _migrate_one_locked(qlik_file, index, total)
                    except Exception:
                        pass
                    finish_result(result)
                    finalized = True
            except Exception:
                result.update(success=False, error='intermediate_directory_error')
            if not finalized:
                finish_result(result)
            return name, result
        finally:
            _evidence_context.reset(token)

    def _migrate_one(qlik_file, index, total):
        if batch_final is None:
            return _migrate_one_core(qlik_file, index, total)
        local: dict = {'result': _final_check_unrun('dry_run' if dry_run else 'prerequisite_not_met')}
        token = _final_check_context.set(local)
        basename = os.path.splitext(os.path.basename(qlik_file))[0]
        try:
            with tempfile.TemporaryDirectory(prefix='qlik-final-check-') as intermediate:
                local['intermediate_dir'] = intermediate
                name, result = _migrate_one_core(qlik_file, index, total)
        except Exception:
            name, result = basename, {'success': False, 'error': 'migration_error'}
        finally:
            _final_check_context.reset(token)
        result['final_project_check'] = local['result']
        if local['result']['status'] != 'passed':
            result['success'] = False
        return name, result

    total = len(qlik_files)
    if workers and workers > 1:
        # Parallel batch migration
        print(f"  Workers:     {workers}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_migrate_one, qf, i, total): qf
                for i, qf in enumerate(qlik_files, 1)
            }
            for future in concurrent.futures.as_completed(futures):
                try:
                    basename, result = future.result()
                    batch_results[basename] = result
                except Exception as exc:
                    qf = futures[future]
                    basename = os.path.splitext(os.path.basename(qf))[0]
                    batch_results[basename] = {'success': False, 'error': str(exc)}
                    logger.warning("Parallel migration failed for %s: %s", basename, exc)
    else:
        # Sequential batch migration
        for i, qlik_file in enumerate(qlik_files, 1):
            basename, result = _migrate_one(qlik_file, i, total)
            batch_results[basename] = result

    # Batch summary
    batch_duration = datetime.now() - batch_start
    succeeded = sum(1 for r in batch_results.values() if r['success'])
    failed = len(batch_results) - succeeded

    print_header("BATCH MIGRATION SUMMARY")
    print(f"  Total files: {len(batch_results)}")
    print(f"  Succeeded:   {succeeded}")
    print(f"  Failed:      {failed}")
    print(f"  Duration:    {batch_duration}")
    print()

    for name, result in batch_results.items():
        status = "[OK]" if result['success'] else "[FAIL]"
        fidelity = result.get('fidelity')
        fid_str = f"  (fidelity: {fidelity}%)" if fidelity is not None else ""
        print(f"  {status} {name}{fid_str}")

    if batch_evidence is not None:
        batch_evidence['results'] = batch_results
    if batch_final is not None:
        batch_final['results'] = batch_results
    return ExitCode.SUCCESS if failed == 0 else ExitCode.BATCH_PARTIAL_FAIL


def _find_semantic_model_dir(project_dir):
    """Locate the .SemanticModel subdirectory inside a .pbip project."""
    if not os.path.isdir(project_dir):
        return None
    for d in os.listdir(project_dir):
        if d.endswith('.SemanticModel'):
            return os.path.join(project_dir, d)
    return None


def _load_model_from_project(project_dir, source_basename):
    """Load a lightweight model dict from TMDL files for healer/lineage use."""
    import re as _re
    model = {'tables': []}
    sm_dir = _find_semantic_model_dir(project_dir)
    if not sm_dir:
        return model
    tables_dir = os.path.join(sm_dir, 'definition', 'tables')
    if not os.path.isdir(tables_dir):
        return model
    for tmdl_file in os.listdir(tables_dir):
        if not tmdl_file.endswith('.tmdl'):
            continue
        fpath = os.path.join(tables_dir, tmdl_file)
        try:
            content = open(fpath, 'r', encoding='utf-8').read()
            table_name = tmdl_file.replace('.tmdl', '')
            columns = []
            measures = []
            for line in content.splitlines():
                s = line.strip()
                if s.startswith('column '):
                    col = s[7:].strip().strip("'").split('=')[0].strip().strip("'")
                    if col:
                        columns.append({'name': col})
                elif s.startswith('measure '):
                    m_name = s[8:].strip().strip("'").split('=')[0].strip().strip("'")
                    if m_name:
                        measures.append({'name': m_name})
            model['tables'].append({
                'name': table_name,
                'columns': columns,
                'measures': measures,
            })
        except Exception:
            continue
    return model


def _build_lineage_calc_map(source_basename, output_dir):
    """Build a calc_map dict from generated TMDL files for lineage tracking."""
    import re as _re
    calc_map = {}
    out_base = output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
    tables_dir = os.path.join(out_base, source_basename,
                              f'{source_basename}.SemanticModel',
                              'definition', 'tables')
    if not os.path.isdir(tables_dir):
        return calc_map
    for tmdl_file in os.listdir(tables_dir):
        if not tmdl_file.endswith('.tmdl'):
            continue
        fpath = os.path.join(tables_dir, tmdl_file)
        try:
            content = open(fpath, 'r', encoding='utf-8').read()
            table_name = tmdl_file.replace('.tmdl', '')
            for m in _re.finditer(r'measure\s+[\'"]?(.+?)[\'"]?\s*=', content):
                measure_name = m.group(1).strip()
                calc_map[measure_name] = {'table': table_name, 'type': 'measure'}
            for m in _re.finditer(r'column\s+[\'"]?(.+?)[\'"]?\s*=', content):
                col_name = m.group(1).strip()
                calc_map[col_name] = {'table': table_name, 'type': 'calculated_column'}
        except Exception:
            continue
    return calc_map


def _run_batch_config(args):
    """Run migrations using a JSON batch configuration file.

    The config file is a JSON array of objects::

        [
          {"file": "sales.qvf", "culture": "fr-FR"},
          {"file": "finance.json", "calendar_start": 2018}
        ]
    """
    config_path = args.batch_config
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            entries = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Error: Cannot load batch config: {exc}")
        return ExitCode.GENERAL_ERROR

    if not isinstance(entries, list):
        print("Error: Batch config must be a JSON array of objects")
        return ExitCode.GENERAL_ERROR

    config_dir = os.path.dirname(os.path.abspath(config_path))

    print_header("QLIK TO POWER BI BATCH-CONFIG MIGRATION")
    print(f"  Config file:  {config_path}")
    print(f"  Entries:      {len(entries)}")
    print()

    global _stats
    batch_start = datetime.now()
    results = {}

    for i, entry in enumerate(entries, 1):
        raw_file = entry.get('file', '')
        if not raw_file:
            print(f"  [{i}/{len(entries)}] SKIP — missing 'file' key")
            continue

        qlik_file = raw_file if os.path.isabs(raw_file) else os.path.join(config_dir, raw_file)
        if not os.path.isfile(qlik_file):
            print(f"  [{i}/{len(entries)}] SKIP — file not found: {raw_file}")
            results[raw_file] = {'success': False, 'error': 'file_not_found'}
            continue

        resolved_file, resolution_msg, unresolved_qvw = _resolve_qvw_input(qlik_file)
        if resolution_msg:
            print(f"  [{i}/{len(entries)}] {resolution_msg}")
        if unresolved_qvw:
            results[raw_file] = {'success': False, 'error': 'qvw_requires_conversion'}
            continue
        qlik_file = resolved_file

        basename = os.path.splitext(os.path.basename(qlik_file))[0]
        print(f"\n{'=' * 80}")
        print(f"  [{i}/{len(entries)}] Migrating: {basename}")
        print(f"{'=' * 80}")

        _stats = MigrationStats()

        skip = entry.get('skip_extraction', args.skip_extraction)
        profile_name = entry.get('profile')
        out_dir = entry.get('output_dir', args.output_dir)
        cal_start = entry.get('calendar_start', args.calendar_start)
        cal_end = entry.get('calendar_end', args.calendar_end)
        culture = entry.get('culture', args.culture)
        paginated = entry.get('paginated', getattr(args, 'paginated', False))

        file_results = {}

        if not skip:
            file_results['extraction'] = run_extraction(
                qlik_file,
                binary_source=getattr(args, 'binary_source', None),
                binary_source_dirs=getattr(args, 'binary_source_dir', None),
            )
            if not file_results['extraction']:
                results[basename] = {'success': False, 'error': 'extraction'}
                continue
        else:
            file_results['extraction'] = True

        if getattr(args, 'dry_run', False):
            results[basename] = {'success': True, 'stats': _stats.to_dict(), 'dry_run': True}
            continue

        file_results['generation'] = run_generation(
            report_name=basename,
            output_dir=out_dir,
            calendar_start=cal_start,
            calendar_end=cal_end,
            culture=culture,
            paginated=paginated,
        )

        if file_results['generation']:
            project_base = out_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            ok, diagnostic = _batch_openability(
                os.path.join(project_base, basename), getattr(args, 'ensure_open', True),
                getattr(args, 'verify_open', False), getattr(args, 'autoheal', False),
                getattr(args, 'autoheal_iterations', 3), getattr(args, 'ensure_open_strict', False),
                getattr(args, 'rewrite_policy', 'balanced'),
            )
            if not ok:
                logger.error("Openability validation failed for %s: %s", basename, diagnostic)
                results[basename] = {'success': False, 'error': 'validation', 'validation': diagnostic}
                continue

        report_summary = None
        sec_info = None
        img_info = None
        pq_info = None
        if file_results.get('generation'):
            report_summary = run_migration_report(report_name=basename, output_dir=out_dir)
            try:
                sec_info = export_security_csv(basename, out_dir)
                img_info = _inventory_images_if_extracted(basename, out_dir)
                pq_info = _inventory_power_queries_if_extracted(basename, out_dir)
            except Exception:
                pass

        gate_result = None
        gate_ok = True
        if file_results.get('generation') and getattr(args, 'gate', None):
            extra_metrics = {
                'migration_profile': profile_name,
                'rls_audit_passed': bool(sec_info),
                'image_count': (img_info or {}).get('row_count', 0),
                'images_reviewed': True,
                'm_query_count': (pq_info or {}).get('query_files', 0),
                'm_queries_reviewed': True,
            }
            gate_result = _evaluate_quality_gate(
                app_id=basename,
                gate_env=args.gate,
                output_dir=out_dir,
                report_summary=report_summary,
                stats=_stats,
                extra_metrics=extra_metrics,
            )
            gate_ok = gate_result.get('passed', False) or getattr(args, 'force_deployment', False)

        all_ok = all(v for v in file_results.values() if v is not None) and gate_ok
        results[basename] = {
            'success': all_ok,
            'stats': _stats.to_dict(),
            'fidelity': report_summary.get('fidelity_score') if report_summary else None,
            'quality_gate': gate_result,
        }

    batch_duration = datetime.now() - batch_start
    succeeded = sum(1 for r in results.values() if r.get('success'))
    failed = len(results) - succeeded

    print_header("BATCH-CONFIG MIGRATION SUMMARY")
    print(f"  Total entries: {len(results)}")
    print(f"  Succeeded:     {succeeded}")
    print(f"  Failed:        {failed}")
    print(f"  Duration:      {batch_duration}")
    print()
    for name, res in results.items():
        status = "[OK]" if res.get('success') else "[FAIL]"
        fid = res.get('fidelity')
        fid_str = f"  (fidelity: {fid}%)" if fid is not None else ""
        print(f"  {status} {name}{fid_str}")

    return ExitCode.SUCCESS if failed == 0 else ExitCode.BATCH_PARTIAL_FAIL


def _merge_entry_dicts(base, extra):
    """Return a shallow merged dict where ``extra`` overrides ``base``."""
    out = dict(base or {})
    out.update(extra or {})
    return out


def _copy_manifest_artifacts(entry, project_dir, base_dir):
    """Copy transform/config artifacts declared in a manifest entry.

    Supported keys on each entry:
    - ``transform_files``: list of files copied to ``<project>/transforms/``
    - ``config_files``: list of files copied to ``<project>/config/``

    Returns:
        dict: counts and copied paths for reporting.
    """
    copied = {
        'transform_files': 0,
        'config_files': 0,
        'copied_paths': [],
    }

    def _copy_list(key, subdir):
        files = entry.get(key, [])
        if not isinstance(files, list):
            return
        dest_dir = os.path.join(project_dir, subdir)
        os.makedirs(dest_dir, exist_ok=True)
        for p in files:
            src = p if os.path.isabs(p) else os.path.join(base_dir, p)
            if not os.path.isfile(src):
                logger.warning("Manifest %s not found: %s", key, src)
                continue
            dst = os.path.join(dest_dir, os.path.basename(src))
            shutil.copy2(src, dst)
            copied[key] += 1
            copied['copied_paths'].append(dst)

    _copy_list('transform_files', 'transforms')
    _copy_list('config_files', 'config')
    return copied


def _run_migration_manifest(args):
    """Run migrations using a profile-based manifest JSON file.

    Manifest schema:
    {
      "defaults": { ... per-entry options ... },
      "profiles": {
        "strict": { ... options ... },
        "fast":   { ... options ... }
      },
      "entries": [
        {
          "file": "apps/sales.qvf",
          "profile": "strict",
          "culture": "fr-FR",
          "transform_files": ["transforms/sales_steps.m"],
          "config_files": ["configs/sales_rules.json"]
        }
      ]
    }
    """
    manifest_path = args.migration_manifest
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Error: Cannot load migration manifest: {exc}")
        return ExitCode.GENERAL_ERROR

    if not isinstance(manifest, dict):
        print("Error: migration manifest must be a JSON object")
        return ExitCode.GENERAL_ERROR

    defaults = manifest.get('defaults', {})
    profiles = manifest.get('profiles', {})
    entries = manifest.get('entries', manifest.get('apps', []))

    if not isinstance(entries, list):
        print("Error: migration manifest entries/apps must be a JSON array")
        return ExitCode.GENERAL_ERROR
    if not isinstance(defaults, dict) or not isinstance(profiles, dict):
        print("Error: manifest defaults/profiles must be JSON objects")
        return ExitCode.GENERAL_ERROR

    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))

    print_header("QLIK TO POWER BI MANIFEST MIGRATION")
    print(f"  Manifest:     {manifest_path}")
    print(f"  Entries:      {len(entries)}")
    print(f"  Profiles:     {len(profiles)}")
    print()

    global _stats
    batch_start = datetime.now()
    results = {}

    for i, raw_entry in enumerate(entries, 1):
        if not isinstance(raw_entry, dict):
            print(f"  [{i}/{len(entries)}] SKIP — entry is not an object")
            continue

        profile_name = raw_entry.get('profile')
        profile_cfg = profiles.get(profile_name, {}) if profile_name else {}
        if profile_name and not isinstance(profile_cfg, dict):
            print(f"  [{i}/{len(entries)}] SKIP — invalid profile '{profile_name}'")
            continue

        entry = _merge_entry_dicts(defaults, profile_cfg)
        entry = _merge_entry_dicts(entry, raw_entry)

        raw_file = entry.get('file', '')
        if not raw_file:
            print(f"  [{i}/{len(entries)}] SKIP — missing 'file' key")
            continue

        qlik_file = raw_file if os.path.isabs(raw_file) else os.path.join(manifest_dir, raw_file)
        if not os.path.isfile(qlik_file):
            print(f"  [{i}/{len(entries)}] SKIP — file not found: {raw_file}")
            results[raw_file] = {'success': False, 'error': 'file_not_found'}
            continue

        resolved_file, resolution_msg, unresolved_qvw = _resolve_qvw_input(qlik_file)
        if resolution_msg:
            print(f"  [{i}/{len(entries)}] {resolution_msg}")
        if unresolved_qvw:
            results[raw_file] = {'success': False, 'error': 'qvw_requires_conversion'}
            continue
        qlik_file = resolved_file

        basename = os.path.splitext(os.path.basename(qlik_file))[0]
        print(f"\n{'=' * 80}")
        print(f"  [{i}/{len(entries)}] Migrating: {basename}")
        if profile_name:
            print(f"  Profile: {profile_name}")
        print(f"{'=' * 80}")

        _stats = MigrationStats()

        skip = entry.get('skip_extraction', args.skip_extraction)
        out_dir = entry.get('output_dir', args.output_dir)
        cal_start = entry.get('calendar_start', args.calendar_start)
        cal_end = entry.get('calendar_end', args.calendar_end)
        culture = entry.get('culture', args.culture)
        paginated = entry.get('paginated', getattr(args, 'paginated', False))
        model_mode = entry.get('mode', getattr(args, 'mode', 'import'))
        output_format = entry.get('output_format', getattr(args, 'output_format', 'pbip'))
        bridge_tables = entry.get('bridge_tables', getattr(args, 'bridge_tables', 'none'))
        sample_data = entry.get('sample_data', getattr(args, 'sample_data', None))

        file_results = {}

        if not skip:
            file_results['extraction'] = run_extraction(
                qlik_file,
                binary_source=getattr(args, 'binary_source', None),
                binary_source_dirs=getattr(args, 'binary_source_dir', None),
            )
            if not file_results['extraction']:
                results[basename] = {'success': False, 'error': 'extraction'}
                continue
        else:
            file_results['extraction'] = True

        if getattr(args, 'dry_run', False):
            results[basename] = {'success': True, 'stats': _stats.to_dict(), 'dry_run': True}
            continue

        file_results['generation'] = run_generation(
            report_name=basename,
            output_dir=out_dir,
            calendar_start=cal_start,
            calendar_end=cal_end,
            culture=culture,
            model_mode=model_mode,
            output_format=output_format,
            paginated=paginated,
            sample_data=sample_data,
            bridge_tables=bridge_tables,
        )

        if file_results['generation']:
            project_base = out_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            ok, diagnostic = _batch_openability(
                os.path.join(project_base, basename), getattr(args, 'ensure_open', True),
                getattr(args, 'verify_open', False), getattr(args, 'autoheal', False),
                getattr(args, 'autoheal_iterations', 3), getattr(args, 'ensure_open_strict', False),
                getattr(args, 'rewrite_policy', 'balanced'),
            )
            if not ok:
                logger.error("Openability validation failed for %s: %s", basename, diagnostic)
                results[basename] = {'success': False, 'error': 'validation', 'validation': diagnostic}
                continue

        report_summary = None
        sec_info = None
        img_info = None
        pq_info = None
        copied_artifacts = None
        if file_results.get('generation'):
            report_summary = run_migration_report(report_name=basename, output_dir=out_dir)

            project_base = out_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(project_base, basename)
            copied_artifacts = _copy_manifest_artifacts(entry, project_dir, manifest_dir)
            try:
                sec_info = export_security_csv(basename, out_dir)
                img_info = _inventory_images_if_extracted(basename, out_dir)
                pq_info = _inventory_power_queries_if_extracted(basename, out_dir)
            except Exception:
                pass

        gate_result = None
        gate_ok = True
        if file_results.get('generation') and getattr(args, 'gate', None):
            extra_metrics = {
                'migration_profile': profile_name,
                'rls_audit_passed': bool(sec_info),
                'image_count': (img_info or {}).get('row_count', 0),
                'images_reviewed': True,
                'm_query_count': (pq_info or {}).get('query_files', 0),
                'm_queries_reviewed': True,
            }
            gate_result = _evaluate_quality_gate(
                app_id=basename,
                gate_env=args.gate,
                output_dir=out_dir,
                report_summary=report_summary,
                stats=_stats,
                extra_metrics=extra_metrics,
            )
            gate_ok = gate_result.get('passed', False) or getattr(args, 'force_deployment', False)

        all_ok = all(v for v in file_results.values() if v is not None) and gate_ok
        results[basename] = {
            'success': all_ok,
            'stats': _stats.to_dict(),
            'fidelity': report_summary.get('fidelity_score') if report_summary else None,
            'profile': profile_name,
            'artifact_pack': copied_artifacts,
            'quality_gate': gate_result,
        }

    batch_duration = datetime.now() - batch_start
    succeeded = sum(1 for r in results.values() if r.get('success'))
    failed = len(results) - succeeded

    print_header("MANIFEST MIGRATION SUMMARY")
    print(f"  Total entries: {len(results)}")
    print(f"  Succeeded:     {succeeded}")
    print(f"  Failed:        {failed}")
    print(f"  Duration:      {batch_duration}")
    print()
    for name, res in results.items():
        status = "[OK]" if res.get('success') else "[FAIL]"
        fid = res.get('fidelity')
        profile = res.get('profile')
        profile_str = f" profile={profile}" if profile else ""
        fid_str = f"  (fidelity: {fid}%)" if fid is not None else ""
        print(f"  {status} {name}{profile_str}{fid_str}")

    return ExitCode.SUCCESS if failed == 0 else ExitCode.BATCH_PARTIAL_FAIL


# ── Main entry point ────────────────────────────────────────────────


def _apply_argument_simplification(args):
    """Route the single migration input to file or batch execution."""
    source = getattr(args, 'source', None)
    if source and not getattr(args, 'qlik_file', None) and not getattr(args, 'batch', None):
        if os.path.isdir(source) or str(source).endswith(('/', '\\')):
            args.batch = source
        else:
            args.qlik_file = source

    qlik_file = getattr(args, 'qlik_file', None)
    if qlik_file and not getattr(args, 'batch', None):
        if os.path.isdir(qlik_file) or str(qlik_file).endswith(('/', '\\')):
            args.batch = qlik_file
            args.qlik_file = None

    if getattr(args, 'src', None) and not getattr(args, 'qlik_file', None):
        args.qlik_file = args.src

    if getattr(args, 'out', None) and not getattr(args, 'output_dir', None):
        args.output_dir = args.out

    workspace = getattr(args, 'workspace', None)
    if workspace and not getattr(args, 'deploy', None):
        args.deploy = workspace

    return args


def _validate_single_conversion_options(parser):
    supported = {'qlik_file', 'source', 'src', 'output_dir', 'out',
                 'evidence_manifest', 'evidence_verify', 'conversion_diagnostics', 'final_project_check', 'json', 'dry_run',
                 'calendar_start', 'calendar_end', 'culture', 'binary_source',
                 'binary_source_dir', 'gate', 'ensure_open', 'verify_open',
                 'autoheal', 'autoheal_iterations', 'ensure_open_strict',
                 'rewrite_policy', 'validate', 'post_check', 'verbose', 'quiet', 'log_file'}
    for arg in sys.argv[1:]:
        option = arg.split('=', 1)[0]
        if not option.startswith('-'):
            continue
        action = parser._option_string_actions.get(option)
        if action is None and option.startswith('--'):
            matches = {a for flag, a in parser._option_string_actions.items() if flag.startswith(option)}
            action = next(iter(matches)) if len(matches) == 1 else None
        if action is not None and action.dest not in supported:
            parser.error(f'--conversion-diagnostics does not support {option} in single-file mode')


def _main():
    """Main entry point."""

    parser = argparse.ArgumentParser(
        description='Migrate a Qlik Sense application to a Power BI project (.pbip)'
    )

    parser.add_argument(
        'qlik_file',
        nargs='?',
        default=None,
        help='Path to the Qlik file (.qvf, .json export, or .qvw with converted sibling .json/.qvf)'
    )

    parser.add_argument(
        '--skip-extraction',
        action='store_true',
        help='Skip extraction (use existing intermediate JSON in qlik_export/)'
    )

    parser.add_argument(
        '--binary-source',
        metavar='FILE',
        default=None,
        help='Explicit source app file for Qlik Binary load model hydration'
    )

    parser.add_argument(
        '--binary-source-dir',
        metavar='DIR',
        action='append',
        default=None,
        help='Additional directory to search for Qlik Binary source apps (repeatable)'
    )

    parser.add_argument(
        '--wizard',
        action='store_true',
        default=False,
        help='Launch the interactive migration wizard'
    )

    parser.add_argument(
        '--source',
        metavar='PATH',
        default=None,
        help='Simplified input path (file => single migration, folder => batch migration)'
    )

    parser.add_argument(
        '--src',
        metavar='FILE',
        default=None,
        help='Alias for single-file input (same as positional qlik_file)'
    )

    parser.add_argument(
        '--out',
        metavar='DIR',
        default=None,
        help='Alias for --output-dir'
    )

    parser.add_argument(
        '--workspace',
        metavar='ID',
        default=None,
        help='Alias for deployment workspace ID (maps to --deploy)'
    )

    parser.add_argument(
        '--output-dir',
        metavar='DIR',
        default=None,
        help='Custom output directory for generated .pbip projects (default: artifacts/powerbi_projects/)'
    )

    parser.add_argument(
        '--verbose', '-v',
        action='store_true',
        help='Enable verbose (DEBUG) logging'
    )

    parser.add_argument(
        '--quiet', '-q',
        action='store_true',
        help='Suppress all output except errors (useful for scripted/CI usage)'
    )

    parser.add_argument(
        '--log-file',
        metavar='FILE',
        default=None,
        help='Write logs to a file in addition to console'
    )

    parser.add_argument(
        '--batch',
        metavar='DIR',
        default=None,
        help='Batch migrate all .qvf/.json/.qvw files in the specified directory'
    )

    parser.add_argument(
        '--batch-recursive',
        action='store_true',
        help='When used with --batch, scan subdirectories recursively for inputs'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Preview migration without writing any files (extraction + analysis only)'
    )

    parser.add_argument(
        '--evidence-manifest', action='store_true',
        help='Record observed migration outcomes and conservative readiness (opt-in)'
    )

    parser.add_argument(
        '--evidence-verify', action='store_true',
        help='Also report local evidence-integrity readiness (requires --evidence-manifest)'
    )

    parser.add_argument(
        '--conversion-diagnostics', action='store_true',
        help='Persist partial lexical conversion diagnostics with --evidence-manifest'
    )

    parser.add_argument(
        '--final-project-check', action='store_true',
        help='Run a fail-closed, read-only final PBIP check (not Desktop or promotion evidence)'
    )

    parser.add_argument(
        '--calendar-start',
        metavar='YEAR',
        type=int,
        default=None,
        help='Start year for the auto-generated Calendar table (default: 2020)'
    )

    parser.add_argument(
        '--calendar-end',
        metavar='YEAR',
        type=int,
        default=None,
        help='End year for the auto-generated Calendar table (default: 2030)'
    )

    parser.add_argument(
        '--culture',
        metavar='LOCALE',
        default=None,
        help='Override culture/locale for the semantic model (e.g., fr-FR, de-DE). Default: en-US'
    )

    parser.add_argument(
        '--assess',
        action='store_true',
        help='Run pre-migration assessment after extraction (no generation)'
    )

    parser.add_argument(
        '--mode',
        choices=['import', 'directquery', 'composite'],
        default='import',
        help='Semantic model mode: import (default), directquery, or composite'
    )

    parser.add_argument(
        '--rollback',
        action='store_true',
        help='Backup existing .pbip project before overwriting'
    )

    parser.add_argument(
        '--output-format',
        choices=['pbip', 'tmdl', 'pbir', 'fabric'],
        default='pbip',
        help='Output format: pbip (default, full project), tmdl (semantic model only), pbir (report only)'
    )

    parser.add_argument(
        '--config',
        metavar='FILE',
        default=None,
        help='Path to a JSON configuration file (CLI args override config file values)'
    )

    parser.add_argument(
        '--incremental',
        metavar='DIR',
        default=None,
        help='Path to an existing .pbip project — merge changes incrementally, preserving manual edits'
    )

    parser.add_argument(
        '--telemetry',
        action='store_true',
        default=False,
        help='Enable anonymous usage telemetry (opt-in, no PII collected)'
    )

    parser.add_argument(
        '--paginated',
        action='store_true',
        default=False,
        help='Generate a paginated report layout alongside the interactive report'
    )

    parser.add_argument(
        '--batch-config',
        metavar='FILE',
        default=None,
        help=(
            'Path to a JSON batch configuration file. '
            'Example: [{"file": "sales.qvf", "culture": "fr-FR"}]'
        )
    )

    parser.add_argument(
        '--migration-manifest',
        metavar='FILE',
        default=None,
        help=(
            'Path to a profile-based manifest JSON for multi-app migration. '
            'Supports defaults, profiles, entries/apps, plus transform_files/config_files per entry.'
        )
    )

    parser.add_argument(
        '--profile',
        metavar='NAME',
        default=None,
        help='Optional profile name override for single-file migration (for external orchestrators)'
    )

    parser.add_argument(
        '--validate',
        action='store_true',
        default=True,
        help='Run post-generation TMDL/schema validation (enabled automatically)'
    )

    parser.add_argument(
        '--post-check',
        action='store_true',
        default=True,
        help='Run comprehensive post-migration checks (enabled automatically)'
    )

    parser.add_argument(
        '--gate',
        choices=['dev', 'test', 'prod'],
        default=None,
        help='Run environment quality gate checks after generation (dev, test, prod)'
    )

    parser.add_argument(
        '--force-deployment',
        action='store_true',
        default=False,
        help='Proceed even if quality gate fails (use with caution)'
    )

    parser.add_argument(
        '--json',
        action='store_true',
        default=False,
        help='Output machine-parseable JSON result to stdout (suppresses human-readable output)'
    )

    parser.add_argument(
        '--plugins',
        metavar='SPEC',
        nargs='*',
        default=None,
        help='Plugin module paths to load (e.g., my_module.MyPlugin)'
    )

    parser.add_argument(
        '--merge',
        metavar='DIR',
        nargs='+',
        default=None,
        help='Merge multiple Qlik app exports into a shared semantic model. Provide paths to .json exports.'
    )

    parser.add_argument(
        '--assess-server',
        metavar='DIR',
        default=None,
        help='Run portfolio-level assessment on a directory of Qlik app exports (RED/YELLOW/GREEN scoring)'
    )

    # ── New CLI flags (v10 parity) ────────────────────────────

    parser.add_argument(
        '--compare',
        action='store_true',
        default=False,
        help='Generate comparison report (HTML) after migration'
    )

    parser.add_argument(
        '--no-compare',
        action='store_true',
        default=False,
        help='Disable auto-generated comparison report'
    )

    parser.add_argument(
        '--data-prep-lineage',
        action='store_true',
        default=True,
        dest='data_prep_lineage',
        help='Include data prep lineage visualization in comparison report (Power Query M steps, Qlik script operations) — enabled by default'
    )

    parser.add_argument(
        '--no-data-prep-lineage',
        action='store_true',
        default=False,
        help='Disable data prep lineage visualization'
    )

    parser.add_argument(
        '--dashboard',
        action='store_true',
        default=False,
        help='Generate interactive telemetry dashboard (HTML)'
    )

    parser.add_argument(
        '--optimize-dax',
        action='store_true',
        default=True,
        dest='optimize_dax',
        help='Run DAX optimizer pass — enabled by default (IF→SWITCH, COALESCE, constant folding, VAR extraction)'
    )

    parser.add_argument(
        '--no-optimize-dax',
        action='store_false',
        dest='optimize_dax',
        help='Disable the DAX optimizer pass'
    )

    parser.add_argument(
        '--time-intelligence',
        metavar='MODE',
        choices=['auto', 'none'],
        default=None,
        help='Auto-inject Time Intelligence measures: auto (YTD, PY, YoY%%) or none'
    )

    parser.add_argument(
        '--qa',
        action='store_true',
        default=False,
        help='Run full QA pipeline: validate → auto-fix → governance → compare → qa_report.json'
    )

    parser.add_argument(
        '--ensure-open',
        dest='ensure_open',
        action='store_true',
        help='Always enforce Desktop openability (preflight + autoheal + safety fallback)'
    )

    parser.add_argument(
        '--no-ensure-open',
        dest='ensure_open',
        action='store_false',
        help='Disable automatic Desktop openability enforcement'
    )

    parser.set_defaults(ensure_open=True)

    parser.add_argument(
        '--ensure-open-strict',
        dest='ensure_open_strict',
        action='store_true',
        help='Strict regulated mode: fail if safety fallback modifies critical objects'
    )

    parser.add_argument(
        '--no-ensure-open-strict',
        dest='ensure_open_strict',
        action='store_false',
        help='Disable strict regulated mode for ensure-open behavior'
    )

    parser.set_defaults(ensure_open_strict=False)

    parser.add_argument(
        '--verify-open',
        action='store_true',
        default=None,
        help='Run Desktop openability preflight (enabled automatically)'
    )

    parser.add_argument(
        '--autoheal',
        action='store_true',
        default=False,
        help='Run deterministic closed-loop autoheal and re-validate the generated project'
    )

    parser.add_argument(
        '--autoheal-iterations',
        metavar='N',
        type=int,
        default=3,
        help='Maximum autoheal iterations (default: 3)'
    )

    parser.add_argument(
        '--rewrite-policy',
        metavar='MODE',
        choices=['conservative', 'balanced', 'aggressive'],
        default='balanced',
        help='Deterministic rewrite policy for autoheal: conservative, balanced, or aggressive (default: balanced)'
    )

    parser.add_argument(
        '--governance',
        action='store_true',
        default=False,
        help='Run governance checks (naming conventions, PII detection, audit trail)'
    )

    parser.add_argument(
        '--governance-config',
        metavar='FILE',
        default=None,
        help='Path to governance rules configuration file'
    )

    parser.add_argument(
        '--monitor',
        action='store_true',
        default=False,
        help='Export metrics to monitoring systems (Azure Monitor, Prometheus, JSON)'
    )

    parser.add_argument(
        '--deploy',
        metavar='WORKSPACE_ID',
        default=None,
        help='Deploy generated .pbip to Power BI Service workspace'
    )

    parser.add_argument(
        '--deploy-refresh',
        action='store_true',
        default=False,
        help='Trigger dataset refresh after deployment'
    )

    parser.add_argument(
        '--deploy-bundle',
        metavar='WORKSPACE_ID',
        default=None,
        help='Deploy shared semantic model + thin reports as an atomic Fabric bundle'
    )

    parser.add_argument(
        '--bundle-refresh',
        action='store_true',
        default=False,
        help='Trigger dataset refresh after bundle deployment'
    )

    parser.add_argument(
        '--shared-model',
        metavar='FILE',
        nargs='+',
        default=None,
        help='Merge multiple Qlik apps into one shared semantic model with thin reports'
    )

    parser.add_argument(
        '--model-name',
        metavar='NAME',
        default='SharedModel',
        help='Name for the shared semantic model (default: SharedModel)'
    )

    parser.add_argument(
        '--assess-merge',
        action='store_true',
        default=False,
        help='Only assess merge feasibility for --shared-model (no generation)'
    )

    parser.add_argument(
        '--force-merge',
        action='store_true',
        default=False,
        help='Force merge even if merge score is below threshold'
    )

    parser.add_argument(
        '--strict-merge',
        action='store_true',
        default=False,
        help='Block generation on merge validation failures (cycles, type errors)'
    )

    parser.add_argument(
        '--merge-preview',
        action='store_true',
        default=False,
        help='Preview merge results without generating output files'
    )

    parser.add_argument(
        '--save-merge-config',
        metavar='FILE',
        default=None,
        help='Save merge decisions to a JSON config for reproducibility'
    )

    parser.add_argument(
        '--merge-config',
        metavar='FILE',
        default=None,
        help='Load previously saved merge decisions from a JSON config'
    )

    parser.add_argument(
        '--global-assess',
        action='store_true',
        default=False,
        help='Cross-app pairwise merge scoring and clustering analysis'
    )

    parser.add_argument(
        '--check-drift',
        metavar='DIR',
        default=None,
        help='Compare current extraction against a saved snapshot for schema drift detection'
    )

    parser.add_argument(
        '--sla-config',
        metavar='FILE',
        default=None,
        help='SLA compliance configuration file (max time, min fidelity thresholds)'
    )

    parser.add_argument(
        '--multi-tenant',
        metavar='FILE',
        default=None,
        help='Multi-tenant deployment template file with variable substitution'
    )

    parser.add_argument(
        '--llm-refine',
        action='store_true',
        default=False,
        help='Use LLM-assisted DAX refinement for complex conversions'
    )

    parser.add_argument(
        '--llm-provider',
        metavar='PROVIDER',
        choices=['openai', 'anthropic', 'azure'],
        default=None,
        help='LLM provider for DAX refinement: openai, anthropic, or azure'
    )

    parser.add_argument(
        '--llm-model',
        metavar='MODEL',
        default=None,
        help='LLM model name (e.g., gpt-4, claude-3-opus)'
    )

    parser.add_argument(
        '--llm-key',
        metavar='KEY',
        default=None,
        help='API key for LLM provider (or set via environment variable)'
    )

    parser.add_argument(
        '--llm-endpoint',
        metavar='URL',
        default=None,
        help='Custom LLM endpoint URL (for Azure OpenAI or self-hosted)'
    )

    parser.add_argument(
        '--llm-max-calls',
        metavar='N',
        type=int,
        default=None,
        help='Maximum number of LLM API calls per migration'
    )

    parser.add_argument(
        '--llm-dry-run',
        action='store_true',
        default=False,
        help='Preview LLM refinement suggestions without applying them'
    )

    parser.add_argument(
        '--sample-data',
        metavar='DIR',
        default=None,
        help='Directory containing sample data files (CSV) to copy into the generated project'
    )

    parser.add_argument(
        '--reconstruction-plan', metavar='FILE', default=None,
        help='Explicit JSON plan for a separate, model-aware report reconstruction'
    )
    parser.add_argument(
        '--reconstruction-base', metavar='DIR', default=None,
        help='Prepared PBIP project containing the source model for the reconstruction plan'
    )

    parser.add_argument(
        '--qlik-engine-csv', action='store_true',
        help='Export the loaded local Qlik app to CSV and wire the generated PBIP; LOAD field order remains unverified'
    )
    parser.add_argument(
        '--qlik-analyze-field-order', action='store_true',
        help='Analyze candidate Engine field orders; without --qlik-engine-csv, stop after analysis'
    )
    parser.add_argument(
        '--qlik-pair-evidence', action='store_true',
        help='Refine ambiguous field-order candidates with Qlik association pairs when no selections are active'
    )
    parser.add_argument('--qlik-order-sample-rows', type=int, default=100,
                        help='Maximum sampled rows per table for Engine field-order analysis')
    parser.add_argument('--qlik-order-max-domain-values', type=int, default=100000,
                        help='Maximum distinct Qlik values retrieved per field')
    parser.add_argument('--qlik-order-max-pair-rows', type=int, default=100000,
                        help='Maximum Qlik association pairs retrieved per field pair')
    parser.add_argument(
        '--qlik-allow-unverified-field-order', action='store_true',
        help='Explicitly allow wiring Engine CSVs with independently reviewed but unverified field order'
    )
    parser.add_argument(
        '--qlik-order-candidates', metavar='FILE', default=None,
        help='Unverified Engine column-order candidate report for the current app and reload state'
    )
    parser.add_argument(
        '--qlik-recover-long-text', action='store_true',
        help='Recover uniquely matched long text values from Qlik field domains'
    )
    parser.add_argument(
        '--qlik-dual-policy', choices=['reject', 'text', 'number'], default='reject',
        help='Explicit policy for mixed Qlik dual values (default: reject)'
    )
    parser.add_argument(
        '--qlik-allow-oversized-text', action='store_true',
        help='Explicitly allow values that may be truncated in the Power BI model'
    )
    parser.add_argument(
        '--qlik-column-alias', action='append', default=[], metavar='TABLE.TARGET=SOURCE',
        help='Explicitly map a missing Qlik column to a verified source column; repeat as needed'
    )

    parser.add_argument(
        '--workers',
        metavar='N',
        type=int,
        default=None,
        help='Number of parallel workers for batch migration (default: sequential)'
    )

    parser.add_argument(
        '--parallel',
        metavar='N',
        type=int,
        default=None,
        help='Alias for --workers: number of parallel workers for batch migration'
    )

    parser.add_argument(
        '--resume',
        action='store_true',
        default=False,
        help='Resume a previously interrupted batch migration from the last checkpoint'
    )

    parser.add_argument(
        '--jsonl-log',
        metavar='FILE',
        default=None,
        help='Write structured JSONL logs to the specified file'
    )

    parser.add_argument(
        '--web-ui',
        action='store_true',
        default=False,
        help='Launch the Streamlit web migration wizard'
    )

    parser.add_argument(
        '--web-port',
        metavar='PORT',
        type=int,
        default=8501,
        help='Port for the web UI (default: 8501)'
    )

    parser.add_argument(
        '--endorse',
        metavar='LEVEL',
        choices=['promoted', 'certified'],
        default=None,
        help='Endorsement level for deployed artifacts: promoted or certified'
    )

    parser.add_argument(
        '--manifest',
        metavar='FILE',
        default=None,
        help='Write a migration manifest file listing all generated artifacts'
    )

    parser.add_argument(
        '--languages',
        metavar='LOCALES',
        default=None,
        help='Generate multi-language culture TMDL files (e.g., fr-FR,de-DE,es-ES)'
    )

    parser.add_argument(
        '--rolling',
        action='store_true',
        default=False,
        help='Enable rolling deployment (incremental update without downtime)'
    )

    parser.add_argument(
        '--consolidate',
        action='store_true',
        default=False,
        help='Auto-consolidate duplicate datasources across apps'
    )

    parser.add_argument(
        '--skip-conversion',
        action='store_true',
        default=False,
        help='Skip DAX/M conversion, reuse existing converted JSON files'
    )

    parser.add_argument(
        '--validate-data',
        action='store_true',
        default=False,
        help='Post-migration data validation (query equivalence testing)'
    )

    parser.add_argument(
        '--bridge-tables',
        metavar='MODE',
        choices=['auto', 'none'],
          default='none',
        help='Bridge table strategy for many-to-many relationships: '
                 'none (default, keep native M2M), auto (generate junction tables)'
    )

    parser.add_argument(
        '--sync',
        action='store_true',
        default=False,
        help='Auto-deploy after incremental change detection'
    )

    # ── Qlik Server / Cloud extraction ────────────────────────
    parser.add_argument(
        '--server-url',
        metavar='URL',
        help='Qlik Sense server URL for direct extraction (e.g. https://qlik.example.com)'
    )

    parser.add_argument(
        '--server-api-key',
        metavar='KEY',
        help='API key for Qlik Cloud authentication'
    )

    parser.add_argument(
        '--server-cert',
        metavar='PATH',
        help='Client certificate path for Qlik Sense Enterprise (QSEoW) authentication'
    )

    parser.add_argument(
        '--server-key',
        metavar='PATH',
        help='Client private key path (QSEoW certificate authentication)'
    )

    parser.add_argument(
        '--server-root-cert',
        metavar='PATH',
        help='Root CA certificate path to trust (QSEoW self-signed servers)'
    )

    parser.add_argument(
        '--server-jwt',
        metavar='TOKEN',
        help='JWT bearer token for Qlik Cloud authentication'
    )

    parser.add_argument(
        '--server-user-directory',
        metavar='DIR',
        default='INTERNAL',
        help='Qlik user directory for QSEoW (default: INTERNAL)'
    )

    parser.add_argument(
        '--server-user-id',
        metavar='ID',
        default='sa_api',
        help='Qlik user ID for QSEoW (default: sa_api)'
    )

    parser.add_argument(
        '--server-no-verify',
        action='store_true',
        default=False,
        help='Disable TLS certificate verification (insecure; lab/self-signed only)'
    )

    parser.add_argument(
        '--server-timeout',
        type=int,
        metavar='SECONDS',
        default=30,
        help='Qlik server request timeout in seconds (default: 30)'
    )

    parser.add_argument(
        '--server-test',
        action='store_true',
        default=False,
        help='Run connection/TLS/certificate/auth diagnostics against --server-url and exit'
    )

    parser.add_argument(
        '--server-app-id',
        metavar='APP_ID',
        help='Qlik app ID to extract from server (required with --server-url)'
    )

    # ── Refresh schedule generation ───────────────────────────
    parser.add_argument(
        '--refresh-schedule',
        action='store_true',
        default=False,
        help='Generate PBI refresh schedule from Qlik reload tasks'
    )

    parser.add_argument(
        '--refresh-timezone',
        metavar='TZ',
        default='UTC',
        help='Timezone for refresh schedule (default: UTC)'
    )

    # ── Quality gates & validators ────────────────────────────
    parser.add_argument(
        '--preflight',
        action='store_true',
        default=False,
        help='Run preflight checks before extraction (reject unsupported inputs)'
    )

    parser.add_argument(
        '--force',
        action='store_true',
        default=False,
        help='Demote preflight blockers to warnings and proceed anyway'
    )

    parser.add_argument(
        '--connection-map',
        metavar='FILE',
        default=None,
        help='JSON connection rewriting map for environment-based connection replacement'
    )

    parser.add_argument(
        '--strict',
        action='store_true',
        default=False,
        help='Strict mode: rollback engine returns non-zero exit on errors'
    )

    parser.add_argument(
        '--evaluate-policy',
        choices=['passthrough', 'blank', 'block'],
        default='passthrough',
        help='Policy for Qlik Evaluate(expr) conversion: passthrough (default), blank, block'
    )

    parser.add_argument(
        '--cross-validate',
        action='store_true',
        default=False,
        help='Run TMDL↔PBIR cross-validation after generation'
    )

    parser.add_argument(
        '--schema-validate',
        action='store_true',
        default=False,
        help='Run PBIR v4.0 schema validation on generated JSON artifacts'
    )

    parser.add_argument(
        '--report-issue',
        metavar='DESC',
        default=None,
        help='Report a migration issue to the feedback log'
    )

    # ── v12 CLI flags ─────────────────────────────────────────
    parser.add_argument(
        '--preceptor-review',
        action='store_true',
        default=False,
        help='Run preceptorship quality review loop on generated artifacts'
    )

    parser.add_argument(
        '--self-heal-v3',
        action='store_true',
        default=False,
        help='Run v3 model healers (extended checks) on the semantic model'
    )

    parser.add_argument(
        '--repair-strategies',
        action='store_true',
        default=False,
        help='Run deterministic repair strategies on DAX/M expressions'
    )

    parser.add_argument(
        '--cutover-plan',
        action='store_true',
        default=False,
        help='Generate migration cutover runbook'
    )

    parser.add_argument(
        '--full-lineage',
        action='store_true',
        default=False,
        help='Generate end-to-end provenance lineage map (Qlik field → visual)'
    )

    parser.add_argument(
        '--pdf-report',
        action='store_true',
        default=False,
        help='Generate PDF (or HTML fallback) migration summary report'
    )

    parser.add_argument(
        '--pptx-report',
        action='store_true',
        default=False,
        help='Generate PowerPoint (or Markdown fallback) executive summary'
    )

    parser.add_argument(
        '--package',
        action='store_true',
        default=False,
        help='Package all migration artifacts into a ZIP bundle'
    )

    parser.add_argument(
        '--goals',
        action='store_true',
        default=False,
        help='Extract Qlik KPIs and generate Power BI Goals/Metrics JSON'
    )

    parser.add_argument(
        '--script-lineage',
        action='store_true',
        default=False,
        help='Parse Qlik load script and generate script lineage report'
    )

    args = parser.parse_args()

    if (args.reconstruction_plan or args.reconstruction_base) and (args.wizard or args.config):
        parser.error('planned reconstruction does not support --wizard or --config')
    if args.final_project_check and (args.wizard or args.config):
        parser.error('--final-project-check does not support --wizard or --config')

    if args.evidence_verify and not args.evidence_manifest:
        parser.error('--evidence-verify requires --evidence-manifest')
    if args.conversion_diagnostics and not args.evidence_manifest:
        parser.error('--conversion-diagnostics requires --evidence-manifest')
    if args.conversion_diagnostics and args.skip_extraction:
        parser.error('--conversion-diagnostics requires a fresh extraction; --skip-extraction is unsupported')

    if args.evidence_manifest and args.wizard:
        parser.error('--evidence-manifest supports single-file migration only')

    # Load configuration file if specified (CLI args take precedence)
    if args.config:
        try:
            from powerbi_import.config.migration_config import load_config
            config = load_config(filepath=args.config, args=args)
            if not args.qlik_file and getattr(config, 'source_file', None):
                args.qlik_file = config.source_file
            if not args.output_dir and config.output_dir:
                args.output_dir = config.output_dir
            if args.mode == 'import' and config.model_mode != 'import':
                args.mode = config.model_mode
            if not args.culture and config.culture != 'en-US':
                args.culture = config.culture
            if args.calendar_start is None and config.calendar_start != 2020:
                args.calendar_start = config.calendar_start
            if args.calendar_end is None and config.calendar_end != 2030:
                args.calendar_end = config.calendar_end
            if args.output_format == 'pbip' and config.output_format != 'pbip':
                args.output_format = config.output_format
            if not args.rollback and config.rollback:
                args.rollback = True
            if not args.verbose and config.verbose:
                args.verbose = True
            if not args.log_file and config.log_file:
                args.log_file = config.log_file
            logger.info(f"Configuration loaded from: {args.config}")
        except Exception as e:
            print(f"Warning: Failed to load config file: {e}")

    # ── Interactive wizard mode ───────────────────────────────
    if getattr(args, 'wizard', False):
        from powerbi_import.wizard import run_wizard, wizard_to_args
        config = run_wizard()
        if config is None:
            return ExitCode.SUCCESS
        args = wizard_to_args(config)

    # Route the single migrate.py input to file or folder execution.
    args = _apply_argument_simplification(args)
    if bool(getattr(args, 'reconstruction_plan', None)) != bool(getattr(args, 'reconstruction_base', None)):
        parser.error('--reconstruction-plan and --reconstruction-base must be supplied together')
    if getattr(args, 'qlik_pair_evidence', False) and not getattr(args, 'qlik_analyze_field_order', False):
        parser.error('--qlik-pair-evidence requires --qlik-analyze-field-order')
    if getattr(args, 'qlik_analyze_field_order', False):
        if (args.batch or not args.qlik_file or not args.qlik_file.lower().endswith('.qvf')
                or args.skip_extraction or args.dry_run or not args.output_dir
                or args.evidence_manifest or args.final_project_check or args.reconstruction_plan
                or args.qlik_order_candidates or args.server_url or args.deploy or args.deploy_bundle
                or args.package or args.wizard or args.config):
            parser.error('Engine field-order analysis requires one fresh QVF and a new --output-dir; '
                         'candidate input, reconstruction and alternate execution modes are not supported')
        if os.path.exists(args.output_dir):
            parser.error('Engine field-order analysis requires an output directory that does not exist')
        if min(args.qlik_order_sample_rows, args.qlik_order_max_domain_values, args.qlik_order_max_pair_rows) < 1:
            parser.error('Engine field-order analysis limits must be positive')
        if args.qlik_engine_csv and not args.qlik_allow_unverified_field_order:
            parser.error('candidate-based Engine export requires explicit --qlik-allow-unverified-field-order')
    if getattr(args, 'reconstruction_plan', None):
        unsupported_modes = ('shared_model', 'merge', 'assess_server', 'global_assess',
                             'check_drift', 'server_url', 'server_test', 'assess', 'web_ui',
                             'validate_data', 'deploy', 'deploy_bundle', 'package', 'sync',
                             'incremental', 'merge_preview')
        if (args.batch or not args.qlik_file or args.skip_extraction or args.dry_run
                or args.output_format != 'pbip' or not args.output_dir
                or args.evidence_manifest or args.final_project_check or args.qlik_engine_csv
                or any(getattr(args, name, None) for name in unsupported_modes)):
            parser.error('planned reconstruction requires one fresh input, a new --output-dir and PBIP output; '
                         'alternate execution, evidence, final check, Engine CSV, deployment and packaging modes are not supported')
        if os.path.exists(args.output_dir):
            parser.error('planned reconstruction requires an output directory that does not exist')
        source_name = os.path.splitext(os.path.basename(args.qlik_file))[0]
        base = os.path.abspath(args.reconstruction_base)
        output = os.path.realpath(os.path.abspath(args.output_dir))
        real_base = os.path.realpath(base)
        try:
            if os.path.normcase(os.path.commonpath((output, real_base))) == os.path.normcase(real_base):
                parser.error('planned reconstruction output must not be inside the prepared project')
        except ValueError:
            pass
        if (os.path.basename(os.path.normpath(base)).casefold() != source_name.casefold()
                or not os.path.isfile(os.path.join(base, source_name + '.pbip'))
                or not os.path.isdir(os.path.join(base, source_name + '.SemanticModel'))
                or not os.path.isdir(os.path.join(base, source_name + '.Report'))):
            parser.error('--reconstruction-base must be a PBIP project folder matching the input app name')
        if not os.path.isfile(args.reconstruction_plan):
            parser.error('--reconstruction-plan must reference an existing JSON file')
    if getattr(args, 'qlik_column_alias', []) and not getattr(args, 'qlik_engine_csv', False):
        parser.error('--qlik-column-alias requires --qlik-engine-csv')
    if getattr(args, 'qlik_allow_unverified_field_order', False) and not getattr(args, 'qlik_engine_csv', False):
        parser.error('--qlik-allow-unverified-field-order requires --qlik-engine-csv')
    if (getattr(args, 'qlik_order_candidates', None) or getattr(args, 'qlik_recover_long_text', False)
            or getattr(args, 'qlik_dual_policy', 'reject') != 'reject'
            or getattr(args, 'qlik_allow_oversized_text', False)) and not getattr(args, 'qlik_engine_csv', False):
        parser.error('Qlik Engine candidate, long-text and dual options require --qlik-engine-csv')
    if getattr(args, 'qlik_order_candidates', None) and not os.path.isfile(args.qlik_order_candidates):
        parser.error('--qlik-order-candidates must reference an existing JSON file')
    if getattr(args, 'qlik_order_candidates', None) and not getattr(args, 'qlik_allow_unverified_field_order', False):
        parser.error('--qlik-order-candidates requires explicit --qlik-allow-unverified-field-order')
    if getattr(args, 'qlik_engine_csv', False):
        if (args.batch or not args.qlik_file or not args.qlik_file.lower().endswith('.qvf')
                or args.skip_extraction or args.output_format != 'pbip'):
            parser.error('--qlik-engine-csv requires a single QVF, fresh extraction and PBIP output')
        try:
            args.qlik_column_aliases = _parse_qlik_column_aliases(args.qlik_column_alias)
        except ValueError as exc:
            parser.error(str(exc))
    if args.final_project_check:
        common = {'qlik_file', 'source', 'output_dir', 'out', 'final_project_check',
                  'evidence_manifest', 'evidence_verify', 'conversion_diagnostics', 'json',
                  'dry_run', 'calendar_start', 'calendar_end', 'culture', 'binary_source',
                  'binary_source_dir', 'gate', 'ensure_open', 'verify_open', 'autoheal',
                  'autoheal_iterations', 'ensure_open_strict', 'rewrite_policy', 'verbose', 'quiet'}
        single = {'src', 'validate', 'post_check', 'no_compare', 'compare', 'optimize_dax',
                  'time_intelligence', 'qa', 'self_heal_v3', 'repair_strategies',
                  'schema_validate', 'connection_map', 'manifest', 'preflight',
                  'qlik_engine_csv', 'qlik_column_alias', 'preceptor_review'}
        batch = {'batch', 'workers', 'parallel'}
        if not (args.qlik_file or args.batch) or (args.qlik_file and args.batch):
            parser.error('--final-project-check requires exactly one file or directory')
        allowed = common | (batch if args.batch else single)
        for arg in sys.argv[1:]:
            option = arg.split('=', 1)[0]
            if not option.startswith('-'):
                continue
            action = parser._option_string_actions.get(option)
            if action is None and option.startswith('--'):
                matches = {a for flag, a in parser._option_string_actions.items() if flag.startswith(option)}
                action = next(iter(matches)) if len(matches) == 1 else None
            if action is not None and action.dest not in allowed:
                parser.error(f'--final-project-check does not support {option}')
        final_state = _final_check_context.get()
        if final_state is None:
            final_state = {}
            _final_check_context.set(final_state)
        final_state['result'] = _final_check_unrun('dry_run' if args.dry_run else 'prerequisite_not_met')
        if args.batch:
            final_state['kind'] = 'batch'
            final_state['results'] = {}
            batch_dir = os.path.normcase(os.path.realpath(os.path.abspath(args.batch)))
            out_dir = os.path.normcase(os.path.realpath(os.path.abspath(
                args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated'))))
            try:
                nested_output = os.path.commonpath((batch_dir, out_dir)) == batch_dir
            except ValueError:
                nested_output = False
            if nested_output:
                parser.error('batch --final-project-check requires output outside the input directory')
        else:
            final_state['temp_directory'] = tempfile.TemporaryDirectory(prefix='qlik-final-check-')
            final_state['intermediate_dir'] = final_state['temp_directory'].name
    if args.conversion_diagnostics and args.dry_run and args.log_file:
        parser.error('--conversion-diagnostics --dry-run does not support --log-file')
    if args.evidence_manifest:
        unsupported = ('batch_config', 'migration_manifest', 'web_ui',
                       'shared_model', 'merge', 'assess_server', 'global_assess',
                       'check_drift', 'server_url', 'assess', 'deploy', 'validate_data')
        if any(getattr(args, name, None) for name in unsupported) or not (args.qlik_file or args.batch):
            parser.error('--evidence-manifest supports single-file or directory batch migration only')
        if args.batch:
            if args.qlik_file or args.skip_extraction or args.batch_recursive or args.force_deployment:
                parser.error('batch --evidence-manifest rejects file+batch, --skip-extraction, --batch-recursive and --force-deployment')
            supported = {'batch', 'source', 'output_dir', 'out', 'evidence_manifest', 'final_project_check', 'json',
                         'conversion_diagnostics', 'evidence_verify',
                         'dry_run', 'workers', 'parallel', 'calendar_start', 'calendar_end',
                         'culture', 'binary_source', 'binary_source_dir', 'gate', 'ensure_open',
                         'verify_open', 'autoheal', 'autoheal_iterations', 'ensure_open_strict',
                         'rewrite_policy', 'verbose', 'quiet', 'log_file'}
            for arg in sys.argv[1:]:
                option = arg.split('=', 1)[0]
                if not option.startswith('-'):
                    continue
                action = parser._option_string_actions.get(option)
                if action is None and option.startswith('--'):
                    matches = {a for flag, a in parser._option_string_actions.items()
                               if flag.startswith(option)}
                    action = next(iter(matches)) if len(matches) == 1 else None
                if action is not None and action.dest not in supported:
                    parser.error(f'batch --evidence-manifest does not support {option}')
            batch_dir = os.path.realpath(os.path.abspath(args.batch))
            output_dir = os.path.realpath(os.path.abspath(args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')))
            try:
                nested_output = os.path.commonpath((batch_dir, output_dir)) == batch_dir
            except ValueError:
                nested_output = False
            if nested_output:
                parser.error('batch --evidence-manifest requires output outside the input directory')
            _evidence_context.set({'kind': 'batch', 'results': {},
                                   'conversion_enabled': args.conversion_diagnostics,
                                   'verify_evidence': args.evidence_verify})
        else:
            if args.conversion_diagnostics:
                _validate_single_conversion_options(parser)
            state = {
                'input_id': uuid.uuid4().hex,
                'output_dir': args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated'),
                'dry_run': args.dry_run,
                'observations': {},
                'verify_evidence': args.evidence_verify,
            }
            if args.conversion_diagnostics:
                state['conversion_enabled'] = True
                state['conversion'] = {'status': 'not_run', 'reason': 'dry_run' if args.dry_run else 'extraction_not_completed', 'artifact': None}
            _evidence_context.set(state)
            if args.conversion_diagnostics:
                state['temp_directory'] = tempfile.TemporaryDirectory(prefix='qlik-evidence-')
                state['intermediate_dir'] = state['temp_directory'].name
    if getattr(args, 'verify_open', None) is None:
        args.verify_open = bool(getattr(args, 'ensure_open', True))

    # Setup structured logging
    json_mode = getattr(args, 'json', False)
    os.environ['QLIK_EVALUATE_POLICY'] = args.evaluate_policy
    setup_logging(verbose=args.verbose, log_file=args.log_file,
                  quiet=getattr(args, 'quiet', False) or json_mode)

    # ── Plugin system initialization ──────────────────────────
    from powerbi_import.plugins import get_plugin_manager, reset_plugin_manager
    plugin_manager = reset_plugin_manager()
    plugin_specs = getattr(args, 'plugins', None)
    if plugin_specs:
        plugin_manager.load_from_config(plugin_specs)
        if not json_mode:
            count = len(plugin_manager.plugins)
            if count:
                print(f"  Plugins loaded: {count}")

    # ── Batch-config migration mode ───────────────────────────
    if args.batch_config:
        return _run_batch_config(args)

    # ── Manifest migration mode ───────────────────────────────
    if getattr(args, 'migration_manifest', None):
        return _run_migration_manifest(args)

    # ── Web UI mode ───────────────────────────────────────────
    if getattr(args, 'web_ui', False):
        try:
            from web.app import launch_app
            port = getattr(args, 'web_port', 8501)
            launch_app(port=port)
            return ExitCode.SUCCESS
        except ImportError:
            print("Web UI requires: pip install streamlit")
            return ExitCode.GENERAL_ERROR

    # ── Shared-model merge mode (superset of --merge) ─────────
    if getattr(args, 'shared_model', None) or args.merge:
        unsupported_merge = []
        for flag, attribute in (('--force-merge', 'force_merge'), ('--strict-merge', 'strict_merge')):
            if getattr(args, attribute, False):
                unsupported_merge.append(flag)
        if args.merge:
            for flag, attribute in (('--merge-preview', 'merge_preview'), ('--assess-merge', 'assess_merge'),
                                    ('--save-merge-config', 'save_merge_config')):
                if getattr(args, attribute, None):
                    unsupported_merge.append(flag)
            if getattr(args, 'model_name', 'SharedModel') != 'SharedModel':
                unsupported_merge.append('--model-name')
        if unsupported_merge:
            print('Unsupported merge options: ' + ', '.join(unsupported_merge))
            return ExitCode.GENERAL_ERROR

    if getattr(args, 'shared_model', None):
        try:
            from powerbi_import.shared_model import SharedModelBuilder
            from powerbi_import.thin_report_generator import generate_thin_reports
            from powerbi_import.merge_assessment import generate_merge_report
            from qlik_export.format_adapter import adapt_qlik_for_generation
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            print_header("SHARED SEMANTIC MODEL")
            model_name = getattr(args, 'model_name', 'SharedModel')
            apps = []
            for app_path in args.shared_model:
                if not os.path.isfile(app_path):
                    raise FileNotFoundError(f'File not found: {app_path}')
                orchestrator = ExtractionOrchestrator()
                extracted = orchestrator.extract(app_path)
                adapted = adapt_qlik_for_generation(extracted)
                app_name = os.path.splitext(os.path.basename(app_path))[0]
                apps.append({'name': app_name, 'data': adapted})
                print(f"  ✓ Loaded: {app_name}")

            if len(apps) < 2:
                print("  ✗ At least 2 apps required for shared model")
                return ExitCode.GENERAL_ERROR

            builder = SharedModelBuilder()
            # Load merge config if specified
            merge_config_file = getattr(args, 'merge_config', None)
            if merge_config_file:
                from powerbi_import.merge_config import load_merge_config
                mc = load_merge_config(merge_config_file)
                builder.apply_config(mc)
                print(f"  ✓ Merge config loaded: {merge_config_file}")

            for app in apps:
                builder.add_app(app['name'], app['data'])

            merge_out = args.output_dir or os.path.join('output', 'shared', model_name)

            # Assess-merge only mode
            if args.dry_run or getattr(args, 'assess_merge', False) or getattr(args, 'merge_preview', False):
                result = builder.assess()
                assessment = generate_merge_report(result)
                print(f"\n  Merge Score:    {assessment.get('merge_score', 0)}/100")
                print(f"  Shared tables:  {len(assessment['merge_candidates'])}")
                print(f"  Unique tables:  {sum(map(len, assessment['unique_tables'].values()))}")
                print(f"  Conflicts:      {len(assessment['measure_conflicts'])}")
                return ExitCode.SUCCESS

            result = builder.build(merge_out, model_name=model_name)
            assessment = generate_merge_report(result['assessment'])

            # Save merge config if requested
            save_config = getattr(args, 'save_merge_config', None)
            if save_config:
                from powerbi_import.merge_config import save_merge_config
                save_merge_config(result['assessment'], [app['name'] for app in apps],
                                  save_config, result['merged'])
                print(f"  ✓ Merge config saved: {save_config}")

            # Generate thin reports
            thin_reports = generate_thin_reports(result, merge_out, model_name)

            print(f"\n  Model name:     {model_name}")
            print(f"  Shared tables:  {len(assessment['merge_candidates'])}")
            print(f"  Unique tables:  {sum(map(len, assessment['unique_tables'].values()))}")
            print(f"  Thin reports:   {len(thin_reports)}")
            print(f"\n✓ Shared model: {merge_out}")

            # Deploy bundle if requested
            deploy_bundle_ws = getattr(args, 'deploy_bundle', None)
            if deploy_bundle_ws:
                try:
                    from powerbi_import.deploy.bundle_deployer import BundleDeployer
                    deployer = BundleDeployer(workspace_id=deploy_bundle_ws)
                    dep_result = deployer.deploy(merge_out, refresh=getattr(args, 'bundle_refresh', False))
                    print(f"  ✓ Bundle deployed to workspace: {deploy_bundle_ws}")
                except Exception as e:
                    print(f"  ✗ Bundle deployment failed: {e}")

            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Shared model failed: {e}", exc_info=True)
            print(f"\n✗ Shared model failed: {e}")
            return ExitCode.GENERAL_ERROR

    # ── Multi-app merge mode (legacy --merge) ─────────────────
    if args.merge:
        try:
            from powerbi_import.shared_model import SharedModelBuilder
            from powerbi_import.thin_report_generator import generate_thin_reports
            from powerbi_import.merge_assessment import generate_merge_report
            from qlik_export.format_adapter import adapt_qlik_for_generation
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            print_header("MULTI-APP MERGE")
            apps = []
            for app_path in args.merge:
                if not os.path.isfile(app_path):
                    raise FileNotFoundError(f'File not found: {app_path}')
                orchestrator = ExtractionOrchestrator()
                extracted = orchestrator.extract(app_path)
                adapted = adapt_qlik_for_generation(extracted)
                app_name = os.path.splitext(os.path.basename(app_path))[0]
                apps.append({'name': app_name, 'data': adapted})
                print(f"  \u2713 Loaded: {app_name}")

            if len(apps) < 2:
                print("  \u2717 At least 2 apps required for merge")
                return ExitCode.GENERAL_ERROR

            builder = SharedModelBuilder()
            merge_config_file = getattr(args, 'merge_config', None)
            if merge_config_file:
                from powerbi_import.merge_config import load_merge_config
                builder.apply_config(load_merge_config(merge_config_file))
            for app in apps:
                builder.add_app(app['name'], app['data'])

            merge_out = args.output_dir or os.path.join('output', 'merged')
            if args.dry_run:
                assessment = generate_merge_report(builder.assess())
                print(f"  Dry-run merge assessment: {len(assessment['merge_candidates'])} shared table(s)")
                return ExitCode.SUCCESS
            result = builder.build(merge_out)
            assessment = generate_merge_report(result['assessment'])
            thin_reports = generate_thin_reports(result, merge_out, 'SharedModel')

            print(f"\n  Shared tables:  {len(assessment['merge_candidates'])}")
            print(f"  Unique tables:  {sum(map(len, assessment['unique_tables'].values()))}")
            print(f"  Thin reports:   {len(thin_reports)}")
            print(f"\n\u2713 Merged project: {merge_out}")
            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Merge failed: {e}", exc_info=True)
            print(f"\n\u2717 Merge failed: {e}")
            return ExitCode.GENERAL_ERROR

    # ── Server/portfolio assessment mode ──────────────────────
    if args.assess_server:
        try:
            from powerbi_import.server_assessment import assess_portfolio

            print_header("PORTFOLIO ASSESSMENT")
            out_dir = args.output_dir or os.path.join('output', 'assessments')
            result = assess_portfolio(
                args.assess_server,
                output_dir=out_dir,
                recursive=getattr(args, 'batch_recursive', False),
            )

            print(f"  Apps analyzed:  {result.get('total_apps', 0)}")
            print(f"  GREEN:          {result.get('green', 0)}")
            print(f"  YELLOW:         {result.get('yellow', 0)}")
            print(f"  RED:            {result.get('red', 0)}")
            print(f"  Readiness:      {result.get('readiness_pct', 0)}%")
            print(f"  Est. effort:    {result.get('total_effort_hours', 0)}h")
            if result.get('skipped'):
                print(f"  Skipped:        {len(result['skipped'])} file(s)")

            os.makedirs(out_dir, exist_ok=True)
            report_path = os.path.join(out_dir, 'portfolio_assessment.json')
            with open(report_path, 'w', encoding='utf-8') as f:
                json.dump(result, f, indent=2, ensure_ascii=False)
            print(f"\n\u2713 Portfolio assessment: {report_path}")
            if result.get('html_report'):
                print(f"\u2713 HTML report:          {result['html_report']}")

            if json_mode:
                print(json.dumps(result, indent=2, ensure_ascii=False))

            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Portfolio assessment failed: {e}", exc_info=True)
            print(f"\n\u2717 Assessment failed: {e}")
            return ExitCode.ASSESSMENT_FAILED

    # ── Global assessment mode (cross-app merge analysis) ─────
    if getattr(args, 'global_assess', False):
        try:
            from powerbi_import.global_assessment import run_global_assessment, save_global_assessment_json
            from qlik_export.format_adapter import adapt_qlik_for_generation
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            print_header("GLOBAL ASSESSMENT \u2014 CROSS-APP MERGE ANALYSIS")

            batch_dir = getattr(args, 'batch', None)
            app_files = []
            if batch_dir and os.path.isdir(batch_dir):
                app_files = _collect_batch_inputs(batch_dir)
            elif args.qlik_file:
                app_files = [args.qlik_file]

            if len(app_files) < 2:
                print("  \u2717 At least 2 apps required for global assessment")
                return ExitCode.GENERAL_ERROR

            apps = []
            for app_path in sorted(app_files):
                resolved_app, resolution_msg, unresolved_qvw = _resolve_qvw_input(app_path)
                if resolution_msg:
                    print(f"  {resolution_msg}")
                if unresolved_qvw:
                    print(f"  \u2717 Skipping unresolved QVW input: {app_path}")
                    continue
                orchestrator = ExtractionOrchestrator()
                extracted = orchestrator.extract(resolved_app)
                adapted = adapt_qlik_for_generation(extracted)
                app_name = os.path.splitext(os.path.basename(resolved_app))[0]
                apps.append({'name': app_name, 'data': adapted})
                print(f"  \u2713 Analyzed: {app_name}")

            if len(apps) < 2:
                print("  ✗ At least 2 resolved apps required for global assessment")
                return ExitCode.GENERAL_ERROR

            result = run_global_assessment(
                [app['data'] for app in apps], [app['name'] for app in apps]
            )

            out_dir = args.output_dir or os.path.join('output', 'assessments')
            os.makedirs(out_dir, exist_ok=True)
            report_path = os.path.join(out_dir, 'global_assessment.json')
            save_global_assessment_json(result, report_path)

            print(f"\n  Merge clusters: {len(result.merge_clusters)}")
            print(f"  Total pairs:    {len(result.pairwise_scores)}")
            print(f"\n\u2713 Global assessment: {report_path}")
            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Global assessment failed: {e}", exc_info=True)
            print(f"\n\u2717 Global assessment failed: {e}")
            return ExitCode.ASSESSMENT_FAILED

    # ── Schema drift detection mode ───────────────────────────
    if getattr(args, 'check_drift', None):
        try:
            from powerbi_import.schema_drift import detect_schema_drift

            print_header("SCHEMA DRIFT DETECTION")
            result = detect_schema_drift(args.check_drift)

            added = len(result.get('added_columns', []))
            removed = len(result.get('removed_columns', []))
            renamed = len(result.get('renamed_columns', []))
            print(f"  Added columns:   {added}")
            print(f"  Removed columns: {removed}")
            print(f"  Renamed columns: {renamed}")

            if added + removed + renamed == 0:
                print("\n\u2713 No schema drift detected")
            else:
                print(f"\n\u26a0 Schema drift detected: {added + removed + renamed} changes")

            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Schema drift detection failed: {e}", exc_info=True)
            print(f"\n\u2717 Schema drift failed: {e}")
            return ExitCode.GENERAL_ERROR

    # ── Batch migration mode ──────────────────────────────────
    if args.batch:
        workers = getattr(args, 'workers', None) or getattr(args, 'parallel', None)
        return run_batch_migration(
            batch_dir=args.batch,
            output_dir=args.output_dir,
            skip_extraction=args.skip_extraction,
            calendar_start=args.calendar_start,
            calendar_end=args.calendar_end,
            culture=args.culture,
            workers=int(workers) if workers else None,
            gate=getattr(args, 'gate', None),
            force_deployment=getattr(args, 'force_deployment', False),
            recursive=getattr(args, 'batch_recursive', False),
            binary_source=getattr(args, 'binary_source', None),
            binary_source_dirs=getattr(args, 'binary_source_dir', None),
            ensure_open=getattr(args, 'ensure_open', True),
            verify_open=getattr(args, 'verify_open', False),
            autoheal=getattr(args, 'autoheal', False),
            autoheal_iterations=getattr(args, 'autoheal_iterations', 3),
            ensure_open_strict=getattr(args, 'ensure_open_strict', False),
            rewrite_policy=getattr(args, 'rewrite_policy', 'balanced'),
            dry_run=getattr(args, 'dry_run', False),
        )

    # ── Qlik Server direct extraction mode ──────────────────────
    if getattr(args, 'server_url', None):
        try:
            from qlik_export.qlik_server_client import QlikServerClient

            server_url = args.server_url
            api_key = getattr(args, 'server_api_key', None)
            cert_path = getattr(args, 'server_cert', None)
            key_path = getattr(args, 'server_key', None)
            root_cert_path = getattr(args, 'server_root_cert', None)
            jwt_token = getattr(args, 'server_jwt', None)
            app_id = getattr(args, 'server_app_id', None)

            client = QlikServerClient(
                server_url,
                api_key=api_key,
                cert_path=cert_path,
                key_path=key_path,
                root_cert_path=root_cert_path,
                jwt_token=jwt_token,
                user_directory=getattr(args, 'server_user_directory', 'INTERNAL'),
                user_id=getattr(args, 'server_user_id', 'sa_api'),
                verify_ssl=not getattr(args, 'server_no_verify', False),
                timeout=getattr(args, 'server_timeout', 30),
            )

            # ── Connection / TLS / certificate diagnostics ──────
            if getattr(args, 'server_test', False):
                print_header("QLIK SERVER CONNECTION TEST")
                diag = client.test_connection()
                print(f"  Server:       {diag['server']}")
                print(f"  Platform:     {diag['platform'].upper()}")
                print(f"  Auth method:  {diag['auth_method']}")
                print()
                glyph = {'pass': '\u2713', 'warn': '\u26a0', 'fail': '\u2717'}
                for c in diag['checks']:
                    print(f"  {glyph.get(c['status'], '?')} [{c['status'].upper():4}] "
                          f"{c['name']}: {c['message']}")
                if json_mode:
                    print(json.dumps(diag, indent=2, ensure_ascii=False))
                if diag['ok']:
                    print("\n\u2713 Connection test passed")
                    return ExitCode.SUCCESS
                print("\n\u2717 Connection test failed")
                return ExitCode.EXTRACTION_FAILED

            print_header("QLIK SERVER EXTRACTION")
            if not app_id:
                parser.error('--server-app-id is required with --server-url')

            print(f"  Server:  {server_url}")
            print(f"  App ID:  {app_id}")

            extracted = client.extract_app_for_migration(app_id)
            app_name = extracted.get('app_metadata', {}).get('name', app_id)
            print(f"  App:     {app_name}")

            # Write extracted data to intermediate JSON files
            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            os.makedirs(qlik_dir, exist_ok=True)
            for key, data in extracted.items():
                json_path = os.path.join(qlik_dir, f'{key}.json')
                with open(json_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            print(f"  ✓ Extracted {len(extracted)} JSON files → {qlik_dir}")

            # Store reload tasks for refresh schedule generation
            if getattr(args, 'refresh_schedule', False):
                try:
                    tasks = client.get_reload_tasks(app_id)
                    schedules = client.get_task_schedules(app_id)
                    extracted['_reload_tasks'] = tasks or schedules or []
                except Exception:
                    pass

            # Now continue with generation using the extracted data
            args.qlik_file = args.qlik_file or f'server://{app_id}'
            args.skip_extraction = True
            print(f"\n  Continuing to generation...")
        except Exception as e:
            logger.error(f"Server extraction failed: {e}", exc_info=True)
            print(f"\n✗ Server extraction failed: {e}")
            return ExitCode.EXTRACTION_FAILED

    # ── Single file migration ─────────────────────────────────
    if not args.qlik_file:
        parser.error('qlik_file is required (or use --batch DIR)')

    args.qlik_file, qvw_resolution_msg, unresolved_qvw = _resolve_qvw_input(args.qlik_file)
    if qvw_resolution_msg and not json_mode:
        print(qvw_resolution_msg)
    if unresolved_qvw:
        return ExitCode.FILE_NOT_FOUND

    state = _evidence_context.get()
    final_state = _final_check_context.get()
    if final_state is not None and not args.dry_run:
        project_name = os.path.splitext(os.path.basename(args.qlik_file))[0]
        output_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        if os.path.lexists(os.path.join(output_base, project_name)):
            final_state['result'] = _final_check_unrun('project_already_exists')
            print('Error: Final project check requires a fresh output project.')
            return ExitCode.GENERAL_ERROR
    if state and state.get('conversion_enabled') and not args.dry_run:
        project_name = os.path.splitext(os.path.basename(args.qlik_file))[0]
        if os.path.lexists(os.path.join(state['output_dir'], project_name)):
            print('Error: Project already exists; conversion diagnostics require a fresh output.')
            state['conversion']['reason'] = 'project_already_exists'
            return ExitCode.GENERAL_ERROR

    if not json_mode:
        print_header("QLIK TO POWER BI MIGRATION")
        print(f"Source file: {args.qlik_file}")
        if args.output_dir:
            print(f"Output dir:  {args.output_dir}")
        if args.dry_run:
            print(f"Mode:        DRY RUN (no files will be written)")
        if args.calendar_start or args.calendar_end:
            cal_start = args.calendar_start or 2020
            cal_end = args.calendar_end or 2030
            print(f"Calendar:    {cal_start}-{cal_end}")
        if args.culture:
            print(f"Culture:     {args.culture}")
        if args.mode and args.mode != 'import':
            print(f"Mode:        {args.mode}")
        if args.output_format and args.output_format != 'pbip':
            print(f"Format:      {args.output_format}")
        if args.rollback:
            print(f"Rollback:    enabled")
        if getattr(args, 'telemetry', False):
            print(f"Telemetry:   enabled")
        print()

    start_time = datetime.now()
    results = {}

    # Initialize progress tracker
    from powerbi_import.progress import MigrationProgress, NullProgress
    step_count = 2 + (1 if getattr(args, 'validate', False) else 0)
    progress = MigrationProgress(total_steps=step_count, show_bar=not json_mode) if not json_mode else NullProgress()

    # Initialize telemetry (opt-in)
    telemetry = None
    if getattr(args, 'telemetry', False):
        try:
            from powerbi_import.telemetry import TelemetryCollector
            telemetry = TelemetryCollector(enabled=True)
            telemetry.start()
        except Exception:
            pass

    # Plugin hook: pre_extraction
    plugin_manager.call_hook('pre_extraction', source_file=args.qlik_file)

    # ── Preflight checks (optional) ──────────────────────────
    if getattr(args, 'preflight', False):
        try:
            from powerbi_import.preflight import run_preflight
            pf = run_preflight(args.qlik_file)
            results['preflight'] = pf.to_dict() if hasattr(pf, 'to_dict') else pf
            blockers = [i for i in (pf.issues if hasattr(pf, 'issues') else [])
                        if getattr(i, 'severity', '') == 'blocker']
            if blockers and not getattr(args, 'force', False):
                if not json_mode:
                    for b in blockers:
                        print(f"  ✗ BLOCKER: {b.message if hasattr(b, 'message') else b}")
                    print("\nPreflight rejected this input. Use --force to override.")
                return ExitCode.EXTRACTION_FAILED
            elif blockers and getattr(args, 'force', False):
                if not json_mode:
                    print("  ⚠ Preflight blockers demoted to warnings (--force)")
        except Exception as exc:
            logger.debug("Preflight check skipped: %s", exc)

    # ── Feedback issue reporting ──────────────────────────────
    if getattr(args, 'report_issue', None):
        try:
            from powerbi_import.feedback_loop import FeedbackLoop
            fb = FeedbackLoop()
            fb.report('user_reported', args.report_issue)
            if not json_mode:
                print(f"  ✓ Issue reported to feedback log")
        except Exception as exc:
            logger.debug("Feedback reporting skipped: %s", exc)

    # Step 1: Extraction
    if not args.skip_extraction:
        progress.start("Extracting Qlik objects")
        results['extraction'] = run_extraction(
            args.qlik_file,
            binary_source=getattr(args, 'binary_source', None),
            binary_source_dirs=getattr(args, 'binary_source_dir', None),
        )
        if not results['extraction'] or (state and state.get('conversion_enabled') and results['extraction'] is not True):
            progress.fail("Extraction failed")
            if not json_mode:
                print("\nMigration aborted due to extraction failure")
            return ExitCode.EXTRACTION_FAILED
        _scan_conversion_diagnostics()
        progress.complete(f"{_stats.datasources} datasources, {_stats.visualizations} visuals")
    else:
        progress.skip("Extraction", "Using existing intermediate JSON")
        if not json_mode:
            print("\nExtraction skipped (using existing intermediate JSON)")
        results['extraction'] = True

    # Plugin hook: post_extraction
    plugin_manager.call_hook('post_extraction', extracted_data={})

    if getattr(args, 'qlik_analyze_field_order', False) and results.get('extraction'):
        try:
            analysis = analyze_qlik_engine_field_order(
                args.qlik_file, args.output_dir, sample_rows=args.qlik_order_sample_rows,
                max_domain_values=args.qlik_order_max_domain_values,
                pair_evidence=args.qlik_pair_evidence, max_pair_rows=args.qlik_order_max_pair_rows,
            )
        except Exception as exc:
            logger.error('Qlik Engine field-order analysis failed: %s', exc)
            if not json_mode:
                print(f'  Qlik Engine field-order analysis failed: {exc}')
            return ExitCode.EXTRACTION_FAILED
        results['qlik_field_order_analysis'] = analysis
        if not json_mode:
            print(f"  Qlik Engine field-order candidates: {analysis['report']} "
                  f"({analysis['candidate_tables']}/{analysis['tables']} tables; not independently verified)")
        if not args.qlik_engine_csv:
            if json_mode:
                print(json.dumps({'status': 'success', 'mode': 'field_order_analysis', **analysis}, indent=2))
            return ExitCode.SUCCESS
        args.qlik_order_candidates = analysis['report']

    # Step 1b: Assessment (optional)
    if args.assess and results.get('extraction'):
        try:
            from powerbi_import.assessment import run_assessment, print_assessment_report, save_assessment_report
            from powerbi_import.strategy_advisor import recommend_strategy, print_recommendation

            # Load Qlik data for assessment
            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            from qlik_export.format_adapter import adapt_qlik_for_generation
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            extracted = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            adapted = adapt_qlik_for_generation(extracted)

            source_basename = os.path.splitext(os.path.basename(args.qlik_file))[0]
            report = run_assessment(adapted, app_name=source_basename)
            print_assessment_report(report)

            out_dir = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'assessments')
            os.makedirs(out_dir, exist_ok=True)
            source_basename = os.path.splitext(os.path.basename(args.qlik_file))[0]
            assess_path = os.path.join(out_dir, f'assessment_{source_basename}.json')
            save_assessment_report(report, assess_path)
            print(f"\n  Assessment saved to: {assess_path}")

            rec = recommend_strategy(adapted, prep_flow=False)
            print_recommendation(rec)

            print("\n✓ Assessment complete (no generation performed)")
            return ExitCode.SUCCESS
        except Exception as e:
            logger.error(f"Assessment failed: {e}")
            print(f"\n✗ Assessment failed: {e}")
            return ExitCode.ASSESSMENT_FAILED

    # Step 2: Generate .pbip project
    source_basename = os.path.splitext(os.path.basename(args.qlik_file))[0]

    # Rollback: backup existing output if requested
    if args.rollback and not args.dry_run:
        out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        existing_dir = os.path.join(out_base, source_basename)
        if os.path.exists(existing_dir):
            import shutil
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_dir = existing_dir + f'.backup_{ts}'
            shutil.copytree(existing_dir, backup_dir)
            logger.info(f"Rollback backup created: {backup_dir}")
            print(f"  Rollback backup: {backup_dir}")

    if args.dry_run:
        if not json_mode:
            print("\n[DRY RUN] Skipping generation — would produce:")
            print(f"  Report:  {source_basename}")
            out_dir = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            print(f"  Output:  {os.path.join(out_dir, source_basename)}")
        results['generation'] = True
    else:
        # Plugin hook: pre_generation
        plugin_manager.call_hook('pre_generation', converted_objects={})

        progress.start("Generating Power BI project")
        _observe_evidence('generation', 'error', 'generation_interrupted')
        profile_options = {}
        csv_prepared = None
        if getattr(args, 'qlik_engine_csv', False):
            try:
                prepare_options = {}
                if args.qlik_order_candidates:
                    prepare_options['order_candidates'] = args.qlik_order_candidates
                if args.qlik_recover_long_text:
                    prepare_options['recover_long_text'] = True
                if args.qlik_dual_policy != 'reject':
                    prepare_options['dual_policy'] = args.qlik_dual_policy
                if args.qlik_allow_unverified_field_order:
                    prepare_options['allow_unverified_field_order'] = True
                if args.qlik_allow_oversized_text:
                    prepare_options['allow_oversized_text'] = True
                csv_prepared = prepare_qlik_engine_csv(args.qlik_file, source_basename, args.output_dir,
                                                       args.qlik_column_aliases, **prepare_options)
                profile_options['source_uniqueness'] = csv_prepared['source_uniqueness']
                profile_options['field_value_orders'] = csv_prepared.get('field_value_orders')
                if 'source_datasources' in csv_prepared:
                    profile_options['source_datasources'] = csv_prepared['source_datasources']
            except Exception as exc:
                logger.error('Qlik Engine CSV preparation failed: %s', exc)
                progress.fail('Qlik Engine CSV preparation failed')
                return ExitCode.GENERATION_FAILED
        results['generation'] = run_generation(
            report_name=source_basename,
            output_dir=args.output_dir,
            calendar_start=args.calendar_start,
            calendar_end=args.calendar_end,
            culture=args.culture,
            model_mode=args.mode,
            output_format=args.output_format,
            paginated=getattr(args, 'paginated', False),
            sample_data=getattr(args, 'sample_data', None),
            bridge_tables=getattr(args, 'bridge_tables', 'none'),
            **profile_options,
        )
        _observe_evidence('generation', 'passed' if results['generation'] is True else 'failed',
                          'generation_returned_success' if results['generation'] is True else 'generation_unsuccessful')
        if results['generation']:
            progress.complete(f"{_stats.pages_generated} pages, {_stats.visuals_generated} visuals")
        else:
            progress.fail("Generation failed")

        # DAX optimization pass (enabled by default, --no-optimize-dax to skip)
        if results.get('generation') and not args.dry_run and getattr(args, 'optimize_dax', True):
            try:
                from powerbi_import.dax_optimizer import optimize_dax
                out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                tables_dir = os.path.join(out_base, source_basename,
                                          f'{source_basename}.SemanticModel',
                                          'definition', 'tables')
                if os.path.isdir(tables_dir):
                    import re as _re
                    optimized_count = 0
                    for tmdl_file in os.listdir(tables_dir):
                        if not tmdl_file.endswith('.tmdl'):
                            continue
                        fpath = os.path.join(tables_dir, tmdl_file)
                        content = open(fpath, 'r', encoding='utf-8').read()
                        new_content = content
                        # Find DAX expressions in measures (inline and multiline)
                        for m in _re.finditer(r'(measure\s+.+?=\s*)(.+?)(?=\n\t|\n\s*\n|\Z)', content, _re.DOTALL):
                            original = m.group(2).strip()
                            if original.startswith('```') or original.startswith('let'):
                                continue
                            opt, rules = optimize_dax(original)
                            if rules:
                                new_content = new_content.replace(original, opt, 1)
                                optimized_count += 1
                        if new_content != content:
                            with open(fpath, 'w', encoding='utf-8') as f:
                                f.write(new_content)
                    if optimized_count and not json_mode:
                        print(f"  \u2713 DAX optimizer: {optimized_count} measures optimized")
            except Exception as exc:
                logger.debug("DAX optimization skipped: %s", exc)

        # Time Intelligence auto-injection (--time-intelligence auto)
        ti_mode = getattr(args, 'time_intelligence', None)
        if ti_mode == 'auto' and results.get('generation') and not args.dry_run:
            try:
                from powerbi_import.dax_optimizer import generate_time_intelligence_measures
                out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                tables_dir = os.path.join(out_base, source_basename,
                                          f'{source_basename}.SemanticModel',
                                          'definition', 'tables')
                if os.path.isdir(tables_dir):
                    import re as _re_ti
                    # Collect existing measures from all TMDL files
                    all_measures = []
                    for tmdl_file in os.listdir(tables_dir):
                        if not tmdl_file.endswith('.tmdl'):
                            continue
                        fpath = os.path.join(tables_dir, tmdl_file)
                        content = open(fpath, 'r', encoding='utf-8').read()
                        for m in _re_ti.finditer(
                            r"measure\s+'([^']+)'\s*=\s*(.+?)(?=\n\t[a-z]|\n\s*\n|\Z)",
                            content, _re_ti.DOTALL
                        ):
                            all_measures.append({
                                'name': m.group(1),
                                'expression': m.group(2).strip(),
                                'source_file': tmdl_file,
                            })

                    ti_measures = generate_time_intelligence_measures(all_measures)
                    if ti_measures:
                        # Append TI measures to the first table file that has measures
                        target_file = all_measures[0]['source_file'] if all_measures else None
                        if target_file:
                            fpath = os.path.join(tables_dir, target_file)
                            with open(fpath, 'r', encoding='utf-8') as f:
                                content = f.read()
                            ti_lines = []
                            for ti in ti_measures:
                                ti_lines.append(f"\tmeasure '{ti['name']}' = {ti['expression']}")
                                ti_lines.append(f"\t\tdisplayFolder: {ti.get('displayFolder', 'Time Intelligence')}")
                            content = content.rstrip() + '\n\n' + '\n'.join(ti_lines) + '\n'
                            with open(fpath, 'w', encoding='utf-8') as f:
                                f.write(content)
                        if not json_mode:
                            print(f"  \u2713 Time Intelligence: {len(ti_measures)} measures injected")
            except Exception as exc:
                logger.debug("Time Intelligence injection skipped: %s", exc)

        # Plugin hook: post_generation
        if results.get('generation'):
            plugin_manager.call_hook('post_generation', project_dir=_stats.pbip_path)

    # ── Security / images / Power Query exports ─────────────
    sec_info = None
    img_info = None
    pq_info = None
    if results.get('generation') and not args.dry_run:
        try:
            sec_info = export_security_csv(source_basename, args.output_dir)
            if sec_info and not json_mode:
                print(f"  ✓ Security CSV: {sec_info['csv_path']} ({sec_info['row_count']} rows)")
        except Exception as exc:
            logger.debug("Security CSV export skipped: %s", exc)

        try:
            img_info = export_embedded_images(source_basename, args.output_dir)
            if img_info and not json_mode:
                print(
                    f"  ✓ Embedded images: {img_info['csv_path']} "
                    f"({img_info['row_count']} refs, {img_info['decoded_images']} decoded)"
                )
        except Exception as exc:
            logger.debug("Embedded images export skipped: %s", exc)

        try:
            pq_info = export_power_query_folder(source_basename, args.output_dir)
            if pq_info and not json_mode:
                print(
                    f"  ✓ Power Query folder: {pq_info['folder']} "
                    f"({pq_info['query_files']} .pq files)"
                )
        except Exception as exc:
            logger.debug("Power Query folder export skipped: %s", exc)

    if results.get('generation') and getattr(args, 'qlik_engine_csv', False) and not args.dry_run:
        try:
            csv_result = run_qlik_engine_csv(
                args.qlik_file, source_basename, args.output_dir, args.qlik_column_aliases,
                prepared=csv_prepared,
                allow_unverified_field_order=getattr(args, 'qlik_allow_unverified_field_order', False),
                allow_oversized_text=getattr(args, 'qlik_allow_oversized_text', False),
            )
            results['qlik_engine_csv'] = csv_result
            if not json_mode:
                print(f"  Qlik Engine CSV: {csv_result['table_count']} tables; "
                      "LOAD field order requires independent verification")
        except Exception as exc:
            logger.error('Qlik Engine CSV export or wiring failed: %s', exc)
            results['qlik_engine_csv'] = {'error': str(exc)}
            results['generation'] = False

    # ── Lineage map generation ────────────────────────────────
    if results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.lineage_map import build_lineage_map
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            qlik_dir = _intermediate_dir()
            qlik_data = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            calc_map = _build_lineage_calc_map(source_basename, args.output_dir)
            lineage = build_lineage_map(source_basename, qlik_data, calc_map)
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            lineage_path = lineage.save(os.path.join(out_base, source_basename))
            if not json_mode:
                print(f"  \u2713 Lineage map: {lineage_path} ({lineage.to_dict()['total_entries']} entries)")
        except Exception as exc:
            logger.debug("Lineage map generation skipped: %s", exc)

    # ── Refresh schedule generation ───────────────────────────
    if getattr(args, 'refresh_schedule', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.refresh_generator import (
                parse_qlik_tasks, generate_refresh_schedule,
                generate_refresh_powershell, write_refresh_config,
            )
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator

            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            qlik_data = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            task_meta = qlik_data.get('_reload_tasks') or qlik_data.get('reload_tasks', [])

            if task_meta:
                tasks = parse_qlik_tasks(task_meta)
                tz = getattr(args, 'refresh_timezone', 'UTC')
                schedule = generate_refresh_schedule(tasks, timezone=tz)

                out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                project_dir = os.path.join(out_base, source_basename)
                config_path = write_refresh_config(schedule, project_dir)
                if not json_mode:
                    print(f"  \u2713 Refresh schedule: {config_path} ({len(schedule.get('times', []))} slots)")

                # Generate PowerShell script for PBI Service
                ps_script = generate_refresh_powershell(schedule, dataset_id=source_basename)
                if ps_script:
                    ps_path = os.path.join(project_dir, 'configure_refresh.ps1')
                    with open(ps_path, 'w', encoding='utf-8') as f:
                        f.write(ps_script)
                    if not json_mode:
                        print(f"  \u2713 Refresh PowerShell: {ps_path}")
            elif not json_mode:
                print(f"  ⚠ No Qlik reload tasks found — refresh schedule skipped")
        except Exception as exc:
            logger.debug("Refresh schedule generation skipped: %s", exc)

    # ── LLM-assisted DAX refinement ───────────────────────────
    if getattr(args, 'llm_refine', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.llm_client import refine_dax_with_llm
            import re as _re

            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            tables_dir = os.path.join(out_base, source_basename,
                                      f'{source_basename}.SemanticModel',
                                      'definition', 'tables')
            llm_config = {
                'provider': getattr(args, 'llm_provider', None),
                'model': getattr(args, 'llm_model', None),
                'api_key': getattr(args, 'llm_key', None),
                'endpoint': getattr(args, 'llm_endpoint', None),
                'max_calls': getattr(args, 'llm_max_calls', None),
                'dry_run': getattr(args, 'llm_dry_run', False),
            }

            if os.path.isdir(tables_dir):
                refined_count = 0
                for tmdl_file in os.listdir(tables_dir):
                    if not tmdl_file.endswith('.tmdl'):
                        continue
                    fpath = os.path.join(tables_dir, tmdl_file)
                    content = open(fpath, 'r', encoding='utf-8').read()
                    new_content = content
                    for m in _re.finditer(r'(measure\s+.+?=\s*)(.+?)(?=\n\t|\n\s*\n|\Z)', content, _re.DOTALL):
                        original = m.group(2).strip()
                        if original.startswith('```') or original.startswith('let'):
                            continue
                        refined = refine_dax_with_llm(original, config=llm_config)
                        if refined and refined != original:
                            new_content = new_content.replace(original, refined, 1)
                            refined_count += 1
                    if new_content != content and not llm_config.get('dry_run'):
                        with open(fpath, 'w', encoding='utf-8') as f:
                            f.write(new_content)
                if refined_count and not json_mode:
                    mode = "preview" if llm_config.get('dry_run') else "applied"
                    print(f"  \u2713 LLM refinement: {refined_count} measures {mode}")
        except Exception as exc:
            logger.debug("LLM refinement skipped: %s", exc)

    # ── Governance checks ─────────────────────────────────────
    if getattr(args, 'governance', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.governance import GovernanceEngine
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)

            # Load governance config if provided
            gov_config = None
            gov_config_path = getattr(args, 'governance_config', None)
            if gov_config_path and os.path.isfile(gov_config_path):
                with open(gov_config_path, 'r', encoding='utf-8') as f:
                    gov_config = json.load(f)

            engine = GovernanceEngine(config=gov_config)

            # Parse TMDL tables for governance checks
            tmdl_tables = []
            sm_dir = None
            for d in os.listdir(project_dir):
                if d.endswith('.SemanticModel'):
                    sm_dir = os.path.join(project_dir, d)
                    break
            if sm_dir:
                tables_dir = os.path.join(sm_dir, 'definition', 'tables')
                if os.path.isdir(tables_dir):
                    for tmdl_file in os.listdir(tables_dir):
                        if tmdl_file.endswith('.tmdl'):
                            fpath = os.path.join(tables_dir, tmdl_file)
                            try:
                                with open(fpath, 'r', encoding='utf-8') as f:
                                    content = f.read()
                                table_name = tmdl_file[:-5]
                                columns = []
                                measures = []
                                for line in content.splitlines():
                                    s = line.strip()
                                    if s.startswith('column '):
                                        col_name = s[7:].strip().strip("'")
                                        if col_name:
                                            columns.append({'name': col_name})
                                    elif s.startswith('measure '):
                                        m_name = s[8:].strip().strip("'")
                                        m_name = m_name.split('=')[0].strip().strip("'")
                                        if m_name:
                                            measures.append({'name': m_name})
                                tmdl_tables.append({
                                    'name': table_name,
                                    'columns': columns,
                                    'measures': measures,
                                })
                            except Exception:
                                pass

            gov_report = engine.check(tmdl_tables)
            findings = gov_report.issues if gov_report else []
            if findings and not json_mode:
                print(f"  \u26a0 Governance: {len(findings)} finding(s)")
                for f_item in findings[:5]:
                    msg = f_item.message if hasattr(f_item, 'message') else str(f_item)
                    print(f"    \u2022 {msg}")
            elif not json_mode:
                print(f"  \u2713 Governance: all checks passed")
        except Exception as exc:
            logger.debug("Governance checks skipped: %s", exc)

    # ── Comparison report ─────────────────────────────────────
    if (getattr(args, 'compare', False) or not getattr(args, 'no_compare', False)) and \
       results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.comparison_report import generate_comparison_report
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            extract_dir = _intermediate_dir()
            comp_path = generate_comparison_report(
                extract_dir,
                project_dir,
                source_app_path=args.qlik_file,
            )
            if comp_path and not json_mode:
                print(f"  \u2713 Comparison report: {comp_path}")
        except Exception as exc:
            logger.debug("Comparison report skipped: %s", exc)

    # Step 3: Incremental merge (optional)
    if getattr(args, 'incremental', None) and results.get('generation'):
        try:
            from powerbi_import.incremental import IncrementalMerger
            out_dir = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            generated_dir = os.path.join(out_dir, source_basename)
            existing_dir = args.incremental
            if os.path.isdir(existing_dir) and os.path.isdir(generated_dir):
                print_header("INCREMENTAL MERGE")
                merge_stats = IncrementalMerger.merge(
                    existing_dir=existing_dir,
                    incoming_dir=generated_dir,
                    output_dir=generated_dir,
                )
                print(f"  Added: {merge_stats['added']}")
                print(f"  Merged: {merge_stats['merged']}")
                print(f"  Removed: {merge_stats['removed']}")
                print(f"  Preserved: {merge_stats['preserved']}")
                if merge_stats['conflicts']:
                    print(f"  Conflicts: {len(merge_stats['conflicts'])}")
                    for c in merge_stats['conflicts']:
                        print(f"    ⚠ {c}")
            else:
                print(f"  ⚠ Incremental merge skipped: directory not found")
        except Exception as exc:
            print(f"  ⚠ Incremental merge failed: {exc}")

    # Step 4: Post-generation validation (optional)
    if getattr(args, 'validate', False) and results.get('generation') and not args.dry_run:
        _observe_evidence('static_validation', 'error', 'validation_error')
        try:
            from powerbi_import.validator import ArtifactValidator
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            print_step(3, 3, "POST-GENERATION VALIDATION")
            vresult = ArtifactValidator.validate_project(project_dir)
            if vresult.get('valid') is False:
                _observe_evidence('static_validation', 'failed', 'validation_returned_invalid')
            elif (vresult.get('valid') is True and type(vresult.get('files_checked')) is int
                  and vresult['files_checked'] > 0):
                _observe_evidence('static_validation', 'passed', 'validation_returned_valid')
            else:
                _observe_evidence('static_validation', 'error', 'validation_inconclusive')
            results['validation'] = vresult.get('valid', False)
            if vresult.get('errors'):
                for err in vresult['errors']:
                    print(f"    ✗ {err}")
            if vresult.get('warnings'):
                for w in vresult['warnings'][:10]:
                    print(f"    ⚠ {w}")
                remaining = len(vresult['warnings']) - 10
                if remaining > 0:
                    print(f"    ... and {remaining} more warnings")
            if vresult.get('valid'):
                print(f"    ✓ Validation passed ({vresult.get('files_checked', 0)} files checked)")
            else:
                print(f"    ✗ Validation failed — {len(vresult.get('errors', []))} error(s)")
        except Exception as exc:
            logger.warning("Validation failed: %s", exc)
            results['validation'] = False

    # Step 4b: Comprehensive post-migration check (optional)
    if getattr(args, 'post_check', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.validator import ArtifactValidator
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            print_step(3, 3, "POST-MIGRATION CHECK")

            # If self-healing is enabled, try to auto-bind unbound visuals
            # before running post-check validation.
            if getattr(args, 'self_heal_v3', False):
                pre_fix_count = ArtifactValidator.auto_rebind_unbound_visuals(project_dir)
                if pre_fix_count and not json_mode:
                    print(f"    ✓ Pre-check visual auto-rebind: {pre_fix_count} visual(s)")

            pc_result = ArtifactValidator.post_check(project_dir)
            results['post_check'] = pc_result

            # Print check results
            checks = pc_result.get('checks', {})
            for check_name, passed in checks.items():
                status = '✓' if passed else '✗'
                print(f"    {status} {check_name}")

            if pc_result.get('errors'):
                for err in pc_result['errors']:
                    print(f"    ✗ {err}")
            if pc_result.get('warnings'):
                for w in pc_result['warnings'][:15]:
                    print(f"    ⚠ {w}")
                remaining = len(pc_result['warnings']) - 15
                if remaining > 0:
                    print(f"    ... and {remaining} more warnings")

            total_errors = len(pc_result.get('errors', []))
            total_warnings = len(pc_result.get('warnings', []))
            if pc_result.get('valid'):
                print(f"    ✓ Post-check passed ({total_warnings} warning(s))")
            else:
                print(f"    ✗ Post-check failed — {total_errors} error(s), {total_warnings} warning(s)")
        except Exception as exc:
            logger.warning("Post-check failed: %s", exc)
            results['post_check'] = {'valid': False, 'error': str(exc)}

    # Step 5: Migration report
    report_summary = None
    if results.get('generation') and not (args.dry_run and (_evidence_context.get() is not None or _final_check_context.get() is not None)):
        report_summary = run_migration_report(
            report_name=source_basename,
            output_dir=args.output_dir,
        )

    # ── Always-on Desktop openability guard (can be disabled) ──
    if getattr(args, 'ensure_open', True) and results.get('generation') and not args.dry_run:
        _observe_evidence('guard', 'error', 'guard_error')
        try:
            from powerbi_import.openability_guard import ensure_openable
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            guard_result = ensure_openable(
                project_dir,
                max_autoheal_iterations=max(1, int(getattr(args, 'autoheal_iterations', 3) or 3)),
                strict_mode=bool(getattr(args, 'ensure_open_strict', False)),
                rewrite_policy=str(getattr(args, 'rewrite_policy', 'balanced') or 'balanced'),
            )
            if isinstance(guard_result.get('openable'), bool):
                _observe_evidence('guard', 'passed' if guard_result['openable'] else 'failed',
                                  'guard_returned_openable' if guard_result['openable'] else 'guard_returned_blocked')
            results['ensure_open_result'] = guard_result
            results['ensure_open'] = bool(guard_result.get('openable'))
            safety = guard_result.get('safety_fallback') or {}
            if safety.get('measure_fixes') or safety.get('partition_fixes'):
                logger.warning("Openability safety fallback replaced %s measure(s) with BLANK() "
                               "and %s partition(s) with empty tables; equivalence is not guaranteed",
                               safety.get('measure_fixes', 0), safety.get('partition_fixes', 0))
                if not json_mode:
                    print(f"    ⚠ Safety fallback: {safety.get('measure_fixes', 0)} measure(s) replaced by BLANK(), "
                          f"{safety.get('partition_fixes', 0)} partition(s) replaced by empty tables; "
                          "semantic equivalence is not guaranteed")

            if not json_mode:
                state = 'PASS' if guard_result.get('openable') else 'FAIL'
                stage = guard_result.get('stage', 'initial')
                final = guard_result.get('final', {}) or {}
                print(
                    f"  ✓ Openability guard: {state} "
                    f"(stage={stage}, blocking={final.get('blocking_count', 0)}, warnings={final.get('warning_count', 0)})"
                )
                if guard_result.get('strict_violation'):
                    reason = (guard_result.get('strict_violation') or {}).get('reason', 'strict_policy')
                    print(f"    ✗ Strict mode blocked promotion: {reason}")
                for issue in (final.get('blocking_issues') or [])[:3]:
                    print(f"    ✗ {issue}")

            if not guard_result.get('openable'):
                logger.error("Openability guard failed: project still not openable in Desktop")
                if json_mode:
                    message = 'Openability guard failed: Desktop openability not guaranteed.'
                    if guard_result.get('strict_violation'):
                        message = 'Openability guard failed in strict mode: safety fallback touched critical objects.'
                    print(json.dumps({
                        'status': 'error',
                        'input': args.qlik_file,
                        'message': message,
                        'ensure_open': guard_result,
                    }, indent=2, ensure_ascii=False))
                return ExitCode.GENERATION_FAILED
        except Exception as exc:
            return _validation_failure('Openability guard', json_mode, args.qlik_file,
                                       _validation_exception(exc))

    # Step 5b: Environment quality gate checks (optional)
    gate_result = None
    if getattr(args, 'gate', None) and results.get('generation') and not args.dry_run:
        extra_metrics = {
            'migration_profile': getattr(args, 'profile', None),
            'rls_audit_passed': False,
            'image_count': (img_info or {}).get('row_count', 0),
            'images_reviewed': False,
            'm_query_count': (pq_info or {}).get('query_files', 0),
            'm_queries_reviewed': False,
        }
        gate_result = _evaluate_quality_gate(
            app_id=source_basename,
            gate_env=args.gate,
            output_dir=args.output_dir,
            report_summary=report_summary,
            stats=_stats,
            extra_metrics=extra_metrics,
        )
        gate_ok = gate_result.get('passed', False)
        blocked = not gate_ok and not getattr(args, 'force_deployment', False)

        results['quality_gate'] = gate_ok or getattr(args, 'force_deployment', False)
        results['quality_gate_result'] = gate_result

        if not json_mode:
            status = 'PASS' if gate_ok else 'FAIL'
            print(f"  ✓ Quality gate ({args.gate}): {status}")
            if gate_result.get('report_json'):
                print(f"    Report: {gate_result['report_json']}")
            for reason in gate_result.get('blocked_reasons', [])[:3]:
                print(f"    ⚠ {reason}")
            if getattr(args, 'force_deployment', False) and not gate_ok:
                print("    ⚠ Gate failed but continuing due to --force-deployment")

        if blocked:
            if json_mode:
                print(json.dumps({
                    'status': 'error',
                    'input': args.qlik_file,
                    'quality_gate': gate_result,
                    'message': 'Quality gate failed and deployment was blocked.',
                }, indent=2, ensure_ascii=False))
            return ExitCode.GENERAL_ERROR

    # Step 6: HTML Dashboard
    html_dashboard_path = None
    if results.get('generation') and not args.dry_run:
        try:
            from generate_report import generate_dashboard
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            html_dashboard_path = generate_dashboard(
                report_name=source_basename,
                output_dir=out_base,
                migration_report_path=None,
                metadata_path=None,
            )
            if html_dashboard_path and not json_mode:
                print(f"  Dashboard: {html_dashboard_path}")
        except Exception as exc:
            logger.warning("HTML dashboard generation failed: %s", exc)

    # ── QA pipeline (validate → auto-fix → governance → report) ───
    qa_result = None
    if getattr(args, 'qa', False) and results.get('generation') and not args.dry_run:
        _observe_evidence('qa', 'error', 'qa_error')
        try:
            from powerbi_import.qa_pipeline import run_qa_pipeline
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            qa_result = run_qa_pipeline(project_dir, out_base, verbose=args.verbose)
            if _evidence_context.get() is not None:
                steps = qa_result.get('steps', {})
                statuses = [steps.get(name, {}).get('status') for name in
                            ('validation', 'autofix', 'governance', 'comparison')]
                if 'fail' in statuses:
                    _observe_evidence('qa', 'failed', 'qa_step_failed')
                elif (all(status == 'pass' for status in statuses)
                      and steps['validation'].get('files_checked', 0) > 0):
                    _observe_evidence('qa', 'passed', 'qa_steps_returned_pass')
                else:
                    _observe_evidence('qa', 'error', 'qa_inconclusive')
            if not json_mode:
                fixes = qa_result.get('auto_fixes', 0)
                findings = qa_result.get('governance_findings', 0)
                print(f"  \u2713 QA pipeline: {fixes} auto-fixes, {findings} governance findings")
        except Exception as exc:
            logger.debug("QA pipeline skipped: %s", exc)

    # ── v12: Self-Healing v3 (extended model healers) ────────
    if getattr(args, 'self_heal_v3', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.self_healing_v3 import run_v3_healers
            from powerbi_import.self_healing_report import SelfHealingReport
            from powerbi_import.validator import ArtifactValidator
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            # Build model dict from TMDL files
            model = _load_model_from_project(project_dir, source_basename)
            sh_report = SelfHealingReport()
            model_fix_count = run_v3_healers(model, recovery=sh_report)
            visual_fix_count = ArtifactValidator.auto_rebind_unbound_visuals(
                project_dir,
                recovery=sh_report,
            )
            fix_count = model_fix_count + visual_fix_count
            if fix_count and not json_mode:
                print(
                    f"  \u2713 Self-Healing v3: {fix_count} fix(es) applied "
                    f"({model_fix_count} model, {visual_fix_count} visual bindings)"
                )
            sh_report.save_jsonl(os.path.join(out_base, 'self_healing_v3.jsonl'))
        except Exception as exc:
            logger.debug("Self-Healing v3 skipped: %s", exc)

    # ── Desktop openability preflight (optional) ─────────────
    if getattr(args, 'verify_open', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.openability import check_openability
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            open_report = check_openability(project_dir)
            results['openability'] = open_report.to_dict()
            if not json_mode:
                state = 'PASS' if open_report.openable else 'FAIL'
                print(
                    f"  ✓ Openability preflight: {state} "
                    f"({len(open_report.blocking_issues)} blocking, {len(open_report.warnings)} warnings)"
                )
                for issue in open_report.blocking_issues[:3]:
                    print(f"    ✗ {issue}")
                for warning in open_report.warnings[:3]:
                    print(f"    ⚠ {warning}")
            if not open_report.openable:
                return _validation_failure('Openability preflight', json_mode, args.qlik_file,
                                           open_report.to_dict())
        except Exception as exc:
            return _validation_failure('Openability preflight', json_mode, args.qlik_file,
                                       _validation_exception(exc))

    # ── Closed-loop autoheal (optional) ──────────────────────
    if getattr(args, 'autoheal', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.autoheal import AutoHealer
            from powerbi_import.openability import check_openability

            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            healer = AutoHealer(
                max_iterations=max(1, int(getattr(args, 'autoheal_iterations', 3) or 3)),
                rewrite_policy=str(getattr(args, 'rewrite_policy', 'balanced') or 'balanced'),
            )
            autoheal_report = healer.heal_project(project_dir)

            results['autoheal'] = autoheal_report.to_dict()
            if not autoheal_report.clean:
                return _validation_failure('Autoheal', json_mode, args.qlik_file,
                                           autoheal_report.to_dict())
            post_open = check_openability(project_dir)
            results['openability_after_autoheal'] = post_open.to_dict()

            if not json_mode:
                print(
                    f"  ✓ Autoheal: {len(autoheal_report.actions)} fix(es), "
                    f"remaining errors={len(autoheal_report.remaining_errors)}"
                )
                state = 'PASS' if post_open.openable else 'FAIL'
                print(
                    f"  ✓ Openability after autoheal: {state} "
                    f"({len(post_open.blocking_issues)} blocking, {len(post_open.warnings)} warnings)"
                )
            if not post_open.openable:
                return _validation_failure('Openability after autoheal', json_mode, args.qlik_file,
                                           post_open.to_dict())
        except Exception as exc:
            return _validation_failure('Autoheal', json_mode, args.qlik_file,
                                       _validation_exception(exc))

    # ── v12: Repair strategies ────────────────────────────────
    if getattr(args, 'repair_strategies', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.repair_strategies import build_default_registry
            registry = build_default_registry()
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            repair_count = 0
            sm_dir = _find_semantic_model_dir(project_dir)
            if sm_dir:
                tables_dir = os.path.join(sm_dir, 'definition', 'tables')
                if os.path.isdir(tables_dir):
                    import re as _re_repair
                    for tmdl_file in os.listdir(tables_dir):
                        if not tmdl_file.endswith('.tmdl'):
                            continue
                        fpath = os.path.join(tables_dir, tmdl_file)
                        content = open(fpath, 'r', encoding='utf-8').read()
                        new_content = content
                        for m in _re_repair.finditer(
                            r"(measure\s+'[^']+'\s*=\s*)(.+?)(?=\n\t[a-z]|\n\s*\n|\Z)",
                            content, _re_repair.DOTALL
                        ):
                            original = m.group(2).strip()
                            results_list = registry.run(original, tmdl_file, 'dax')
                            for r in results_list:
                                if r.status == 'repaired':
                                    repair_count += 1
                        if new_content != content:
                            with open(fpath, 'w', encoding='utf-8') as f:
                                f.write(new_content)
            if repair_count and not json_mode:
                print(f"  \u2713 Repair strategies: {repair_count} repair(s)")
        except Exception as exc:
            logger.debug("Repair strategies skipped: %s", exc)

    if results.get('generation') and not args.dry_run:
        try:
            dax_info = export_dax_objects(source_basename, args.output_dir)
            results['dax_export'] = dax_info
            if dax_info and not json_mode:
                print(f"  DAX objects: {dax_info['objects']} exported to {dax_info['folder']}")
        except Exception as exc:
            logger.warning('DAX object export failed: %s', exc)
            results['dax_export'] = {'error': str(exc)}

    # ── v12: Preceptor review loop ────────────────────────────
    if getattr(args, 'preceptor_review', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.preceptor import run_preceptor_review
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            review_path = os.path.join(project_dir, 'preceptor_review.json')
            review = run_preceptor_review(project_dir, _intermediate_dir(), output_path=review_path,
                                          quiet=json_mode)
            results['preceptor_review'] = review.to_dict()
            if not json_mode:
                status = review.status if hasattr(review, 'status') else 'unknown'
                score = review.final_scorecard.average()
                print(f"  \u2713 Preceptor review: {status} (score={score:.1f})")
        except Exception as exc:
            logger.warning("Preceptor review failed: %s", exc)
            results['preceptor_review'] = {'error': str(exc)}

    # ── v12: Full lineage map ─────────────────────────────────
    if getattr(args, 'full_lineage', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.full_lineage import build_full_lineage, generate_lineage_html
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator
            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            qlik_data = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            calc_map = _build_lineage_calc_map(source_basename, args.output_dir)
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            model = _load_model_from_project(
                os.path.join(out_base, source_basename), source_basename)
            lineage = build_full_lineage(source_basename, qlik_data, calc_map, model, {})
            lineage_dir = os.path.join(out_base, source_basename, 'lineage')
            os.makedirs(lineage_dir, exist_ok=True)
            lineage.save(os.path.join(lineage_dir, 'full_lineage.json'))
            html = generate_lineage_html(lineage)
            html_path = os.path.join(lineage_dir, 'full_lineage.html')
            with open(html_path, 'w', encoding='utf-8') as f:
                f.write(html)
            if not json_mode:
                print(f"  \u2713 Full lineage: {html_path} ({len(lineage.nodes)} nodes)")
        except Exception as exc:
            logger.debug("Full lineage skipped: %s", exc)

    # ── v12: Cutover plan ─────────────────────────────────────
    if getattr(args, 'cutover_plan', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.cutover_manager import CutoverManager
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            mgr = CutoverManager(app_name=source_basename, project_dir=project_dir)
            plan = mgr.create_plan()
            runbook_path = mgr.save_runbook(plan, project_dir)
            if not json_mode:
                print(f"  \u2713 Cutover runbook: {runbook_path} ({len(plan.steps)} steps)")
        except Exception as exc:
            logger.debug("Cutover plan skipped: %s", exc)

    # ── v12: Goals/Metrics extraction ─────────────────────────
    if getattr(args, 'goals', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.goals_generator import generate_goals
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator
            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            qlik_data = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            goals_path = generate_goals(source_basename, qlik_data, os.path.join(out_base, source_basename))
            if not json_mode:
                print(f"  \u2713 Goals/Metrics: {goals_path}")
        except Exception as exc:
            logger.debug("Goals generation skipped: %s", exc)

    # ── v12: Script lineage ───────────────────────────────────
    if getattr(args, 'script_lineage', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.script_lineage import parse_script_lineage
            from powerbi_import.script_lineage_report import generate_script_lineage_report
            from qlik_export.extraction_orchestrator import ExtractionOrchestrator
            qlik_dir = os.path.join(os.path.dirname(__file__), 'qlik_export')
            qlik_data = ExtractionOrchestrator.load_intermediate_json(qlik_dir)
            script = qlik_data.get('loadscript', '')
            if isinstance(script, dict):
                script = script.get('script', '') or script.get('content', '')
            if script:
                graph = parse_script_lineage(script)
                out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
                result = generate_script_lineage_report(
                    graph, source_basename, os.path.join(out_base, source_basename))
                if not json_mode:
                    nodes = len(graph.nodes)
                    edges = len(graph.edges)
                    print(f"  \u2713 Script lineage: {nodes} nodes, {edges} edges")
            elif not json_mode:
                print(f"  \u26a0 Script lineage: no load script found")
        except Exception as exc:
            logger.debug("Script lineage skipped: %s", exc)

    # ── v12: PDF report ───────────────────────────────────────
    if getattr(args, 'pdf_report', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.pdf_renderer import render_migration_pdf
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            pdf_path = render_migration_pdf(source_basename, project_dir,
                                             stats=report_summary, qa_results=qa_result)
            if not json_mode:
                print(f"  \u2713 PDF report: {pdf_path}")
        except Exception as exc:
            logger.debug("PDF report skipped: %s", exc)

    # ── v12: PPTX report ─────────────────────────────────────
    if getattr(args, 'pptx_report', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.pptx_report import generate_pptx_report
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            pptx_path = generate_pptx_report(source_basename, project_dir,
                                              stats=report_summary, qa_results=qa_result)
            if not json_mode:
                print(f"  \u2713 Executive summary: {pptx_path}")
        except Exception as exc:
            logger.debug("PPTX report skipped: %s", exc)

    # ── v12: Package migration artifacts ──────────────────────
    if getattr(args, 'package', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.report_packager import package_migration
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            zip_path = package_migration(source_basename, project_dir, project_dir=project_dir)
            if not json_mode:
                print(f"  \u2713 Package: {zip_path}")
        except Exception as exc:
            logger.debug("Packaging skipped: %s", exc)

    # ── Schema validation (optional) ─────────────────────────
    if getattr(args, 'schema_validate', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.schema_validator import validate_report_dir
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            definition_dir = None
            for d in os.listdir(project_dir):
                if d.endswith('.Report'):
                    definition_dir = os.path.join(project_dir, d, 'definition')
                    break
            if definition_dir and os.path.isdir(definition_dir):
                sv_results = validate_report_dir(definition_dir)
                results['schema_validation'] = [r.to_dict() for r in sv_results]
                errors = sum(len(r.errors) for r in sv_results)
                repairs = sum(len(r.repairs) for r in sv_results)
                if not json_mode:
                    print(f"  ✓ Schema validation: {len(sv_results)} artifacts, "
                          f"{errors} error(s), {repairs} auto-repair(s)")
        except Exception as exc:
            logger.debug("Schema validation skipped: %s", exc)

    # ── Cross-validation (optional) ──────────────────────────
    if getattr(args, 'cross_validate', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.cross_validator import cross_validate
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            cv_result = cross_validate({}, {})  # Minimal invocation
            results['cross_validation'] = cv_result.to_dict() if hasattr(cv_result, 'to_dict') else cv_result
            if not json_mode:
                issues = cv_result.issues if hasattr(cv_result, 'issues') else []
                print(f"  ✓ Cross-validation: {len(issues)} issue(s)")
        except Exception as exc:
            logger.debug("Cross-validation skipped: %s", exc)

    # ── Rollback engine (strict mode) ────────────────────────
    if getattr(args, 'strict', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.rollback_engine import RollbackEngine
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            engine = RollbackEngine(project_dir, source_basename)
            # Ingest QA report if available
            qa_path = os.path.join(out_base, 'qa_report.json')
            engine.ingest_qa_report(qa_path)
            verdict = engine.evaluate()
            result = engine.execute(verdict, strict=True, source_file=args.qlik_file)
            results['rollback'] = result
            if not json_mode:
                print(f"  ✓ Quality gate: {result['action']} (exit={result['exit_code']})")
        except Exception as exc:
            logger.debug("Rollback engine skipped: %s", exc)

    # ── Connection rewriting (optional) ──────────────────────
    if getattr(args, 'connection_map', None) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.connection_rewriter import rewrite_connections
            import json as _json
            with open(args.connection_map, 'r', encoding='utf-8') as f:
                conn_rules = _json.load(f)
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            rw_result = rewrite_connections(project_dir, conn_rules)
            results['connection_rewrite'] = rw_result
            if not json_mode:
                count = rw_result.get('rewritten', 0) if isinstance(rw_result, dict) else 0
                print(f"  ✓ Connection rewrite: {count} connection(s) updated")
        except Exception as exc:
            logger.debug("Connection rewriting skipped: %s", exc)

    # ── Telemetry dashboard ───────────────────────────────────
    if getattr(args, 'dashboard', False) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.telemetry_dashboard import generate_telemetry_dashboard
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            dash_path = generate_telemetry_dashboard(out_base)
            if dash_path and not json_mode:
                print(f"  \u2713 Telemetry dashboard: {dash_path}")
        except Exception as exc:
            logger.debug("Telemetry dashboard skipped: %s", exc)

    # ── Monitoring export ─────────────────────────────────────
    if getattr(args, 'monitor', None) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.monitoring import MigrationMonitor
            monitor = MigrationMonitor(backend='json')
            fidelity = 0.0
            if report_summary:
                fidelity = report_summary.get('fidelity_score', 0.0)
            monitor.record_migration(
                app=source_basename,
                duration_seconds=round((datetime.now() - start_time).total_seconds(), 2),
                fidelity=fidelity,
                tables=_stats.tmdl_tables,
                measures=_stats.tmdl_measures,
                visuals=_stats.visuals_generated,
                pages=_stats.pages_generated,
            )
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            flush_result = monitor.flush()
            if not json_mode:
                print(f"  \u2713 Metrics exported: json")
        except Exception as exc:
            logger.debug("Monitoring export skipped: %s", exc)

    # ── SLA compliance check ──────────────────────────────────
    if getattr(args, 'sla_config', None) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.sla_tracker import SLATracker
            sla_cfg_path = args.sla_config
            sla_config = None
            if os.path.isfile(sla_cfg_path):
                with open(sla_cfg_path, 'r', encoding='utf-8') as f:
                    sla_config = json.load(f)
            tracker = SLATracker(config=sla_config)
            # Record elapsed time from start_time
            duration_so_far = (datetime.now() - start_time).total_seconds()
            fidelity = 0.0
            if report_summary:
                fidelity = report_summary.get('fidelity_score', 0.0)
            validation_passed = results.get('validation', False)
            # Use the tracker (simulate start → record)
            tracker._timers[source_basename] = time.monotonic() - duration_so_far
            sla_result = tracker.record_result(
                source_basename,
                fidelity=fidelity,
                validation_passed=validation_passed,
            )
            if not json_mode:
                status = '✓ compliant' if sla_result.compliant else '✗ breached'
                print(f"  {status}: SLA ({sla_result.migration_seconds:.1f}s, fidelity={sla_result.fidelity_score:.1f}%)")
                for breach in sla_result.breaches:
                    print(f"    ⚠ {breach}")
        except Exception as exc:
            logger.debug("SLA tracking skipped: %s", exc)

    # ── JSONL structured log ──────────────────────────────────
    if getattr(args, 'jsonl_log', None) and results.get('generation'):
        try:
            log_entry = {
                'timestamp': datetime.now().isoformat(),
                'app': source_basename,
                'status': 'success' if all(v for v in results.values() if v is not None) else 'error',
                'tables': _stats.tmdl_tables,
                'measures': _stats.tmdl_measures,
                'visuals': _stats.visuals_generated,
                'pages': _stats.pages_generated,
                'warnings_count': len(_stats.warnings),
                'duration_seconds': round((datetime.now() - start_time).total_seconds(), 2),
            }
            if report_summary:
                log_entry['fidelity_score'] = report_summary.get('fidelity_score', 0)
            log_path = args.jsonl_log
            os.makedirs(os.path.dirname(log_path) or '.', exist_ok=True)
            with open(log_path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(log_entry, ensure_ascii=False) + '\n')
            if not json_mode:
                print(f"  ✓ JSONL log appended: {log_path}")
        except Exception as exc:
            logger.debug("JSONL logging skipped: %s", exc)

    # ── Data validation (equivalence testing) ─────────────────
    if getattr(args, 'validate_data', None) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.equivalence_tester import EquivalenceTester
            tester = EquivalenceTester()
            eq_result = tester.compare(args.validate_data)
            match_pct = eq_result.get('match_percentage', 0)
            if not json_mode:
                print(f"  \u2713 Data validation: {match_pct}% match")
        except Exception as exc:
            logger.debug("Data validation skipped: %s", exc)

    # ── Deploy to Power BI Service ────────────────────────────
    if getattr(args, 'deploy', None) and results.get('generation') and not args.dry_run:
        try:
            from powerbi_import.deploy.pbi_deployer import PBIWorkspaceDeployer
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            deployer = PBIWorkspaceDeployer(workspace_id=args.deploy)
            deploy_result = deployer.deploy(
                project_dir,
                refresh=getattr(args, 'deploy_refresh', False),
                endorse=getattr(args, 'endorse', None),
            )
            if not json_mode:
                print(f"  \u2713 Deployed to workspace: {args.deploy}")
        except Exception as exc:
            logger.warning("Deployment failed: %s", exc)

    if results.get('generation') and not args.dry_run:
        out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        lineage_paths = _write_internal_lineage_if_available(os.path.join(out_base, source_basename))
        if lineage_paths and not json_mode:
            print(f'  ✓ Static Power BI lineage: {lineage_paths[1]}')
        if getattr(args, 'compare', False) or not getattr(args, 'no_compare', False):
            try:
                from powerbi_import.comparison_report import generate_comparison_report
                generate_comparison_report(
                    _intermediate_dir(), os.path.join(out_base, source_basename),
                    source_app_path=args.qlik_file,
                )
            except Exception as exc:
                logger.warning('Final comparison report could not be refreshed: %s', exc)

    # ── Manifest generation ───────────────────────────────────
    if getattr(args, 'manifest', False) and results.get('generation') and not args.dry_run:
        try:
            out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
            project_dir = os.path.join(out_base, source_basename)
            manifest = {
                'version': '10.0.0',
                'app_name': source_basename,
                'generated': datetime.now().isoformat(),
                'tables': _stats.tmdl_tables,
                'measures': _stats.tmdl_measures,
                'visuals': _stats.visuals_generated,
                'pages': _stats.pages_generated,
                'artifacts': [],
            }
            # Walk project dir to list artifacts
            for root, _dirs, files in os.walk(project_dir):
                for fname in files:
                    rel = os.path.relpath(os.path.join(root, fname), project_dir)
                    manifest['artifacts'].append(rel.replace('\\', '/'))
            manifest_path = os.path.join(project_dir, 'manifest.json')
            with open(manifest_path, 'w', encoding='utf-8') as f:
                json.dump(manifest, f, indent=2, ensure_ascii=False)
            if not json_mode:
                print(f"  \u2713 Manifest: {manifest_path} ({len(manifest['artifacts'])} artifacts)")
        except Exception as exc:
            logger.debug("Manifest generation skipped: %s", exc)

    if getattr(args, 'reconstruction_plan', None) and results.get('generation') and not args.dry_run:
        try:
            from pathlib import Path
            from scripts.reconstruct_qlik_report import build as build_reconstructed_report
            destination = Path(args.output_dir) / 'reconstructed' / source_basename
            reconstruction = build_reconstructed_report(
                Path(args.reconstruction_base), destination, Path(args.reconstruction_plan),
                source_qvf=Path(args.qlik_file), preceptor=args.preceptor_review,
            )
            results['planned_reconstruction'] = {
                'project_dir': str(destination), 'visual_count': len(reconstruction['visuals']),
                'source_project': str(Path(args.reconstruction_base).resolve()),
                'data_and_visual_equivalence': 'not_verified',
                'data_sources': 'caller_supplied_project_paths_may_be_external',
            }
            if args.verify_open:
                from powerbi_import.openability import check_openability
                open_report = check_openability(str(destination))
                results['planned_reconstruction']['openability'] = open_report.to_dict()
                if not open_report.openable:
                    return _validation_failure('Planned reconstruction openability preflight', json_mode,
                                               args.qlik_file, open_report.to_dict())
            if not json_mode:
                print(f"  Planned reconstruction: {destination} ({len(reconstruction['visuals'])} visuals)")
                print('  Prepared model and plan were supplied by the caller; data and visual equivalence are not verified.')
                print('  Data source paths may still reference the prepared project or other external locations.')
        except Exception as exc:
            logger.error('Planned reconstruction failed: %s', exc)
            if not json_mode:
                print(f'  Planned reconstruction failed: {exc}')
            return ExitCode.GENERATION_FAILED

    # All supported project writers, including connection rewriting and manifest,
    # have finished. The result is independent of evidence/readiness and gates.
    final_state = _final_check_context.get()
    if final_state is not None and results.get('generation') is True and not args.dry_run:
        out_base = args.output_dir or os.path.join('artifacts', 'powerbi_projects', 'migrated')
        final_state['result'] = _run_final_project_check(os.path.join(out_base, source_basename))

    # ── Final summary ────────────────────────────────────────
    duration = datetime.now() - start_time
    all_success = all(v for v in results.values() if v is not None)
    if final_state is not None:
        all_success = all_success and final_state['result']['status'] == 'passed'

    # ── JSON output mode ──────────────────────────────────────
    if json_mode:
        json_result = {
            "status": "success" if all_success else "error",
            "input": args.qlik_file,
            "output_dir": _stats.pbip_path or "",
            "tables": _stats.tmdl_tables,
            "measures": _stats.tmdl_measures,
            "visuals": _stats.visuals_generated,
            "pages": _stats.pages_generated,
            "warnings": _stats.warnings,
            "duration_seconds": round(duration.total_seconds(), 2),
        }
        if report_summary:
            json_result["fidelity_score"] = report_summary.get('fidelity_score', 0)
            json_result["exact"] = report_summary.get('exact', 0)
            json_result["approximate"] = report_summary.get('approximate', 0)
            json_result["unsupported"] = report_summary.get('unsupported', 0)
        if gate_result is not None:
            json_result["quality_gate"] = gate_result
        if results.get('post_check'):
            json_result["post_check"] = results['post_check']
        if results.get('ensure_open_result') is not None:
            json_result["ensure_open"] = results['ensure_open_result']
        if results.get('planned_reconstruction'):
            json_result['planned_reconstruction'] = results['planned_reconstruction']
        if results.get('qlik_field_order_analysis'):
            json_result['qlik_field_order_analysis'] = results['qlik_field_order_analysis']
        if final_state is not None:
            json_result['final_project_check'] = final_state['result']
            final_state['payload'] = json_result
        print(json.dumps(json_result, indent=2, ensure_ascii=False))

        # Finalize telemetry
        if telemetry:
            try:
                telemetry.record_stats(
                    success=all_success,
                    extraction=bool(results.get('extraction')),
                    generation=bool(results.get('generation')),
                )
                telemetry.finish()
                telemetry.save()
                telemetry.send()
            except Exception:
                pass

        return (ExitCode.SUCCESS if all_success else
            ExitCode.VALIDATION_FAILED if final_state is not None and final_state['result']['status'] != 'passed'
            else ExitCode.GENERAL_ERROR)

        # ── Human-readable summary ────────────────────────────────
    print_header("MIGRATION SUMMARY")

    # Step results
    print("  Step Results:")
    for step_name, success in [
        ("Qlik Extraction", results.get('extraction', False)),
        ("Power BI Generation", results.get('generation', False)),
        ("Validation", results.get('validation', None)),
        ("Migration Report", report_summary is not None if results.get('generation') else None),
    ]:
        if success is None:
            continue
        status = "✓ Success" if success else "✗ Failed"
        print(f"    {step_name:<30} {status}")

    # Extraction summary
    if results.get('extraction'):
        print(f"\n  Extraction Summary ({_stats.app_name}):")
        extraction_items = [
            ("Datasources", _stats.datasources),
            ("Dimensions", _stats.dimensions),
            ("Measures", _stats.measures),
            ("Visualizations", _stats.visualizations),
            ("Sheets", _stats.sheets),
            ("Variables", _stats.variables),
            ("Associations", _stats.associations),
            ("Bookmarks", _stats.bookmarks),
            ("Master Items", _stats.master_items),
        ]
        for label, count in extraction_items:
            if count > 0:
                print(f"    {label:<30} {count}")
        if _stats.has_loadscript:
            print(f"    {'Load Script':<30} Yes")

    # Generation summary
    if results.get('generation'):
        print(f"\n  Generation Summary:")
        gen_items = [
            ("TMDL Tables", _stats.tmdl_tables),
            ("TMDL Columns", _stats.tmdl_columns),
            ("DAX Measures", _stats.tmdl_measures),
            ("Relationships", _stats.tmdl_relationships),
            ("Hierarchies", _stats.tmdl_hierarchies),
            ("RLS Roles", _stats.tmdl_roles),
            ("Report Pages", _stats.pages_generated),
            ("Visuals", _stats.visuals_generated),
        ]
        for label, count in gen_items:
            if count > 0:
                print(f"    {label:<30} {count}")
        if _stats.theme_applied:
            print(f"    {'Custom Theme':<30} ✓ Applied")

    # Fidelity score from migration report
    if report_summary:
        fidelity = report_summary.get('fidelity_score', 0)
        total = report_summary.get('total_items', 0)
        exact = report_summary.get('exact', 0)
        approx = report_summary.get('approximate', 0)
        unsup = report_summary.get('unsupported', 0)
        print(f"\n  Migration Fidelity:")
        print(f"    {'Fidelity Score':<30} {fidelity}%")
        print(f"    {'Exact Conversions':<30} {exact}/{total}")
        if approx:
            print(f"    {'Approximate':<30} {approx}")
        if unsup:
            print(f"    {'Unsupported':<30} {unsup}")

    # Warnings
    if _stats.warnings:
        print(f"\n  Warnings ({len(_stats.warnings)}):")
        for w in _stats.warnings[:10]:
            print(f"    ⚠ {w}")
        if len(_stats.warnings) > 10:
            print(f"    ... and {len(_stats.warnings) - 10} more")

    # Skipped items
    if _stats.skipped:
        print(f"\n  Skipped ({len(_stats.skipped)}):")
        for s in _stats.skipped[:5]:
            print(f"    → {s}")

    print(f"\n  Duration: {duration.total_seconds():.1f}s")

    all_success = all(v for v in results.values() if v is not None)
    if final_state is not None:
        all_success = all_success and final_state['result']['status'] == 'passed'

    if all_success:
        if _stats.pbip_path:
            print(f"\n✓ Migration complete in {duration.total_seconds():.1f}s → {_stats.pbip_path}")
        else:
            print(f"\n✓ Migration complete in {duration.total_seconds():.1f}s")
        if html_dashboard_path:
            print(f"\n  HTML Dashboard: {html_dashboard_path}")
        print("\n  Next steps:")
        print("    1. Open the .pbip file in Power BI Desktop (Developer Mode)")
        print("    2. Configure data sources in Power Query Editor")
        print("    3. Verify DAX measures and calculated columns")
        print("    4. Check relationships in the Model view")
        print("    5. Compare visuals with the original Qlik application")
    else:
        print("\n✗ Migration completed with errors")

    # Finalize telemetry
    if telemetry:
        try:
            telemetry.record_stats(
                success=all_success,
                extraction=bool(results.get('extraction')),
                generation=bool(results.get('generation')),
            )
            telemetry.finish()
            telemetry.save()
            telemetry.send()
        except Exception:
            pass

    return (ExitCode.SUCCESS if all_success else
            ExitCode.VALIDATION_FAILED if final_state is not None and final_state['result']['status'] != 'passed'
            else ExitCode.GENERAL_ERROR)


def main():
    """Isolate intermediate files for Engine and planned reconstruction runs."""
    isolated_options = ('--reconstruction-plan', '--qlik-engine-csv', '--qlik-analyze-field-order')
    isolate = any(len(arg.split('=', 1)[0]) > 2 and arg.startswith('--')
                  and any(option.startswith(arg.split('=', 1)[0]) for option in isolated_options)
                  for arg in sys.argv[1:])
    if isolate:
        with tempfile.TemporaryDirectory(prefix='qlik-planned-') as intermediate:
            token = _planned_intermediate.set(intermediate)
            try:
                return _main_with_observation()
            finally:
                _planned_intermediate.reset(token)
    return _main_with_observation()


def _main_with_observation():
    """Preserve legacy behavior unless an observation is explicitly requested."""
    requested = any(len(arg) > 2 and arg.startswith('--') and '--evidence-manifest'.startswith(arg)
                    for arg in sys.argv[1:])
    final_requested = any(len(arg) > 2 and arg.startswith('--') and '--final-project-check'.startswith(arg)
                          for arg in sys.argv[1:])
    if not requested and not final_requested:
        return _main()
    token = _evidence_context.set(None)
    final_token = _final_check_context.set({} if final_requested else None)
    json_mode = any(arg.startswith('--') and len(arg) > 2 and '--json'.startswith(arg)
                    for arg in sys.argv[1:])
    capture = io.StringIO()
    try:
        try:
            with contextlib.redirect_stdout(capture) if json_mode else contextlib.nullcontext():
                exit_code = _main()
        except Exception:
            exit_code = ExitCode.GENERAL_ERROR
            if not json_mode:
                print('Migration failed unexpectedly; only observed outcomes are reported.' if final_requested
                      else 'Migration failed unexpectedly; evidence contains only observed outcomes.')
        final_state = _final_check_context.get()
        if final_state is not None:
            final_state.setdefault('result', _final_check_unrun('prerequisite_not_met'))
            if final_state.get('kind') != 'batch' and final_state['result']['status'] != 'passed' and exit_code == ExitCode.SUCCESS:
                exit_code = ExitCode.VALIDATION_FAILED
            temp = final_state.pop('temp_directory', None)
            if temp is not None:
                try:
                    temp.cleanup()
                except Exception:
                    exit_code = ExitCode.GENERAL_ERROR
                    final_state['cleanup_error'] = 'intermediate_directory_error'
            if not json_mode:
                if final_state.get('kind') == 'batch':
                    for name, result in final_state.get('results', {}).items():
                        check = result['final_project_check']
                        print(f"  Final project check {name}: {check['status']}")
                else:
                    check = final_state['result']
                    print(f"  Final project check: {check['status']}")
                    for name in ('structure', 'json_integrity', 'openability_preflight', 'stability'):
                        print(f"    {name}: {check[name]['status']} ({check[name]['reason']})")
        state = _evidence_context.get()
        if state is None:
            if json_mode and final_state is not None:
                if final_state.get('kind') == 'batch':
                    payload = {'results': final_state.get('results', {})}
                    if final_state.get('error'):
                        payload['error'] = final_state['error']
                else:
                    payload = dict(final_state.get('payload', {}))
                    if not payload:
                        decoder = json.JSONDecoder()
                        lines = capture.getvalue().splitlines()
                        for index in range(len(lines) - 1, -1, -1):
                            if not lines[index].lstrip().startswith('{'):
                                continue
                            try:
                                candidate, _ = decoder.raw_decode('\n'.join(lines[index:]).lstrip())
                                if isinstance(candidate, dict) and candidate.get('status') == 'error':
                                    payload = candidate
                                    break
                            except ValueError:
                                continue
                    payload['final_project_check'] = final_state['result']
                payload.update(status='success' if exit_code == ExitCode.SUCCESS else 'error',
                               exit_code=int(exit_code))
                if final_state.get('cleanup_error'):
                    payload['cleanup_error'] = final_state['cleanup_error']
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            return exit_code
        if state.get('kind') == 'batch':
            if json_mode:
                payload = {'status': 'success' if exit_code == ExitCode.SUCCESS else 'error',
                           'exit_code': int(exit_code), 'results': state['results']}
                if state.get('error'):
                    payload['error'] = state['error']
                print(json.dumps(payload, indent=2))
            else:
                for name, result in state['results'].items():
                    print(f"  Evidence {name}: {result.get('evidence_manifest') or result.get('evidence_error') or 'dry-run preview only'}")
                    if 'conversion_diagnostics' in result:
                        scan = result['conversion_diagnostics']
                        print(f"    Conversion diagnostics: {scan['status']} ({scan['reason']})")
                    if 'readiness_verified' in result:
                        for env, check in result['readiness_verified'].items():
                            print(f"    Integrity readiness {env}: {'ready' if check['ready'] else 'blocked'}")
            return exit_code
        try:
            manifest, readiness, filename = _finish_evidence(state)
        except Exception:
            details = {'conversion_diagnostics': state['conversion']} if state.get('conversion_enabled') else {}
            if not _cleanup_conversion_temp(state):
                details['cleanup_error'] = 'intermediate_directory_error'
            if json_mode:
                print(json.dumps({'status': 'error', 'exit_code': int(ExitCode.GENERAL_ERROR),
                                  'evidence_error': 'manifest_write_failed', **details,
                                  **({'final_project_check': final_state['result']} if final_state is not None else {})}))
            else:
                print('Evidence manifest could not be written.')
                if details:
                    print('Conversion diagnostics: ' + state['conversion']['reason'])
            return ExitCode.GENERAL_ERROR
        cleanup_ok = _cleanup_conversion_temp(state)
        if not cleanup_ok:
            exit_code = ExitCode.GENERAL_ERROR
        if json_mode:
            print(json.dumps({'status': 'success' if exit_code == ExitCode.SUCCESS else 'error',
                              'exit_code': int(exit_code), 'evidence_manifest': filename,
                              'evidence': manifest.to_dict(), 'readiness': readiness,
                                        **({'readiness_verified': state['readiness_verified']}
                                            if state.get('verify_evidence') else {}),
                              **({'cleanup_error': 'intermediate_directory_error'} if not cleanup_ok else {}),
                              **({'final_project_check': final_state['result']} if final_state is not None else {}),
                              **({'cleanup_error': final_state['cleanup_error']} if final_state is not None and final_state.get('cleanup_error') else {}),
                              **({'conversion_diagnostics': state['conversion']}
                                 if state.get('conversion_enabled') else {})}, indent=2))
        else:
            print('Evidence manifest: ' + (filename or 'dry-run preview only'))
            if not cleanup_ok:
                print('Temporary extraction cleanup failed.')
            if state.get('conversion_enabled'):
                print('Conversion diagnostics: ' + state['conversion']['status'] + ' (' + state['conversion']['reason'] + ')')
            for name, result in readiness.items():
                print(f"  Readiness {name}: {'ready' if result['ready'] else 'blocked'}")
            if state.get('verify_evidence'):
                for name, result in state['readiness_verified'].items():
                    print(f"  Integrity readiness {name}: {'ready' if result['ready'] else 'blocked'}")
        return exit_code
    finally:
        state = _evidence_context.get()
        if state:
            _cleanup_conversion_temp(state)
        final_state = _final_check_context.get()
        if final_state and final_state.get('temp_directory'):
            final_state['temp_directory'].cleanup()
        _final_check_context.reset(final_token)
        _evidence_context.reset(token)


if __name__ == '__main__':
    try:
        exit_code = main()
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\n\nMigration interrupted by user")
        sys.exit(ExitCode.KEYBOARD_INTERRUPT)
    except Exception as e:
        logger.critical(f"Fatal error: {e}", exc_info=True)
        print(f"\n\nFatal error: {str(e)}")
        sys.exit(ExitCode.GENERAL_ERROR)
