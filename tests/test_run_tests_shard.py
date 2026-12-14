"""The test runner's --shard option must partition the suite exactly."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_tests  # noqa: E402


class TestSharding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # a small but real suite: every test file except this one
        loader = unittest.TestLoader()
        cls.suite = unittest.TestSuite()
        for name in ("test_doctor", "test_bridge_common", "test_i18n"):
            cls.suite.addTests(loader.loadTestsFromName(name))
        cls.ids = sorted(t.id() for t in run_tests._flatten(cls.suite))

    def _ids(self, index, count):
        part = run_tests.shard_suite(self.suite, index, count)
        return sorted(t.id() for t in run_tests._flatten(part))

    def test_slices_partition_the_suite_exactly(self):
        for count in (1, 2, 3, 5):
            seen = []
            for index in range(1, count + 1):
                seen.extend(self._ids(index, count))
            self.assertEqual(sorted(seen), self.ids, count)
            self.assertEqual(len(seen), len(set(seen)), "overlap")

    def test_a_class_is_never_split(self):
        for index in (1, 2, 3):
            part = run_tests.shard_suite(self.suite, index, 3)
            classes = {(type(t).__module__, type(t).__qualname__)
                       for t in run_tests._flatten(part)}
            for mod, cls in classes:
                total = sum(
                    1 for t in run_tests._flatten(self.suite)
                    if (type(t).__module__, type(t).__qualname__)
                    == (mod, cls))
                got = sum(
                    1 for t in run_tests._flatten(part)
                    if (type(t).__module__, type(t).__qualname__)
                    == (mod, cls))
                self.assertEqual(got, total)

    def test_split_is_deterministic(self):
        self.assertEqual(self._ids(2, 3), self._ids(2, 3))

    def test_every_slice_gets_work_when_there_are_enough_classes(self):
        for index in (1, 2, 3):
            self.assertGreater(len(self._ids(index, 3)), 0)

    def test_parse_shard(self):
        self.assertEqual(run_tests.parse_shard("2/3"), (2, 3))
        for bad in ("0/3", "4/3", "a/b", "1", "1/0", "", "1/2/3"):
            with self.assertRaises(ValueError):
                run_tests.parse_shard(bad)

    def test_bad_shard_exits_with_usage_error(self):
        self.assertEqual(run_tests.main(["--shard", "9/3"]), 2)
        self.assertEqual(run_tests.main(["--shard"]), 2)


if __name__ == "__main__":
    unittest.main()
