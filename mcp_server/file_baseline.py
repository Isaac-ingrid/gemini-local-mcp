"""Identity + content optimistic-lock checks shared by all atomic writers."""
from __future__ import annotations

import os

import fs_guard


def verify_baseline(cfg, target, boundary, *, expected_identity=None, expected_sha256=None,
                    reject_hardlinks=True, max_bytes=8 * 1024 * 1024):
    if not os.path.lexists(target):
        if expected_identity is not None or expected_sha256 is not None:
            raise ValueError("IDENTITY_MISMATCH [ABORTED_NO_WRITE]: Target disappeared.")
        return None
    snap = fs_guard.read_verified_file_snapshot(cfg, target, boundary_root=boundary,
                                               max_bytes=max_bytes, reject_hardlinks=reject_hardlinks)
    if expected_identity is not None:
        actual_id = (snap.identity.volume_serial, snap.identity.file_index)
        if actual_id != tuple(expected_identity[:2]):
            raise ValueError("IDENTITY_MISMATCH [ABORTED_NO_WRITE]: Target file identity changed.")
    if expected_sha256 is not None and snap.sha256.lower() != expected_sha256.lower():
        raise ValueError("SHA256_MISMATCH [ABORTED_NO_WRITE]: Target content changed.")
    return snap
