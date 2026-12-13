"""Tests for update.sh: the one-command update path.

A local bare repository stands in for GitHub: update.sh must
back up runtime/ (config + settings, language included),
fast-forward only, refuse loudly on a dirty tree or a diverged
history, and report the old and new versions.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *args):
    result = subprocess.run(
        ["git", "-c", "user.email=test@example.com",
         "-c", "user.name=Test"] + list(args),
        cwd=cwd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {result.stderr}")
    return result


class UpdateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        # Seed repo: just the files update.sh needs.
        self.seed = os.path.join(root, "seed")
        os.makedirs(self.seed)
        for name in ("update.sh", "VERSION"):
            shutil.copy(os.path.join(REPO, name),
                        os.path.join(self.seed, name))
        # A passing test suite the update can gate on; the
        # rollback test swaps in a failing one remotely.
        os.makedirs(os.path.join(self.seed, "tests"))
        with open(os.path.join(self.seed, "tests",
                               "run_tests.py"), "w") as f:
            f.write("import sys\nsys.exit(0)\n")
        _git(self.seed, "init", "-b", "main")
        _git(self.seed, "add", "-A")
        _git(self.seed, "commit", "-m", "seed")
        self.remote = os.path.join(root, "remote.git")
        _git(root, "clone", "--bare", self.seed, self.remote)
        self.install = os.path.join(root, "install")
        _git(root, "clone", self.remote, self.install)
        # An identity for the install clone, so a merge pull
        # COULD succeed there — the diverged-history test then
        # proves --ff-only (not a missing identity) is what
        # refuses the update.
        _git(self.install, "config", "user.email",
             "test@example.com")
        _git(self.install, "config", "user.name", "Test")
        # A runtime with a chosen language: the update must back
        # it up and leave it untouched.
        runtime = os.path.join(self.install, "runtime")
        os.makedirs(runtime)
        with open(os.path.join(runtime, "settings.json"), "w") as f:
            json.dump({"language": "en", "mode": "short",
                       "locked": False}, f)
        with open(os.path.join(runtime, "config.json"), "w") as f:
            json.dump({"chat_id": 111111111, "language": "en"}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def _advance_remote(self, version):
        with open(os.path.join(self.seed, "VERSION"), "w") as f:
            f.write(version + "\n")
        _git(self.seed, "add", "-A")
        _git(self.seed, "commit", "-m", f"version {version}")
        _git(self.seed, "push", self.remote, "main")

    def _run_update(self, *extra, skip_tests=True, no_restart=True):
        args = ["bash", os.path.join(self.install, "update.sh")]
        if skip_tests:
            args.append("--skip-tests")
        if no_restart:
            args.append("--no-restart")
        return subprocess.run(
            args + list(extra),
            cwd=self.install, capture_output=True, text=True,
            timeout=120)

    def _install_head(self):
        return _git(self.install, "rev-parse", "HEAD").stdout.strip()

    def _advance_remote_broken_tests(self, version):
        with open(os.path.join(self.seed, "VERSION"), "w") as f:
            f.write(version + "\n")
        with open(os.path.join(self.seed, "tests",
                               "run_tests.py"), "w") as f:
            f.write("import sys\nsys.exit(1)\n")
        _git(self.seed, "add", "-A")
        _git(self.seed, "commit", "-m", f"broken {version}")
        _git(self.seed, "push", self.remote, "main")

    def _write_state(self, pid, beat_at=1):
        with open(os.path.join(self.install, "runtime",
                               "poller-state.json"), "w") as f:
            json.dump({"pid": pid, "beat_at": beat_at}, f)

    def _write_fake_setup(self, fresh_heartbeat):
        """A stand-in setup.sh in the install clone (untracked,
        so the update's dirty-tree check ignores it). With
        fresh_heartbeat it rewrites poller-state.json the way a
        real poller start does; without, it changes nothing."""
        state = os.path.join(self.install, "runtime",
                             "poller-state.json")
        lines = ["#!/usr/bin/env bash"]
        if fresh_heartbeat:
            lines.append(
                "python3 -c \"import json,sys,time; "
                "json.dump({'pid': 424242, 'beat_at': "
                "time.time()+1000}, open(sys.argv[1],'w'))\" "
                f"\"{state}\"")
        lines.append("exit 0")
        with open(os.path.join(self.install, "setup.sh"),
                  "w") as f:
            f.write("\n".join(lines) + "\n")

    def _install_version(self):
        with open(os.path.join(self.install, "VERSION")) as f:
            return f.read().strip()


class TestUpdateHappyPath(UpdateCase):
    def test_fast_forward_backup_and_report(self):
        old = self._install_version()
        self._advance_remote("9.9.9")
        result = self._run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._install_version(), "9.9.9")
        self.assertIn(f"{old} -> 9.9.9", result.stdout)
        backups = glob.glob(os.path.join(
            self.install, "backups", "update-*", "runtime",
            "settings.json"))
        self.assertEqual(len(backups), 1)
        with open(backups[0]) as f:
            self.assertEqual(json.load(f)["language"], "en")
        # The live runtime itself is untouched by the update.
        with open(os.path.join(
                self.install, "runtime", "settings.json")) as f:
            self.assertEqual(json.load(f)["language"], "en")

    def test_already_up_to_date(self):
        result = self._run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Already up to date", result.stdout)


class TestUpdateRefusals(UpdateCase):
    def test_diverged_history_refused(self):
        # Diverge on a DIFFERENT file than the remote touches,
        # so a plain merge pull would succeed cleanly — only
        # --ff-only keeps this update refused.
        with open(os.path.join(self.install, "local.txt"), "w") as f:
            f.write("local work\n")
        _git(self.install, "add", "-A")
        _git(self.install, "commit", "-m", "local change")
        self._advance_remote("9.9.9")
        result = self._run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fast-forward", result.stderr)
        self.assertNotEqual(self._install_version(), "9.9.9")

    def test_dirty_tree_refused(self):
        with open(os.path.join(self.install, "VERSION"), "a") as f:
            f.write("dirty\n")
        result = self._run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uncommitted changes", result.stderr)


class TestUpdateRollback(UpdateCase):
    def test_failed_tests_roll_back_to_old_head(self):
        # Regression (Claude review B1): parts of the bridge
        # execute straight from the checkout (scan per hook
        # tick, keeper/watchdog per turn, the helper per call),
        # so "tests failed, poller not restarted" did NOT keep
        # the old version alive — the broken code was already
        # live. A failed suite must roll the checkout back to
        # the pre-update commit automatically.
        old_head = self._install_head()
        old_version = self._install_version()
        self._advance_remote_broken_tests("9.9.9")
        result = self._run_update(skip_tests=False, no_restart=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("roll", result.stderr.lower())
        self.assertEqual(self._install_head(), old_head)
        self.assertEqual(self._install_version(), old_version)


class TestUpdateRestart(UpdateCase):
    def test_stale_pid_is_never_killed(self):
        # Regression (Claude review B2): the pid in
        # poller-state.json can be stale and recycled by an
        # unrelated process. update.sh must verify via
        # /proc/<pid>/cmdline that it really is poller.py
        # before killing — here the pid belongs to a sleep.
        sleeper = subprocess.Popen(["sleep", "60"])
        try:
            self._write_state(sleeper.pid)
            self._write_fake_setup(fresh_heartbeat=True)
            result = self._run_update(no_restart=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Update complete", result.stdout)
            self.assertIsNone(sleeper.poll(),
                              "the unrelated process was killed")
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_restart_success_requires_fresh_heartbeat(self):
        # Regression (Claude review B2): setup.sh exiting 0 is
        # not proof the poller restarted. Without a fresher
        # heartbeat the update must fail, not print success.
        self._write_state("")
        self._write_fake_setup(fresh_heartbeat=False)
        result = self._run_update(no_restart=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Update complete", result.stdout)

    def test_real_poller_process_is_killed_and_verified(self):
        script = os.path.join(self.tmp.name, "poller.py")
        with open(script, "w") as f:
            f.write("import time\ntime.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, script])
        try:
            self._write_state(proc.pid)
            self._write_fake_setup(fresh_heartbeat=True)
            result = self._run_update(no_restart=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Update complete", result.stdout)
            self.assertIsNotNone(proc.wait(timeout=10),
                                 "the old poller kept running")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_stubborn_poller_fails_loudly(self):
        # A poller that ignores SIGTERM must produce a loud
        # failure — never a printed success over a still-running
        # old process.
        script = os.path.join(self.tmp.name, "poller.py")
        with open(script, "w") as f:
            f.write("import signal, time\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, script])
        try:
            # Give the child a moment to install its handler.
            time.sleep(1)
            self._write_state(proc.pid)
            self._write_fake_setup(fresh_heartbeat=True)
            result = self._run_update(no_restart=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Update complete", result.stdout)
            self.assertIsNone(proc.poll())
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
