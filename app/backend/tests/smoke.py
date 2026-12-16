"""Keep phased unittest runs, then cover modules not yet run in this job."""

import json
import os
from pathlib import Path
import sys
import unittest


class InventoryResult(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        self.run_ids[test.id()] = None

    def startTestRun(self):
        self.run_ids = {}

    def stopTestRun(self):
        # setUpClass and setUpModule skips do not call startTest.
        self.run_ids.update((case.id(), reason) for case, reason in self.skipped)
        with inventory_path().open("a", encoding="utf-8") as output:
            for case_id, reason in self.run_ids.items():
                print(json.dumps({"id": case_id, "skip": reason}), file=output)


def inventory_path():
    return Path(os.environ["RUNNER_TEMP"]) / "backend-tests.jsonl"


def covered_modules():
    with inventory_path().open(encoding="utf-8") as records:
        return {json.loads(line)["id"].removeprefix("tests.").split(".")[0] for line in records}


def main():
    remaining = sys.argv[1:] == ["--remaining"]
    if remaining:
        modules = {path.stem for path in Path(__file__).parent.glob("test_*.py")}
        names = [f"tests.{name}" for name in sorted(modules - covered_modules())]
        print(f"Running {len(names)} remaining modules out of {len(modules)}", flush=True)
        if not modules:
            sys.exit("No backend test modules discovered.")
        if not names:
            return
    else:
        names = sys.argv[1:]
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    if not suite.countTestCases():
        sys.exit(f"No tests found in {names}")
    result = unittest.TextTestRunner(resultclass=InventoryResult).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
    if result.skipped:
        for case, reason in result.skipped:
            print(f"Skipped {case.id()}: {reason}", file=sys.stderr)
        sys.exit("Backend smoke tests must run. Provide the missing dependency or fixture.")
    if remaining:
        missing = modules - covered_modules()
        if missing:
            sys.exit(f"No tests ran for {sorted(missing)}. Add a test or rename non-test helpers.")


if __name__ == "__main__":
    main()
