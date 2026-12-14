"""Scan selected expression fields in the 11 intermediate Qlik JSON files.

This lexical inventory does not run conversion, resolve variables, or establish
that a detected occurrence reaches generation. It deliberately covers only a
bounded subset of script, datasource and expression syntax. Results never include
expression contents, paths, arbitrary keys or connection details.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, Tuple, Union

from qlik_export.conversion_registry import RULES
from qlik_export.extraction_orchestrator import INTERMEDIATE_FILES


_OBJECT_FILES = {"app_metadata", "loadscript"}
_EXPRESSION_FILES = {"dimensions", "measures", "visualizations", "sheets",
                     "variables", "master_items"}
_FUNCTIONS = re.compile(r"\b(aggr|skew|hash128|hash160|hash256|evaluate|above|below|peek|previous|rangesum)\s*\(", re.I)
# This is a lexical subset, not a Qlik grammar or a validation of the set.
_SETS = re.compile(r"\{\s*(?:(?:\$|1|[A-Za-z_]\w*)\s*)?<|\{\s*(?:\$|1)\s*\}")
_FROM = re.compile(r"\bfrom\b", re.I)
_QVD_SOURCE = re.compile(r'''\s+(?:\[[^\]\r\n]*\.qvd\]|'[^'\r\n]*\.qvd'|"[^"\r\n]*\.qvd"|[^\s;()\[\]'"]+\.qvd)(?=\s|;|\(|$)''', re.I)
_SAFE_KEYS = frozenset({"expression", "qDef", "definition", "field", "fields",
                        "qFieldDefs", "dimensions", "measures", "settings",
                        "objects", "visualizations", "qMeasure", "qDim", "script",
                        "connectionType", "type", "connection", "cells", "properties",
                        "qHyperCubeDef", "qDimensions", "qMeasures", "qSortCriterias",
                        "qExpression", "qCalcCond", "qCalcCondition", "qCond", "qv"})
_MAX_TEXT = 200_000
_MAX_NODES = 50_000
_MAX_DEPTH = 64
_MAX_DIAGNOSTICS = 2_000
_MAX_FILE_BYTES = 16 * 1024 * 1024


def _mask_literals(text: str) -> str:
    """Mask quoted strings, bracketed identifiers and comments; retain offsets."""
    result = list(text)
    i = 0
    while i < len(text):
        start = i
        if text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = len(text) if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
        elif text[i] in "'\"[":
            close = "]" if text[i] == "[" else text[i]
            i += 1
            while i < len(text):
                if text[i] == close:
                    if i + 1 < len(text) and text[i + 1] == close:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        else:
            i += 1
            continue
        for pos in range(start, i):
            if text[pos] not in "\r\n":
                result[pos] = " "
    return "".join(result)


def _pointer(path: Tuple[Any, ...]) -> Union[str, None]:
    # Dictionary keys can themselves contain secrets. Never serialize unknown keys.
    if any(not isinstance(part, int) and part not in _SAFE_KEYS for part in path):
        return None
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1")
                   for part in path)


def _is_hypercube_expression(path: Tuple[Any, ...], file_key: str) -> bool:
    """Recognize selected Qlik expression-value paths, not arbitrary qv text."""
    if file_key not in ("sheets", "visualizations"):
        return False
    container = "properties" if file_key == "sheets" else "settings"
    for index in range(len(path) - 1):
        if path[index:index + 2] != (container, "qHyperCubeDef"):
            continue
        tail = path[index + 2:]
        if tail in (("qCalcCond", "qv"), ("qCalcCondition", "qCond", "qv")):
            return True
        if (len(tail) < 3 or tail[0] not in ("qDimensions", "qMeasures")
            or not isinstance(tail[1], int)):
            continue
        item = tail[2:]
        if item in (("qCalcCond", "qv"), ("qCalcCondition", "qCond", "qv")):
            return True
        if (len(item) == 5 and item[:2] == ("qDef", "qSortCriterias")
                and isinstance(item[2], int) and item[3:] == ("qExpression", "qv")):
            return True
    return False


def _expressions(value: Any, file_key: str, budget: dict, path: Tuple[Any, ...] = ()):
    """Yield only recognized expression-bearing fields, not arbitrary strings."""
    if budget["remaining"] <= 0 or len(path) > _MAX_DEPTH:
        budget["omitted"] = True
        return
    budget["remaining"] -= 1
    if isinstance(value, dict):
        for key, child in value.items():
            if budget["remaining"] <= 0:
                budget["omitted"] = True
                return
            budget["remaining"] -= 1
            child_path = path + (key,)
            is_expression = (
                key in ("expression", "qDef")
                or (key == "definition" and file_key in ("variables", "master_items"))
                or (key == "field" and file_key in ("dimensions", "visualizations", "sheets"))
                or (key == "qv" and _is_hypercube_expression(child_path, file_key))
            )
            if is_expression and isinstance(child, str):
                yield child_path, child
            elif key in ("fields", "qFieldDefs") and file_key in ("dimensions", "visualizations", "sheets") and isinstance(child, list):
                for index, field in enumerate(child):
                    if budget["remaining"] <= 0:
                        budget["omitted"] = True
                        return
                    budget["remaining"] -= 1
                    if isinstance(field, str):
                        yield child_path + (index,), field
                    else:
                        yield from _expressions(field, file_key, budget, child_path + (index,))
            elif isinstance(child, (dict, list)):
                yield from _expressions(child, file_key, budget, child_path)
            if budget["remaining"] <= 0:
                budget["omitted"] = True
                return
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _expressions(child, file_key, budget, path + (index,))
            if budget["remaining"] <= 0:
                budget["omitted"] = True
                return


def scan_intermediate(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a JSON-serializable inventory. Missing or invalid inputs are partial.

    Each diagnostic refers to one lexical occurrence in an intermediate field;
    repeated copies in different files are not deduplicated. Character offsets
    are zero-based, relative to that field. No actual target is observed.
    """
    if not isinstance(data, dict):
        raise TypeError("intermediate data must be a dict")

    issues = []
    diagnostics = []
    checked = []
    budget = {"remaining": _MAX_NODES, "omitted": False}

    def add_diagnostic(filename, path, start, end, feature):
        if len(diagnostics) >= _MAX_DIAGNOSTICS:
            return False
        rule = RULES[feature]
        assumptions = list(rule.assumptions)
        if _is_hypercube_expression(path, filename[:-5]):
            assumptions.append(
                "This is a Qlik sort or calculation-condition expression; preservation of the visual behavior is not established."
            )
        diagnostics.append({
            "source": {"file": filename, "pointer": _pointer(path),
                       "start": start, "end": end},
            "feature": rule.feature, "category": rule.category,
            "classification_scope": "potential_conversion_risk",
            "target": None, "target_hint": rule.target_hint,
            "assumptions": assumptions, "remediation": rule.remediation,
        })
        return True

    def scan_text(filename, path, text, script=False):
        if len(text) > _MAX_TEXT:
            issues.append({"file": filename, "code": "text_limit_exceeded"})
            return
        masked = _mask_literals(text)
        matches = [(m.start(), m.end(), m.group(1).lower()) for m in _FUNCTIONS.finditer(masked)]
        if script:
            # Match FROM only outside literals/comments; inspect its immediate
            # source separately because Qlik normally quotes QVD paths.
            for match in _FROM.finditer(masked):
                source = _QVD_SOURCE.match(text, match.end())
                if source and "$(" not in source.group():
                    matches.append((match.start(), match.end(), "qvd"))
        else:
            matches.extend((m.start(), m.end(), "set_analysis") for m in _SETS.finditer(masked))
        for start, end, feature in sorted(matches):
            if not add_diagnostic(filename, path, start, end, feature):
                if not any(issue["code"] == "diagnostic_limit_exceeded" for issue in issues):
                    issues.append({"file": filename, "code": "diagnostic_limit_exceeded"})
                break

    for filename in INTERMEDIATE_FILES:
        key = filename[:-5]
        expected = dict if key in _OBJECT_FILES else list
        if key not in data:
            issues.append({"file": filename, "code": "missing"})
            continue
        if not isinstance(data[key], expected):
            issues.append({"file": filename, "code": "invalid_top_level_type"})
            continue
        checked.append(filename)
        if key == "loadscript":
            script = data[key].get("script")
            if isinstance(script, str):
                scan_text(filename, ("script",), script, script=True)
            elif script is not None:
                issues.append({"file": filename, "code": "invalid_script_type"})
            continue
        if key == "datasources":
            for index, source in enumerate(data[key]):
                if index >= _MAX_NODES:
                    issues.append({"file": filename, "code": "node_limit_exceeded"})
                    break
                if not isinstance(source, dict):
                    continue
                connection = source.get("connection")
                for path, value in ((('connectionType',), source.get('connectionType')),
                                    (('type',), source.get('type')),
                                    (('connection', 'type'), connection.get('type') if isinstance(connection, dict) else None)):
                    if isinstance(value, str) and value.strip().lower() == "qvd":
                        if not add_diagnostic(filename, (index,) + path, None, None, "qvd"):
                            if not any(issue["code"] == "diagnostic_limit_exceeded" for issue in issues):
                                issues.append({"file": filename, "code": "diagnostic_limit_exceeded"})
                            break
                        break
                if len(diagnostics) >= _MAX_DIAGNOSTICS and any(
                    issue["code"] == "diagnostic_limit_exceeded" for issue in issues
                ):
                    break
            continue
        if key not in _EXPRESSION_FILES:
            continue
        for path, expression in _expressions(data[key], key, budget):
            scan_text(filename, path, expression)

    if budget["omitted"]:
        issues.append({"file": None, "code": "traversal_limit_exceeded"})

    return {
        "schema_version": "0.2",
        "scan_status": "partial",
        "files_checked": checked,
        "input_issues": issues,
        "diagnostics": diagnostics,
        "checks": {"conversion": "not_run", "native_execution": "not_run",
                   "value_parity": "not_run"},
        "limitations": [
            "Lexical detection covers only selected expression fields and registered patterns; an empty result does not imply support.",
            "Selected Qlik hypercube sort expressions and calculation conditions are inventoried, not their visual behavior or other qv fields.",
            "Only selected script calls, literal QVD FROM paths and explicit QVD types are analyzed; dynamic paths, other connections, associations and variable expansion are not analyzed.",
            "The scanner is partial even with all files present; bounded lexical checks do not cover every expression or source.",
            "Pointers containing unrecognized keys are withheld; offsets refer to the original field.",
            "Categories describe potential conversion risk, not an observed conversion or proven equivalence.",
            "Occurrences are counted per intermediate field, including duplicate copies.",
        ],
    }


def scan_intermediate_directory(directory: Union[str, Path]) -> Dict[str, Any]:
    """Read the 11 expected files, reporting missing/unreadable/invalid JSON.

    Paths and exception messages are intentionally excluded from the result.
    """
    root = Path(directory)
    data = {}
    read_issues = {}
    for filename in INTERMEDIATE_FILES:
        try:
            with (root / filename).open("rb") as source:
                content = source.read(_MAX_FILE_BYTES + 1)
            if len(content) > _MAX_FILE_BYTES:
                read_issues[filename] = "file_limit_exceeded"
                continue
            data[filename[:-5]] = json.loads(content.decode("utf-8"))
        except FileNotFoundError:
            read_issues[filename] = "missing"
        except (ValueError, RecursionError):
            read_issues[filename] = "invalid_json"
        except OSError:
            read_issues[filename] = "unreadable"
    result = scan_intermediate(data)
    for issue in result["input_issues"]:
        issue["code"] = read_issues.get(issue["file"], issue["code"])
    return result