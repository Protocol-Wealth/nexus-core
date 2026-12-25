# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Exercise the deploy gate with a fake Cloud Run CLI."""

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("statuses", "has_probe", "has_container_healthy", "exit_code", "message"),
    [
        (["False"], True, True, 1, "startup failed"),
        (["Unknown", "Unknown", "Unknown"], True, True, 1, "timed out"),
        ([None, "Unknown", "True"], True, True, 0, "is Ready"),
        (["True"] * 3, True, False, 1, "ContainerHealthy was not True"),
        (
            ["True"],
            False,
            True,
            1,
            "has no HTTP startup probe on /health and traffic was not moved",
        ),
    ],
)
def test_wait_revision_ready(
    tmp_path, statuses, has_probe, has_container_healthy, exit_code, message
):
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(
        "#!/bin/bash\n"
        '[[ "$*" == "run revisions describe test-rev --region=test --project=test --format=json" ]] || exit 2\n'
        "echo call >> calls\n"
        'cat "$(wc -l < calls).json"\n'
    )
    gcloud.chmod(0o755)
    container = {"startupProbe": {"httpGet": {"path": "/health"}}} if has_probe else {}
    for attempt, status in enumerate(statuses, 1):
        conditions = [{"type": "ResourcesAvailable", "status": "True"}]
        if status:
            conditions.append({"type": "Ready", "status": status, "message": "startup failed"})
        if has_container_healthy:
            conditions.append({"type": "ContainerHealthy", "status": "True"})
        (tmp_path / f"{attempt}.json").write_text(
            json.dumps({"spec": {"containers": [container]}, "status": {"conditions": conditions}})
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
