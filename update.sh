#!/usr/bin/env bash
# Update the Muse-Telegram bridge to the latest version.
#
#   bash update.sh [--skip-tests] [--no-restart]
#
# What it does, in order:
#   1. Backs up the whole runtime/ directory (config, settings —
#      including your bot language — state, inbox) to
#      backups/update-<timestamp>/.
#   2. Fast-forwards the checkout with git pull --ff-only. If a
#      fast-forward is impossible (diverged history, local
#      edits to tracked files, no network), it stops with a
#      clear message and changes nothing.
#   3. Runs the test suite (skip with --skip-tests). If the
#      tests fail, the checkout is rolled back to the
#      pre-update commit automatically: parts of the bridge
#      (scan_inbox.py on every hook tick, the keeper/watchdog
#      per turn, bin/telegram.py per call) execute straight
#      from this checkout, so merely "not restarting the
#      poller" would leave the broken code live.
#   4. Restarts the poller via setup.sh (skip with --no-restart)
#      and reports the version you were on and the one you are
#      on now. The old poller is killed only after /proc proves
#      the pid from the state file really is poller.py, and
#      success is claimed only when the heartbeat advances.
#
# Your runtime data is never touched by the update itself: code
# and runtime are separate, and the backup covers accidents.
set -uo pipefail
umask 077

BRIDGE_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME="$BRIDGE_DIR/runtime"
SKIP_TESTS=0
NO_RESTART=0
for arg in "$@"; do
  case "$arg" in
    --skip-tests) SKIP_TESTS=1 ;;
    --no-restart) NO_RESTART=1 ;;
    *) echo "update.sh: unknown option: $arg" >&2
       echo "Usage: bash update.sh [--skip-tests] [--no-restart]" >&2
       exit 2 ;;
  esac
done

cd "$BRIDGE_DIR"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "update.sh: $BRIDGE_DIR is not a git checkout — cannot update." >&2
  echo "Re-clone the repository, then copy your runtime/ directory back in." >&2
  exit 1
fi

OLD_VERSION="$(cat VERSION 2>/dev/null || echo unknown)"
OLD_HEAD="$(git rev-parse HEAD 2>/dev/null || echo '')"
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo main)"
echo "Updating the Muse-Telegram bridge (branch $BRANCH, current version $OLD_VERSION)..."

# 1. Backup the runtime (config + settings + state) before
# anything can change.
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$BRIDGE_DIR/backups/update-$STAMP"
if [ -d "$RUNTIME" ]; then
  mkdir -p "$BACKUP_DIR"
  cp -a "$RUNTIME" "$BACKUP_DIR/runtime"
  echo "Runtime backed up to $BACKUP_DIR/runtime"
else
  echo "No runtime/ directory yet — nothing to back up."
fi

# 2. Fast-forward only. Local edits to tracked files would be
# at risk in a pull, so refuse loudly instead of guessing.
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "update.sh: you have uncommitted changes to tracked files:" >&2
  git status --porcelain --untracked-files=no >&2
  echo "Commit or stash them first, then run update.sh again. Nothing was changed." >&2
  exit 1
fi
if ! git fetch origin; then
  echo "update.sh: git fetch failed (network?). Nothing was changed." >&2
  exit 1
fi
if ! git pull --ff-only origin "$BRANCH"; then
  echo "update.sh: a fast-forward update is not possible — your checkout" >&2
  echo "has diverged from origin/$BRANCH. Nothing was changed." >&2
  echo "Your runtime backup is at $BACKUP_DIR — ask Muse to help reconcile" >&2
  echo "the histories, or re-clone and copy runtime/ back in." >&2
  exit 1
fi

NEW_VERSION="$(cat VERSION 2>/dev/null || echo unknown)"
if [ "$OLD_VERSION" = "$NEW_VERSION" ]; then
  echo "Already up to date (version $NEW_VERSION)."
else
  echo "Updated: $OLD_VERSION -> $NEW_VERSION"
fi

# 3. Tests gate the update itself: if the new code fails its
# suite, the checkout rolls back to the pre-update commit at
# once. (Not restarting the poller would NOT be enough — the
# hook re-executes scan_inbox.py from this checkout on every
# tick, the poller spawns the keeper/watchdog fresh per turn,
# and bin/telegram.py runs per call, so pulled code is live
# code whether the poller restarts or not.) The tree was
# verified clean before the pull, so a hard reset only undoes
# the update; runtime/ is untracked and untouched. The reset
# is guarded: with no known pre-update commit it never runs
# (a bare `git reset --hard` would be a footgun).
if [ "$SKIP_TESTS" -eq 0 ]; then
  echo "Running the test suite..."
  if ! python3 tests/run_tests.py; then
    echo "update.sh: the test suite FAILED on the new code." >&2
    if [ -n "$OLD_HEAD" ]; then
      echo "Rolling the code back to $OLD_HEAD ..." >&2
      if git reset --hard "$OLD_HEAD"; then
        echo "Rolled back — the bridge is on the old code again (version $OLD_VERSION)." >&2
      else
        echo "update.sh: the automatic rollback FAILED. Roll back manually:" >&2
        echo "  git reset --hard $OLD_HEAD" >&2
      fi
    else
      echo "update.sh: the pre-update commit is unknown, so no automatic" >&2
      echo "rollback was attempted. Ask Muse to help roll back." >&2
    fi
    echo "(your runtime backup is at $BACKUP_DIR)" >&2
    exit 1
  fi
else
  echo "Test suite skipped (--skip-tests)."
fi

# 4. Restart the poller so the new code takes over. The poller
# runs from this checkout, so a restart is the whole "sync".
if [ "$NO_RESTART" -eq 1 ]; then
  echo "Poller restart skipped (--no-restart). Restart it with: bash setup.sh"
  exit 0
fi
if [ ! -f "$RUNTIME/config.json" ]; then
  echo "No runtime/config.json yet — run bash setup.sh to finish the install."
  exit 0
fi
# The state file's path travels to python as sys.argv, never
# interpolated into the code string (a quote in the path would
# break the read — and worse).
STATE_FILE="$RUNTIME/poller-state.json"
read_state_field() {
  python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ''))" \
    "$STATE_FILE" "$1" 2>/dev/null || echo ''
}
read_state_beat() {
  python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('beat_at', 0))" \
    "$STATE_FILE" 2>/dev/null || echo 0
}
poller_pid_is_bridge() {
  # True only when $1 is a live process whose cmdline really
  # runs poller.py. A pid from a state file can be stale and
  # recycled by a completely unrelated process; killing on
  # faith could take down anything (the hook script checks
  # /proc the same way before killing a hung poller).
  [ -n "$1" ] && kill -0 "$1" 2>/dev/null \
    && [ -r "/proc/$1/cmdline" ] \
    && tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null \
       | grep -q "poller.py"
}

PID="$(read_state_field pid)"
if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
  if poller_pid_is_bridge "$PID"; then
    echo "Restarting the poller (pid $PID)..."
    kill "$PID" 2>/dev/null || true
    # Wait on the identity check, not kill -0: a killed child
    # can linger as a zombie (kill -0 still succeeds on it)
    # until its parent reaps it, but a zombie's cmdline is
    # empty — it is no longer running poller.py, which is what
    # "still running" must mean here.
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      poller_pid_is_bridge "$PID" || break
      sleep 1
    done
    if poller_pid_is_bridge "$PID"; then
      echo "update.sh: the old poller (pid $PID) did not stop after" >&2
      echo "SIGTERM. The code is updated to $NEW_VERSION, but the OLD" >&2
      echo "poller is still running — the update is NOT complete." >&2
      echo "Stop it manually, then run: bash setup.sh" >&2
      exit 1
    fi
  else
    echo "update.sh: pid $PID in poller-state.json is not the poller"
    echo "(stale state, or the pid was recycled) — leaving it alone."
  fi
fi
OLD_BEAT="$(read_state_beat)"
if ! bash "$BRIDGE_DIR/setup.sh"; then
  echo "update.sh: the code is updated to $NEW_VERSION, but the poller" >&2
  echo "did not restart. Run bash setup.sh and check runtime/poller.log." >&2
  exit 1
fi
# Verify the restart really happened, the way setup.sh does:
# the heartbeat must become NEWER than it was before setup
# ran. setup.sh exiting 0 alone is not proof enough to print
# success over a possibly still-old poller.
RESTART_OK=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
  NEW_BEAT="$(read_state_beat)"
  if python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)" \
      "$NEW_BEAT" "$OLD_BEAT" 2>/dev/null; then
    RESTART_OK=1
    break
  fi
  sleep 1
done
if [ "$RESTART_OK" -eq 1 ]; then
  echo "Update complete — now on version $NEW_VERSION."
else
  echo "update.sh: setup ran, but the poller heartbeat did not advance," >&2
  echo "so the restart could NOT be verified. Check runtime/poller.log." >&2
  exit 1
fi
