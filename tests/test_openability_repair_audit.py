"""Audit and safety regressions for destructive openability fallbacks."""

import hashlib
import json
from pathlib import Path

import pytest

from powerbi_import import openability_guard as guard
from powerbi_import.openability import ValidatorUnavailableError


class _NoopHealer:
    def __init__(self, **kwargs):
        pass

    def heal_project(self, project_dir):
        return self

    def to_dict(self):
        return {"actions": [], "remaining_errors": []}


def _project(tmp_path):
    project = tmp_path / "project"
    definition = project / "Demo.SemanticModel" / "definition"
    definition.mkdir(parents=True)
    report = project / "Demo.Report"
    report.mkdir()
    (report / "definition.pbir").write_text('{}', encoding="utf-8")
    table = definition / "model.tmdl"
    table.write_text(
        "table T\n"
        "\tmeasure 'Bad Measure' = COUNTD([Secret]))\n"
        "\tmeasure Good = 1\n"
        "\tpartition 'Bad M' = m\n\t\tsource =\n"
        "\t\t\t\tlet\n\t\t\t\t    Source = \"secret-token\"\n"
        "\tpartition 'Also Bad' = m\n\t\tsource =\n"
        "\t\t\t\tlet\n\t\t\t\t    Source = 2\n",
        encoding="utf-8",
    )
    return project, table


def _snapshot(project):
    return {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}


def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def test_destructive_fallback_audit_and_idempotence(tmp_path, monkeypatch, caplog):
    project, table = _project(tmp_path)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)

    result = guard.ensure_openable(project)
    safety = result["safety_fallback"]
    assert result["openable"] and result["stage"] == "safety_fallback"
    assert (safety["measure_fixes"], safety["partition_fixes"]) == (1, 2)
    assert safety["potentially_destructive"] and safety["commit_status"] == "committed"
    assert safety["post_fallback_static_openable"]
    assert "semantic equivalence is not guaranteed" in safety["warning"]
    assert "BLANK()" in caplog.text and "empty tables" in caplog.text
    actions = safety["actions"]
    assert [(a["object_type"], a["object_name"], a["line"]) for a in actions] == [
        ("measure", "Bad Measure", 2), ("partition", "Bad M", 4),
        ("partition", "Also Bad", 8),
    ]
    assert all(a["path"] == "Demo.SemanticModel/definition/model.tmdl" for a in actions)
    assert all(a["potentially_destructive"] and a["replacement_validation"] == "passed" for a in actions)
    assert actions[0]["before_sha256"] == _sha("COUNTD([Secret]))")
    assert actions[0]["after_sha256"] == _sha("BLANK()")
    assert actions[1]["before_sha256"] == _sha('let\n    Source = "secret-token"')
    assert actions[1]["after_sha256"] == _sha("\n".join(guard._SAFE_M_QUERY))
    assert "secret-token" not in json.dumps(safety)
    assert "COUNTD([Secret])" not in json.dumps(safety)
    assert "measure Good = 1" in table.read_text(encoding="utf-8")

    original = _snapshot(project)
    caplog.clear()
    second = guard.ensure_openable(project)
    assert second["openable"] and second["stage"] == "initial"
    assert second["safety_fallback"] == {}
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text


def test_validator_error_does_not_commit_or_log_repairs(tmp_path, monkeypatch, caplog):
    project, _ = _project(tmp_path)
    original = _snapshot(project)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    real = guard.validate_m_query

    def broken(expression):
        if expression == "\n".join(guard._SAFE_M_QUERY):
            raise RuntimeError("secret-token")
        return real(expression)

    monkeypatch.setattr(guard, "validate_m_query", broken)
    with pytest.raises(ValidatorUnavailableError, match="validator_unavailable: M execution"):
        guard.ensure_openable(project)
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text
    assert "secret-token" not in caplog.text


def test_unavailable_final_validation_marks_audit_discarded(tmp_path, monkeypatch, caplog):
    project, _ = _project(tmp_path)
    original = _snapshot(project)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    real = guard.check_openability
    calls = 0

    def check(path):
        nonlocal calls
        calls += 1
        if calls == 3:
            class Unavailable:
                openable = False

                def to_dict(self):
                    return {"openable": False, "blocking_count": 1,
                            "blocking_issues": ["[dax] validator_unavailable: DAX execution"]}
            return Unavailable()
        return real(path)

    monkeypatch.setattr(guard, "check_openability", check)
    result = guard.ensure_openable(project)
    assert not result["openable"]
    assert result["safety_fallback"]["commit_status"] == "discarded"
    assert not result["safety_fallback"]["post_fallback_static_openable"]
    assert len(result["safety_fallback"]["actions"]) == 3
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text


def test_strict_mode_retains_existing_policy_and_audit(tmp_path, monkeypatch):
    project, _ = _project(tmp_path)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    result = guard.ensure_openable(project, strict_mode=True)
    assert not result["openable"] and result["stage"] == "strict_block"
    assert result["strict_violation"]["reason"] == "safety_fallback_modified_critical_objects"
    assert result["safety_fallback"]["commit_status"] == "committed"
    assert len(result["safety_fallback"]["actions"]) == 3


def test_empty_m_source_audit_and_tuple_compatibility(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    table = project / "model.tmdl"
    table.write_text("table T\n\tpartition Empty = m\n\t\tsource =\n", encoding="utf-8")
    counts = guard._apply_tmdl_safety_fallback(str(project))
    assert counts == (0, 1)
    action = counts.actions[0]
    assert action["reason"] == "empty_m_source"
    assert action["before_sha256"] == _sha("")
    assert action["path"] == "model.tmdl" and action["line"] == 2
    assert guard._apply_tmdl_safety_fallback(str(project)) == (0, 0)


def test_rejected_replacement_does_not_commit(tmp_path, monkeypatch, caplog):
    project, _ = _project(tmp_path)
    original = _snapshot(project)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    real = guard.validate_m_query

    def reject_safe_query(expression):
        if expression == "\n".join(guard._SAFE_M_QUERY):
            return ["invalid replacement"]
        return real(expression)

    monkeypatch.setattr(guard, "validate_m_query", reject_safe_query)
    with pytest.raises(ValueError, match="M safety fallback did not validate"):
        guard.ensure_openable(project)
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text


def test_no_fallback_changes_do_not_generate_destructive_warning(tmp_path, monkeypatch, caplog):
    project, table = _project(tmp_path)
    table.write_text("table T\n\tmeasure Good = 1\n", encoding="utf-8")
    (project / "Demo.Report" / "definition.pbir").write_text("{", encoding="utf-8")
    original = _snapshot(project)
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    result = guard.ensure_openable(project)
    safety = result["safety_fallback"]
    assert not result["openable"] and result["stage"] == "safety_fallback"
    assert safety["actions"] == [] and not safety["potentially_destructive"]
    assert safety["warning"] is None
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text


def _two_file_project(tmp_path, monkeypatch):
    project, first = _project(tmp_path)
    second = first.parent / "z_other.tmdl"
    second.write_bytes(b"table Other\r\n\tmeasure Bad = COUNTD([X]))\r\n")
    monkeypatch.setattr(guard, "AutoHealer", _NoopHealer)
    return project, first, second


def test_original_files_are_never_written_in_place(tmp_path, monkeypatch):
    project, _, _ = _two_file_project(tmp_path, monkeypatch)
    write = guard._write

    def reject_original_write(path, content):
        if str(path).startswith(str(project)):
            raise OSError("direct write to original")
        return write(path, content)

    monkeypatch.setattr(guard, "_write", reject_original_write)
    assert guard.ensure_openable(project)["openable"]


def test_second_publication_failure_restores_all_bytes_and_retry_is_idempotent(tmp_path, monkeypatch, caplog):
    project, _, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    replace = guard.os.replace
    calls = 0

    def fail_second(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected publication failure")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(guard.os, "replace", fail_second)
        with pytest.raises(guard.PublicationError) as caught:
            guard.ensure_openable(project)
    assert caught.value.publication["status"] == "rolled_back"
    assert caught.value.result["safety_fallback"]["commit_status"] == "rolled_back"
    assert caught.value.publication["recovery_dir"] is None
    assert _snapshot(project) == original
    assert "Destructive safety fallback" not in caplog.text
    assert not list(tmp_path.glob(".openability-recovery-*"))

    result = guard.ensure_openable(project)
    assert result["publication"]["status"] == "committed"
    assert result["publication"]["file_count"] == 2
    repaired = _snapshot(project)
    second = guard.ensure_openable(project)
    assert second["publication"]["status"] == "unchanged"
    assert _snapshot(project) == repaired


def test_rollback_failure_preserves_original_backups_and_audit(tmp_path, monkeypatch):
    project, first, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    replace = guard.os.replace
    calls = 0

    def fail_publication_and_restore(source, destination):
        nonlocal calls
        calls += 1
        if calls in (2, 3):
            raise OSError("injected failure")
        return replace(source, destination)

    monkeypatch.setattr(guard.os, "replace", fail_publication_and_restore)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    publication = caught.value.publication
    assert publication["status"] == "rollback_failed"
    assert caught.value.result["safety_fallback"]["commit_status"] == "rollback_failed"
    assert publication["rollback_failures"] == [first.relative_to(project).as_posix()]
    recovery = Path(publication["recovery_dir"])
    assert str(recovery) in str(caught.value)
    assert (recovery / "backup" / first.relative_to(project)).read_bytes() == original[first.relative_to(project)]
    assert len(caught.value.result["safety_fallback"]["actions"]) == 4


def test_concurrent_change_before_publication_is_not_overwritten(tmp_path, monkeypatch):
    project, first, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    implementation = guard._ensure_openable_impl

    def edit_after_staging(*args):
        result = implementation(*args)
        first.write_bytes(b"external change\r\n")
        return result

    monkeypatch.setattr(guard, "_ensure_openable_impl", edit_after_staging)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    assert caught.value.publication["status"] == "discarded"
    assert first.read_bytes() == b"external change\r\n"
    assert all(path == first.relative_to(project) or data == original[path]
               for path, data in _snapshot(project).items())


def test_backup_preparation_failure_never_changes_project(tmp_path, monkeypatch):
    project, _, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    copy = guard.shutil.copy2
    calls = 0

    def fail_backup(source, destination, *args, **kwargs):
        nonlocal calls
        if "backup" in str(destination):
            calls += 1
            if calls == 2:
                raise OSError("injected backup failure")
        return copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(guard.shutil, "copy2", fail_backup)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    assert caught.value.publication["status"] == "discarded"
    assert _snapshot(project) == original


def test_rollback_does_not_overwrite_concurrent_edits(tmp_path, monkeypatch):
    project, first, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    replace = guard.os.replace
    calls = 0

    def concurrent_edit_on_failure(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            first.write_bytes(b"external edit after first publication")
            raise OSError("publication interrupted")
        return replace(source, destination)

    monkeypatch.setattr(guard.os, "replace", concurrent_edit_on_failure)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    publication = caught.value.publication
    assert publication["status"] == "rollback_failed"
    assert first.read_bytes() == b"external edit after first publication"
    backup = Path(publication["recovery_dir"]) / "backup" / first.relative_to(project)
    assert backup.read_bytes() == original[first.relative_to(project)]


def test_replace_succeeds_then_raises_still_restores_original(tmp_path, monkeypatch):
    project, _, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    replace = guard.os.replace
    calls = 0

    def replace_then_fail(source, destination):
        nonlocal calls
        calls += 1
        replace(source, destination)
        if calls == 1:
            raise OSError("ambiguous replacement")

    monkeypatch.setattr(guard.os, "replace", replace_then_fail)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    assert caught.value.publication["status"] == "rolled_back"
    assert _snapshot(project) == original


def test_restore_succeeds_then_raises_is_recognized(tmp_path, monkeypatch):
    project, _, _ = _two_file_project(tmp_path, monkeypatch)
    original = _snapshot(project)
    replace = guard.os.replace
    calls = 0

    def ambiguous_restore(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("publication failed")
        replace(source, destination)
        if calls == 3:
            raise OSError("restore completed but reported error")

    monkeypatch.setattr(guard.os, "replace", ambiguous_restore)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    assert caught.value.publication["status"] == "rolled_back"
    assert caught.value.publication["recovery_dir"] is None
    assert _snapshot(project) == original


def test_unmodified_tmdl_concurrent_edit_discards_publication(tmp_path, monkeypatch):
    project, first, _ = _two_file_project(tmp_path, monkeypatch)
    untouched = first.parent / "untouched.tmdl"
    untouched.write_text("table Valid\n\tmeasure Good = 1\n", encoding="utf-8")
    original_first = first.read_bytes()
    implementation = guard._ensure_openable_impl

    def edit_after_staging(*args):
        result = implementation(*args)
        untouched.write_bytes(b"external edit")
        return result

    monkeypatch.setattr(guard, "_ensure_openable_impl", edit_after_staging)
    with pytest.raises(guard.PublicationError) as caught:
        guard.ensure_openable(project)
    assert caught.value.publication["status"] == "discarded"
    assert untouched.read_bytes() == b"external edit"
    assert first.read_bytes() == original_first