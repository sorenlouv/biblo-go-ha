"""Run the offline tests in several processes. Name files without .py to run only those."""
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest

HERE = Path(__file__).parent
JOBS = int(os.environ.get("JOBS") or os.cpu_count())
# Some files change the settings for themselves as soon as they are loaded.
ENV = dict(os.environ)
LIMIT = 120
# Recovery takes seconds of real time. Its small parts also start first.
SIZE = {"test_recovery_flow": 2, "test_recovery_freeze": 2}


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item.id()


def parts(name):
    tests = list(cases(unittest.defaultTestLoader.loadTestsFromName(name)))
    if not tests:
        return [[name + ".py"]]  # A script that runs its checks in order.
    if any("_FailedTest" in test for test in tests):
        return [["-m", "unittest", name]]
    # Small parts spread the work over the processors, but each part with a player starts a Firefox.
    return [["-m", "unittest", *part] for part in batched(tests, SIZE.get(name, 6))]


def run(part):
    try:
        done = subprocess.run([sys.executable, "-B", *part], cwd=HERE, env=ENV, text=True, timeout=LIMIT,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        print(f"{' '.join(part)}\nstill running after {LIMIT} s", flush=True)
        return True, 0
    if done.returncode:
        print(f"{' '.join(part)}\n{done.stdout}", flush=True)
    return bool(done.returncode), sum(map(int, re.findall(r"^Ran (\d+) test", done.stdout, re.M)))


def main():
    began = time.monotonic()
    sys.path.insert(0, str(HERE))
    names = sys.argv[1:] or sorted(path.stem for path in (*HERE.glob("test_*.py"), *HERE.glob("*_ui.py")))
    names.sort(key=lambda name: name not in SIZE)
    work = [part for name in names for part in parts(name)]
    with ThreadPoolExecutor(JOBS) as pool:
        # Files start in turn, so that the slow parts of one do not wait for each other.
        results = list(pool.map(run, work))
    failed = sum(wrong for wrong, _ in results)
    print(f"{sum(count for _, count in results)} tests and {sum(len(part) == 1 for part in work)} page scripts "
          f"in {time.monotonic() - began:.0f} s: " + (f"{failed} of {len(work)} parts FAILED" if failed else "all passed"))
    raise SystemExit(bool(failed))


if __name__ == "__main__":
    main()
