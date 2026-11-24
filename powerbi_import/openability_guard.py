"""Openability guard: enforce a Desktop-openable PBIP as safely as possible.

Pipeline:
1. Run openability preflight.
2. If blocked, run deterministic autoheal loop.
3. If still blocked, apply conservative TMDL safety fallback:
   - Invalid DAX measures -> BLANK()
   - Invalid M partitions -> safe empty table query
4. Re-run openability and return full status.
"""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import re
import shutil
import tempfile
from typing import Dict, List, Tuple

from powerbi_import.autoheal import AutoHealer
from powerbi_import.openability import (
    _require_validator, _run_validator, _unavailable_validator, check_openability,
    extract_m_partitions,
)

logger = logging.getLogger(__name__)

try:
    from powerbi_import.dax_validator import validate_dax_expression
except Exception as exc:  # pragma: no cover
    validate_dax_expression = _unavailable_validator("DAX", exc)

try:
    from powerbi_import.m_validator import validate_m_query
except Exception as exc:  # pragma: no cover
    validate_m_query = _unavailable_validator("M", exc)


_MEASURE_RE = re.compile(r"^(\s*measure\s+(?:'(?:[^']|'')+'|[^=\n]+?)\s*=\s*)(.+?)\s*$")
_PARTITION_RE = re.compile(r"^\tpartition\s+(.+?)\s*=\s*(\w+)\s*$")
_SOURCE_RE = re.compile(r"^\t\tsource\s*=\s*$")

_SAFE_M_QUERY = [
    "let",
    "    Source = #table(type table [__openability_guard = text], {})",
    "in",
    "    Source",
]

_DESTRUCTIVE_WARNING = (
    "Destructive safety fallback: measures replaced with BLANK() and/or "
    "partitions replaced with empty tables; semantic equivalence is not guaranteed."
)


class PublicationError(RuntimeError):
    """Publication failed; inspect publication and result before retrying."""

    def __init__(self, publication):
        message = "Openability repair publication failed: " + publication["status"]
        if publication['recovery_dir']:
            message += "; recovery backups: " + publication['recovery_dir']
        super().__init__(message)
        self.publication = publication
        self.result = None


class _FallbackCounts(tuple):
    """Keep the existing two-count tuple contract while carrying audit records."""

    def __new__(cls, measure_fixes, partition_fixes, actions):
        instance = super().__new__(cls, (measure_fixes, partition_fixes))
        instance.actions = actions
        return instance


def _fingerprint(expression: str) -> str:
    return hashlib.sha256(expression.encode("utf-8")).hexdigest()


def _audit_action(rule, object_type, name, line, before, after, reason):
    return {
        "rule": rule,
        "object_type": object_type,
        "object_name": name,
        "line": line,
        "reason": reason,
        "before_sha256": _fingerprint(before),
        "after_sha256": _fingerprint(after),
        "potentially_destructive": True,
        "replacement_validation": "passed",
    }


def _tmdl_bytes(root):
    return {
        os.path.relpath(path, root): _read_bytes(path)
        for path in glob.glob(os.path.join(root, '**', '*.tmdl'), recursive=True)
    }


def _read_bytes(path):
    with open(path, 'rb') as stream:
        return stream.read()


def _contains_symlink(root, relative):
    path = root
    if os.path.islink(path):
        return True
    for part in relative.split(os.sep):
        path = os.path.join(path, part)
        if os.path.islink(path):
            return True
    return False


def _publish_tmdl(staged_project, project_dir, baseline):
    """Publish individually replaced files, rolling back detected failures.

    This is not a transaction: concurrent writers and process interruption are
    not controlled. Backups survive when rollback cannot be completed.
    """
    publication = {'status': 'unchanged', 'file_count': 0, 'rollback_failures': [],
                   'recovery_dir': None}
    recovery = None
    attempted = []
    prepared = {}
    try:
        staged = _tmdl_bytes(staged_project)
        if staged.keys() != baseline.keys():
            raise OSError('TMDL creation or deletion is not supported during publication')
        changed = sorted(path for path in staged if staged[path] != baseline[path])
        publication['file_count'] = len(changed)
        if _tmdl_bytes(project_dir) != baseline:
            raise OSError('Project TMDL changed since staging')
        if not changed:
            return publication
        recovery = tempfile.mkdtemp(prefix='.openability-recovery-',
                                   dir=os.path.dirname(os.path.abspath(project_dir)))
        for relative in changed:
            target = os.path.join(project_dir, relative)
            if _contains_symlink(project_dir, relative) or _read_bytes(target) != baseline[relative]:
                raise OSError('TMDL changed or is a symbolic link')
            backup = os.path.join(recovery, 'backup', relative)
            new = os.path.join(recovery, 'new', relative)
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            os.makedirs(os.path.dirname(new), exist_ok=True)
            shutil.copy2(target, backup)
            shutil.copyfile(os.path.join(staged_project, relative), new)
            shutil.copystat(target, new)
            if (_read_bytes(backup) != baseline[relative]
                    or _read_bytes(target) != baseline[relative]
                    or _read_bytes(new) != staged[relative]):
                raise OSError('TMDL changed while preparing publication')
            prepared[relative] = (target, backup, new)

        # Check the whole set before the first replacement, then each target again.
        if _tmdl_bytes(project_dir) != baseline:
            raise OSError('Project TMDL changed before publication')
        for relative in changed:
            if (_contains_symlink(project_dir, relative)
                    or _read_bytes(prepared[relative][0]) != baseline[relative]):
                raise OSError('TMDL changed before publication')
        for relative in changed:
            target, backup, new = prepared[relative]
            if _contains_symlink(project_dir, relative) or _read_bytes(target) != baseline[relative]:
                raise OSError('TMDL changed during publication')
            attempted.append(relative)
            os.replace(new, target)
        publication['status'] = 'committed'
    except Exception as exc:
        failures = []
        for relative in reversed(attempted):
            target, backup, _ = prepared[relative]
            try:
                if _contains_symlink(project_dir, relative):
                    raise OSError('TMDL path changed during rollback')
                current = _read_bytes(target)
                if current == baseline[relative]:
                    continue
                if current != staged[relative]:
                    raise OSError('TMDL changed during rollback')
                os.replace(backup, target)
            except Exception:
                # The replacement may have completed before an error was reported.
                try:
                    restored = (not _contains_symlink(project_dir, relative)
                                and _read_bytes(target) == baseline[relative])
                except OSError:
                    restored = False
                if not restored:
                    failures.append(relative.replace(os.sep, '/'))
        publication['rollback_failures'] = sorted(failures)
        publication['status'] = ('rollback_failed' if failures else
                                 'rolled_back' if attempted else 'discarded')
        if failures:
            publication['recovery_dir'] = recovery
        elif recovery:
            try:
                shutil.rmtree(recovery)
            except OSError:
                publication['recovery_dir'] = recovery
        raise PublicationError(publication) from exc

    if recovery:
        try:
            shutil.rmtree(recovery)
        except OSError:
            publication['recovery_dir'] = recovery
    return publication


def ensure_openable(
    project_dir: str,
    max_autoheal_iterations: int = 3,
    strict_mode: bool = False,
    rewrite_policy: str = "balanced",
) -> Dict:
    """Validate and stage repairs before committing them to the project.

    A validator failure leaves the original TMDL untouched. A successful static
    check does not establish semantic equivalence or actual Desktop opening.
    """
    if not os.path.isdir(project_dir):
        return _ensure_openable_impl(project_dir, max_autoheal_iterations, strict_mode, rewrite_policy)
    project_dir = os.fspath(project_dir)

    def ignore_unchecked(directory, names):
        return [name for name in names
                if os.path.isfile(os.path.join(directory, name))
                and name != '.platform'
                and not name.lower().endswith(('.tmdl', '.json', '.pbir', '.pbip'))]

    with tempfile.TemporaryDirectory(prefix='openability-') as temp:
        staged_project = os.path.join(temp, 'project')
        shutil.copytree(project_dir, staged_project, ignore=ignore_unchecked)
        baseline = _tmdl_bytes(staged_project)
        result = _ensure_openable_impl(staged_project, max_autoheal_iterations, strict_mode, rewrite_policy)
        unavailable = (_validation_unavailable(result.get('initial', {}))
                       or _validation_unavailable(result.get('final', {}))
                       or any('validator_unavailable:' in str(error.get('message', ''))
                              for error in (result.get('autoheal') or {}).get('remaining_errors', [])))
        def restore_paths(value):
            if isinstance(value, dict):
                return {key: restore_paths(item) for key, item in value.items()}
            if isinstance(value, list):
                return [restore_paths(item) for item in value]
            if isinstance(value, str):
                return value.replace(staged_project, project_dir)
            return value

        result = restore_paths(result)
        safety = result.get('safety_fallback') or {}
        if unavailable:
            publication = {'status': 'discarded', 'file_count': 0,
                           'rollback_failures': [], 'recovery_dir': None}
        else:
            try:
                publication = _publish_tmdl(staged_project, project_dir, baseline)
            except PublicationError as exc:
                result['publication'] = exc.publication
                if safety:
                    safety['commit_status'] = exc.publication['status']
                exc.result = result
                raise
        result['publication'] = publication
        if safety:
            safety['commit_status'] = 'discarded' if unavailable else 'committed'
            if not unavailable and safety.get('potentially_destructive'):
                logger.warning('%s (measures=%s, partitions=%s)', _DESTRUCTIVE_WARNING,
                               safety['measure_fixes'], safety['partition_fixes'])
        return result


def _ensure_openable_impl(project_dir, max_autoheal_iterations, strict_mode, rewrite_policy):
    """Run the guard against an isolated staging copy."""
    _require_validator(validate_dax_expression, "DAX")
    _require_validator(validate_m_query, "M")
    for path in glob.glob(os.path.join(project_dir, "**", "*.tmdl"), recursive=True):
        text = _read(path)
        for line in text.splitlines():
            match = _MEASURE_RE.match(line)
            if match:
                _run_validator(validate_dax_expression, match.group(2), "DAX")
        for _, expression in extract_m_partitions(text):
            if expression.strip():
                _run_validator(validate_m_query, expression, "M")
    initial = check_openability(project_dir)
    initial_dict = initial.to_dict()
    result: Dict = {
        "project_dir": project_dir,
        "strict_mode": bool(strict_mode),
        "rewrite_policy": str(rewrite_policy or "balanced"),
        "strict_violation": None,
        "stage": "initial",
        "openable": initial.openable,
        "initial": initial_dict,
        "autoheal": None,
        "autoheal_metrics": {
            "action_count": 0,
            "by_artifact": {},
            "by_confidence": {},
            "by_source": {},
        },
        "safety_fallback": {},
        "final": initial_dict,
        "stage_trace": [_stage_entry("initial", initial_dict)],
        "root_cause_taxonomy": {
            "initial": _build_root_cause_taxonomy(initial_dict),
            "final": _build_root_cause_taxonomy(initial_dict),
        },
    }
    if initial.openable or _validation_unavailable(initial_dict):
        return result

    autoheal_report = AutoHealer(
        max_iterations=max(1, int(max_autoheal_iterations)),
        rewrite_policy=str(rewrite_policy or "balanced"),
    ).heal_project(project_dir)
    autoheal_dict = autoheal_report.to_dict()
    after_auto = check_openability(project_dir)
    after_auto_dict = after_auto.to_dict()
    result["autoheal"] = autoheal_dict
    result["autoheal_metrics"] = _build_autoheal_metrics(autoheal_dict)
    result["final"] = after_auto_dict
    result["stage"] = "autoheal"
    result["openable"] = after_auto.openable
    result["stage_trace"].append(_stage_entry("autoheal", after_auto_dict))
    result["root_cause_taxonomy"]["final"] = _build_root_cause_taxonomy(after_auto_dict)
    if any("validator_unavailable:" in str(error.get("message", ""))
           for error in autoheal_dict.get("remaining_errors", [])):
        result["openable"] = False
        return result
    if _validation_unavailable(after_auto_dict):
        return result
    if after_auto.openable:
        return result

    fallback = _apply_tmdl_safety_fallback(project_dir)
    measure_fixes, partition_fixes = fallback
    after_fallback = check_openability(project_dir)
    result["safety_fallback"] = {
        "measure_fixes": measure_fixes,
        "partition_fixes": partition_fixes,
        "potentially_destructive": bool(measure_fixes or partition_fixes),
        "warning": _DESTRUCTIVE_WARNING if measure_fixes or partition_fixes else None,
        "actions": getattr(fallback, "actions", []),
        "post_fallback_static_openable": bool(after_fallback.openable),
    }
    after_fallback_dict = after_fallback.to_dict()
    result["final"] = after_fallback_dict
    result["stage"] = "safety_fallback"
    result["openable"] = after_fallback.openable
    result["stage_trace"].append(_stage_entry("safety_fallback", after_fallback_dict))
    result["root_cause_taxonomy"]["final"] = _build_root_cause_taxonomy(after_fallback_dict)

    strict_violation = _evaluate_strict_violation(result)
    if strict_violation is not None:
        result["strict_violation"] = strict_violation
        result["openable"] = False
        result["stage"] = "strict_block"
        result["stage_trace"].append(_strict_stage_entry(after_fallback_dict, strict_violation))
    return result


def _validation_unavailable(report: Dict) -> bool:
    return any("validator_unavailable:" in str(issue)
               for issue in report.get("blocking_issues", []))


def _stage_entry(stage_name: str, openability: Dict) -> Dict:
    return {
        "stage": stage_name,
        "openable": bool(openability.get("openable")),
        "blocking_count": int(openability.get("blocking_count", 0) or 0),
        "warning_count": int(openability.get("warning_count", 0) or 0),
    }


def _strict_stage_entry(openability: Dict, violation: Dict) -> Dict:
    entry = _stage_entry("strict_block", openability)
    entry["openable"] = False
    entry["policy_violation"] = str(violation.get("reason", "strict_policy"))
    return entry


def _build_root_cause_taxonomy(openability: Dict) -> Dict:
    """Categorize blocking issues by check and coarse reason class."""
    issues = openability.get("blocking_issues") or []
    by_check: Dict[str, int] = {}
    by_reason: Dict[str, int] = {}
    normalized: List[str] = []

    for issue in issues:
        issue_text = str(issue)
        normalized.append(issue_text)
        check = _extract_check_name(issue_text)
        reason = _classify_reason(check, issue_text)
        by_check[check] = by_check.get(check, 0) + 1
        by_reason[reason] = by_reason.get(reason, 0) + 1

    return {
        "total_blocking": len(normalized),
        "by_check": by_check,
        "by_reason": by_reason,
        "sample_issues": normalized[:5],
    }


def _extract_check_name(issue_text: str) -> str:
    m = re.match(r"^\[([^\]]+)\]", issue_text)
    if m:
        return m.group(1).strip().lower()
    return "unknown"


def _classify_reason(check_name: str, issue_text: str) -> str:
    text = issue_text.lower()
    if check_name == "power_query":
        if "quoted identifier" in text or "let/in" in text or "string literal" in text:
            return "m_syntax"
        if "credential" in text:
            return "m_credentials"
        return "m_other"
    if check_name == "dax":
        if "unknown function" in text:
            return "dax_unknown_function"
        if "unmatched" in text or "syntax" in text:
            return "dax_syntax"
        return "dax_other"
    if check_name == "json_parse":
        return "json_parse"
    if check_name == "structure":
        return "structure_missing"
    if check_name == "tmdl_present":
        return "tmdl_missing"
    return "other"


def _build_autoheal_metrics(autoheal_report: Dict) -> Dict:
    actions = autoheal_report.get("actions") or []
    by_artifact: Dict[str, int] = {}
    by_confidence: Dict[str, int] = {}
    by_source: Dict[str, int] = {}

    for action in actions:
        artifact = str(action.get("artifact", "unknown") or "unknown")
        confidence = str(action.get("confidence", "unknown") or "unknown")
        source = str(action.get("source", "unknown") or "unknown")
        by_artifact[artifact] = by_artifact.get(artifact, 0) + 1
        by_confidence[confidence] = by_confidence.get(confidence, 0) + 1
        by_source[source] = by_source.get(source, 0) + 1

    return {
        "action_count": len(actions),
        "by_artifact": by_artifact,
        "by_confidence": by_confidence,
        "by_source": by_source,
    }


def _evaluate_strict_violation(result: Dict) -> Dict | None:
    if not bool(result.get("strict_mode")):
        return None

    if result.get("stage") != "safety_fallback":
        return None

    safety = result.get("safety_fallback") or {}
    measure_fixes = int(safety.get("measure_fixes", 0) or 0)
    partition_fixes = int(safety.get("partition_fixes", 0) or 0)
    if measure_fixes <= 0 and partition_fixes <= 0:
        return None

    return {
        "reason": "safety_fallback_modified_critical_objects",
        "details": {
            "measure_fixes": measure_fixes,
            "partition_fixes": partition_fixes,
        },
    }


def _apply_tmdl_safety_fallback(project_dir: str) -> Tuple[int, int]:
    measure_fixes = 0
    partition_fixes = 0
    _require_validator(validate_dax_expression, "DAX")
    _require_validator(validate_m_query, "M")
    staged = {}
    actions = []
    for tmdl in glob.glob(os.path.join(project_dir, "**", "*.tmdl"), recursive=True):
        try:
            text = _read(tmdl)
        except OSError:
            continue

        file_actions = []
        text_after_measure, mfix = _fallback_invalid_measures(text, file_actions)
        text_after_partition, pfix = _fallback_invalid_partitions(text_after_measure, file_actions)
        for action in file_actions:
            action["path"] = os.path.relpath(tmdl, project_dir).replace(os.sep, "/")
        actions.extend(file_actions)

        if text_after_partition != text:
            staged[tmdl] = text_after_partition
        measure_fixes += mfix
        partition_fixes += pfix

    for tmdl, text in staged.items():
        _write(tmdl, text)
    return _FallbackCounts(measure_fixes, partition_fixes, actions)


def _fallback_invalid_measures(text: str, actions=None) -> Tuple[str, int]:
    fixes = 0
    out_lines: List[str] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        m = _MEASURE_RE.match(line)
        if not m:
            out_lines.append(line)
            continue
        prefix, expr = m.group(1), m.group(2)
        if _run_validator(validate_dax_expression, expr, "DAX"):
            if _run_validator(validate_dax_expression, "BLANK()", "DAX"):
                raise ValueError("DAX safety fallback did not validate")
            out_lines.append(prefix + "BLANK()")
            fixes += 1
            if actions is not None:
                name = re.sub(r"^\s*measure\s+|\s*=\s*$", "", prefix).strip()
                if name.startswith("'") and name.endswith("'"):
                    name = name[1:-1].replace("''", "'")
                actions.append(_audit_action("invalid_dax_to_blank", "measure", name,
                                             line_number, expr, "BLANK()", "invalid_dax"))
        else:
            out_lines.append(line)
    new_text = "\n".join(out_lines)
    if text.endswith("\n"):
        new_text += "\n"
    return new_text, fixes


def _fallback_invalid_partitions(text: str, actions=None) -> Tuple[str, int]:
    lines = text.splitlines()
    fixes = 0
    i, n = 0, len(lines)
    line_offset = 0

    while i < n:
        pm = _PARTITION_RE.match(lines[i])
        if not pm:
            i += 1
            continue

        is_m = pm.group(2) == "m"
        partition_line = i + 1 - line_offset
        partition_name = pm.group(1).strip()
        if partition_name.startswith("'") and partition_name.endswith("'"):
            partition_name = partition_name[1:-1].replace("''", "'")
        i += 1
        if not is_m:
            continue
        if i >= n or not _SOURCE_RE.match(lines[i]):
            continue
        i += 1

        start = i
        block: List[str] = []
        while i < n and lines[i].startswith("\t\t\t\t"):
            block.append(lines[i][4:])
            i += 1

        current_m = "\n".join(block)
        if current_m.strip() and not _run_validator(validate_m_query, current_m, "M"):
            continue

        if _run_validator(validate_m_query, "\n".join(_SAFE_M_QUERY), "M"):
            raise ValueError("M safety fallback did not validate")
        replacement = [("\t\t\t\t" + ln) for ln in _SAFE_M_QUERY]
        lines[start:i] = replacement
        delta = len(replacement) - (i - start)
        line_offset += delta
        i += delta
        n = len(lines)
        fixes += 1
        if actions is not None:
            actions.append(_audit_action(
                "invalid_m_to_empty_table", "partition", partition_name, partition_line,
                current_m, "\n".join(_SAFE_M_QUERY),
                "invalid_m" if current_m.strip() else "empty_m_source",
            ))

    new_text = "\n".join(lines)
    if text.endswith("\n"):
        new_text += "\n"
    return new_text, fixes


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
