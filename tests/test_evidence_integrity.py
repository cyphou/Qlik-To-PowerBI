import hashlib
import os
import stat
from dataclasses import replace
from types import SimpleNamespace

import pytest

from powerbi_import.evidence import Artifact, EvidenceManifest, EvidenceRecord
from powerbi_import.evidence_integrity import (
    MAX_BYTES, verify_referenced_artifacts,
)
from powerbi_import.quality_gates import GateEnvironment
from powerbi_import.readiness import evaluate_readiness, evaluate_readiness_verified


def sha(content):
    return hashlib.sha256(content).hexdigest()


def build(root):
    proofs = root / "proofs"
    proofs.mkdir()
    records, artifacts = [], []
    for step in ("generation", "static_validation"):
        content = step.encode()
        path = f"proofs/{step}.json"
        (root / path).write_bytes(content)
        records.append(EvidenceRecord(step, "passed", "declared", "tool", "1", path))
        artifacts.append(Artifact(path, sha(content)))
    return EvidenceManifest("app", "tool", "1", records=records, artifacts=artifacts)


def decision(value, root, step="generation", **kwargs):
    return next(d for d in verify_referenced_artifacts(value, root, **kwargs) if d.step == step)


def test_verified_readiness_and_manifest_roundtrip(tmp_path):
    value = EvidenceManifest.from_json(build(tmp_path).to_json())
    assert all(item.verified and item.reason == "verified"
               for item in verify_referenced_artifacts(value, tmp_path))
    assert evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path).ready
    assert evaluate_readiness(value, GateEnvironment.DEV).ready


@pytest.mark.parametrize("problem,reason", [
    ("missing", "file_missing"), ("tampered", "digest_mismatch"),
    ("undeclared", "artifact_not_declared"), ("no_digest", "digest_missing"),
    ("directory", "not_regular_file"), ("oversized", "file_too_large"),
])
def test_integrity_failures_block_only_verified_readiness(tmp_path, problem, reason):
    value = build(tmp_path)
    target = tmp_path / "proofs/generation.json"
    if problem == "missing":
        target.unlink()
    elif problem == "tampered":
        target.write_bytes(b"old or modified")
    elif problem == "undeclared":
        value = replace(value, artifacts=value.artifacts[1:])
    elif problem == "no_digest":
        value = replace(value, artifacts=(Artifact(value.artifacts[0].path), value.artifacts[1]))
    elif problem == "directory":
        target.unlink()
        target.mkdir()
    else:
        target.write_bytes(b"x" * 100)
    kwargs = {"max_bytes": 32} if problem == "oversized" else {}
    assert decision(value, tmp_path, **kwargs).reason == reason
    result = evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path, **kwargs)
    assert not result.ready and result.checks[0].reason == reason
    assert evaluate_readiness(value, GateEnvironment.DEV).ready


def test_stale_success_is_not_reused_and_unreferenced_artifacts_are_ignored(tmp_path):
    value = build(tmp_path)
    value = replace(value, artifacts=value.artifacts + (Artifact("stale.json", sha(b"old")),))
    assert evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path).ready
    (tmp_path / "proofs/generation.json").write_bytes(b"new run")
    assert decision(value, tmp_path).reason == "digest_mismatch"
    assert not evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path).ready
    (tmp_path / "proofs/generation.json").unlink()
    assert decision(value, tmp_path).reason == "file_missing"


@pytest.mark.parametrize("root_value", [None, "relative", "", "missing", "parent"])
def test_invalid_root_blocks_without_exposing_path(tmp_path, root_value):
    value = build(tmp_path)
    root = {None: None, "relative": "relative", "": "", "missing": tmp_path / "private-root",
            "parent": tmp_path / ".." / tmp_path.name}[root_value]
    result = evaluate_readiness_verified(value, GateEnvironment.DEV, root)
    assert not result.ready
    assert result.checks[0].reason == "invalid_root"
    assert "private-root" not in str(result.to_dict())


@pytest.mark.parametrize("path", ["../escape", "/absolute", "a/../b", "a//b", "C:/file", "a\\b", "a%2fb"])
def test_manifest_rejects_traversal_and_unsafe_paths(path):
    with pytest.raises(ValueError):
        Artifact(path, sha(b"content"))


@pytest.mark.parametrize("path", ["NUL", "proofs/CON.txt", "proofs/name.", "LPT1.json"])
def test_nonportable_aliases_fail_closed(tmp_path, path):
    value = build(tmp_path)
    value = replace(value, records=(replace(value.records[0], reference=path), value.records[1]),
                    artifacts=(Artifact(path, sha(b"content")), value.artifacts[1]))
    assert decision(value, tmp_path).reason == "unsafe_path"
    assert not evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path).ready


def symlink_or_skip(link, target, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symbolic links unavailable: {type(exc).__name__}")


@pytest.mark.parametrize("location", ["file", "parent", "root"])
def test_symlinks_are_refused(tmp_path, location):
    root = tmp_path / "real"
    root.mkdir()
    value = build(root)
    if location == "file":
        path = root / "proofs/generation.json"
        path.unlink()
        symlink_or_skip(path, root / "proofs/static_validation.json")
    elif location == "parent":
        os.rename(root / "proofs", root / "actual")
        symlink_or_skip(root / "proofs", root / "actual", directory=True)
    else:
        link = tmp_path / "root-link"
        symlink_or_skip(link, root, directory=True)
        root = link
    expected = "invalid_root" if location == "root" else "link_refused"
    assert decision(value, root).reason == expected
    assert not evaluate_readiness_verified(value, GateEnvironment.DEV, root).ready


def test_reparse_point_and_io_failures_are_non_sensitive(tmp_path, monkeypatch):
    from powerbi_import import evidence_integrity as integrity

    value = build(tmp_path)
    monkeypatch.setattr(integrity, "_is_link", lambda info: True)
    assert decision(value, tmp_path).reason == "invalid_root"
    monkeypatch.undo()
    def deny(*args, **kwargs):
        raise PermissionError("secret-user-path")
    monkeypatch.setattr(integrity.os, "open", deny)
    result = decision(value, tmp_path)
    assert result.reason == "file_unavailable"
    assert "secret-user-path" not in str(result.to_dict())


def test_windows_reparse_attribute_is_refused_even_for_directory():
    from powerbi_import.evidence_integrity import _is_link

    info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
    assert _is_link(info)


def test_detects_file_changed_during_read(tmp_path, monkeypatch):
    from powerbi_import import evidence_integrity as integrity

    value = build(tmp_path)
    original = integrity.os.fstat
    calls = 0

    def changed(fd):
        nonlocal calls
        calls += 1
        info = original(fd)
        if calls == 2:
            fields = {name: getattr(info, name) for name in
                      ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode")}
            fields["st_mtime_ns"] += 1
            return SimpleNamespace(**fields)
        return info

    monkeypatch.setattr(integrity.os, "fstat", changed)
    assert decision(value, tmp_path).reason == "file_changed"


def test_matching_is_exact_and_shared_reference_is_checked_per_step(tmp_path):
    value = build(tmp_path)
    first = value.records[0].reference
    value = replace(value, records=(value.records[0], replace(value.records[1], reference=first)))
    assert all(item.verified for item in verify_referenced_artifacts(value, tmp_path))
    assert evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path).ready
    # A differently spelled artifact does not satisfy the reference, even on Windows.
    value = replace(value, artifacts=(Artifact(first.upper(), value.artifacts[0].sha256),))
    assert all(item.reason == "artifact_not_declared"
               for item in verify_referenced_artifacts(value, tmp_path))


def test_size_boundary_and_empty_file(tmp_path):
    value = build(tmp_path)
    path = tmp_path / "proofs/generation.json"
    path.write_bytes(b"")
    value = replace(value, artifacts=(Artifact(value.artifacts[0].path, sha(b"")), value.artifacts[1]))
    assert decision(value, tmp_path, max_bytes=1).verified
    path.write_bytes(b"abc")
    value = replace(value, artifacts=(Artifact(value.artifacts[0].path, sha(b"abc")), value.artifacts[1]))
    assert decision(value, tmp_path, max_bytes=3).verified
    assert decision(value, tmp_path, max_bytes=2).reason == "file_too_large"


def test_invalid_readiness_inputs_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        evaluate_readiness_verified(None, GateEnvironment.DEV, tmp_path)
    with pytest.raises(ValueError):
        evaluate_readiness_verified(build(tmp_path), "dev", tmp_path)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, MAX_BYTES + 1, "100"])
def test_invalid_size_limit_is_rejected(tmp_path, limit):
    with pytest.raises(ValueError, match="invalid maximum file size"):
        verify_referenced_artifacts(build(tmp_path), tmp_path, max_bytes=limit)


def test_optional_failure_does_not_block_required_steps(tmp_path):
    value = build(tmp_path)
    record = EvidenceRecord("qa", "passed", "declared", "tool", "1", "missing.json")
    value = replace(value, records=value.records + (record,),
                    artifacts=value.artifacts + (Artifact("missing.json", sha(b"x")),))
    result = evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path)
    assert result.ready
    check = next(c for c in result.checks if c.step == "qa")
    assert not check.required and not check.acceptable and check.reason == "file_missing"


def test_missing_record_and_failed_status_still_block(tmp_path):
    value = build(tmp_path)
    value = replace(value, records=(replace(value.records[0], status="failed"),))
    result = evaluate_readiness_verified(value, GateEnvironment.DEV, tmp_path)
    assert not result.ready
    assert result.checks[0].reason == "declared"
    assert result.checks[1].reason == "missing_record"