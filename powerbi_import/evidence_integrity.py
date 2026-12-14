"""Opt-in, point-in-time integrity checks for referenced local evidence files.

This verifies bytes against caller-supplied digests, not provenance or quality.
It is not a sandbox against concurrent changes to the filesystem.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from powerbi_import.evidence import EvidenceManifest, _relative_path

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
MAX_BYTES = 64 * 1024 * 1024
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}


@dataclass(frozen=True)
class IntegrityDecision:
    step: str
    verified: bool
    reason: str

    def to_dict(self):
        return {"step": self.step, "verified": self.verified, "reason": self.reason}


def _is_link(info):
    # Windows junctions and other reparse points may not be reported as symlinks.
    return (stat.S_ISLNK(info.st_mode) or
            bool(getattr(info, "st_file_attributes", 0) &
                 getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)))


def _safe_components(path):
    try:
        _relative_path(path)
    except ValueError:
        return False
    # Reject aliases and device names even when a manifest is consumed on Unix.
    return all(not part.endswith(".") and part.split(".")[0].upper() not in _WINDOWS_RESERVED
               for part in path.split("/"))


def _directory_chain(root):
    """Check every component, including ancestors of the explicit root."""
    current = Path(root.anchor)
    info = current.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        return False
    for part in root.parts[1:]:
        current = current / part
        info = current.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _cross_fingerprint(info):
    # Windows may report different st_ctime_ns for lstat() and fstat().
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _verify_file(root, relative, expected, max_bytes):
    if not _safe_components(relative):
        return "unsafe_path"
    current = root
    try:
        for component in relative.split("/")[:-1]:
            current = current / component
            info = current.lstat()
            if _is_link(info):
                return "link_refused"
            if not stat.S_ISDIR(info.st_mode):
                return "not_directory"
        path = current / relative.split("/")[-1]
        before = path.lstat()
        if _is_link(before):
            return "link_refused"
        if not stat.S_ISREG(before.st_mode):
            return "not_regular_file"
        if before.st_size > max_bytes:
            return "file_too_large"
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _cross_fingerprint(before) != _cross_fingerprint(opened):
                return "file_changed"
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = stream.read(min(1024 * 1024, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return "file_too_large"
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        final = path.lstat()
        if (_is_link(final) or _fingerprint(opened) != _fingerprint(after) or
            _fingerprint(before) != _fingerprint(final) or
            _cross_fingerprint(after) != _cross_fingerprint(final) or not _directory_chain(root) or
                not _directory_chain(current)):
            return "file_changed"
        return "verified" if digest.hexdigest() == expected else "digest_mismatch"
    except FileNotFoundError:
        return "file_missing"
    except (OSError, ValueError):
        return "file_unavailable"


def verify_referenced_artifacts(manifest: EvidenceManifest, root, *,
                                max_bytes: int = DEFAULT_MAX_BYTES) -> Tuple[IntegrityDecision, ...]:
    """Verify every referenced step using its exact matching artifact and SHA-256.

    Root must be an explicit absolute local directory. Results contain only step
    names and fixed reason codes, never paths, digests or exception messages.
    Unreferenced artifacts are ignored. A new call re-reads the files.
    """
    if not isinstance(manifest, EvidenceManifest):
        raise ValueError("a validated evidence manifest is required")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 < max_bytes <= MAX_BYTES:
        raise ValueError("invalid maximum file size")
    try:
        root = Path(root)
        valid_root = (root.is_absolute() and ".." not in root.parts and
                      not root.anchor.startswith(("//", "\\\\")) and _directory_chain(root))
    except (TypeError, ValueError, OSError):
        valid_root = False
    artifacts = {artifact.path: artifact for artifact in manifest.artifacts}
    results = []
    for record in manifest.records:
        if record.reference is None:
            continue
        artifact = artifacts.get(record.reference)
        if artifact is None:
            reason = "artifact_not_declared"
        elif artifact.sha256 is None:
            reason = "digest_missing"
        elif not valid_root:
            reason = "invalid_root"
        else:
            reason = _verify_file(root, record.reference, artifact.sha256, max_bytes)
        results.append(IntegrityDecision(record.step, reason == "verified", reason))
    return tuple(results)