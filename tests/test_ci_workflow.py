"""G2: verify hosted CI workflow exists and adheres to repo hardening rules."""
from __future__ import annotations

from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def test_hosted_ci_workflow_runs_pytest_on_push_and_pins_actions():
    assert WORKFLOW.is_file(), "Missing .github/workflows/ci.yml"
    raw = WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    # PyYAML parses bare `on` as boolean True unless quoted.
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict) and "push" in triggers
    assert data["permissions"] == {"contents": "read"}

    for job in data["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.match(r"^[^@]+@[0-9a-f]{40}(?:\s+#.*)?$", step["uses"]), step["uses"]
            if "run" in step:
                assert "${{" not in step["run"], "Do not interpolate expressions into shell scripts"
    assert any(
        "pytest" in step.get("run", "")
        for job in data["jobs"].values()
        for step in job["steps"]
    )
