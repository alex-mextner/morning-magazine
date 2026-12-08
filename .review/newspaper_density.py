"""Project extension for review visual; dependencies stay in this project's venv."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

from reviewlib.features.visual.module_api import ModuleVerdict


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = (
    "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
    "runpy.run_module('morning_magazine.visual_quality',run_name='__main__')"
)


def check_image(image):
    interpreter = Path(os.environ.get("MORNING_MAGAZINE_VISUAL_PYTHON", ROOT / ".venv/bin/python"))
    if not interpreter.is_absolute() or not interpreter.is_file():
        raise ValueError("Install the magazine project environment before visual review")
    completed = subprocess.run(
        [str(interpreter), "-c", BOOTSTRAP, str(ROOT / "src"), "--stdin"],
        input=image, capture_output=True, check=False, timeout=45,
        cwd=ROOT,
    )
    if len(completed.stdout) > 100_000:
        raise ValueError("Visual checker returned an oversized report")
    report = json.loads(completed.stdout)
    expected_code = {"pass": 0, "block": 2}.get(report.get("verdict"))
    if (report.get("schema") != "morning-visual@1" or report.get("complete") is not True
            or expected_code is None or completed.returncode != expected_code
            or not report.get("pages")):
        raise ValueError("Project density verification was incomplete")
    return report


def explain(report):
    descriptions = []
    for page in report["pages"]:
        columns = page["columns"]
        occupancy = "/".join(f"{column['occupancy']:.0%}" for column in columns)
        void = max(column["largest_empty_height_fraction"] for column in columns)
        descriptions.append(f"page {page['page']}: columns {occupancy}, largest empty height {void:.0%}")
    return "; ".join(descriptions)


class Module:
    name = "newspaper-density"

    def __init__(self):
        self._cache = {}

    def activates(self, _ctx):
        return True

    def cv_check(self, ctx):
        digest = hashlib.sha256(ctx.after_image).hexdigest()
        if digest not in self._cache:
            try:
                report = check_image(ctx.after_image)
                verdict = ModuleVerdict(
                    module=self.name, decision=report["verdict"], confidence=1.0,
                    reason=explain(report),
                )
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                verdict = ModuleVerdict(
                    module=self.name, decision="block", confidence=1.0,
                    reason=f"Density check could not complete: {exc}",
                )
            self._cache[digest] = verdict
        return self._cache[digest]

    def vision_questions(self, _ctx):
        return []

    def judge(self, ctx, _vision):
        return self.cv_check(ctx)


MODULE = Module()
