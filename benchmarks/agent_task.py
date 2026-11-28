"""Run once per profile with its server and harness installed in the active environment."""
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

times = []
for trial in range(3):
    with tempfile.TemporaryDirectory() as workspace:
        path = Path(workspace, "stats_local.py")
        path.write_text("def mean(values):\n    return sum(values) // len(values)\n")
        start = time.monotonic()
        proc = subprocess.run([sys.executable, "-m", "harness", "run",
                               "Fix mean in stats_local.py so it supports fractional results. Verify the fix."],
                              cwd=workspace, timeout=900)
        elapsed = time.monotonic() - start
        check = subprocess.run([sys.executable, "-c",
                                "from stats_local import mean; assert mean([1,2]) == 1.5 and mean([-2,1]) == -0.5"],
                               cwd=workspace, timeout=15)
        passed = proc.returncode == check.returncode == 0
        print(json.dumps(dict(trial=trial+1, seconds=round(elapsed,2), passed=passed)), flush=True)
        if passed:
            times.append(elapsed)
print(json.dumps(dict(passed=len(times), trials=3, median_success_seconds=statistics.median(times) if times else None)))
