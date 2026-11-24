import json

import pytest

from powerbi_import.evidence import Artifact, EvidenceManifest, EvidenceRecord, EvidenceStatus, STEPS
from powerbi_import.quality_gates import GateEnvironment, QualityGate
from powerbi_import.readiness import REQUIRED_EVIDENCE, evaluate_readiness


def record(step, status="passed", reference="proofs/check.json", **kwargs):
    return EvidenceRecord(step, status, "check_completed", "checker", "1.0", reference, **kwargs)


def manifest(records=(), **kwargs):
    return EvidenceManifest("app", "migration-tool", "12.0", records=records, **kwargs)


def complete(environment):
    return manifest(tuple(record(step, reference=f"proofs/{step}.json")
                          for step in REQUIRED_EVIDENCE[environment]))


def metrics():
    return {"fidelity_score": 100, "error_count": 0, "rls_audit_passed": True,
            "pii_fields_detected": 0, "pii_fields_masked": 0,
            "image_count": 0, "images_reviewed": False,
            "m_query_count": 0, "m_queries_reviewed": False}


@pytest.mark.parametrize("environment", list(GateEnvironment))
def test_missing_evidence_blocks_and_all_steps_are_explicit(environment):
    result = evaluate_readiness(manifest(), environment)
    assert not result.ready
    assert len(result.checks) == len(STEPS)
    assert all(c.status == EvidenceStatus.NOT_RUN and c.reason == "missing_record" for c in result.checks)
    assert "blocked" in result.summary()


@pytest.mark.parametrize("environment", list(GateEnvironment))
@pytest.mark.parametrize("status", ["failed", "not_run", "error"])
def test_each_required_check_blocks_for_each_nonpassing_status(environment, status):
    for step in REQUIRED_EVIDENCE[environment]:
        records = [record(name) for name in REQUIRED_EVIDENCE[environment] if name != step]
        records.append(EvidenceRecord(step, status, "not_passed", "checker", "1.0",
                                      None if status == "not_run" else "proofs/failure.json"))
        result = evaluate_readiness(manifest(records), environment)
        check = next(c for c in result.checks if c.step == step)
        assert not result.ready and not check.acceptable
        assert check.status.value == status


@pytest.mark.parametrize("environment", list(GateEnvironment))
def test_each_required_pass_without_reference_blocks(environment):
    for step in REQUIRED_EVIDENCE[environment]:
        records = [record(name, reference=None if name == step else "proofs/check.json")
                   for name in REQUIRED_EVIDENCE[environment]]
        result = evaluate_readiness(manifest(records), environment)
        assert not result.ready
        check = next(c for c in result.checks if c.step == step)
        assert check.status == EvidenceStatus.PASSED
        assert check.reason == "missing_reference"


@pytest.mark.parametrize("environment", list(GateEnvironment))
def test_declared_required_evidence_can_pass_without_claiming_other_checks(environment):
    result = evaluate_readiness(complete(environment), environment)
    assert result.ready and "ready" in result.summary()
    for check in result.checks:
        assert check.status == (EvidenceStatus.PASSED if check.required else EvidenceStatus.NOT_RUN)


def test_failed_optional_evidence_is_visible_but_does_not_change_policy():
    value = manifest((record("generation"), record("static_validation"),
                      record("desktop_open", "failed")))
    result = evaluate_readiness(value, GateEnvironment.DEV)
    assert result.ready
    assert next(c for c in result.checks if c.step == "desktop_open").status == EvidenceStatus.FAILED


def test_strict_json_roundtrip_preserves_every_field():
    value = manifest((record("generation"), EvidenceRecord("refresh", "not_run", "not_executed")),
                     artifacts=(Artifact("output/model.pbip", "a" * 64),),
                     warnings=("warning_code",), limitations=("no_native_check",),
                     repairs=("repair_applied",))
    encoded = value.to_json()
    decoded = EvidenceManifest.from_json(encoded)
    assert decoded == value
    assert json.loads(encoded) == value.to_dict()
    assert evaluate_readiness(decoded, GateEnvironment.PROD).to_dict() == evaluate_readiness(value, GateEnvironment.PROD).to_dict()


@pytest.mark.parametrize("version", ["0.9", "2.0", "", None, 1])
def test_unsupported_schema_rejected(version):
    data = manifest().to_dict()
    data["schema_version"] = version
    with pytest.raises(ValueError):
        EvidenceManifest.from_dict(data)


@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate_json", "bad_json", "wrong_root", "bad_arrays"])
def test_invalid_manifest_is_rejected(mutation):
    data = manifest().to_dict()
    if mutation == "missing":
        del data["records"]
    elif mutation == "extra":
        data["extra"] = True
    elif mutation == "duplicate_json":
        with pytest.raises(ValueError):
            EvidenceManifest.from_json('{"schema_version":"1.0","schema_version":"1.0"}')
        return
    elif mutation == "bad_json":
        with pytest.raises(ValueError):
            EvidenceManifest.from_json("{")
        return
    elif mutation == "wrong_root":
        data = []
    else:
        data["records"] = {}
    with pytest.raises(ValueError):
        EvidenceManifest.from_dict(data)


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../private", "a/../b", "a//b", "a/./b",
                                  "C:/secret", "\\\\server\\file", "https://host/file", "a%2fb",
                                  "file?token=secret", "name@example.com", "file\nname", ".", "a/"])
def test_unsafe_reference_or_artifact_path_is_rejected(path):
    with pytest.raises(ValueError):
        record("generation", reference=path)
    with pytest.raises(ValueError):
        Artifact(path)


@pytest.mark.parametrize("value", ["", "contains spaces", "secret=value", "https://example.com", "user@example.com", None])
def test_private_or_invalid_identifiers_rejected(value):
    with pytest.raises(ValueError):
        EvidenceManifest(value, "migration-tool", "12.0")


@pytest.mark.parametrize("status", ["passed", "failed", "error"])
def test_executed_record_requires_tool_and_version(status):
    with pytest.raises(ValueError):
        EvidenceRecord("qa", status, "reason", reference="proofs/qa.json")
    with pytest.raises(ValueError):
        EvidenceRecord("qa", status, "reason", tool="checker", reference="proofs/qa.json")


def test_record_validation_and_duplicate_rejection():
    with pytest.raises(ValueError):
        record("not_a_step")
    with pytest.raises(ValueError):
        record("qa", "success")
    with pytest.raises(ValueError):
        EvidenceRecord("qa", "not_run", "reason", reference="proofs/qa.json")
    with pytest.raises(ValueError):
        manifest((record("qa"), record("qa")))
    with pytest.raises(ValueError):
        manifest(artifacts=(Artifact("a"), Artifact("a")))
    with pytest.raises(ValueError):
        Artifact("a", "ABC")
    with pytest.raises(ValueError):
        manifest(warnings=("password=secret",))
    with pytest.raises(ValueError):
        manifest(records=("not a record",))


def test_invalid_nested_schema_and_input_types_are_rejected():
    data = manifest((record("qa"),)).to_dict()
    data["records"][0]["extra"] = "ignored?"
    with pytest.raises(ValueError):
        EvidenceManifest.from_dict(data)
    data = manifest(artifacts=(Artifact("a"),)).to_dict()
    del data["artifacts"][0]["sha256"]
    with pytest.raises(ValueError):
        EvidenceManifest.from_dict(data)
    for value in (None, {}, "manifest"):
        with pytest.raises(ValueError):
            evaluate_readiness(value, GateEnvironment.DEV)
    with pytest.raises(ValueError):
        evaluate_readiness(manifest(), "dev")


def test_existing_gate_still_has_legacy_contract_and_opt_in_gate_blocks():
    gate = QualityGate()
    values = metrics()
    legacy = gate.evaluate("app", GateEnvironment.DEV, values)
    assert legacy.overall_passed and "readiness" not in legacy.to_dict()
    combined = gate.evaluate_with_evidence("app", GateEnvironment.DEV, values, manifest())
    assert not combined.overall_passed
    assert not combined.to_dict()["readiness"]["ready"]
    assert {c.check_id for c in combined.check_results if not c.passed} == {
        "evidence_generation", "evidence_static_validation"}


@pytest.mark.parametrize("environment", list(GateEnvironment))
def test_combined_gate_requires_both_evidence_and_legacy_checks(environment):
    gate = QualityGate()
    values = metrics()
    assert gate.evaluate_with_evidence("app", environment, values, complete(environment)).overall_passed
    values["error_count"] = 1
    combined = gate.evaluate_with_evidence("app", environment, values, complete(environment))
    assert not combined.overall_passed and combined.readiness["ready"]
    assert any("critical errors" in reason for reason in combined.blocked_reasons)


def test_prod_evidence_failure_sets_approval_flag_but_never_passes():
    gate = QualityGate()
    result = gate.evaluate_with_evidence("app", GateEnvironment.PROD,
                                         metrics(), manifest())
    assert result.approval_required and not result.overall_passed
    result.approved_by = "approver"
    assert not result.overall_passed


def test_combined_gate_rejects_evidence_for_a_different_input():
    with pytest.raises(ValueError):
        QualityGate().evaluate_with_evidence("another-app", GateEnvironment.DEV, metrics(),
                                             complete(GateEnvironment.DEV))


@pytest.mark.parametrize("key", ["fidelity_score", "error_count", "pii_fields_detected", "pii_fields_masked",
                                "image_count", "images_reviewed", "m_query_count", "m_queries_reviewed"])
def test_combined_prod_rejects_missing_metrics(key):
    values = metrics()
    del values[key]
    with pytest.raises(ValueError):
        QualityGate().evaluate_with_evidence("app", GateEnvironment.PROD, values, complete(GateEnvironment.PROD))


@pytest.mark.parametrize("key,value", [("fidelity_score", float("nan")), ("fidelity_score", 101),
                                      ("fidelity_score", True), ("error_count", -1),
                                      ("error_count", False), ("pii_fields_masked", 1),
                                      ("images_reviewed", "false"), ("rls_audit_passed", "false")])
def test_combined_gate_rejects_malformed_metrics(key, value):
    values = metrics()
    values[key] = value
    with pytest.raises(ValueError):
        QualityGate().evaluate_with_evidence("app", GateEnvironment.PROD, values, complete(GateEnvironment.PROD))