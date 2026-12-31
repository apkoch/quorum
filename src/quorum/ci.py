"""The test gates: nothing goes to code review until the tests for its module pass, and nothing
goes to a human until the full suite does.

The suite had a few flaky tests, and rerunning everything on each flake wasted minutes. Now a
failure is rerun only when every failing test is on the known-flaky list, and then only those
tests, one at a time, up to max_reruns times each. Any other failure is real.

Failing tests are read from pytest's JUnit XML, so the command must be a pytest command that
names no test paths of its own (use testpaths), since a node id is appended for each rerun.
"""

import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class CiResult:
    passed: bool
    failed: list[str]  # node ids still failing
    output: str  # the tail of the last run's output
    reruns: dict[str, int] = field(default_factory=dict)  # flaky test → reruns it took
    empty: bool = False  # pytest found no tests to run


def node_id(case: ET.Element) -> str:
    """pytest's node id, rebuilt from an xunit1 testcase."""
    file = case.get("file") or ""
    if not file:
        return f"(collection) {case.get('classname', '')}::{case.get('name', '')}"
    module = file.removesuffix(".py").replace("/", ".")
    classname = case.get("classname", "")
    inner = classname[len(module) + 1 :] if classname.startswith(module + ".") else ""
    return "::".join([file, *([*inner.split(".")] if inner else []), case.get("name", "")])


def run_tests(
    cwd: Path, command: tuple[str, ...], only: tuple[str, ...] = ()
) -> tuple[int, list[str], str]:
    fd, name = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    report = Path(name)
    done = subprocess.run(
        [*command, f"--junitxml={report}", "-o", "junit_family=xunit1", *only],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    failed: list[str] = []
    if report.stat().st_size:
        for case in ET.parse(report).iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(node_id(case))
    report.unlink()
    return done.returncode, failed, (done.stdout + done.stderr)[-4000:]


def run_ci(
    cwd: Path,
    command: tuple[str, ...],
    flaky: frozenset[str],
    max_reruns: int,
    only: tuple[str, ...] = (),
) -> CiResult:
    """Run the tests under `only`, or the full suite if it's empty."""
    code, failed, output = run_tests(cwd, command, only)
    if code == 0:
        return CiResult(True, [], output)
    # No failing test with a non-zero exit is a collection or configuration error: real.
    if not failed or not set(failed) <= flaky:
        return CiResult(False, failed or ["(the test run itself failed)"], output, empty=code == 5)
    reruns: dict[str, int] = {}
    for test in failed:
        for attempt in range(1, max_reruns + 1):
            code, _, output = run_tests(cwd, command, (test,))
            if code == 0:
                reruns[test] = attempt
                break
        else:
            return CiResult(False, [test], output, reruns)
    return CiResult(True, [], output, reruns)
