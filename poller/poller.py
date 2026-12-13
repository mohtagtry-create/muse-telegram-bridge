#!/usr/bin/env python3
"""Lightweight Telegram poller for the Muse-Telegram bridge.

Long-polls getUpdates forever and appends each new update from the
owner as one JSON line to inbox.jsonl. A hook watches the inbox and
wakes the agent when a new message arrives. This process uses no
agent turns; an agent is woken only when there is a real message to
answer.

Layout (all under --runtime-dir unless a path is given explicitly):
  config.json       read-only owner config (chat_id) — the single
                    source of truth for who the owner is
  state.json        the poll offset only ({"offset": N})
  inbox.jsonl       claimed updates from the owner
  poller-state.json heartbeat (epoch timestamps, pid, cycles, errors)
  poller.lock       single-instance lock (flock)
  handled.txt       messages the agent has replied to

Reliability rules (see the code review):
- The offset lives in memory; state.json is only persistence. It is
  loaded once at startup and never re-read, so a corrupt file can
  never wipe the offset mid-run. A corrupt state or config at
  startup fails loudly (exit 1) instead of silently defaulting.
- The whole loop body is wrapped in try/except: no single bad
  update, bad offset, or failed write can kill the poller.
- Update-id epoch handling is defensive and unconfirmed
  against real Telegram behaviour. After more than seven days
  without updates, a stale stored offset is dropped once so a
  lower-id epoch could be seen; if Telegram never returns such
  updates, the path simply never activates.
- Only the owner's updates are written to the inbox (strangers
  still advance the offset, so Telegram does not resend them), and
  the inbox is compacted against the hook's seen marker.
- Signalling (read receipt, typing keeper, watchdog) runs in a
  daemon thread so a slow reaction can never stall the poll loop,
  and updates at or below the seen marker are not signalled again.
- Telegram 429 answers are honoured via retry_after; 409 (another
  poller) backs off instead of crashing.
- The heartbeat is written at once at startup and then by a
  separate thread every few seconds — but only until the main
  loop's progress deadline (set before every blocking wait, plus
  a grace period). A bounded wait (a long poll, a 429 backoff)
  keeps beating; a main loop stuck past its deadline goes stale,
  so the hook can kill and restart it instead of trusting a
  live-looking heartbeat forever.
- A keeper and a watchdog are started per message, not per chat,
  on purpose: a per-chat keeper would need to know when ALL of
  the chat's messages are handled, which means consulting the
  hook's pending state — a coupling that adds failure modes for
  the price of one short-lived process per message. Each keeper
  exits as soon as its own message is handled.

Usage:
  poller.py --config config.json --state state.json \
            --inbox inbox.jsonl --log poller.log \
            --runtime-dir runtime [--seen seen.json] [--chat-id N]
"""

import argparse
import datetime
import fcntl
import html
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "bin"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge_common  # noqa: E402
import fast_lane  # noqa: E402
import telegram  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_ROTATE_BYTES = 5 * 1024 * 1024

_stop = threading.Event()
_in_poll = threading.Event()
_heartbeat_lock = threading.Lock()


def _handle_signal(signum, _frame):
    # A signal arriving while getUpdates is blocked must end the
    # poll at once: just setting the stop flag leaves the process
    # alive until the (up to 60 s) read returns, so the hook's
    # 5-second kill window is missed and systemd-style stops hang.
    # SystemExit is a BaseException, so it passes straight through
    # the loop's `except Exception` guards.
    _stop.set()
    if _in_poll.is_set():
        raise SystemExit(0)


def log_line(log_path, text):
    """Append one timestamped line, rotating the log past 5 MB.
    (Exceptions arriving here are already token-redacted by
    telegram.call, so no secret can leak through a log line.)"""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        try:
            if (os.path.exists(log_path)
                    and os.path.getsize(log_path) > LOG_ROTATE_BYTES):
                os.replace(log_path, log_path + ".1")
        except OSError:
            pass
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {text}\n")
    except OSError:
        pass


def load_owner_id(config_path, override=None):
    """Read the owner chat id from config (or the --chat-id
    override). Returns the id, or None when it is missing or
    invalid. Never defaults to 0. Validation is shared with the
    hook and setup.sh via bridge_common.parse_chat_id, so a
    digit string ("12345") is valid everywhere or nowhere."""
    if override is not None:
        return bridge_common.parse_chat_id(override)
    config = bridge_common.load_json_file(config_path)
    if not config:
        return None
    return bridge_common.parse_chat_id(config.get("chat_id"))


def load_offset(state_path):
    """Read the poll offset. Returns an int, or None when the
    state file is missing or corrupt. Never defaults to 0."""
    state = bridge_common.load_json_file(state_path)
    if state is None:
        return None
    return bridge_common.parse_offset(state.get("offset"))


def save_offset(state_path, offset, log_path):
    """Persist the offset atomically (offset only; the config
    holds the chat id). Returns True on success, False on
    failure — a failed save is logged, never raised."""
    try:
        bridge_common.atomic_write_json(state_path, {"offset": offset})
        return True
    except OSError as exc:
        log_line(log_path, f"cannot save offset {offset}: {exc}")
        return False


def write_heartbeat(state_file, info):
    with _heartbeat_lock:
        snapshot = dict(info)
    try:
        # No fsync: the heartbeat is rewritten every few seconds
        # and a lost newest version only makes it look slightly
        # older. An fsync here sat on the claim path (twice per
        # poll cycle) for no safety benefit.
        bridge_common.atomic_write_json(state_file, snapshot,
                                        durable=False)
    except OSError:
        pass


def _set_progress_deadline(info, seconds):
    """The main loop promises progress within `seconds`: the
    heartbeat thread only refreshes beat_at until then. A bounded
    wait (a 10 s long poll, a 429 backoff) sets a deadline past
    its end, so a healthy poller keeps beating; a main loop stuck
    past its deadline stops beating and goes stale, so the hook
    can kill and restart it instead of trusting a live-looking
    heartbeat forever (review item D)."""
    with _heartbeat_lock:
        info["progress_deadline"] = time.time() + seconds


def heartbeat_loop(state_file, info, interval):
    """Keep the heartbeat fresh from a background thread, but
    only until the main loop's progress deadline: beating past
    it would hide a hung poller from the hook's stale check."""
    while not _stop.wait(interval):
        now = time.time()
        with _heartbeat_lock:
            deadline = info.get("progress_deadline", float("inf"))
            if now <= deadline:
                info["beat_at"] = now
        write_heartbeat(state_file, info)


def read_seen_state(seen_path):
    """The hook's seen state: (last_update_id, recent_ids,
    epoch_boundary_at). Missing/corrupt markers return
    (None, set(), None). Legacy markers with only
    last_update_id use the file mtime as the epoch boundary,
    matching scan_inbox, so compaction and signalling judge
    fresh lower-id lines the same way the scan does."""
    if not seen_path:
        return None, set(), None
    seen = bridge_common.load_json_file(seen_path)
    if seen is None:
        return None, set(), None
    value = bridge_common.parse_offset(seen.get("last_update_id"))
    if value is None:
        return None, set(), None
    recent = set()
    raw = seen.get("recent_update_ids")
    if isinstance(raw, list):
        for item in raw:
            parsed = bridge_common.parse_offset(item)
            if parsed is not None:
                recent.add(parsed)
    boundary = bridge_common.parse_timestamp(
        seen.get("epoch_boundary_at"))
    if boundary is None:
        try:
            boundary = os.path.getmtime(seen_path)
        except OSError:
            boundary = None
    return value, recent, boundary


def read_seen(seen_path):
    """Read the hook's seen marker. Returns the last confirmed
    update id, or None when the file is missing or corrupt."""
    return read_seen_state(seen_path)[0]


def read_seen_recent_ids(seen_path):
    """The recent update ids from the seen marker (epoch-reset
    state), as a set. Empty for legacy/corrupt markers. The
    signal loop uses it to avoid re-firing receipts for updates
    the scan already processed, without suppressing a fresh
    epoch-reset update below the marker."""
    return read_seen_state(seen_path)[1]


def compact_inbox(inbox_path, seen_id, log_path, recent_ids=None,
                  epoch_boundary_at=None, now=None):
    """Drop inbox lines at or below the seen marker (already
    delivered), keeping the file bounded. Atomic replace, so a
    concurrent reader sees either the old or the new file, never
    a mix. Only runs when the inbox is large. Lines are handled
    as bytes: a truncated UTF-8 byte must never make compaction
    (or the scan) fail on the whole file (review item A).

    Epoch consistency: a fresh lower-id line that the scan would
    still deliver as an epoch reset (received after the epoch
    boundary, within the recovery age, and not already in
    recent_ids) is preserved even though its id is at or below
    the marker. Compaction must not delete it before the scan
    has had a chance to handle it."""
    lines = bridge_common.read_inbox_lines(inbox_path)
    if len(lines) <= bridge_common.MAX_INBOX_LINES:
        return
    if seen_id is None:
        keep = lines[-bridge_common.MAX_INBOX_LINES // 2:]
    else:
        recent = set(recent_ids or ())
        now = time.time() if now is None else now
        recover_cutoff = now - bridge_common.MAX_MESSAGE_AGE_SECS
        keep = []
        for raw in lines:
            try:
                parsed = json.loads(
                    bridge_common.decode_inbox_line(raw))
            except (ValueError, RecursionError):
                # Invalid or deeply nested line: drop it during
                # compaction instead of failing compaction (and
                # retrying it) forever.
                continue
            if not isinstance(parsed, dict):
                continue
            uid = parsed.get("update_id")
            if not isinstance(uid, int) or isinstance(uid, bool):
                continue
            if uid > seen_id:
                keep.append(raw)
                continue
            if uid in recent or epoch_boundary_at is None:
                continue
            received = bridge_common.parse_timestamp(
                parsed.get("received_at"))
            if received is not None \
                    and received > epoch_boundary_at \
                    and received >= recover_cutoff:
                keep.append(raw)
    tmp_path = inbox_path + ".tmp.%d" % os.getpid()
    try:
        with open(tmp_path, "wb") as f:
            for raw in keep:
                f.write(raw + b"\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, inbox_path)
        log_line(log_path,
                 f"inbox compacted: {len(lines)} -> {len(keep)} lines")
    except OSError as exc:
        log_line(log_path, f"inbox compaction failed: {exc}")
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def run_maintenance(inbox_path, seen_path, handled_path, runtime_dir,
                    log_path):
    """One maintenance pass: compact the inbox, prune handled.txt,
    clean up stale lock files. Called from the poll loop after
    20 non-empty cycles OR every 10 minutes — including on empty
    cycles, so a quiet bridge still gets it (the old code put
    this after the empty-cycle `continue` and it never ran)."""
    seen_id, recent_ids, epoch_boundary_at = read_seen_state(seen_path)
    compact_inbox(inbox_path, seen_id, log_path,
                  recent_ids=recent_ids,
                  epoch_boundary_at=epoch_boundary_at)
    prune_handled(handled_path, log_path)
    _prune_draft_sidecars(runtime_dir)
    bridge_common.cleanup_stale_locks(
        os.path.join(runtime_dir, "locks"))


def prune_handled(handled_path, log_path):
    """Keep handled.txt bounded (last MAX_HANDLED_LINES entries).
    Old entries are long handled; the hook only consults recent
    ones, so pruning is safe.

    The replace runs under the same flock every append takes
    (bridge_common.append_handled), so a concurrent append can
    never be lost by the rewrite."""
    import fcntl

    try:
        with open(handled_path, encoding="utf-8",
                  errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return
    if len(lines) <= bridge_common.MAX_HANDLED_LINES * 2:
        return
    lock_path = handled_path + ".lock"
    try:
        lock_file = open(lock_path, "a", encoding="utf-8")
    except OSError:
        return
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        # Re-read under the lock: an append may have landed since
        # the first read, and it must survive the replace.
        try:
            with open(handled_path, encoding="utf-8",
                      errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return
        keep = lines[-bridge_common.MAX_HANDLED_LINES:]
        tmp_path = handled_path + ".tmp.%d" % os.getpid()
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.writelines(keep)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, handled_path)
        except OSError as exc:
            log_line(log_path, f"handled prune failed: {exc}")
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    finally:
        lock_file.close()


def append_inbox(inbox_path, updates):
    """Append updates to the inbox, one JSON line each. Returns
    True on success, False on failure — and a failed write never
    leaves a partial line behind: the file is truncated back to
    its pre-write size, and a previous write that ended without
    a newline is repaired first, so the retry cannot glue two
    updates into one invalid JSON line.

    Binary mode on purpose (review item A): checking the last
    byte in text mode reads one CHARACTER, and a file ending
    mid-way through a multi-byte (e.g. Persian) character raises
    UnicodeDecodeError — which is not an OSError, so the old
    code logged it, never advanced the offset, and retried the
    same update forever. In binary mode the last byte is just
    compared to b"\\n", and no decode ever happens here."""
    # Stamp each claimed update with its arrival time. The scan
    # judges freshness by received_at (callbacks included), so
    # an old tap can no longer hide behind its button message's
    # date when the seen marker is lost (item B).
    received_at = time.time()
    stamped = []
    for upd in updates:
        if isinstance(upd, dict):
            copy = dict(upd)
            if bridge_common.parse_timestamp(
                    copy.get("received_at")) is None:
                copy["received_at"] = received_at
            stamped.append(copy)
        else:
            stamped.append(upd)
    lines = [(json.dumps(upd, ensure_ascii=False) + "\n").encode("utf-8")
             for upd in stamped]
    try:
        with open(inbox_path, "ab+") as f:
            f.seek(0, os.SEEK_END)
            size_before = f.tell()
            try:
                if size_before > 0:
                    f.seek(size_before - 1)
                    if f.read(1) != b"\n":
                        f.seek(size_before)
                        f.write(b"\n")
                        f.flush()
                for line in lines:
                    f.write(line)
                f.flush()
                os.fsync(f.fileno())
            except OSError:
                # Roll back to the pre-write size: a partial line
                # would corrupt the next scan and lose an update.
                try:
                    f.flush()
                except OSError:
                    pass
                try:
                    os.ftruncate(f.fileno(), size_before)
                except OSError:
                    pass
                return False
    except OSError:
        return False
    return True


def start_detached(script, chat_id, key, runtime_dir, log_path):
    """Start a keeper/watchdog detached. Options come before a
    "--" separator and the positionals after it: in group mode
    the chat id is negative and the key looks like
    "-100...:7", which argparse would otherwise treat as an
    unknown option and exit rc=2 (hidden by DEVNULL stderr).
    Returns the Popen object, or None when the spawn failed."""
    try:
        return subprocess.Popen(
            [sys.executable, os.path.join(SCRIPT_DIR, script),
             "--runtime-dir", runtime_dir, "--", str(chat_id), key],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception as exc:  # noqa: BLE001 - best-effort spawn
        log_line(log_path, f"cannot start {script} for {key}: {exc}")
        return None


# NOTE: Telegram's AI Actions custom emoji were tried in the
# thinking draft and removed the same day: in some clients the
# <tg-emoji> renders as a broken empty outline in draft
# previews, which looks worse than clean text. Keep the
# thinking draft plain text.

# The thinking draft IS these status lines, cycled by elapsed
# time, instead of a generic "thinking" line. Plain paragraph
# on purpose: the <tg-thinking> block renders as a broken
# empty cloud outline in some clients. The worker replaces
# the line with real progress/answer text once it takes over.
# The shipped defaults are Persian (the project is
# Persian-first); override them with the "thinking_lines"
# key in config.json — a list of [after_seconds, text] pairs.
THINKING_LINES = (
    (0, "پیامت رو خوندم، دارم روش کار می‌کنم"),
    (10, "دارم جواب رو آماده می‌کنم"),
    (30, "یکم طول کشید، هنوز دارم روش کار می‌کنم"),
)


_thinking_override = False


def _apply_thinking_lines(config):
    """Apply the optional config.json "thinking_lines" override.

    Expected shape: [[after_seconds, "text"], ...]. Returns True
    when a valid override replaced THINKING_LINES; any malformed
    value is ignored (returns False) so a config typo can never
    break the thinking draft. A config override wins over the
    locale's lines (it is the owner's explicit per-bot choice)."""
    global THINKING_LINES, _thinking_override
    raw = (config or {}).get("thinking_lines")
    if not raw:
        return False
    lines = []
    try:
        for after, text in raw:
            lines.append((float(after), str(text)))
    except (TypeError, ValueError):
        return False
    if not lines or any(not text for _, text in lines):
        return False
    lines.sort(key=lambda pair: pair[0])
    THINKING_LINES = tuple(lines)
    _thinking_override = True
    return True


def _active_thinking_lines(runtime_dir=None):
    """The thinking lines for the next message: the config
    override when one was applied, else the active language's
    locale lines (read dynamically, so /language localizes the
    very next thinking draft), else the shipped defaults."""
    if _thinking_override:
        return THINKING_LINES
    if runtime_dir:
        lines = bridge_common.locale_thinking_lines(
            runtime_dir=runtime_dir)
        if lines:
            return lines
    return THINKING_LINES


def _thinking_html(dots, elapsed=0, lines=None):
    lines = lines or THINKING_LINES
    line = lines[0][1]
    for limit, text in lines:
        if elapsed >= limit:
            line = text
    return f"<p>{line}{dots}</p>"
_placeholders_lock = threading.Lock()


def _record_placeholder(runtime_dir, key, placeholder_id, log_path):
    """Remember which bot message is the thinking placeholder
    for an owner message, so the scan can hand its id to the
    worker, which edits it into the final answer. Best-effort:
    a lost record only means the worker sends its own
    placeholder."""
    path = os.path.join(runtime_dir, "placeholders.json")
    with _placeholders_lock:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except Exception:  # noqa: BLE001 - missing/corrupt = empty
            data = {}
        data[key] = placeholder_id
        while len(data) > 200:
            data.pop(next(iter(data)))
        try:
            tmp = path + ".tmp.%d" % os.getpid()
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001 - best-effort record
            log_line(log_path,
                     f"placeholder record failed for {key}: {exc}")


_THINKING_FRAMES = (".", "..", "...")


def _ack_or_handled(runtime_dir, key):
    """True once the worker acked or handled this message: it
    owns the draft from then on, so the animator must stop."""
    for name in ("handled.txt.ack", "handled.txt"):
        try:
            with open(os.path.join(runtime_dir, name),
                      encoding="utf-8") as f:
                for line in f:
                    if line.split(" ", 1)[0].strip() == key:
                        return True
        except OSError:
            continue
    return False


def _handled_only(runtime_dir, key):
    """True once the worker marked this message handled (its
    final answer is already sent)."""
    try:
        with open(os.path.join(runtime_dir, "handled.txt"),
                  encoding="utf-8") as f:
            for line in f:
                if line.split(" ", 1)[0].strip() == key:
                    return True
    except OSError:
        pass
    return False


def _entry_ts(entry):
    """An activity-log entry's timestamp as an epoch float.
    New entries carry epoch floats; legacy entries carry
    "%Y-%m-%dT%H:%M:%S%z" strings. Anything else is None."""
    ts = entry.get("ts")
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            return datetime.datetime.strptime(
                ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except ValueError:
            return None
    return None


def _read_draft_log_entries(runtime_dir, tail_bytes=128 * 1024):
    """Read the tail of the activity log
    (runtime/draft-updates.jsonl) as a list of dicts. Only the
    tail is read (seek from the end), never the whole file.
    Bytes-level and fully tolerant (finding 6): invalid UTF-8
    is replaced per line, malformed JSON is skipped, and
    non-dict JSON values are dropped — a bad line can never
    crash the animator."""
    path = os.path.join(runtime_dir, "draft-updates.jsonl")
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()  # drop the partial first line
            raw = f.read()
    except OSError:
        return []
    entries = []
    for line in raw.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _draft_log_state(runtime_dir, chat_id, draft_id, started):
    """Read the activity log and report this draft's
    coordination state:
      ("finalized", ts) — a sendRichMessage whose log entry
                          carries finalizes == this draft_id
                          landed: THIS turn's answer is out.
                          An unrelated send in the same chat no
                          longer counts (finding 1).
      ("foreign", ts)   — the worker wrote its own content into
                          the draft (a draft entry without the
                          animator's "own" flag — text is never
                          matched, finding 5); it owns the draft
                          now. ts is the newest write.
      ("own", ts)       — only animator status frames so far;
                          ts is the newest write to the draft.
      ("none", None)    — no entries for this draft yet.

    Scoping is by draft id / finalizes tag, not by timestamp:
    draft ids are message ids (unique per turn), and the
    poller's initial draft frame is written a few milliseconds
    BEFORE this animator's `started`, so a ts >= started filter
    would blind the state machine to its own first frame. The
    `started` argument is kept for signature compatibility.
    """
    finalized_ts = None
    last_ts = None
    saw_foreign = False
    saw_own = False
    for entry in _read_draft_log_entries(runtime_dir):
        if str(entry.get("chat_id")) != str(chat_id):
            continue
        ts = _entry_ts(entry)
        if ts is None:
            continue
        method = entry.get("method")
        if method == "sendRichMessage" \
                and entry.get("finalizes") == draft_id:
            finalized_ts = ts
        elif method == "sendRichMessageDraft" \
                and entry.get("draft_id") == draft_id:
            last_ts = ts if last_ts is None else max(last_ts, ts)
            if entry.get("own") is True:
                saw_own = True
            else:
                saw_foreign = True
    if finalized_ts is not None:
        return ("finalized", finalized_ts)
    if saw_foreign:
        return ("foreign", last_ts)
    if saw_own:
        return ("own", last_ts)
    return ("none", None)


def _read_draft_sidecar(runtime_dir, draft_id):
    """The worker's last full draft text for this draft, as a
    rich_message dict (mirrored by the helper on every
    send_rich_draft to runtime/draft-last-<draft_id>.html plus a
    .json meta sibling), or None when no mirror exists. The
    guard phase re-sends this exact content, so the preview the
    owner sees never regresses to a status line (finding 3)."""
    base = os.path.join(runtime_dir, "draft-last-%s" % draft_id)
    try:
        with open(base + ".html", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return None
    if not content.strip():
        return None
    meta = {}
    try:
        with open(base + ".json", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            meta = loaded
    except Exception:  # noqa: BLE001 - meta is optional
        meta = {}
    rich = {"markdown" if meta.get("markdown") else "html": content}
    if meta.get("rtl", True):
        rich["is_rtl"] = True
    return rich


def _cleanup_draft_sidecar(runtime_dir, draft_id):
    for suffix in (".html", ".json"):
        try:
            os.unlink(os.path.join(
                runtime_dir, "draft-last-%s%s" % (draft_id, suffix)))
        except OSError:
            pass


def _prune_draft_sidecars(runtime_dir, now=None):
    """Drop sidecar mirrors older than a day (an animator that
    died before its cleanup must not leave them forever)."""
    now = time.time() if now is None else now
    try:
        names = os.listdir(runtime_dir)
    except OSError:
        return
    for name in names:
        if not name.startswith("draft-last-"):
            continue
        path = os.path.join(runtime_dir, name)
        try:
            if now - os.path.getmtime(path) > 86400:
                os.unlink(path)
        except OSError:
            pass


_active_animators = 0
_active_animators_lock = threading.Lock()


def _animator_enter():
    global _active_animators
    with _active_animators_lock:
        _active_animators += 1


def _animator_exit():
    global _active_animators
    with _active_animators_lock:
        _active_animators = max(0, _active_animators - 1)


def _phase_a_interval():
    """Phase-A frame interval: ~1.5s, lengthened by the number
    of animators currently running for this poller, so several
    messages in flight do not crowd out the worker's sends
    against the chat's rate budget (finding 9)."""
    with _active_animators_lock:
        count = max(1, _active_animators)
    return 1.5 * count


# Phase B (keepalive/guard): a frame goes out once the draft
# has been silent this long. The preview dies at 30s from the
# last write; 18s with a 2.5s poll leaves real margin (finding
# 7 — the old 25s/5s pair left almost none).
_KEEPALIVE_AFTER_SECS = 18
_KEEPALIVE_POLL_SECS = 2.5
_PHASE_A_CAP_SECS = 90
_ANIMATOR_CAP_SECS = 600


def _animator_send_frame(chat_id, draft_id, runtime_dir, started,
                         guarding, status_html):
    """Send one animator frame under the shared coordination
    lock, re-checking the log state first (finding 2): a worker
    write that landed after the caller's own check must never
    be overwritten. In guard mode the frame re-sends the
    worker's mirrored draft text; otherwise it is a status
    frame. Returns "sent", "skip" (state changed / still
    fresh), or "finalized". Raises whatever the send raised."""
    with telegram.draft_coordination_lock(runtime_dir):
        state, last_ts = _draft_log_state(
            runtime_dir, chat_id, draft_id, started)
        if state == "finalized":
            return "finalized"
        if state == "foreign" and not guarding:
            return "skip"
        if guarding and last_ts is not None \
                and time.time() - last_ts < _KEEPALIVE_AFTER_SECS:
            return "skip"
        rich = _read_draft_sidecar(runtime_dir, draft_id) \
            if guarding else None
        if rich is None:
            rich = {"html": status_html, "is_rtl": True}
        with telegram.log_own_frames():
            telegram.call("sendRichMessageDraft", {
                "chat_id": chat_id,
                "draft_id": draft_id,
                "rich_message": rich,
            }, timeout=10)
        return "sent"


def _animate_thinking(chat_id, draft_id, runtime_dir, log_path):
    """Phase A: cycle the dots of the thinking draft (., ..,
    ...) every ~1.5s until the worker acks, so the bubble
    visibly breathes while the worker wakes. Phase B
    (keepalive, after the ack): the worker owns the draft, but
    one long silent stretch (a big tool call) can outlive the
    draft's 30-second preview life and the bubble would vanish
    mid-work — so whenever the activity log shows no write to
    this draft for 18 seconds, send one frame to keep the
    preview alive. Once the worker has written its own content
    the animator does NOT leave (finding 3): it switches to
    guard mode and re-sends the worker's mirrored draft text
    instead of a status line. Both phases run the same
    log-state check, so a worker write that lands before its
    ack is never overwritten by status dots (finding 8). The
    animator stops when the turn's final send lands (tagged
    with this draft id), the message is handled, or a
    600-second cap is hit (the typing keeper's budget). The
    loop body is fully guarded: a malformed log line or any
    other error is logged and the loop continues — the thread
    never dies silently (finding 6). Two failed sends in a row
    stop it; a Telegram retry_after is honoured as a pause
    (finding 9)."""
    key = f"{chat_id}:{draft_id}"
    started = time.time()
    frame = 0
    failures = 0
    acked = False
    guarding = False
    _animator_enter()
    try:
        while True:
            try:
                if _handled_only(runtime_dir, key):
                    return
                now = time.time()
                if now > started + _ANIMATOR_CAP_SECS:
                    return
                if not acked:
                    if _ack_or_handled(runtime_dir, key):
                        acked = True
                        continue
                    if now > started + _PHASE_A_CAP_SECS:
                        # Finding 8: never vanish silently — a
                        # slow or dead wake leaves a trace.
                        log_line(
                            log_path,
                            f"thinking animation gave up for {key}: "
                            "no ack within 90s and message not "
                            "handled")
                        return
                state, last_ts = _draft_log_state(
                    runtime_dir, chat_id, draft_id, started)
                if state == "finalized":
                    return
                if state == "foreign":
                    # The worker owns the draft (it may have
                    # written before its ack): guard it, never
                    # overwrite it with status dots.
                    guarding = True
                    acked = True
                if not acked:
                    # Phase A: breathe on the phase-A cadence.
                    time.sleep(_phase_a_interval())
                    if _handled_only(runtime_dir, key):
                        return
                    dots = _THINKING_FRAMES[
                        frame % len(_THINKING_FRAMES)]
                    frame += 1
                    status = _thinking_html(
                        dots, time.time() - started,
                        lines=_active_thinking_lines(runtime_dir))
                    outcome = _animator_send_frame(
                        chat_id, draft_id, runtime_dir, started,
                        guarding=False, status_html=status)
                    if outcome == "finalized":
                        return
                    failures = 0
                    continue
                # Phase B / guard: send only once the draft has
                # been silent past the keepalive threshold.
                if last_ts is not None \
                        and time.time() - last_ts < _KEEPALIVE_AFTER_SECS:
                    time.sleep(_KEEPALIVE_POLL_SECS)
                    continue
                dots = _THINKING_FRAMES[frame % len(_THINKING_FRAMES)]
                frame += 1
                status = _thinking_html(
                    dots, time.time() - started,
                    lines=_active_thinking_lines(runtime_dir))
                outcome = _animator_send_frame(
                    chat_id, draft_id, runtime_dir, started,
                    guarding=guarding, status_html=status)
                if outcome == "finalized":
                    return
                failures = 0
                time.sleep(_KEEPALIVE_POLL_SECS)
            except Exception as exc:  # noqa: BLE001 - never die silently
                retry_after = telegram.http_retry_after(exc)
                if retry_after is not None:
                    # Finding 9: honour Telegram's pause.
                    failures = 0
                    time.sleep(min(max(retry_after, 1), 30))
                    continue
                failures += 1
                if failures >= 2:
                    log_line(log_path,
                             f"thinking animation stopped for {key}: "
                             f"{exc}")
                    return
                log_line(log_path,
                         f"thinking animator error for {key}: {exc}")
                time.sleep(2)
    finally:
        _animator_exit()
        _cleanup_draft_sidecar(runtime_dir, draft_id)


def _handled_keys(handled_path):
    try:
        with open(handled_path, encoding="utf-8",
                  errors="replace") as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def _payload_key(payload):
    """The handled key for a classified payload (mirrors
    scan_inbox.handled_key): 'chat:message' for messages,
    'chat:cb:<id>' for callbacks, None otherwise."""
    if not isinstance(payload, dict):
        return None
    chat_id = payload.get("chat_id")
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return None
    if payload.get("kind") == "callback":
        cb_id = payload.get("callback_query_id")
        return f"{chat_id}:cb:{cb_id}" if cb_id else None
    message_id = payload.get("message_id")
    if isinstance(message_id, int) and not isinstance(message_id, bool) \
            and message_id:
        return f"{chat_id}:{message_id}"
    return None


def _key_message_id(key):
    try:
        return int(str(key).rsplit(":", 1)[1])
    except (ValueError, IndexError):
        return None


def _unhandled_inbox_keys(inbox_path, handled, chat_id, stop_key,
                          stop_mid, allow_groups=False):
    """Keys of owner turns still sitting in the inbox: not
    handled, not the stop command itself, and older than it."""
    keys = set()
    for raw in bridge_common.read_inbox_lines(inbox_path):
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            upd = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, other = bridge_common.classify(
            upd, chat_id, allow_groups=allow_groups)
        if kind is None:
            continue
        key = _payload_key(other)
        if key and key != stop_key and key not in handled \
                and (stop_mid is None
                     or (_key_message_id(key) or 0) < stop_mid):
            keys.add(key)
    return keys


def _album_group_keys(inbox_path, chat_id, allow_groups=False):
    """Map every album item's handled key to the full set of
    keys in its media group, read from the inbox.

    The poller must KNOW the group (round-2 review B3): a
    /stop that lands on one album item — usually the last
    sibling, the one that looks "current" — has to cancel the
    WHOLE album, or the primary's answer still goes out."""
    groups = {}
    by_key = {}
    for raw in bridge_common.read_inbox_lines(inbox_path):
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            upd = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, other = bridge_common.classify(
            upd, chat_id, allow_groups=allow_groups)
        if kind is None:
            continue
        mgid = other.get("media_group_id")
        key = _payload_key(other)
        if not key or not isinstance(mgid, str) or not mgid:
            continue
        group_id = (other.get("chat_id") or chat_id, mgid)
        groups.setdefault(group_id, set()).add(key)
        by_key[key] = group_id
    return {key: groups[gid] for key, gid in by_key.items()}


def _album_key_group_ids(inbox_path, chat_id, allow_groups=False):
    """Map every album item's handled key to its raw
    media_group_id, read from the inbox (the companion of
    _album_group_keys). The stop marker records these ids so
    the scan can skip a sibling that arrives only AFTER the
    stop, by group (round-3 review, item 1)."""
    by_key = {}
    for raw in bridge_common.read_inbox_lines(inbox_path):
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            upd = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, other = bridge_common.classify(
            upd, chat_id, allow_groups=allow_groups)
        if kind is None:
            continue
        mgid = other.get("media_group_id")
        key = _payload_key(other)
        if key and isinstance(mgid, str) and mgid:
            by_key[key] = mgid
    return by_key


def handle_stop_command(runtime_dir, inbox_path, handled_path,
                        chat_id, payload, allow_groups=False,
                        log_path=None):
    """Act on an owner /stop or /stopall at claim time.

    /stop cancels the current turn: the newest in-progress turn
    (a turn is in progress when the poller opened a thinking
    placeholder / draft for it and it is not handled yet). The
    placeholder is created asynchronously, so a /stop claimed
    in the window before it exists falls back to the newest
    unhandled inbox turn older than the stop command — that
    turn IS the current work, and a /stop that cancels nothing
    while announcing "stopped" is a lie (Claude review). Only
    when there is genuinely nothing unhandled does /stop cancel
    nothing, and the caller then sends the different
    nothing-to-stop notice. /stopall cancels every unhandled
    turn older than the stop command itself — in progress AND
    still queued in the inbox. Cancelled keys are recorded in
    runtime/stop.json (the delivery path in bin/telegram.py
    suppresses their answers) AND marked handled, so the scan
    never re-wakes them and their typing keepers/animators
    exit. The stop command itself is marked handled too: it is
    mechanical, never a worker turn.
    Returns the list of cancelled keys."""
    command = payload.get("parsed_command")
    stop_key = _payload_key(payload)
    stop_mid = payload.get("message_id")
    if not isinstance(stop_mid, int) or isinstance(stop_mid, bool):
        stop_mid = None
    handled = _handled_keys(handled_path)

    placeholders = {}
    try:
        with open(os.path.join(runtime_dir, "placeholders.json"),
                  encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            placeholders = data
    except (OSError, ValueError):
        placeholders = {}
    active = [k for k in placeholders
              if k not in handled and k != stop_key
              and (stop_mid is None
                   or (_key_message_id(k) or 0) < stop_mid)]

    if command == "stopall":
        queued = set(active) | _unhandled_inbox_keys(
            inbox_path, handled, chat_id, stop_key, stop_mid,
            allow_groups=allow_groups)
        stopped = sorted(queued,
                         key=lambda k: _key_message_id(k) or 0)
        scope = "all"
    else:
        stopped = []
        if active:
            stopped = [max(active,
                           key=lambda k: _key_message_id(k) or 0)]
        else:
            queued = _unhandled_inbox_keys(
                inbox_path, handled, chat_id, stop_key, stop_mid,
                allow_groups=allow_groups)
            if queued:
                stopped = [max(
                    queued, key=lambda k: _key_message_id(k) or 0)]
        scope = "current"

    if stopped:
        # Album expansion (round-2 review B3): if any stopped
        # key is one item of an inbound album, the whole group
        # is stopped and handled — the scan wakes an album as
        # ONE turn (its primary), so stopping only the sibling
        # the owner happened to target would let the primary's
        # answer through.
        group_map = _album_group_keys(
            inbox_path, chat_id, allow_groups=allow_groups)
        expanded = set(stopped)
        for key in stopped:
            expanded |= group_map.get(key, set())
        expanded.discard(stop_key)
        stopped = sorted(expanded,
                         key=lambda k: _key_message_id(k) or 0)

    # Record the media groups the stopped keys belong to
    # (item 1): a sibling arriving after this stop carries a
    # fresh key, but its group id is now in the marker and
    # the scan skips the whole group.
    group_ids = []
    if stopped:
        key_group_ids = _album_key_group_ids(
            inbox_path, chat_id, allow_groups=allow_groups)
        group_ids = sorted({key_group_ids[key] for key in stopped
                            if key in key_group_ids})
    bridge_common.write_stop_marker(
        runtime_dir, scope, chat_id, stop_mid, stopped,
        media_group_ids=group_ids)
    for key in stopped:
        try:
            bridge_common.append_handled(handled_path, key)
        except (OSError, ValueError):
            pass
    if stop_key:
        try:
            bridge_common.append_handled(handled_path, stop_key)
        except (OSError, ValueError):
            pass
    if log_path:
        log_line(log_path,
                 f"stop command /{command}: cancelled "
                 f"{len(stopped)} turn(s): {stopped}")
    return stopped


def _send_control_reply(chat_id, reply_to, text, log_path,
                        fail_label="control reply"):
    """Best-effort fixed reply for a mechanical control command,
    sent by the poller itself (the turn never reaches the
    worker). Always HTML parse mode, like every other bot
    message: the texts are fixed locale strings (no markup of
    their own) plus values the handlers escape before they get
    here (the /language unknown-code echo), so nothing raw can
    break the parse or inject formatting. The send goes
    through the helper's send_text — the sanitized path, whose
    entity-parse rejection retries once as stripped plain
    text — never a bare telegram.call (round-6 review
    suggestion 4). The stop check is skipped: control replies
    are the bridge's own fixed strings, and the stop notice
    must not suppress itself."""
    try:
        telegram.send_text(
            chat_id, text, reply_to=reply_to,
            parse_mode="HTML", skip_stop_check=True)
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort notice
        log_line(log_path, f"{fail_label} failed: {exc}")
        return False


def _stop_notice_text(stopped, runtime_dir=None):
    """The notice for a stop command, in the active language:
    the stopped notice when something was actually cancelled,
    a different one when there was nothing to stop — the owner
    must never be told "stopped" for a no-op."""
    key = "stopped_notice" if stopped else "stop_nothing_notice"
    return bridge_common.get_string(key, runtime_dir=runtime_dir)


def _send_stop_notice(chat_id, stop_message_id, log_path,
                      runtime_dir=None, stopped=None):
    """Best-effort stop notice for a stop command, in the active
    language, sent by the poller itself (the stop turn never
    reaches the worker)."""
    # Exactly ONE stop notice per cancelled turn (multi-message
    # audit item 5), race-free (round-2 review B2): the keys
    # are CLAIMED under the stop lock before sending — if the
    # delivery path already claimed every key, this send is
    # skipped; a failed send releases the claim so the notice
    # is not lost. (For a no-op stop there are no keys and the
    # nothing-to-stop notice always goes out.)
    claimed = list(stopped or [])
    claim_taken = False
    if stopped and runtime_dir:
        try:
            claimed = bridge_common.claim_stop_notice(
                runtime_dir, stopped)
            claim_taken = True
        except Exception:  # noqa: BLE001 - dedupe never blocks
            claimed = list(stopped)
        if not claimed:
            return
    text = _stop_notice_text(stopped, runtime_dir=runtime_dir)
    sent = _send_control_reply(chat_id, stop_message_id, text,
                               log_path, fail_label="stop notice")
    if not sent and claimed and runtime_dir and claim_taken:
        # Release only a claim this call actually took
        # (round-3 review, item 4): when the claim itself
        # raised, the keys may belong to the other sender's
        # claim, and releasing them would free a notice that
        # is not ours to free.
        try:
            bridge_common.release_stop_notice(runtime_dir, claimed)
        except Exception:  # noqa: BLE001 - dedupe best-effort
            pass


def _mark_handled_quietly(handled_path, key):
    if key:
        try:
            bridge_common.append_handled(handled_path, key)
        except (OSError, ValueError):
            pass


def handle_language_command(runtime_dir, handled_path, payload,
                            log_path=None):
    """Act on an owner /language at claim time and return the
    fixed reply text (in the resulting language).

    No argument: report the current language and the available
    ones. With a code: switch — the choice is stored in
    runtime/settings.json via the helper's settings_set (which
    refuses codes with no locale file), and the command menu is
    re-registered so its descriptions follow at once. The
    command itself is marked handled: it is mechanical, never
    a worker turn, and locked mode never blocks it (gate class
    control)."""
    _mark_handled_quietly(handled_path, _payload_key(payload))
    args = (payload.get("args") or "").strip()
    available = bridge_common.available_languages()
    current = bridge_common.current_language(runtime_dir)
    if not args:
        strings = bridge_common.load_locale(current)
        names = ", ".join(
            "%s (%s)" % (
                bridge_common.load_locale(code).get(
                    "language_name", code), code)
            for code in available)
        return "\n".join([
            bridge_common.get_string(
                "language_current", language=current,
                name=strings.get("language_name", current),
                code=current),
            bridge_common.get_string(
                "language_available", language=current,
                languages=names),
            bridge_common.get_string(
                "language_usage", language=current),
        ])
    code = bridge_common.normalize_language(args.split()[0])
    if not code or code not in available:
        return bridge_common.get_string(
            "language_unknown", language=current,
            code=html.escape(args.split()[0]),
            languages=", ".join(available))
    telegram.settings_set(language=code, runtime_dir=runtime_dir)
    try:
        telegram.set_commands()
    except Exception as exc:  # noqa: BLE001 - menu refresh is
        # best-effort; the poller re-registers on its next start.
        if log_path:
            log_line(log_path,
                     f"setMyCommands after /language failed: {exc}")
    if log_path:
        log_line(log_path,
                 f"language command: {current} -> {code}")
    strings = bridge_common.load_locale(code)
    return bridge_common.get_string(
        "language_changed", language=code,
        name=strings.get("language_name", code), code=code)


def handle_version_command(runtime_dir, handled_path, payload):
    """Act on an owner /version at claim time: mark it handled
    (mechanical, never a worker turn) and return the fixed
    reply text with the current bridge version. Reporting only
    — updating always happens through update.sh, never from
    inside the bot."""
    _mark_handled_quietly(handled_path, _payload_key(payload))
    return bridge_common.get_string(
        "version_text", runtime_dir=runtime_dir,
        version=bridge_common.bridge_version())


def handle_fast_command(runtime_dir, handled_path, payload,
                        log_path=None, config_path=None):
    """Act on an owner /fast at claim time and return the fixed
    reply text announcing the (new) fast-lane state.

    No argument toggles the lane; "on"/"off" set it outright.
    The choice is stored in runtime/settings.json through the
    helper's settings_set, so it survives poller restarts and
    unrelated settings writes preserve it. The command itself
    is marked handled: mechanical, never a worker turn, and
    locked mode never blocks it (gate class control). An
    unknown argument changes nothing and earns the usage
    line. "Current" is read through the poll loop's own
    config path (config_path), never the default: the two
    must agree, or a toggle flips the wrong way."""
    _mark_handled_quietly(handled_path, _payload_key(payload))
    args = (payload.get("args") or "").strip().lower()
    current = fast_lane.load_settings(
        runtime_dir, config_path)["enabled"]
    if args == "on":
        new = True
    elif args == "off":
        new = False
    elif not args:
        new = not current
    else:
        return bridge_common.get_string(
            "fast_usage", runtime_dir=runtime_dir)
    if new != current:
        telegram.settings_set(fast_lane=new,
                              runtime_dir=runtime_dir)
    if log_path:
        log_line(log_path,
                 f"fast command: {'on' if current else 'off'} "
                 f"-> {'on' if new else 'off'}")
    return "\n".join([
        bridge_common.get_string(
            "fast_on" if new else "fast_off",
            runtime_dir=runtime_dir),
        bridge_common.get_string(
            "fast_usage", runtime_dir=runtime_dir),
    ])


def signal_message(chat_id, message_id, runtime_dir, log_path,
                   with_placeholder=False):
    """Read receipt plus typing keeper plus stuck watchdog, all
    best-effort. A failure here must never block the message flow.
    Runs in a daemon thread so a slow reaction cannot stall the
    poll loop. For typed owner messages (with_placeholder), the
    thinking placeholder is sent in this same thread, right
    after the reaction and before the typing keeper starts, so
    the reaction, the placeholder and the typing indicator all
    land at claim time instead of waiting for the worker."""
    key = f"{chat_id}:{message_id}"

    def _send_reaction():
        try:
            telegram.call("setMessageReaction", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": "👀"}],
            }, timeout=10)
        except Exception as exc:  # noqa: BLE001 - best-effort signal
            log_line(log_path, f"read receipt failed for {key}: {exc}")

    # The reaction and the thinking draft are independent Bot API
    # calls. They used to run back to back (two full round trips
    # before the owner saw a draft); now the reaction goes out in
    # its own thread while this thread sends the draft, so the
    # draft lands one round trip sooner.
    reaction_thread = threading.Thread(target=_send_reaction,
                                       daemon=True)
    reaction_thread.start()
    if not with_placeholder:
        reaction_thread.join(timeout=12)
    if with_placeholder:
        # First choice: a rich draft carrying the thinking
        # status lines (see THINKING_LINES). The worker streams
        # into this same draft_id and finalizes with
        # sendRichMessage. Drafts are 30s previews, so if the
        # draft call fails we fall back to a real placeholder
        # message the worker edits in place. Lines and direction
        # follow the active language, read now, per message.
        lines = _active_thinking_lines(runtime_dir)
        rtl = bridge_common.locale_is_rtl(runtime_dir=runtime_dir)
        drafted = False
        try:
            # An own frame: the activity log tags it with the
            # explicit own flag, so the animator never mistakes
            # it for worker content (finding 5).
            with telegram.log_own_frames():
                telegram.call("sendRichMessageDraft", {
                    "chat_id": chat_id,
                    "draft_id": message_id,
                    "rich_message": {
                        "html": _thinking_html("...", lines=lines),
                        "is_rtl": rtl,
                    },
                }, timeout=10)
            drafted = True
            _record_placeholder(runtime_dir, key,
                                {"draft_id": message_id}, log_path)
            threading.Thread(
                target=_animate_thinking,
                args=(chat_id, message_id, runtime_dir, log_path),
                daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - best-effort signal
            log_line(log_path,
                     f"thinking draft failed for {key}: {exc}")
        if not drafted:
            try:
                result = telegram.call("sendRichMessage", {
                    "chat_id": chat_id,
                    "rich_message": {
                        "html": f"<p>{lines[0][1]}...</p>",
                        "is_rtl": rtl,
                    },
                    "reply_to_message_id": message_id,
                    "allow_sending_without_reply": True,
                }, timeout=10)
                ph_id = (result.get("result") or {}).get("message_id")
                if ph_id:
                    _record_placeholder(
                        runtime_dir, key,
                        {"placeholder_message_id": ph_id}, log_path)
            except Exception as exc:  # noqa: BLE001 - best-effort
                log_line(log_path,
                         f"thinking placeholder failed for {key}: "
                         f"{exc}")
    reaction_thread.join(timeout=12)
    start_detached("typing_keeper.py", chat_id, key, runtime_dir, log_path)
    start_detached("stuck_watchdog.py", chat_id, key, runtime_dir, log_path)


def signal_async(chat_id, message_id, runtime_dir, log_path,
                 with_placeholder=False):
    thread = threading.Thread(
        target=signal_message,
        args=(chat_id, message_id, runtime_dir, log_path),
        kwargs={"with_placeholder": with_placeholder},
        daemon=True)
    thread.start()


def _lane_ceremony(signalled, chat_id, message_id, runtime_dir,
                   log_path):
    """Start the claim-time ceremony for a message the fast
    lane has engaged (the unification batch): the very signal
    the normal path starts — reaction, thinking draft,
    typing keeper, watchdog — begun while the provider is
    still thinking, so a lane answer lands on the same
    surface as the worker's answers instead of arriving as a
    bare message with no ceremony at all. The key is
    recorded in `signalled` BEFORE the signal starts, so the
    signal loop below never starts a second ceremony for the
    same message when the lane hands it back (an escalation
    or a provider error): the wake itself is untouched — the
    message sits in the inbox unhandled and the scan wakes
    the worker exactly as today, into a draft that is
    already streaming. Starting the keeper and the watchdog
    early is safe by their own design: both are singletons
    per key and both stop the moment the key is handled."""
    signalled.add(f"{chat_id}:{message_id}")
    signal_async(chat_id, message_id, runtime_dir, log_path,
                 with_placeholder=True)


def _valid_update_ids(updates):
    return [u.get("update_id") for u in updates
            if isinstance(u, dict)
            and isinstance(u.get("update_id"), int)
            and not isinstance(u.get("update_id"), bool)]


def compute_new_offset(offset, updates):
    """Advance the offset past a batch of updates. Returns
    max(offset, max(valid update_id)) + 1, or the unchanged
    offset when no update carries a valid integer id (never
    resets to 1)."""
    valid_ids = _valid_update_ids(updates)
    if valid_ids:
        return max(offset, max(valid_ids)) + 1
    return offset


def epoch_reset_offset(offset, updates, now=None):
    """Detect a Telegram update-id epoch reset. Returns the new
    offset (max id + 1) when EVERY valid id in the batch is
    below the stored offset and the batch looks fresh (a recent
    message date, or a callback claimed just now) — the stored
    offset belongs to a previous id epoch, and keeping it would
    make getUpdates skip the new epoch's updates forever.
    Returns None for normal batches and for stale replays."""
    valid_ids = _valid_update_ids(updates)
    if not valid_ids or max(valid_ids) >= offset:
        return None
    now = time.time() if now is None else now
    cutoff = now - bridge_common.MAX_MESSAGE_AGE_SECS
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        if isinstance(upd.get("callback_query"), dict):
            return max(valid_ids) + 1
        msg = upd.get("message")
        if isinstance(msg, dict):
            date = bridge_common.parse_timestamp(msg.get("date"))
            if date is not None and date >= cutoff:
                return max(valid_ids) + 1
    return None


def should_drop_offset_for_silence(offset, last_update_at, now=None,
                                   already_dropped=False):
    """True when a stored offset should be dropped once after a
    long silence. The epoch-reset path is defensive and
    unconfirmed against real Telegram behaviour; with a high
    stored offset getUpdates may never return a lower-id epoch
    at all, so after OFFSET_SILENCE_DROP_SECS without any
    updates the poller polls once from offset 0. The scan's
    seen/recent/handled checks still stop old history from
    being re-woken if Telegram resends it."""
    if already_dropped or not offset or last_update_at is None:
        return False
    now = time.time() if now is None else now
    return now - last_update_at > bridge_common.OFFSET_SILENCE_DROP_SECS


def state_last_update_at(state_path, fallback):
    """Approximate the last update time from state.json's mtime
    (the offset is saved whenever a batch advances it). Falls
    back to the poller start time when the state file cannot be
    stat'ed, so a first run never drops its offset."""
    try:
        return os.path.getmtime(state_path)
    except OSError:
        return fallback


def signal_target(payload, owner_chat_id):
    """The (chat_id, message_id) the receipt/keeper/watchdog
    should target for a classified payload, or None. The chat
    is the payload's own chat (the group chat in group mode),
    so typing and the stuck hint land where the message came
    from, not in the owner's private chat."""
    if not isinstance(payload, dict) or payload.get("kind") == "callback":
        return None
    if payload.get("parsed_command") in bridge_common.CONTROL_COMMANDS:
        # Stop commands are mechanical: no receipt/keeper/
        # watchdog, and never a thinking placeholder.
        return None
    message_id = payload.get("message_id")
    if not isinstance(message_id, int) or isinstance(message_id, bool) \
            or not message_id:
        return None
    chat_id = payload.get("chat_id")
    if not isinstance(chat_id, int) or isinstance(chat_id, bool) \
            or chat_id == 0:
        chat_id = owner_chat_id
    return chat_id, message_id


def album_signal_once(seen_groups, chat_id, payload):
    """True when a payload should get the claim-time signal
    (receipt, typing keeper, stuck watchdog).

    An inbound album is ONE turn (round-2 review B3): only
    its first item signals; the siblings share that keeper
    and watchdog, instead of spawning one pair per item (and
    leaving sibling watchdog hints nobody deletes). Payloads
    without a media_group_id always signal. `seen_groups` is
    the caller's set of (chat_id, media_group_id) already
    signalled; it is updated in place and trimmed when it
    grows past 500 entries."""
    if not isinstance(payload, dict):
        return True
    mgid = payload.get("media_group_id")
    if not isinstance(mgid, str) or not mgid:
        return True
    group_key = (chat_id, mgid)
    if group_key in seen_groups:
        return False
    seen_groups.add(group_key)
    if len(seen_groups) > 500:
        seen_groups.clear()
        seen_groups.add(group_key)
    return True


def _pin_bridge_dir(runtime_dir):
    """Pin BRIDGE_DIR to the resolved runtime dir. The
    transport layer (bin/telegram.py) resolves its runtime from
    BRIDGE_DIR, and the animator's activity log and coordination
    lock follow it — so if a manual restart runs the poller
    with --runtime-dir X but BRIDGE_DIR unset (or pointing
    elsewhere), the log and lock split away from the poller's
    own runtime: the animator goes blind to its own frames and
    the lock stops excluding the worker. main() therefore
    forces the env var to the resolved --runtime-dir, so the
    two can never disagree."""
    os.environ["BRIDGE_DIR"] = runtime_dir
    return runtime_dir


def main():
    os.umask(0o077)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    parser = argparse.ArgumentParser(description="Telegram lightweight poller")
    parser.add_argument("--config", required=True,
                        help="Owner config file (chat_id)")
    parser.add_argument("--state", required=True,
                        help="Offset state file")
    parser.add_argument("--inbox", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--runtime-dir", default=None,
                        help="Working dir for heartbeat/lock/handled "
                             "(default: the script's directory)")
    parser.add_argument("--seen", default=None,
                        help="Hook seen-marker file (for inbox "
                             "compaction and replay skipping)")
    parser.add_argument("--chat-id", type=int, default=None,
                        help="Owner chat id (overrides config)")
    parser.add_argument("--allow-groups", action="store_true",
                        help="Also claim the owner's group/supergroup "
                             "messages (BRIDGE_ALLOW_GROUPS)")
    parser.add_argument("--heartbeat-secs", type=float, default=15.0,
                        help="Heartbeat refresh interval (seconds)")
    parser.add_argument("--poll-timeout", type=float, default=60.0,
                        help="Client timeout for one getUpdates call "
                             "(seconds); the heartbeat deadline covers "
                             "this plus the grace below")
    parser.add_argument("--progress-grace-secs", type=float, default=60.0,
                        help="Extra seconds past a blocking wait's "
                             "expected end before the heartbeat thread "
                             "stops beating (review item D)")
    args = parser.parse_args()

    config_path = os.path.abspath(args.config)
    state_path = os.path.abspath(args.state)
    inbox_path = os.path.abspath(args.inbox)
    log_path = os.path.abspath(args.log)
    runtime_dir = os.path.abspath(args.runtime_dir or SCRIPT_DIR)
    _pin_bridge_dir(runtime_dir)
    seen_path = os.path.abspath(args.seen) if args.seen else None
    heartbeat_path = os.path.join(runtime_dir, "poller-state.json")
    handled_path = os.path.join(runtime_dir, "handled.txt")
    lock_path = os.path.join(runtime_dir, "poller.lock")
    os.makedirs(os.path.dirname(inbox_path), exist_ok=True)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    os.makedirs(runtime_dir, exist_ok=True)

    # Fail loudly on bad config/state instead of silently defaulting.
    chat_id = load_owner_id(config_path, args.chat_id)
    if not chat_id:
        log_line(log_path,
                 f"no valid chat_id in {config_path} (and no --chat-id); "
                 "refusing to start")
        print(f"no valid chat_id in {config_path}", file=sys.stderr)
        return 1
    try:
        _config = bridge_common.load_json_file(config_path)
    except Exception:  # noqa: BLE001 - config was already validated
        _config = {}
    if _apply_thinking_lines(_config if isinstance(_config, dict)
                              else {}):
        log_line(log_path,
                 "thinking_lines override applied from config")
    log_line(log_path,
             "bot language: %s" % bridge_common.current_language(
                 runtime_dir))
    offset = load_offset(state_path)
    if offset is None:
        # A missing state file is fine on first run (start at 0 and
        # let Telegram send only new updates); a corrupt one is not.
        if os.path.exists(state_path):
            log_line(log_path,
                     f"state file {state_path} is corrupt; refusing to "
                     "start (fix or delete it)")
            print(f"state file {state_path} is corrupt", file=sys.stderr)
            return 1
        offset = 0
        save_offset(state_path, offset, log_path)

    # "a" mode: never truncate the lock file before locking it.
    lock_file = open(lock_path, "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log_line(log_path, "another poller is already running, exiting")
        return 0
    lock_file.write(str(os.getpid()))
    lock_file.flush()

    started_at = time.time()
    heartbeat = {"started_at": started_at, "beat_at": started_at,
                 "last_ok_at": None, "pid": os.getpid(),
                 "cycles": 0, "errors": 0,
                 "progress_deadline": started_at + args.poll_timeout
                 + args.progress_grace_secs}
    # The first heartbeat goes out at once (a hook tick in the
    # first seconds must see a live poller, not a missing file),
    # and a thread keeps it fresh while the main loop blocks.
    write_heartbeat(heartbeat_path, heartbeat)
    hb_thread = threading.Thread(
        target=heartbeat_loop,
        args=(heartbeat_path, heartbeat, args.heartbeat_secs),
        daemon=True)
    hb_thread.start()
    log_line(log_path, f"poller started (pid {os.getpid()})")

    def _register_commands():
        # Keep the bot's command menu (setMyCommands) in sync
        # with BOT_COMMANDS on every start, so new commands
        # (e.g. /stop, /stopall) appear without a manual step.
        # Best-effort: a failure never blocks polling.
        try:
            telegram.set_commands()
            log_line(log_path, "bot command menu registered")
        except Exception as exc:  # noqa: BLE001 - best-effort
            log_line(log_path,
                     f"setMyCommands at startup failed: {exc}")

    threading.Thread(target=_register_commands, daemon=True).start()

    # Optional fast paths (both off by default): the relay executes the
    # worker's turn commands inside this process; the warmer keeps
    # pooled connections open while the owner is active.
    if os.environ.get("BRIDGE_RELAY") == "1":
        os.environ.setdefault("TELEGRAM_HANDLED_FILE", handled_path)
        os.environ.setdefault("TELEGRAM_ACK_FILE", handled_path + ".ack")
        os.environ.setdefault("TELEGRAM_CONFIG_FILE", config_path)
        os.environ.setdefault("TELEGRAM_SETTINGS_FILE",
                              os.path.join(runtime_dir, "settings.json"))
        import relay
        relay.start(runtime_dir, telegram,
                    log=lambda text: log_line(log_path, text))
    if os.environ.get("BRIDGE_HTTP_KEEPALIVE") == "1":
        threading.Thread(target=_warm_loop, args=(log_path,),
                         daemon=True).start()
    backoff = 5
    cycles_since_maintenance = 0
    last_maintenance = time.time()
    signalled_album_groups = set()
    try:
        _run_loop(args, config_path, state_path, inbox_path, log_path,
                  runtime_dir, seen_path, heartbeat_path, handled_path,
                  chat_id, offset, heartbeat, backoff,
                  cycles_since_maintenance, last_maintenance,
                  signalled_album_groups)
    except SystemExit:
        # Raised by the signal handler while blocked in a poll:
        # a clean, fast shutdown, not an error.
        log_line(log_path, "poller stopping (signal)")
        return 0
    log_line(log_path, "poller stopping")
    return 0


_activity = [0.0]   # last owner activity (claim), for the connection warmer


def _note_activity():
    """An owner message was claimed: pre-open warm connections now, in
    parallel with the hook tick and the agent start-up, so the first
    send of the turn is one round trip instead of three. No-op unless
    BRIDGE_HTTP_KEEPALIVE=1."""
    _activity[0] = time.time()
    if os.environ.get("BRIDGE_HTTP_KEEPALIVE") == "1":
        threading.Thread(target=telegram.keepalive_warm, daemon=True).start()


def _warm_loop(log_path):
    """While the owner was active in the last 10 minutes keep two
    connections warm (an idle pooled connection is dropped after
    ~20 s, see bridge_net.IDLE_MAX). A quiet bridge makes no calls."""
    while not _stop.wait(12):
        if time.time() - _activity[0] < 600:
            try:
                telegram.keepalive_warm()
            except Exception as exc:  # noqa: BLE001 - best-effort
                log_line(log_path, f"warmer: {exc}")


def _run_loop(args, config_path, state_path, inbox_path, log_path,
              runtime_dir, seen_path, heartbeat_path, handled_path,
              chat_id, offset, heartbeat, backoff,
              cycles_since_maintenance, last_maintenance,
              signalled_album_groups=None):
    """The poll loop, split out of main() so the signal handler's
    SystemExit can end it cleanly."""
    if signalled_album_groups is None:
        signalled_album_groups = set()
    grace = args.progress_grace_secs
    last_update_at = state_last_update_at(state_path, time.time())
    silence_drop_done = False
    while not _stop.is_set():
        cycle_start = time.time()
        try:
            heartbeat["cycles"] += 1
            heartbeat["beat_at"] = time.time()
            # Promise progress by the end of this poll (plus
            # grace): the heartbeat thread beats until then, so a
            # main loop stuck past it goes stale (item D).
            _set_progress_deadline(
                heartbeat, args.poll_timeout + grace)
            if should_drop_offset_for_silence(
                    offset, last_update_at, cycle_start,
                    silence_drop_done):
                log_line(
                    log_path,
                    f"offset dropped after long silence: {offset} -> 0")
                offset = 0
                silence_drop_done = True
                save_offset(state_path, offset, log_path)
            try:
                _in_poll.set()
                try:
                    result = telegram.call(
                        "getUpdates",
                        {"offset": offset, "timeout": 10,
                         "allowed_updates": ["message", "callback_query"]},
                        timeout=args.poll_timeout)
                finally:
                    _in_poll.clear()
            except Exception as exc:  # noqa: BLE001 - poller must never die
                retry_after = telegram.http_retry_after(exc)
                heartbeat["errors"] += 1
                write_heartbeat(heartbeat_path, heartbeat)
                if retry_after is not None:
                    wait = min(max(retry_after, 1), 300)
                    log_line(log_path,
                             f"getUpdates rate-limited (429); waiting "
                             f"{wait}s")
                    _set_progress_deadline(heartbeat, wait + grace)
                    _stop.wait(wait)
                    continue
                if (isinstance(exc, urllib.error.HTTPError)
                        and exc.code == 409):
                    log_line(log_path,
                             "getUpdates 409: another poller holds the "
                             "updates; backing off 30s")
                    _set_progress_deadline(heartbeat, 30 + grace)
                    _stop.wait(30)
                    continue
                log_line(log_path,
                         f"getUpdates failed: {exc}; retry in {backoff}s")
                _set_progress_deadline(heartbeat, backoff + grace)
                _stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 5
            if not isinstance(result, dict) or not result.get("ok"):
                heartbeat["errors"] += 1
                write_heartbeat(heartbeat_path, heartbeat)
                log_line(log_path, f"getUpdates not ok: {result}; retry in 5s")
                _set_progress_deadline(heartbeat, 5 + grace)
                _stop.wait(5)
                continue
            heartbeat["last_ok_at"] = time.time()
            write_heartbeat(heartbeat_path, heartbeat)
            updates = result.get("result") or []
            if not updates:
                # Long polling normally blocks ~10s, so an instant
                # empty return means the server is misbehaving (or
                # the call is mocked). Enforce a minimum cycle time
                # so the poller never busy-loops.
                elapsed = time.time() - cycle_start
                if elapsed < 1:
                    _stop.wait(1 - elapsed)
                # Time-based maintenance runs even on empty cycles:
                # a quiet bridge must still compact and prune.
                if time.time() - last_maintenance >= 600:
                    last_maintenance = time.time()
                    run_maintenance(inbox_path, seen_path, handled_path,
                                    runtime_dir, log_path)
                continue
            # The offset advances past ALL updates (including
            # strangers'), but only the owner's updates are written
            # to the inbox. A fresh batch entirely below the
            # stored offset means Telegram reused lower ids (an
            # epoch reset): adopt the new epoch's offset instead
            # of skipping its updates forever.
            reset_offset = epoch_reset_offset(offset, updates)
            if reset_offset is not None:
                new_offset = reset_offset
                log_line(log_path,
                         f"update-id epoch reset: offset {offset} "
                         f"-> {new_offset}")
            else:
                new_offset = compute_new_offset(offset, updates)
            if new_offset == offset and updates:
                log_line(log_path,
                         "updates without update_id; not advancing offset")
            owner_updates = []
            owner_payloads = []
            for upd in updates:
                kind, payload = bridge_common.classify(
                    upd, chat_id, allow_groups=args.allow_groups)
                if kind is not None:
                    owner_updates.append(upd)
                    owner_payloads.append((upd, payload))
            if owner_updates:
                if not append_inbox(inbox_path, owner_updates):
                    heartbeat["errors"] += 1
                    write_heartbeat(heartbeat_path, heartbeat)
                    log_line(log_path,
                             "cannot write inbox; retry in 5s")
                    _set_progress_deadline(heartbeat, 5 + grace)
                    _stop.wait(5)
                    continue
                # Start opening warm connections NOW (parallel to the
                # hook tick and the agent start-up).
                _note_activity()
            offset = new_offset
            if not save_offset(state_path, offset, log_path):
                heartbeat["errors"] += 1
                write_heartbeat(heartbeat_path, heartbeat)
            log_line(log_path,
                     f"claimed {len(updates)} updates "
                     f"({len(owner_updates)} owner), offset -> {offset}")
            last_update_at = time.time()
            silence_drop_done = False
            # Owner mechanical controls act at claim time,
            # before any signalling: /stop and /stopall write
            # the stop marker and cancel turns; /language shows
            # or switches the bot language; /version reports the
            # bridge version. Each confirms with its fixed reply.
            for upd, payload in owner_payloads:
                if payload.get("parsed_command") \
                        not in bridge_common.CONTROL_COMMANDS \
                        or payload.get("gate_class") != "control":
                    continue
                command = payload.get("parsed_command")
                target_chat = payload.get("chat_id") or chat_id
                if command in ("stop", "stopall"):
                    stopped_keys = handle_stop_command(
                        runtime_dir, inbox_path, handled_path,
                        chat_id, payload,
                        allow_groups=args.allow_groups,
                        log_path=log_path)
                    threading.Thread(
                        target=_send_stop_notice,
                        args=(target_chat,
                              payload.get("message_id"), log_path),
                        kwargs={"runtime_dir": runtime_dir,
                                "stopped": stopped_keys},
                        daemon=True).start()
                elif command == "language":
                    reply_text = handle_language_command(
                        runtime_dir, handled_path, payload,
                        log_path=log_path)
                    threading.Thread(
                        target=_send_control_reply,
                        args=(target_chat,
                              payload.get("message_id"), reply_text,
                              log_path),
                        kwargs={"fail_label": "language reply"},
                        daemon=True).start()
                elif command == "version":
                    reply_text = handle_version_command(
                        runtime_dir, handled_path, payload)
                    threading.Thread(
                        target=_send_control_reply,
                        args=(target_chat,
                              payload.get("message_id"), reply_text,
                              log_path),
                        kwargs={"fail_label": "version reply"},
                        daemon=True).start()
                elif command == "fast":
                    reply_text = handle_fast_command(
                        runtime_dir, handled_path, payload,
                        log_path=log_path, config_path=config_path)
                    threading.Thread(
                        target=_send_control_reply,
                        args=(target_chat,
                              payload.get("message_id"), reply_text,
                              log_path),
                        kwargs={"fail_label": "fast reply"},
                        daemon=True).start()
            seen_id = read_seen(seen_path)
            seen_recent = read_seen_recent_ids(seen_path)
            # Fast lane (pre-wake): with the lane on, a
            # plain typed owner message may be answered by the
            # bridge itself here — after the mechanical
            # controls, before any signalling — and can never
            # be answered twice (the lane marks it handled,
            # the same claim/scan mechanism the control
            # commands use). A message the lane actually
            # engages starts its claim ceremony (receipt,
            # thinking draft, keeper, watchdog) through the
            # ceremony callback, in parallel with the provider
            # call, so its answer lands on the worker's
            # surface; a message the lane hands back keeps
            # that ceremony and falls through to the normal
            # wake below, with the signal loop skipping a
            # second signal for it. With the lane off this
            # pass is skipped entirely. Replayed updates
            # (already processed before a crash) are skipped
            # with the same rule the signal loop uses.
            fast_answered = set()
            lane_signalled = set()
            fl_settings = fast_lane.load_settings(
                runtime_dir, config_path)
            if fl_settings["enabled"]:
                # One time budget for the whole batch (round-7
                # B4): the lane refreshes the progress deadline
                # before every provider call, and once the budget
                # is spent the rest of the batch skips the lane
                # entirely, so a stalled provider can never stall
                # the poll loop batch after batch.
                fl_deadline = time.time() \
                    + fast_lane.BATCH_BUDGET_SECS

                def _ceremony(ceremony_chat_id,
                              ceremony_message_id):
                    _lane_ceremony(
                        lane_signalled, ceremony_chat_id,
                        ceremony_message_id, runtime_dir,
                        log_path)

                for upd, payload in owner_payloads:
                    uid = upd.get("update_id", 0)
                    if uid in seen_recent:
                        continue
                    if seen_id is not None and uid <= seen_id \
                            and not seen_recent:
                        continue
                    key = _payload_key(payload)
                    if not key:
                        continue
                    try:
                        if fast_lane.attempt(
                                runtime_dir, inbox_path,
                                handled_path, chat_id, payload,
                                settings=fl_settings,
                                log=lambda text: log_line(
                                    log_path, text),
                                progress=lambda secs:
                                    _set_progress_deadline(
                                        heartbeat, secs),
                                budget_deadline=fl_deadline,
                                ceremony=_ceremony):
                            fast_answered.add(key)
                    except Exception as exc:  # noqa: BLE001
                        # The lane must never block the wake
                        # path: a lane bug costs latency, never
                        # the message.
                        log_line(log_path,
                                 f"fast lane error for {key}: "
                                 f"{exc}; signalling normally")
            for upd, payload in owner_payloads:
                uid = upd.get("update_id", 0)
                # A replayed update (crash between inbox write and
                # offset save) must not re-fire the receipt, keeper,
                # or watchdog for an already-processed message.
                # With v5 seen state the recent-id set decides, so
                # a fresh epoch-reset update below the marker still
                # signals; a legacy marker keeps the old rule.
                if uid in seen_recent:
                    continue
                if seen_id is not None and uid <= seen_id \
                        and not seen_recent:
                    continue
                if _payload_key(payload) in fast_answered:
                    # Answered by the fast lane at claim time:
                    # no receipt, keeper, watchdog, or wake.
                    continue
                if _payload_key(payload) in lane_signalled:
                    # The lane engaged this message and handed
                    # it back (escalation or provider error):
                    # its claim ceremony — receipt, thinking
                    # draft, keeper, watchdog — is already
                    # running, started at claim time. Signalling
                    # again would double-start the draft
                    # animator for the same draft; the wake
                    # itself proceeds through the inbox as
                    # usual.
                    continue
                target = signal_target(payload, chat_id)
                if target is not None:
                    if not album_signal_once(
                            signalled_album_groups, target[0],
                            payload):
                        continue
                    with_ph = (payload.get("kind") == "message"
                               and payload.get("turn_class") == "typed")
                    signal_async(target[0], target[1], runtime_dir,
                                 log_path, with_placeholder=with_ph)
            cycles_since_maintenance += 1
            # Maintenance runs after 20 non-empty cycles OR every
            # 10 minutes, whichever comes first.
            if (cycles_since_maintenance >= 20
                    or time.time() - last_maintenance >= 600):
                cycles_since_maintenance = 0
                last_maintenance = time.time()
                run_maintenance(inbox_path, seen_path, handled_path,
                                runtime_dir, log_path)
        except Exception as exc:  # noqa: BLE001 - the loop never dies
            heartbeat["errors"] += 1
            try:
                write_heartbeat(heartbeat_path, heartbeat)
            except Exception:  # noqa: BLE001 - heartbeat is best-effort
                pass
            log_line(log_path, f"poll loop error: {exc}; continuing")
            _set_progress_deadline(heartbeat, 5 + grace)
            _stop.wait(5)


if __name__ == "__main__":
    sys.exit(main())
