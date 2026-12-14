"""Versioned, deliberately small evidence contract; no checks are run here.

References are declarations, not proof that a file exists or is trustworthy.
Only caller-supplied, non-sensitive identifiers and reason codes are accepted.
"""

import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Optional, Tuple

SCHEMA_VERSION = "1.0"
STEPS = (
    "generation", "static_validation", "qa", "guard", "desktop_open",
    "refresh", "semantic_execution", "value_parity", "visual_parity", "deployment",
)
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PATH = re.compile(r"[A-Za-z0-9._/-]+\Z")


class EvidenceStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not_run"
    ERROR = "error"


def _token(value, name):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError(f"{name} must be a non-sensitive identifier or code")
    return value


def _relative_path(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("reference must be a nonempty relative path")
    # Reject Windows paths, URI schemes, encoded traversal and ambiguous segments
    # on every OS, including when a manifest is read on a different platform.
    if (not _PATH.fullmatch(value) or "\\" in value or ":" in value or "%" in value or
            any(ord(c) < 32 or ord(c) == 127 for c in value) or
            any(part in ("", ".", "..") for part in value.split("/")) or
            PurePosixPath(value).is_absolute()):
        raise ValueError("reference must be a safe relative path")
    return value


@dataclass(frozen=True)
class EvidenceRecord:
    step: str
    status: EvidenceStatus
    reason: str
    tool: Optional[str] = None
    tool_version: Optional[str] = None
    reference: Optional[str] = None

    def __post_init__(self):
        if self.step not in STEPS:
            raise ValueError("unknown evidence step")
        try:
            object.__setattr__(self, "status", EvidenceStatus(self.status))
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid evidence status") from exc
        _token(self.reason, "reason")
        if self.status != EvidenceStatus.NOT_RUN and (self.tool is None or self.tool_version is None):
            raise ValueError("executed evidence requires tool and tool_version")
        for name in ("tool", "tool_version"):
            value = getattr(self, name)
            if value is not None:
                _token(value, name)
        if (self.tool is None) != (self.tool_version is None):
            raise ValueError("tool and tool_version must be supplied together")
        if self.reference is not None:
            _relative_path(self.reference)
        if self.status == EvidenceStatus.NOT_RUN and self.reference is not None:
            raise ValueError("not_run evidence cannot have a reference")

    def to_dict(self):
        return {"step": self.step, "status": self.status.value, "reason": self.reason,
                "tool": self.tool, "tool_version": self.tool_version, "reference": self.reference}


@dataclass(frozen=True)
class Artifact:
    path: str
    sha256: Optional[str] = None

    def __post_init__(self):
        _relative_path(self.path)
        if self.sha256 is not None and (not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256)):
            raise ValueError("sha256 must be a lowercase SHA-256 digest")

    def to_dict(self):
        return {"path": self.path, "sha256": self.sha256}


@dataclass(frozen=True)
class EvidenceManifest:
    input_id: str
    tool: str
    tool_version: str
    records: Tuple[EvidenceRecord, ...] = ()
    artifacts: Tuple[Artifact, ...] = ()
    warnings: Tuple[str, ...] = ()
    limitations: Tuple[str, ...] = ()
    repairs: Tuple[str, ...] = ()
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self):
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported evidence schema version")
        for name in ("input_id", "tool", "tool_version"):
            _token(getattr(self, name), name)
        for name in ("records", "artifacts", "warnings", "limitations", "repairs"):
            value = getattr(self, name)
            if not isinstance(value, (list, tuple)):
                raise ValueError(f"{name} must be an array")
            object.__setattr__(self, name, tuple(value))
        if not all(isinstance(item, EvidenceRecord) for item in self.records):
            raise ValueError("invalid evidence record")
        if len({item.step for item in self.records}) != len(self.records):
            raise ValueError("duplicate evidence step")
        if not all(isinstance(item, Artifact) for item in self.artifacts):
            raise ValueError("invalid artifact")
        if len({item.path for item in self.artifacts}) != len(self.artifacts):
            raise ValueError("duplicate artifact path")
        for name in ("warnings", "limitations", "repairs"):
            for value in getattr(self, name):
                _token(value, name)

    def to_dict(self):
        return {"schema_version": self.schema_version, "input_id": self.input_id,
                "tool": self.tool, "tool_version": self.tool_version,
                "records": [record.to_dict() for record in self.records],
                "artifacts": [artifact.to_dict() for artifact in self.artifacts],
                "warnings": list(self.warnings), "limitations": list(self.limitations),
                "repairs": list(self.repairs)}

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("manifest must be an object")
        fields = {"schema_version", "input_id", "tool", "tool_version", "records",
                  "artifacts", "warnings", "limitations", "repairs"}
        if set(data) != fields:
            raise ValueError("manifest fields do not match schema 1.0")
        if data["schema_version"] != SCHEMA_VERSION:
            raise ValueError("unsupported evidence schema version")
        if not isinstance(data["records"], list) or not isinstance(data["artifacts"], list):
            raise ValueError("records and artifacts must be arrays")
        record_fields = {"step", "status", "reason", "tool", "tool_version", "reference"}
        artifact_fields = {"path", "sha256"}
        if any(not isinstance(item, dict) or set(item) != record_fields for item in data["records"]):
            raise ValueError("invalid record fields")
        if any(not isinstance(item, dict) or set(item) != artifact_fields for item in data["artifacts"]):
            raise ValueError("invalid artifact fields")
        return cls(input_id=data["input_id"], tool=data["tool"], tool_version=data["tool_version"],
                   records=tuple(EvidenceRecord(**item) for item in data["records"]),
                   artifacts=tuple(Artifact(**item) for item in data["artifacts"]),
                   warnings=data["warnings"], limitations=data["limitations"], repairs=data["repairs"],
                   schema_version=data["schema_version"])

    @classmethod
    def from_json(cls, text):
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result
        try:
            data = json.loads(text, object_pairs_hook=unique_object)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid evidence JSON") from exc
        return cls.from_dict(data)