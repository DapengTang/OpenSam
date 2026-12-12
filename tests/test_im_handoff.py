"""Keep the packaged receiver rehearsal in the source regression suite."""

import runpy
from pathlib import Path


def test_cross_channel_project_handoff():
    script = Path(__file__).resolve().parents[1] / "scripts/check-im-handoff.py"
    runpy.run_path(str(script))["run"]()
