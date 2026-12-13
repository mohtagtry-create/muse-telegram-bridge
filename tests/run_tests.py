#!/usr/bin/env python3
"""Run the muse-telegram-bridge test suite.

Usage: python3 tests/run_tests.py [-v]

The suite runs with BRIDGE_DIR pointed at a throwaway temp
directory, so test runs never write into a real bridge runtime
(the transport activity log, locks and markers all derive from
BRIDGE_DIR). Tests that need their own runtime set it per test.
"""
import os
import shutil
import sys
import tempfile
import unittest

if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    verbosity = 2 if "-v" in sys.argv else 1
    test_runtime = tempfile.mkdtemp(prefix="bridge-test-runtime-")
    os.environ["BRIDGE_DIR"] = test_runtime
    try:
        suite = unittest.defaultTestLoader.discover(
            here, pattern="test_*.py")
        result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    finally:
        shutil.rmtree(test_runtime, ignore_errors=True)
    sys.exit(0 if result.wasSuccessful() else 1)
