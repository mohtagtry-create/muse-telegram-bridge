#!/usr/bin/env python3
"""Run the muse-telegram-bridge test suite.

Usage: python3 tests/run_tests.py [-v] [--shard I/N]

The suite runs with BRIDGE_DIR pointed at a throwaway temp
directory, so test runs never write into a real bridge runtime
(the transport activity log, locks and markers all derive from
BRIDGE_DIR). Tests that need their own runtime set it per test.

--shard I/N runs only the I-th of N deterministic slices (1-based),
so CI can run the slices on separate machines in parallel (the whole
suite takes a couple of minutes because several tests start real
subprocesses and wait on short timers). A slice is made of whole test
classes, so a class's set-up and its tests never get separated.
Do not run slices concurrently on ONE machine: several tests are
timing-sensitive.
"""
import os
import shutil
import sys
import tempfile
import unittest


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def parse_shard(spec):
    """'2/3' -> (2, 3); raises ValueError on anything else."""
    try:
        index_text, count_text = spec.split("/")
        index, count = int(index_text), int(count_text)
    except (ValueError, AttributeError):
        raise ValueError("shard must look like I/N, e.g. 1/3") from None
    if count < 1 or not 1 <= index <= count:
        raise ValueError("shard index must be within 1..N")
    return index, count


def shard_suite(suite, index, count):
    """The index-th (1-based) of `count` slices of `suite`. Classes are
    ordered by name and dealt round-robin, so the split is the same on
    every machine and every run."""
    groups = {}
    for test in _flatten(suite):
        key = (type(test).__module__, type(test).__qualname__)
        groups.setdefault(key, []).append(test)
    selected = unittest.TestSuite()
    for position, key in enumerate(sorted(groups)):
        if position % count == index - 1:
            selected.addTests(groups[key])
    return selected


def main(argv):
    verbosity = 2 if "-v" in argv else 1
    shard = None
    if "--shard" in argv:
        try:
            shard = parse_shard(argv[argv.index("--shard") + 1])
        except (IndexError, ValueError) as exc:
            print("run_tests: %s" % exc, file=sys.stderr)
            return 2
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    test_runtime = tempfile.mkdtemp(prefix="bridge-test-runtime-")
    os.environ["BRIDGE_DIR"] = test_runtime
    try:
        suite = unittest.defaultTestLoader.discover(
            here, pattern="test_*.py")
        if shard:
            suite = shard_suite(suite, *shard)
        result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    finally:
        shutil.rmtree(test_runtime, ignore_errors=True)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
