"""Bounded, read-only, point-in-time checks for generated Qlik PBIP projects.

This is not a Desktop, schema, semantic, or parity certification. See
docs/FINAL_PROJECT_CHECK.md for the supported layout and race assumptions.
"""

from __future__ import annotations

import builtins
import json
import os
import stat
import types
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Limits:
    max_entries: int = 10000
    max_depth: int = 32
    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 128 * 1024 * 1024


@dataclass(frozen=True)
class Stage:
    status: str
    reason: str


@dataclass(frozen=True)
class FinalProjectResult:
    status: str
    structure: Stage
    json_integrity: Stage
    openability_preflight: Stage
    stability: Stage
    entries_checked: int = 0
    bytes_checked: int = 0
    warning_count: int = 0
    desktop_open: Stage = Stage("not_run", "outside_scope")
    refresh: Stage = Stage("not_run", "outside_scope")
    semantic_execution: Stage = Stage("not_run", "outside_scope")
    value_parity: Stage = Stage("not_run", "outside_scope")
    visual_parity: Stage = Stage("not_run", "outside_scope")
    deployment: Stage = Stage("not_run", "outside_scope")

    def to_dict(self):
        return asdict(self)


class _Stop(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _signature(info):
    return (info.st_mode, info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns, getattr(info, "st_file_attributes", 0))


def _root_chain(root):
    # Do not resolve(): doing so would follow links before checking them.
    current = Path(root.anchor)
    for part in ("", *root.parts[1:]):
        if part:
            current = current / part
        info = current.lstat()
        if _link(info):
            raise _Stop("failed", "link_refused")
        if not stat.S_ISDIR(info.st_mode):
            raise _Stop("failed", "not_directory")


def _inventory(root, limits):
    _root_chain(root)
    entries = {}
    total = 0
    pending = [(root, 0)]
    while pending:
        directory, depth = pending.pop()
        if depth > limits.max_depth:
            raise _Stop("failed", "depth_limit")
        # Bound enumeration as well as file reading; do not materialize an
        # arbitrarily large directory before checking its entry count.
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if len(entries) >= limits.max_entries:
                    raise _Stop("failed", "entry_limit")
                path = Path(entry.path)
                rel = path.relative_to(root).as_posix()
                # On Windows DirEntry.stat() can return zero device/inode,
                # unlike lstat()/fstat(), making identity comparisons fail.
                info = path.lstat()
                if _link(info):
                    raise _Stop("failed", "link_refused")
                if stat.S_ISDIR(info.st_mode):
                    pending.append((path, depth + 1))
                elif stat.S_ISREG(info.st_mode):
                    if info.st_size > limits.max_file_bytes:
                        raise _Stop("failed", "file_size_limit")
                    total += info.st_size
                    if total > limits.max_total_bytes:
                        raise _Stop("failed", "total_size_limit")
                else:
                    raise _Stop("failed", "special_file_refused")
                entries[rel] = _signature(info)
    return entries, total


def _read_file(root, relative, signature, limits):
    path = root.joinpath(*relative.split("/"))
    # Recheck parents immediately before opening; O_NOFOLLOW protects the leaf
    # on systems that provide it. See documentation for remaining races.
    _root_chain(path.parent)
    before = path.lstat()
    if _link(before) or _signature(before) != signature:
        raise _Stop("error", "project_changed")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) |
             getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _signature(opened)[:5] != signature[:5]:
            raise _Stop("error", "project_changed")
        data = stream.read(limits.max_file_bytes + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limits.max_file_bytes:
        raise _Stop("failed", "file_size_limit")
    if (_signature(opened)[:5] != _signature(after)[:5] or
            _signature(path.lstat()) != signature or len(data) != signature[3]):
        raise _Stop("error", "project_changed")
    return data


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("non-finite JSON number")


def _structure(entries):
    files = {name for name, info in entries.items() if stat.S_ISREG(info[0])}
    pbips = [name for name in files if "/" not in name and name.endswith(".pbip")]
    if len(pbips) != 1:
        raise _Stop("failed", "expected_one_pbip")
    stem = pbips[0][:-5]
    report, model = stem + ".Report", stem + ".SemanticModel"
    required = {
        pbips[0], report + "/.platform", report + "/definition.pbir",
        report + "/definition/version.json", report + "/definition/report.json",
        report + "/definition/pages/pages.json", model + "/.platform",
        model + "/definition.pbism", model + "/definition/database.tmdl",
        model + "/definition/model.tmdl",
    }
    if not required <= files:
        raise _Stop("failed", "essential_file_missing")
    table_prefix = model + "/definition/tables/"
    tables = [f for f in files if f.startswith(table_prefix)
              and "/" not in f[len(table_prefix):] and f.endswith(".tmdl")]
    if not tables:
        raise _Stop("failed", "table_missing")
    # Recursive glob in openability ignores dot-prefixed directories/files.
    # Refuse TMDL it would silently miss rather than claim coverage.
    for name in files:
        if name.lower().endswith(".tmdl"):
            if not name.endswith(".tmdl") or any(p.startswith(".") for p in name.split("/")):
                raise _Stop("failed", "openability_coverage_missing")
    return files, pbips[0], report, model


def _references(documents, pbip, report, model, files, entries):
    try:
        essential_json = (pbip, report + "/.platform", report + "/definition.pbir",
                          report + "/definition/version.json", report + "/definition/report.json",
                          report + "/definition/pages/pages.json", model + "/.platform",
                          model + "/definition.pbism")
        if any(not isinstance(documents[name], dict) for name in essential_json):
            raise ValueError()
        artifacts = documents[pbip]["artifacts"]
        if not isinstance(artifacts, list) or len(artifacts) != 1:
            raise ValueError()
        if artifacts[0]["report"]["path"] != report:
            raise ValueError()
        pbir = documents[report + "/definition.pbir"]
        if pbir["datasetReference"]["byPath"]["path"] != "../" + model:
            raise ValueError()
        pages = documents[report + "/definition/pages/pages.json"]
        order = pages["pageOrder"]
        if not isinstance(order, list) or len(set(order)) != len(order):
            raise ValueError()
        for name in order:
            if (not isinstance(name, str) or not name or name in (".", "..")
                    or "/" in name or "\\" in name or ":" in name):
                raise ValueError()
            if report + "/definition/pages/" + name + "/page.json" not in files:
                raise ValueError()
        if pages.get("activePageName", "") not in ([""] + order):
            raise ValueError()
        prefix = report + "/definition/pages/"
        for path, info in entries.items():
            if not path.startswith(prefix) or not stat.S_ISDIR(info[0]):
                continue
            parts = path[len(prefix):].split("/")
            if len(parts) == 1:
                descriptor = path + "/page.json"
            elif len(parts) == 3 and parts[1] == "visuals":
                descriptor = path + "/visual.json"
            else:
                continue
            if descriptor not in files or not isinstance(documents[descriptor], dict):
                raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise _Stop("failed", "unsupported_or_broken_references") from None


def _limits_valid(limits):
    if not isinstance(limits, Limits):
        return False
    values = (limits.max_entries, limits.max_depth, limits.max_file_bytes,
              limits.max_total_bytes)
    ceilings = (10000, 32, 8 * 1024 * 1024, 128 * 1024 * 1024)
    return all(type(v) is int and 0 < v <= cap for v, cap in zip(values, ceilings))


def _run_preflight(root, files):
    """Run the existing functions with isolated globals and monitored reads.

    openability currently suppresses some OSError exceptions. The private
    execution namespace makes those exceptions observable without patching the
    shared module, which would affect concurrent calls elsewhere.
    """
    from powerbi_import import openability

    namespace = dict(vars(openability))
    check = namespace.get("check_openability")
    if not isinstance(check, types.FunctionType) or check.__module__ != openability.__name__:
        raise _Stop("error", "openability_coverage_missing")
    # Rebind module-defined helpers to one independent namespace. Imported
    # validators and dataclasses remain the existing objects.
    for name, value in list(namespace.items()):
        if isinstance(value, types.FunctionType) and value.__module__ == openability.__name__:
            clone = types.FunctionType(value.__code__, namespace, value.__name__,
                                       value.__defaults__, value.__closure__)
            clone.__kwdefaults__ = value.__kwdefaults__
            clone.__dict__.update(value.__dict__)
            namespace[name] = clone

    read_failed = []
    tmdl_scans = []
    expected = {os.path.normcase(os.path.abspath(root / name)) for name in files
                if name.endswith(".tmdl")}
    original_open = builtins.open
    original_read = namespace["_read"]
    original_tmdl_files = namespace["_tmdl_files"]

    def monitored_open(*args, **kwargs):
        try:
            return original_open(*args, **kwargs)
        except OSError:
            read_failed.append(True)
            raise

    def monitored_read(*args, **kwargs):
        try:
            return original_read(*args, **kwargs)
        except OSError:
            read_failed.append(True)
            raise

    def monitored_tmdl_files(*args, **kwargs):
        paths = original_tmdl_files(*args, **kwargs)
        tmdl_scans.append({os.path.normcase(os.path.abspath(p)) for p in paths})
        return paths

    def monitored_json_load(*args, **kwargs):
        try:
            return json.load(*args, **kwargs)
        except (OSError, UnicodeError, json.JSONDecodeError):
            read_failed.append(True)
            raise

    namespace["open"] = monitored_open
    namespace["_read"] = monitored_read
    namespace["_tmdl_files"] = monitored_tmdl_files
    namespace["json"] = types.SimpleNamespace(load=monitored_json_load,
                                               JSONDecodeError=json.JSONDecodeError)
    result = namespace["check_openability"](str(root))
    if read_failed or not tmdl_scans or any(scan != expected for scan in tmdl_scans):
        raise _Stop("error", "openability_coverage_missing")
    return result


def check_final_project(project_dir, *, limits=Limits()):
    """Check one complete local generated project without modifying it.

    Return fixed reason codes, never paths, source content or exception text.
    ``passed`` concerns only the bounded checks documented for this API.
    """
    stages = {name: Stage("not_run", "prerequisite_not_met") for name in
              ("structure", "json_integrity", "openability_preflight", "stability")}
    current = "structure"
    count = total = warnings = 0
    try:
        if not _limits_valid(limits):
            raise _Stop("error", "invalid_limits")
        root = Path(project_dir)
        if (not root.is_absolute() or ".." in root.parts or
                root.anchor.startswith(("//", "\\\\"))):
            raise _Stop("error", "invalid_root")
        entries, total = _inventory(root, limits)
        count = len(entries)
        files, pbip, report, model = _structure(entries)
        stages[current] = Stage("passed", "essential_files_present")

        current = "json_integrity"
        documents = {}
        for name in sorted(files):
            lower_name = name.lower()
            is_json = lower_name.endswith((".json", ".pbip", ".pbir", ".pbism")) or lower_name.split("/")[-1] == ".platform"
            is_tmdl = name.endswith(".tmdl")
            if not (is_json or is_tmdl):
                continue
            data = _read_file(root, name, entries[name], limits)
            try:
                text = data.decode("utf-8-sig")
                if is_json:
                    documents[name] = json.loads(text, object_pairs_hook=_pairs,
                                                 parse_constant=_invalid_constant)
                elif (not text.strip() and
                      (name in {model + "/definition/database.tmdl", model + "/definition/model.tmdl"}
                       or (name.startswith(model + "/definition/tables/") and
                           "/" not in name[len(model + "/definition/tables/"):]))):
                    raise _Stop("failed", "empty_tmdl")
            except (UnicodeError, ValueError, RecursionError):
                raise _Stop("failed", "invalid_json_or_text") from None
        _references(documents, pbip, report, model, files, entries)
        stages[current] = Stage("passed", "json_and_references_checked")

        current = "openability_preflight"
        # This API only reports existing checks, never runs the mutating guard.
        result = _run_preflight(root, files)
        expected = {"structure", "json_parse", "tmdl_present", "power_query",
                    "shared_expressions", "dax", "relationships", "model_names", "schema"}
        checks = result.checks
        if (len(checks) != len(expected) or {c.name for c in checks} != expected or
                any(type(c.ok) is not bool or c.severity not in ("error", "warning")
                    for c in checks) or
                any(c.severity != ("warning" if c.name == "schema" else "error") for c in checks)):
            raise _Stop("error", "openability_coverage_missing")
        warnings = sum(not c.ok for c in checks if c.severity == "warning")
        if any(not c.ok and c.name in ("dax", "power_query") and
               any(isinstance(issue, str) and issue.startswith("validator_unavailable:")
                   for issue in c.issues) for c in checks):
            raise _Stop("error", "validator_unavailable")
        if any(not c.ok for c in checks if c.severity == "error"):
            raise _Stop("failed", "openability_check_failed")
        stages[current] = Stage("passed", "preflight_checks_returned")

        current = "stability"
        after, after_total = _inventory(root, limits)
        if entries != after or total != after_total:
            raise _Stop("error", "project_changed")
        stages[current] = Stage("passed", "metadata_unchanged")
    except _Stop as exc:
        stages[current] = Stage(exc.status, exc.reason)
    except FileNotFoundError:
        stages[current] = Stage("error", "path_unavailable")
    except Exception:  # no exception text or paths in the public result
        stages[current] = Stage("error", "check_unavailable")
    status = "passed" if all(s.status == "passed" for s in stages.values()) else (
        "error" if any(s.status == "error" for s in stages.values()) else "failed")
    return FinalProjectResult(status=status, entries_checked=count, bytes_checked=total,
                              warning_count=warnings, **stages)