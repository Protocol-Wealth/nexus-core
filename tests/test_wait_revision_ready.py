# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Exercise the deploy gate with a fake Cloud Run CLI."""

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("statuses", "exit_code", "message"),
    [
        (["False"], 1, "startup failed"),
        (["Unknown", "Unknown", "Unknown"], 1, "timed out"),
        ([None, "Unknown", "True"], 0, "is Ready"),
    ],
)
def test_wait_revision_ready(tmp_path, statuses, exit_code, message):
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(
        "#!/bin/bash\n"
        '[[ "$*" == "run revisions describe test-rev --region=test --project=test --format=json" ]] || exit 2\n'
        "echo call >> calls\n"
        'cat "$(wc -l < calls).json"\n'
    )
    gcloud.chmod(0o755)
    for attempt, status in enumerate(statuses, 1):
        conditions = [{"type": "ResourcesAvailable", "status": "True"}]
        if status:
            conditions.append({"type": "Ready", "status": status, "message": "startup failed"})
        (tmp_path / f"{attempt}.json").write_text(
            json.dumps({"status": {"conditions": conditions}})
        )

    script = Path(__file__).resolve().parents[1] / "scripts/wait_revision_ready.sh"
    result = subprocess.run(
        ["bash", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "NEW_REVISION": "test-rev",
            "REGION": "test",
            "PROJECT_ID": "test",
            "READY_ATTEMPTS": "3",
            "READY_INTERVAL": "0",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == exit_code
    assert message in result.stdout + result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["call"] * len(statuses)
