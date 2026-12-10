"""Contract-driven recovery decision grid against real files, plus replay.

Model -> Code -> Regression: COMMITTING + candidate => acknowledge;
COMMITTING + base + original identity => resume; everything else => recovery.
The grid covers this decision only; process-death/interleaving tests live in
test_write_transactions.py. It does not prove arbitrary editor interleavings.
"""
import json
import os

import pytest

import patch_plan
from test_write_transactions import prepare


@pytest.mark.parametrize("content", ["base", "candidate", "other"])
@pytest.mark.parametrize("identity", ["original", "replaced"])
@pytest.mark.parametrize("expired", [False, True])
def test_committing_recovery_decision_grid(tmp_path, content, identity, expired):
    cfg, target, pid = prepare(tmp_path)
    plan = cfg.data_dir / "patch_plans" / f"{pid}.json"
    record = json.loads(plan.read_text())
    record.update(status="COMMITTING", commit_receipt={
        "preview_id": pid, "status": "COMMITTED", "file_count": 1,
        "files": [{"new_sha256": record["edits"][0]["candidate_sha256"]}],
        "idempotent_replay": False})
    plan.write_text(json.dumps(record))
    raw = {"base": b"A = 1\n", "candidate": b"A = 2\n", "other": b"A = 999\n"}[content]
    if identity == "replaced":
        replacement = target.with_suffix(".tmp")
        replacement.write_bytes(raw)
        os.replace(replacement, target)
    else:
        target.write_bytes(raw)
    clock = lambda: record["expires_at"] + 1 if expired else record["created_at"] + 1
    allowed = content == "candidate" or (content == "base" and identity == "original")
    if allowed:
        result = patch_plan.commit_patch_plan(cfg, pid, clock_fn=clock)
        assert result["status"] == "COMMITTED"
        assert result["idempotent_replay"] == (content == "candidate")
        assert target.read_bytes() == b"A = 2\n"
        again = patch_plan.commit_patch_plan(cfg, pid, clock_fn=clock)
        assert again["idempotent_replay"]
    else:
        for _ in range(2):
            with pytest.raises(ValueError, match="RECOVERY_REQUIRED"):
                patch_plan.commit_patch_plan(cfg, pid, clock_fn=clock)
        assert target.read_bytes() == raw
