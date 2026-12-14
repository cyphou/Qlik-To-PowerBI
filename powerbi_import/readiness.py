"""Evidence-based promotion decisions, with optional local integrity checks."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Tuple

from powerbi_import.evidence import EvidenceManifest, EvidenceStatus, STEPS
from powerbi_import.quality_gates import GateEnvironment

# Initial conservative policies, not an assertion that these controls are sufficient
# for a particular organization. Deployment is not a pre-deployment prerequisite.
REQUIRED_EVIDENCE = MappingProxyType({
    GateEnvironment.DEV: ("generation", "static_validation"),
    GateEnvironment.TEST: ("generation", "static_validation", "qa", "desktop_open"),
    GateEnvironment.PROD: ("generation", "static_validation", "qa", "desktop_open",
                           "refresh", "semantic_execution", "value_parity", "visual_parity"),
})


@dataclass(frozen=True)
class EvidenceDecision:
    step: str
    status: EvidenceStatus
    required: bool
    acceptable: bool
    reason: str

    def to_dict(self):
        return {"step": self.step, "status": self.status.value, "required": self.required,
                "acceptable": self.acceptable, "reason": self.reason}


@dataclass(frozen=True)
class ReadinessResult:
    environment: GateEnvironment
    ready: bool
    checks: Tuple[EvidenceDecision, ...]

    def to_dict(self):
        return {"environment": self.environment.value, "ready": self.ready,
                "checks": [check.to_dict() for check in self.checks]}

    def summary(self):
        blocked = [check.step for check in self.checks if check.required and not check.acceptable]
        return (f"{self.environment.value}: ready" if self.ready else
                f"{self.environment.value}: blocked: {', '.join(blocked)}")


def evaluate_readiness(manifest: EvidenceManifest, environment: GateEnvironment) -> ReadinessResult:
    """Require passed status, tool/version and a reference for each required step.

    A reference is only a declaration; existence, contents and authenticity are not
    validated. Missing steps are explicitly represented as not_run. No waivers.
    """
    if not isinstance(manifest, EvidenceManifest):
        raise ValueError("a validated evidence manifest is required")
    if not isinstance(environment, GateEnvironment):
        raise ValueError("invalid gate environment")
    required = REQUIRED_EVIDENCE[environment]
    records = {record.step: record for record in manifest.records}
    checks = []
    for step in STEPS:
        record = records.get(step)
        status = record.status if record else EvidenceStatus.NOT_RUN
        acceptable = bool(record and status == EvidenceStatus.PASSED and record.reference)
        reason = ("missing_record" if record is None else
                  "missing_reference" if status == EvidenceStatus.PASSED and not record.reference else
                  record.reason)
        checks.append(EvidenceDecision(step, status, step in required, acceptable, reason))
    return ReadinessResult(environment, all(c.acceptable for c in checks if c.required), tuple(checks))


def evaluate_readiness_verified(manifest: EvidenceManifest, environment: GateEnvironment, root, *,
                                max_bytes=None) -> ReadinessResult:
    """Require declared readiness and a fresh local integrity check per reference.

    Integrity does not establish evidence quality, authenticity or freshness.
    """
    from powerbi_import.evidence_integrity import DEFAULT_MAX_BYTES, verify_referenced_artifacts

    declared = evaluate_readiness(manifest, environment)
    decisions = {item.step: item for item in verify_referenced_artifacts(
        manifest, root, max_bytes=DEFAULT_MAX_BYTES if max_bytes is None else max_bytes)}
    checks = []
    for check in declared.checks:
        verification = decisions.get(check.step)
        if check.acceptable and (verification is None or not verification.verified):
            check = EvidenceDecision(check.step, check.status, check.required, False,
                                     verification.reason if verification else "verification_missing")
        checks.append(check)
    return ReadinessResult(environment, all(c.acceptable for c in checks if c.required), tuple(checks))