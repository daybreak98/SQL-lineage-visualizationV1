"""Run every script suite in a separate process, including the original CLI scenarios."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import subprocess
import sys


def run(path):
    return path, subprocess.run([sys.executable, "-B", str(path)], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=2)
    jobs = parser.parse_args().jobs
    suites = sorted(Path(__file__).resolve().parent.glob("test_*.py"))
    if jobs < 1 or not suites or not __debug__:
        parser.error("Use an unoptimized Python interpreter, at least one suite and --jobs >= 1")
    failed = []
    with ThreadPoolExecutor(max_workers=jobs) as workers:
        for path, result in workers.map(run, suites):
            print(f"--- {path.name} ---\n{result.stdout}", flush=True)
            if result.returncode:
                failed.append(path.name)
    print(f"{len(suites)-len(failed)}/{len(suites)} suites passed", *failed)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
