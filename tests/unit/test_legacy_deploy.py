"""Verify the legacy deploy guard using synthetic Compose output."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("overrides", "allow"),
    [
        ({}, True),
        ({"TENANT_RLS_ENABLED": "on"}, False),
        ({"tenant_rls_enabled": "True"}, False),
        ({"DATABASE_URL": "postgresql://workflow%5Fruntime@db/jobs"}, False),
        ({"DATABASE_URL": "postgresql://old@db/jobs?user=workflow_runtime"}, False),
        ({"DATABASE_URL": ""}, False),
    ],
)
@pytest.mark.parametrize("service", ["app", "worker"])
def test_legacy_deploy_guard(service, overrides, allow):
    services = {
        name: {
            "environment": {
                "DATABASE_URL": "postgresql+asyncpg://old:fake@db/jobs?ssl=require"
            }
        }
        for name in ("app", "worker")
    }
    services[service]["environment"].update(overrides)
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[2] / "scripts/check_legacy_mode.py"),
        ],
        input=json.dumps({"services": services}),
        text=True,
        capture_output=True,
    )
    assert result.returncode == (0 if allow else 1)
    assert not result.stdout and not result.stderr
