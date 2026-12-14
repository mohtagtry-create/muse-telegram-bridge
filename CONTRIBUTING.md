# Contributing

Thanks for helping people connect Muse with Telegram. This is a small
community project; issues and pull requests are welcome.

## Before you open an issue

- **Never paste your bot token, your chat id's private context, or
  anything from `runtime/`** (it holds your messages). Redact logs.
  If you found a security problem, follow [SECURITY.md](SECURITY.md)
  instead of opening a public issue.
- Say which Muse setup you use, your Python version (3.10+; 3.12 is
  what CI runs), and whether the poller runs (`runtime/poller.log`,
  `hook.log`).

## Development

There are no third-party dependencies: Python 3.10+, `bash`, `flock`.

```bash
git clone https://github.com/mohtagtry-create/muse-telegram-bridge
cd muse-telegram-bridge
python3 tests/run_tests.py      # the whole suite, about 2.5 minutes
python3 tests/run_tests.py --shard 1/3   # one third (CI runs the 3 slices in parallel)
python3 -m unittest tests.test_fast_delivery   # one file, a few seconds
```

When something is wrong on a real install, `python3 bin/telegram.py doctor`
explains most causes (see the README); please paste its output (it holds no
token, chat id or message text) in a bug report.

Some tests start real subprocesses and wait on short timers (hook,
keeper, relay). Do not run two copies of the suite (or two slices) at
the same time on one machine.

## Pull requests

- Keep a change focused, and add or update tests next to it. A fix for
  a bug should come with a test that fails without the fix.
- Behaviour that changes defaults needs a `CHANGELOG.md` entry under
  `[Unreleased]`. Prefer new behaviour that is opt-in through an
  environment variable, with the old behaviour as the default.
- The security model is a hard constraint: owner-only, the token never
  in code, files or logs, and external content treated as data. A change
  that weakens one of those will not be merged.
- Worker prompts under `docs/` are tested for anchors
  (`tests/test_prompt_anchors.py`); if you edit them, run those tests.
- Run `bash -n poller/hook-script.sh setup.sh update.sh` after editing
  shell scripts.

## Benchmarks

`bench/` has runnable scripts (see `docs/performance-tuning.md`). If you
claim a speed-up, include the before/after output of the matching
script and say what it does not measure.
