#!/usr/bin/env python3
"""Telegram Bot API helper for the Muse-Telegram bridge.

Calls api.telegram.org with the bot token. The token is resolved in
two ways, in order:

1. Muse Secure Vault (when running inside a Muse VM): the token is
   stored in the `custom.telegram` connection and exchanged for a
   short-lived `hsurr:` surrogate. The real token is never read,
   printed, or logged here; only the surrogate passes through, and
   it is never printed either.
2. Environment variable: TELEGRAM_BOT_TOKEN. Used when the Muse
   credential helpers are not available (standalone use).

IMPORTANT (Muse path): the surrogate must be placed in the URL path
UNENCODED. url_with_surrogate_path_segment() percent-encodes it
(hsurr%3A...), which Sentinel does not recognise, so the request
reaches Telegram with a malformed token and fails with 404. Placing
the raw surrogate works: Sentinel replaces the literal hsurr: form
with the real token.

Safety rules enforced here (see the code review):
- The token is redacted out of every exception message before it
  can reach a log line (some URL errors embed the request URL).
- `download` writes only under the download directory, with a
  generated safe file name, a size cap, and a temp-file + rename
  (no sender-controlled path can escape the directory).
- `send_photo` only sends image files from allow-listed
  directories (TELEGRAM_SEND_PATHS, default: the bridge's
  runtime/outbox), with a size cap, and the file name is escaped
  in the multipart header. Images are verified by magic bytes,
  not by extension.
- `send` splits messages over 4096 characters, reads text from
  stdin with `-` (so secrets never appear in `ps`), and sets
  allow_sending_without_reply when replying to a deleted message.
  A failure after the first chunk reports parts_sent, so a retry
  resumes instead of duplicating.
- `mark_handled` appends a handled key under a lock, so it can
  never be lost by the poller's prune of handled.txt.
- `send`/`send_photo` (and the other chat-targeting commands)
  refuse any chat_id that is not the configured owner chat, an
  explicitly allowed chat, or a recent bridge chat (one with a
  pending payload), so a prompt-injected agent cannot message
  arbitrary chats.
- `ack` records that work on a message has started; while the
  ack is fresh the scan postpones redelivery instead of
  duplicating long-running work.

Usage:
  telegram.py getme
  telegram.py getupdates [--offset N] [--timeout SECONDS] [--force]
  telegram.py send <chat_id> <text|-> [--reply-to ID] [--markup JSON]
                                      [--menu NAME] [--parse-mode HTML]
  telegram.py send_rich <chat_id> <html|-> [--reply-to ID] [--rtl]
                                      [--protect-content] [--strip-urls]
                                      [--markdown] [--draft-id ID]
  telegram.py turn_begin <chat_id:message_id>
  telegram.py reply <chat_id:message_id> <html|-> [--rtl] [--markdown]
                                      [--protect-content] [--strip-urls]
  telegram.py send_rich_draft <chat_id> <draft_id> <html|->
                                      [--rtl] [--markdown]
  telegram.py edit_rich <chat_id> <message_id> <html|->
                                      [--rtl] [--markdown]
  telegram.py send_photo <chat_id> <photo_path> [caption]
                                      [--parse-mode HTML]
  telegram.py send_document <chat_id> <document_path> [caption]
                                      [--parse-mode HTML]
  telegram.py send_voice <chat_id> <voice_path> [caption]
                                      [--parse-mode HTML] [--reply-to ID]
  telegram.py voice_reply <chat_id> <text|-> --lang fa|en
                                      [--caption TEXT] [--reply-to ID]
  telegram.py chat_action <chat_id> [action]
  telegram.py react <chat_id> <message_id> <emoji>
  telegram.py answer_callback <callback_query_id> [text]
  telegram.py get_file <file_id>
  telegram.py download <file_id> <dest_dir_or_path> [--max-bytes N]
  telegram.py edit_message <chat_id> <message_id> <text>
                                      [--parse-mode HTML]
  telegram.py mark_handled <chat_id:message_id|chat_id:cb:callback_id>
  telegram.py ack <chat_id:message_id|chat_id:cb:callback_id>
  telegram.py set_commands
  telegram.py bridge_status [--runtime-dir DIR]
  telegram.py doctor [--online] [--json]
  telegram.py setwebhook <url> [--secret TOKEN]
  telegram.py deletewebhook [--drop-pending]
  telegram.py getwebhookinfo
"""

import os
import sys

# --- Fast path (BRIDGE_RELAY=1) ---------------------------------
# A helper process pays ~90 ms of interpreter + import start-up and
# a fresh TLS handshake for every call. With the relay on, the
# poller (already running, connections already warm) executes the
# four turn commands instead: this prelude forwards them over a
# private unix socket and exits BEFORE any heavy import. On any
# problem (no socket, rejected, timeout before a reply) it falls
# through to the normal path below, so the relay can only make a
# call faster, never make it fail.
_RELAY_COMMANDS = ("turn_begin", "reply", "mark_handled", "ack")
_RELAY_ENV = ("BRIDGE_DIR", "TELEGRAM_HANDLED_FILE", "TELEGRAM_ACK_FILE",
              "TELEGRAM_CONFIG_FILE", "TELEGRAM_SETTINGS_FILE")


def _relay_client(argv):
    import json
    import socket
    if not argv or argv[0] not in _RELAY_COMMANDS:
        return None
    if "--handled-file" in argv or "--ack-file" in argv:
        return None  # a custom file: the poller's env would differ
    runtime = os.environ.get("BRIDGE_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "runtime")
    sock_path = os.path.join(runtime, "relay.sock")
    if not os.path.exists(sock_path):
        return None
    stdin_text = None
    if "-" in argv[1:]:
        stdin_text = sys.stdin.read()
    request = {"argv": argv,
               "stdin": stdin_text,
               "env": {k: os.environ[k] for k in _RELAY_ENV
                       if os.environ.get(k)}}
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(0.3)
        conn.connect(sock_path)
        conn.settimeout(120)
        conn.sendall((json.dumps(request) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                return None
            buf += chunk
        reply = json.loads(buf.decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        conn.close()
    if reply.get("reject"):
        return None
    sys.stdout.write(reply.get("out", ""))
    sys.stderr.write(reply.get("err", ""))
    return int(reply.get("rc", 1))


if __name__ == "__main__" and os.environ.get("BRIDGE_RELAY") == "1":
    try:
        _relay_rc = _relay_client(sys.argv[1:])
    except Exception:  # noqa: BLE001 - never block the normal path
        _relay_rc = None
    if _relay_rc is not None:
        sys.stdout.flush()
        sys.exit(_relay_rc)

import argparse
import contextlib
import fcntl
import hashlib
import html
import html.parser
import io
import json
import mimetypes
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "poller"))
import bridge_common  # noqa: E402

# Muse Secure Vault helpers, when available (running inside a Muse VM).
try:
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import (  # noqa: E402
        DynamicCredentialError,
        dynamic_credential_entry,
        ensure_allowed_url,
        read_json_response,
    )
    HAVE_MUSE_CREDENTIALS = True
except ImportError:
    HAVE_MUSE_CREDENTIALS = False
    DynamicCredentialError = RuntimeError

    def read_json_response(response):
        return json.loads(response.read().decode("utf-8"))

CREDENTIAL = "custom.telegram-bot"
ALLOWED_HOSTS = ["api.telegram.org"]

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _bridge_runtime_dir():
    """The bridge's runtime dir: BRIDGE_DIR when the hook set it
    (a custom runtime location), else the repo's runtime/
    (the standalone default). The hook exports BRIDGE_DIR before
    waking the agent, so every path below follows the runtime
    the hook actually scans — never a different directory
    (review item C2c)."""
    return os.environ.get("BRIDGE_DIR") or os.path.join(REPO_DIR, "runtime")

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # 50 MB per sent document
# Default split part size (round-3 review BL-1): parts must
# PACK into media groups — a group holds at least 2 items
# and at most ALBUM_MAX_TOTAL_BYTES in total, so a part size
# of at most a third of the group cap guarantees any number
# of parts forms valid groups of 2-3. The old 50 MB default
# made every file over 100 MB unsendable as an album.
DEFAULT_SPLIT_PART_BYTES = 32 * 1024 * 1024
MAX_VOICE_BYTES = 10 * 1024 * 1024  # 10 MB per sent voice note
MAX_VOICE_TEXT_CHARS = 1000  # voice replies stay short

# Local Piper voices for voice_reply. PIPER_PYTHON defaults to
# ~/workspace/piper-venv/bin/python when present, else the current
# interpreter; PIPER_VOICES_DIR defaults to ~/workspace/models/piper.
PIPER_VOICES = {
    "fa": "fa_IR-magnoliasis-medium.onnx",
    "en": "en_US-lessac-medium.onnx",
}

# Predefined inline keyboards, so callers never hand-write JSON
# (and never hit shell-quoting bugs like an apostrophe in a label).
# Callback data stays short (Telegram caps it at 64 bytes); any
# state behind a button lives server-side, never in the callback.
MENUS = {
    "main": {"inline_keyboard": [
        [{"text": "📅 امروز", "callback_data": "cmd:today"},
         {"text": "📊 وضعیت", "callback_data": "cmd:status"}],
        [{"text": "🎓 مطالعه", "callback_data": "cmd:study"},
         {"text": "🧩 اپ", "callback_data": "cmd:app"}],
        [{"text": "❓ راهنما", "callback_data": "cmd:help"}],
    ]},
    "study": {"inline_keyboard": [
        [{"text": "📚 مطالعه", "callback_data": "cmd:study"},
         {"text": "🧠 آزمون", "callback_data": "cmd:quiz"}],
        [{"text": "📅 برنامه", "callback_data": "cmd:schedule"}],
        [{"text": "🏠 اصلی", "callback_data": "cmd:main"}],
    ]},
    "app": {"inline_keyboard": [
        [{"text": "💬 چت‌ها", "callback_data": "cmd:chats"},
         {"text": "🎯 هدف‌ها", "callback_data": "cmd:goals"}],
        [{"text": "✅ کارها", "callback_data": "cmd:tasks"},
         {"text": "⏰ یادآوری‌ها", "callback_data": "cmd:reminders"}],
        [{"text": "🏠 اصلی", "callback_data": "cmd:main"}],
    ]},
    "admin": {"inline_keyboard": [
        [{"text": "🩺 سلامت", "callback_data": "cmd:health"},
         {"text": "📊 وضعیت", "callback_data": "cmd:status"}],
        [{"text": "🔒 حریم خصوصی", "callback_data": "cmd:privacy"}],
        [{"text": "🏠 اصلی", "callback_data": "cmd:main"}],
    ]},
}

# Bot command menu registered with setMyCommands, scoped to the
# owner's chat. Only the revised Phase 1/2 surface is listed;
# deferred external/destructive commands are absent on purpose.
BOT_COMMANDS = [
    {"command": "start", "description": "شروع"},
    {"command": "menu", "description": "منوی اصلی"},
    {"command": "help", "description": "راهنمای فرمان‌ها"},
    {"command": "status", "description": "وضعیت پل و مصرف"},
    {"command": "health", "description": "سلامت پل با شمارش‌ها"},
    {"command": "today", "description": "برنامه و کارهای امروز"},
    {"command": "schedule", "description": "برنامه‌ی امروز"},
    {"command": "study", "description": "وضعیت مطالعه و مرور"},
    {"command": "goals", "description": "هدف‌های فعال"},
    {"command": "goal", "description": "جزئیات یک هدف"},
    {"command": "chats", "description": "فهرست چت‌های اپ"},
    {"command": "chat", "description": "خلاصه‌ی یک چت اپ"},
    {"command": "search", "description": "جستجو در حافظه و چت‌ها"},
    {"command": "tasks", "description": "کارهای باز"},
    {"command": "reminders", "description": "یادآوری‌های فعال"},
    {"command": "privacy", "description": "حریم خصوصی و داده‌های پل"},
    {"command": "approvals", "description": "تأییدهای منتظر تصمیم در اپ"},
    {"command": "remind", "description": "ساخت یادآوری"},
    {"command": "quiz", "description": "آزمون ساده‌ی مطالعه"},
    {"command": "note", "description": "ثبت نکته با پیش‌نمایش"},
    {"command": "progress", "description": "ثبت پیشرفت با پیش‌نمایش"},
    {"command": "done", "description": "بستن کار با تأیید"},
    {"command": "cancelreminder", "description": "لغو یادآوری با تأیید"},
    {"command": "lock", "description": "قفل‌کردن فرمان‌های نوشتنی"},
    {"command": "mode", "description": "حالت پاسخ: کوتاه، عمیق، مطالعه، کد"},
    {"command": "unlock", "description": "بازکردن قفل فرمان‌ها"},
    {"command": "stop", "description": "توقف کار در حال انجام"},
    {"command": "stopall", "description": "توقف همه‌ی کارها و صف"},
    {"command": "language", "description": "تغییر زبان ربات"},
    {"command": "version", "description": "نسخه‌ی فعلی پل"},
    {"command": "fast", "description": "خط سریع گروک (روشن/خاموش)"},
]

# Command names in menu order; descriptions live in the locales
# (cmd_<name>_desc), so the registered menu follows the active
# language. BOT_COMMANDS above is the Persian default rendering.
BOT_COMMAND_NAMES = [entry["command"] for entry in BOT_COMMANDS]


def bot_commands(language=None, runtime_dir=None):
    """The setMyCommands payload in the active language.

    Descriptions come from locales/<code>.json; a language whose
    locale lacks a description falls back through the locale
    chain, and the Persian default above is the last resort. For
    the default language the shipped BOT_COMMANDS list is
    returned verbatim."""
    if language is None:
        language = bridge_common.current_language(
            runtime_dir or _bridge_runtime_dir())
    if language == bridge_common.DEFAULT_LANGUAGE:
        return [dict(entry) for entry in BOT_COMMANDS]
    strings = bridge_common.load_locale(language)
    commands = []
    for entry in BOT_COMMANDS:
        description = strings.get("cmd_%s_desc" % entry["command"])
        if not isinstance(description, str) or not description:
            description = entry["description"]
        commands.append({"command": entry["command"],
                         "description": description})
    return commands


def menus(language=None, runtime_dir=None):
    """The predefined inline keyboards in the active language.

    Button labels come from the locales (menu_* keys); MENUS
    above is the Persian default rendering and is returned
    verbatim for the default language."""
    if language is None:
        language = bridge_common.current_language(
            runtime_dir or _bridge_runtime_dir())
    if language == bridge_common.DEFAULT_LANGUAGE:
        return MENUS
    strings = bridge_common.load_locale(language)

    def label(key, default):
        value = strings.get(key)
        return value if isinstance(value, str) and value else default

    def button(key, default, data):
        return {"text": label(key, default), "callback_data": data}

    return {
        "main": {"inline_keyboard": [
            [button("menu_today", "📅 امروز", "cmd:today"),
             button("menu_status", "📊 وضعیت", "cmd:status")],
            [button("menu_study", "🎓 مطالعه", "cmd:study"),
             button("menu_app", "🧩 اپ", "cmd:app")],
            [button("menu_help", "❓ راهنما", "cmd:help")],
        ]},
        "study": {"inline_keyboard": [
            [button("menu_books", "📚 مطالعه", "cmd:study"),
             button("menu_quiz", "🧠 آزمون", "cmd:quiz")],
            [button("menu_schedule", "📅 برنامه", "cmd:schedule")],
            [button("menu_home", "🏠 اصلی", "cmd:main")],
        ]},
        "app": {"inline_keyboard": [
            [button("menu_chats", "💬 چت‌ها", "cmd:chats"),
             button("menu_goals", "🎯 هدف‌ها", "cmd:goals")],
            [button("menu_tasks", "✅ کارها", "cmd:tasks"),
             button("menu_reminders", "⏰ یادآوری‌ها", "cmd:reminders")],
            [button("menu_home", "🏠 اصلی", "cmd:main")],
        ]},
        "admin": {"inline_keyboard": [
            [button("menu_health", "🩺 سلامت", "cmd:health"),
             button("menu_status", "📊 وضعیت", "cmd:status")],
            [button("menu_privacy", "🔒 حریم خصوصی", "cmd:privacy")],
            [button("menu_home", "🏠 اصلی", "cmd:main")],
        ]},
    }


def get_token():
    """Return the bot token (Muse surrogate or env var), never printed."""
    if HAVE_MUSE_CREDENTIALS:
        entry = dynamic_credential_entry(CREDENTIAL)
        return str(entry["surrogate"]).strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "no bot token: set TELEGRAM_BOT_TOKEN or run inside a Muse VM "
            "with the custom.telegram connection")
    return token


def check_url(url):
    """Allow only api.telegram.org, via Muse's checker when available."""
    if HAVE_MUSE_CREDENTIALS:
        ensure_allowed_url(url, ALLOWED_HOSTS)
        return
    host = urllib.parse.urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise RuntimeError(f"refusing non-Telegram host: {host}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _redacted_error(exc, token):
    """Re-raise an exception with the token scrubbed from its
    message. HTTPError is preserved as-is (its str() is only
    'HTTP Error <code>: <reason>' and carries no URL); every other
    error becomes a RuntimeError with a redacted message, because
    URL errors embed the full request URL, token included. The
    new error is raised `from None`: chaining (`from exc`) would
    keep the original traceback — URL and token included —
    attached to it."""
    if isinstance(exc, urllib.error.HTTPError):
        raise exc
    raise RuntimeError(bridge_common.redact(str(exc), [token])) from None


# Methods whose sends race with the poller's thinking-draft
# animator: a rich send/draft and an animator keepalive frame for
# the same draft must never be in flight at the same time, or the
# frame can land on top of the worker's text (review finding 2).
_DRAFT_LOCK_METHODS = frozenset({"sendRichMessage", "sendRichMessageDraft"})
_draft_lock_local = threading.local()


@contextlib.contextmanager
def draft_coordination_lock(runtime_dir=None):
    """Hold the shared draft flock (runtime/draft.lock).

    The transport layer takes it around the HTTP call (and its
    activity-log write) for rich sends/drafts; the poller's
    animator takes it across re-read-log -> decide -> send, so a
    keepalive frame can never be decided on a stale log while a
    worker send is in flight. Re-entrant within one thread (the
    animator's locked send goes through call(), which locks
    again); one process serves exactly one bridge runtime, so a
    nested call always wants the same lock. Best-effort: when
    the lock file cannot be opened, the caller proceeds
    unlocked rather than failing the send."""
    depth = getattr(_draft_lock_local, "depth", 0)
    if depth > 0:
        _draft_lock_local.depth = depth + 1
        try:
            yield
        finally:
            _draft_lock_local.depth = depth
        return
    fd = None
    try:
        runtime = runtime_dir or _bridge_runtime_dir()
        os.makedirs(runtime, exist_ok=True)
        fd = os.open(os.path.join(runtime, "draft.lock"),
                     os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            os.close(fd)
            fd = None
    _draft_lock_local.depth = 1
    try:
        yield
    finally:
        _draft_lock_local.depth = 0
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


_log_own_local = threading.local()


@contextlib.contextmanager
def log_own_frames():
    """Tag API calls made inside this block as the caller's own
    coordination frames ("own": true in the activity log). The
    poller's animator wraps its status/keepalive sends in this,
    so the log state machine can tell animator frames from
    worker content by an explicit flag instead of matching
    message text (review finding 5). Thread-local: the tag
    applies to calls made on the same thread, which is exactly
    the thread that entered the block."""
    previous = getattr(_log_own_local, "own", False)
    _log_own_local.own = True
    try:
        yield
    finally:
        _log_own_local.own = previous


def call(method, params=None, timeout=30, finalizes=None):
    """Call a Telegram Bot API method (POST JSON when params are given).

    `finalizes` (a draft id) is recorded in the activity log for
    a sendRichMessage that completes a thinking draft, so the
    poller's animator stops for THAT draft only (finding 1)."""
    token = get_token()
    # Raw token/surrogate, unencoded: Sentinel only replaces the literal
    # hsurr: form in the path. (See module docstring for why the
    # percent-encoded form from url_with_surrogate_path_segment fails
    # with 404.)
    url = f"https://api.telegram.org/bot{token}/{method}"
    check_url(url)
    data = None
    headers = {}
    if params:
        data = json.dumps(params).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=headers, method="POST" if data else "GET"
    )
    # The lock wraps the HTTP call AND the activity-log write:
    # the animator must never observe "request done but log
    # entry not yet written" (finding 2).
    lock = draft_coordination_lock() \
        if method in _DRAFT_LOCK_METHODS else contextlib.nullcontext()
    try:
        with lock:
            if _keepalive_on():
                result = _call_keepalive(url, method, data, headers,
                                         timeout)
                _log_api_call(method, params, result,
                              finalizes=finalizes)
                return result
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=timeout
            ) as response:
                result = read_json_response(response)
                _log_api_call(method, params, result,
                              finalizes=finalizes)
                return result
    except Exception as exc:  # noqa: BLE001 - redacted re-raise
        _redacted_error(exc, token)


def _keepalive_on():
    return os.environ.get("BRIDGE_HTTP_KEEPALIVE", "") == "1"


def _call_keepalive(url, method, data, headers, timeout):
    """The same request through the pooled transport. Errors keep the
    shapes callers already handle: HTTPError for 4xx/5xx, RuntimeError
    for a redirect."""
    import bridge_net
    parsed = urllib.parse.urlparse(url)
    status, reason, hdrs, body = bridge_net.request(
        parsed.hostname, parsed.path, data, headers, timeout, method)
    if 300 <= status < 400:
        raise RuntimeError("redirect refused, verify the endpoint")
    if status >= 400:
        raise urllib.error.HTTPError(url, status, reason, hdrs,
                                     io.BytesIO(body))
    return read_json_response(io.BytesIO(body))


def keepalive_warm(count=2):
    """Pre-open pooled connections (poller, at claim time and while a
    turn is active). No-op unless BRIDGE_HTTP_KEEPALIVE=1."""
    if not _keepalive_on():
        return 0
    import bridge_net
    return bridge_net.warm("api.telegram.org",
                           f"/bot{get_token()}/getMe", count=count)


def net_probe(count=5):
    """Measure fresh-connection vs pooled latency of getMe from THIS
    machine (run it inside Muse before enabling keep-alive)."""
    import bridge_net
    fresh, pooled = [], []
    for _ in range(count):
        t0 = time.monotonic()
        with urllib.request.build_opener(NoRedirect()).open(
                urllib.request.Request(
                    f"https://api.telegram.org/bot{get_token()}/getMe"),
                timeout=20) as response:
            read_json_response(response)
        fresh.append(round((time.monotonic() - t0) * 1000))
    prev = os.environ.get("BRIDGE_HTTP_KEEPALIVE")
    os.environ["BRIDGE_HTTP_KEEPALIVE"] = "1"
    try:
        for _ in range(count + 1):
            t0 = time.monotonic()
            call("getMe")
            pooled.append(round((time.monotonic() - t0) * 1000))
    finally:
        if prev is None:
            os.environ.pop("BRIDGE_HTTP_KEEPALIVE", None)
        else:
            os.environ["BRIDGE_HTTP_KEEPALIVE"] = prev
        bridge_net.close_all()
    return {"fresh_ms": fresh, "pooled_ms": pooled[1:],
            "pooled_first_ms": pooled[0],
            "note": "pooled_ms should be roughly one round trip; if it "
                    "is not clearly below fresh_ms, keep keep-alive off"}


# Message-affecting methods recorded in the activity log.
# Read/noise methods (getUpdates, getMe, sendChatAction, ...)
# are deliberately skipped.
_LOG_METHODS = frozenset({
    "sendMessage", "sendRichMessage", "sendRichMessageDraft",
    "editMessageText", "setMessageReaction", "sendPhoto",
    "sendDocument", "sendVoice", "sendAudio", "sendVideo",
    "sendAnimation", "sendSticker", "sendMediaGroup",
    "deleteMessage",
})


def _log_api_call(method, params, result, finalizes=None):
    """Transport-level activity-log entry: EVERY call to a
    message-affecting method through this module is recorded,
    whoever the caller is (poller, helper CLI, worker, any
    bridge script), so no send can bypass the log by skipping
    the CLI layer. Best-effort via _log_draft_update.

    Privacy (finding 5): the entry NEVER carries message text —
    only its length. Animator frames are recognised by the
    explicit "own" flag (see log_own_frames), never by matching
    text, and a final send carries "finalizes": <draft_id> so
    the animator stops for that draft only (finding 1)."""
    if method not in _LOG_METHODS or not isinstance(params, dict):
        return
    fields = {"method": method, "chat_id": params.get("chat_id")}
    if params.get("draft_id") is not None:
        fields["draft_id"] = params.get("draft_id")
    if params.get("message_id") is not None:
        fields["message_id"] = params.get("message_id")
    if isinstance(result, dict):
        res = result.get("result")
        if isinstance(res, dict) and res.get("message_id"):
            fields["sent_message_id"] = res["message_id"]
    text = params.get("text") or params.get("caption")
    rich = params.get("rich_message")
    if text is None and isinstance(rich, dict):
        text = rich.get("html") or rich.get("markdown")
    if text:
        fields["text_len"] = len(str(text))
    if getattr(_log_own_local, "own", False):
        fields["own"] = True
    if finalizes is not None:
        fields["finalizes"] = finalizes
    _log_draft_update("api", **fields)
    _record_sent_messages(params.get("chat_id"), result)


SENT_MESSAGES_FILE = "sent_messages.jsonl"
SENT_MESSAGES_MAX = 2000  # registry tail kept on disk


def _sent_messages_path(runtime_dir=None):
    return os.path.join(runtime_dir or _bridge_runtime_dir(),
                        SENT_MESSAGES_FILE)


def _record_sent_messages(chat_id, result):
    """Record the message ids of a successful send in
    runtime/sent_messages.jsonl (one JSON line per message).

    This registry is what confines the delete_message CLI
    (round-2 review N3): the worker may only delete messages
    the bridge itself sent and recorded here — never arbitrary
    messages in the chat (e.g. the owner's own). Recording is
    transport-level (hooked into _log_api_call, so EVERY send
    through this module is captured, whoever the caller is)
    and best-effort: a registry failure must never fail a
    send. The file is trimmed to its newest SENT_MESSAGES_MAX
    lines whenever it grows past twice that.

    Round-3 review, item 6: appends run under an flock on
    sent_messages.jsonl.lock, and the trim rewrites through
    a temp file + os.replace. Two bridge processes send
    concurrently (the poller and a worker helper), and the
    old lock-free append raced the trim's truncate-rewrite:
    lines appended during the rewrite were lost, and a
    reader could catch the file mid-truncate."""
    try:
        if not isinstance(result, dict) or not result.get("ok"):
            return
        res = result.get("result")
        sent = res if isinstance(res, list) else [res]
        ids = [entry["message_id"] for entry in sent
               if isinstance(entry, dict)
               and isinstance(entry.get("message_id"), int)
               and not isinstance(entry.get("message_id"), bool)]
        if not ids or chat_id is None:
            return
        path = _sent_messages_path()
        import fcntl
        lock_file = open(path + ".lock", "a", encoding="utf-8")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            with open(path, "a", encoding="utf-8") as f:
                for message_id in ids:
                    f.write(json.dumps(
                        {"chat_id": chat_id,
                         "message_id": message_id}) + "\n")
            try:
                if os.path.getsize(path) > 256 * 1024:
                    with open(path, encoding="utf-8") as f:
                        lines = f.readlines()
                    tmp_path = path + ".tmp.%d" % os.getpid()
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        f.writelines(lines[-SENT_MESSAGES_MAX:])
                    os.replace(tmp_path, path)
            except OSError:
                pass
        finally:
            lock_file.close()
    except Exception:  # noqa: BLE001 - registry is best-effort
        pass


def sent_message_registered(chat_id, message_id, runtime_dir=None):
    """True when (chat_id, message_id) is in the sent-message
    registry — i.e. the bridge itself sent that message and
    recorded it. A missing/corrupt registry records nothing,
    so every delete through the confined path is refused."""
    try:
        with open(_sent_messages_path(runtime_dir),
                  encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) \
                        and str(entry.get("chat_id")) == str(chat_id) \
                        and entry.get("message_id") == message_id:
                    return True
    except OSError:
        return False
    return False


def http_retry_after(exc):
    """Return Telegram's retry_after seconds for a 429 HTTPError,
    or None. Reads the error body once — and restores it on
    the original error afterwards (round-5 review N-1: the
    body is a stream, and the poller logs the same error
    after this call, so a later reader must still see it).

    The restore replaces the stream itself, not just the
    bound read methods: an HTTPError is a
    _TemporaryFileWrapper whose `readlines()` and iteration
    delegate to its `file` attribute, while `read()` and
    `readline()` resolve to instance attributes — restoring
    only `fp` left `readlines()` and `list(exc)` reading the
    drained original, and `readinto()` was never rebound at
    all because `BytesIO` has no `peek` and a single
    try/except swallowed that AttributeError (round-5
    follow-up, verified: after the old restore,
    `readlines()` was [] and `list(exc)` was []). Each
    assignment below is guarded separately, so one missing
    method cannot hide the rest. The new stream is a fresh
    BytesIO owned by this error: transplanting the stream
    of a rebuilt error would close it again when that
    rebuilt error is collected (its wrapper finalizer
    closes its file), so `_http_error_with_body` is not
    used here — the raw bytes are read once and re-wrapped
    directly."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 429:
        return None
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - no body, no retry hint
        return None
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    new_fp = io.BytesIO(raw)
    for attr in ("fp", "file"):
        try:
            setattr(exc, attr, new_fp)
        except Exception:  # noqa: BLE001 - restore is best-effort
            pass
    for name in ("read", "readline", "read1", "peek", "readinto"):
        try:
            setattr(exc, name, getattr(new_fp, name))
        except AttributeError:
            pass
    return bridge_common.parse_retry_after_body(
        raw.decode("utf-8", errors="replace"))


class _HTMLTextExtractor(html.parser.HTMLParser):
    """Collect visible text from Telegram HTML for plain fallback."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li", "blockquote", "pre"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def strip_html_tags(text):
    """Return the visible plain text of an HTML message: tags
    removed, entities unescaped, block breaks kept as newlines.
    Used when HTML is too long to send safely or Telegram rejects
    its entities, so the reply still arrives as plain text."""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(str(text))
        parser.close()
    except Exception:  # noqa: BLE001 - fallback must never fail
        return str(text)
    return "".join(parser.parts).strip("\n")


def _http_error_body(exc):
    """Best-effort text of an HTTPError body (read once)."""
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - unreadable body
        return ""


def _http_error_with_body(exc):
    """Read an HTTPError body once and return (error, text):
    `error` is an equivalent HTTPError whose body is still
    readable, `text` is the decoded body. An HTTPError body
    is a stream — reading it drains the original, so a
    handler that inspected it and then re-raised left every
    later reader (the CLI's error printer included) with an
    empty body (round-5 review N-1: send_album drained the
    body and re-raised it empty). Re-raise the returned
    error, never the drained original — a bare `raise` after
    this call re-raises the original, not the rebuilt one."""
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - unreadable body
        return exc, ""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    text = raw.decode("utf-8", errors="replace")
    rebuilt = urllib.error.HTTPError(
        exc.url, exc.code, exc.msg, exc.headers, io.BytesIO(raw))
    return rebuilt, text


def is_parse_entity_error(exc, body=None):
    """True only for Telegram's explicit entity-parse rejection.
    Other 400s are real errors and must not trigger a plain-text
    retry that could duplicate or mask them. `body` may carry
    the error text already read: an HTTPError body is a stream
    and reads empty the second time, so callers that test
    several conditions must read it once and pass it in (round-4
    review B-1: the caption retry never fired because the
    dimensions check had already drained the body)."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 400:
        return False
    if body is None:
        body = _http_error_body(exc)
    body = body.lower()
    return ("can't parse entities" in body
            or "cannot parse entities" in body)


def is_photo_dimensions_error(exc, body=None):
    """True only for Telegram's PHOTO_INVALID_DIMENSIONS
    rejection (a photo whose width/height or ratio it refuses):
    the one album failure a retry as documents can fix. `body`
    is the error text already read, for the same reason as in
    is_parse_entity_error — never read the stream twice."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 400:
        return False
    if body is None:
        body = _http_error_body(exc)
    return "photo_invalid_dimensions" in body.lower()


_ALLOWED_HTML_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "code", "pre", "blockquote", "tg-spoiler",
}


class _HTMLSanitizer(html.parser.HTMLParser):
    """Allow-list sanitizer for Telegram HTML.

    Only Telegram formatting tags survive; text is escaped and
    the output is balanced. Anchor tags are dropped entirely
    (their visible text is kept), so no clickable HTML link can
    leave the helper. Everything else (scripts, event handlers,
    unknown tags) is dropped while its visible text is kept as
    escaped text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.stack = []

    def _close_through(self, tag):
        if tag not in self.stack:
            return
        while self.stack:
            open_tag = self.stack.pop()
            self.parts.append(f"</{open_tag}>")
            if open_tag == tag:
                break

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            self.parts.append("\n")
            return
        if tag not in _ALLOWED_HTML_TAGS:
            return
        attr_text = ""
        attr_map = {str(k).lower(): v for k, v in attrs}
        if tag == "blockquote" and "expandable" in attr_map:
            attr_text = " expandable"
        elif tag == "code":
            cls = attr_map.get("class") or ""
            if re.fullmatch(r"language-[a-z0-9+#-]+", cls):
                attr_text = f' class="{cls}"'
        self.parts.append(f"<{tag}{attr_text}>")
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("p", "div", "li"):
            self.parts.append("\n")
            return
        if tag in _ALLOWED_HTML_TAGS:
            self._close_through(tag)

    def handle_data(self, data):
        self.parts.append(html.escape(data, quote=False))

    def close(self):
        super().close()
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")


def sanitize_html(text):
    """Return Telegram-safe HTML for text (allow-listed tags,
    no anchor tags, escaped text, balanced tags)."""
    parser = _HTMLSanitizer()
    try:
        parser.feed(str(text))
        parser.close()
    except Exception:  # noqa: BLE001 - sanitizer must never fail open
        return html.escape(str(text), quote=False)
    return "".join(parser.parts)


_BARE_URL_RE = re.compile(
    r"(?:https?://|tg://|mailto:|www\.|t\.me/)[^\s<>\"]+"
    r"|(?<![\w@.\-])(?:[a-z0-9\-]+\.)+"
    r"(?:com|org|net|io|me|co|ir|info|biz|dev|app|site|online|xyz|top|"
    r"ai|gg|tv|cc|us|uk|de|fr|ru|cn|jp|in|br|au|ca|it|es|nl|se|no|fi|"
    r"dk|pl|tr|ae|sa|qa|kw|eg|pk|id|my|sg|hk|tw|kr|vn|th|ph|nz|za|mx|"
    r"ar|cl|pe|ve|ua|cz|at|ch|be|pt|gr|hu|ro|bg|hr|sk|si|lt|lv|ee|ie|"
    r"il|kz|uz|az|ge|am|by|md|rs|ba|mk|al|mt|cy|lu|eu|gov|edu|mil|"
    r"int|museum|name|pro|mobi|travel|jobs|asia|tel|cat|coop|aero|"
    r"arpa|onion)\b(?:/[^\s<>\"]*)?",
    re.IGNORECASE)


def strip_urls(text):
    """Replace bare URLs with a neutral placeholder.

    Telegram auto-links bare URLs even when link previews are
    disabled and anchor tags are stripped, so data-driven
    replies (chat/search summaries, media turns) strip them in
    code instead of relying on the worker to remember."""
    return _BARE_URL_RE.sub("[link removed]", str(text))


def visible_html_length(text):
    """Visible character count of HTML after tags/entities are
    resolved — the length Telegram's 4096 limit applies to."""
    return len(strip_html_tags(text))


def _parse_any_chat_id(value):
    """Parse a chat id that may be negative (group chats).
    Returns a non-zero int or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value != 0 else None
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        if digits.isascii() and digits.isdigit():
            try:
                parsed = int(text)
            except ValueError:
                return None
            return parsed if parsed != 0 else None
    return None


def _configured_owner_chat_id():
    """The owner's chat id from the environment or the bridge
    config (the same config the hook and poller read)."""
    for env_name in ("BRIDGE_CHAT_ID", "TELEGRAM_OWNER_CHAT_ID"):
        parsed = bridge_common.parse_chat_id(os.environ.get(env_name))
        if parsed:
            return parsed
    candidates = []
    for env_name in ("TELEGRAM_CONFIG_FILE", "BRIDGE_CONFIG"):
        if os.environ.get(env_name):
            candidates.append(os.environ[env_name])
    candidates.append(os.path.join(_bridge_runtime_dir(), "config.json"))
    for path in candidates:
        config = bridge_common.load_json_file(path)
        if config:
            parsed = bridge_common.parse_chat_id(config.get("chat_id"))
            if parsed:
                return parsed
    return None


def _recent_bridge_chat_ids():
    """Chat ids with a pending bridge payload (recent bridge
    chats, e.g. a group chat awaiting its reply). Read from
    pending.json (and its .bak); anything unreadable simply
    contributes nothing."""
    pending_path = os.environ.get(
        "TELEGRAM_PENDING_FILE",
        os.path.join(_bridge_runtime_dir(), "pending.json"))
    chats = set()
    for path in (pending_path, pending_path + ".bak"):
        data = bridge_common.load_json_file(path)
        if not data:
            continue
        entries = data.get("entries")
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if not isinstance(entry, dict):
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict):
                parsed = _parse_any_chat_id(payload.get("chat_id"))
                if parsed is not None:
                    chats.add(parsed)
    return chats


def allowed_chat_ids():
    """Chats the CLI may message: the configured owner chat,
    TELEGRAM_ALLOWED_CHAT_IDS (comma/space separated), and
    recent bridge chats with pending payloads."""
    allowed = set()
    owner = _configured_owner_chat_id()
    if owner:
        allowed.add(owner)
    raw = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
    for part in raw.replace(",", " ").split():
        parsed = _parse_any_chat_id(part)
        if parsed is not None:
            allowed.add(parsed)
    allowed |= _recent_bridge_chat_ids()
    return allowed


def require_allowed_chat(chat_id, command):
    """Refuse a chat-targeting command aimed outside the
    allowed chats. Returns the parsed chat id. This is the
    prompt-injection boundary: message/file contents can ask
    the agent to message a stranger, but the helper will not."""
    parsed = _parse_any_chat_id(chat_id)
    if parsed is None or parsed not in allowed_chat_ids():
        raise ValueError(
            f"{command} refused: chat_id {chat_id!r} is not the "
            "configured owner chat or a recent bridge chat")
    return parsed


def _send_dirs():
    """Directories send_photo may read from (colon-separated env,
    default: the bridge's outbox directory only)."""
    raw = os.environ.get("TELEGRAM_SEND_PATHS", "")
    if raw.strip():
        return [d for d in raw.split(os.pathsep) if d.strip()]
    return [os.path.join(_bridge_runtime_dir(), "outbox")]


_MULTIPART_CHUNK_BYTES = 1024 * 1024


_MULTIPART_SPOOL_MAX_AGE_SECS = 3600  # a live upload cannot
# outlive its 120s timeout, so anything older is a crash leftover


def _multipart_spool_dir():
    """Disk-backed dir for spooled multipart bodies, or None
    to use the system temp dir. /tmp on this VM is a 512 MB
    tmpfs: a 100 MB group scratch file there IS RAM, which
    defeats the S-6 streaming (the point was to keep file
    bytes out of RAM). The bridge runtime dir is disk-backed,
    so the spool lives under it; creation failure (a
    read-only runtime) falls back to the system temp dir
    instead of breaking the send. Spooled files are
    unlinked at creation, so a crash mid-upload cannot leak
    them; the stale pass below only clears stray files
    someone else dropped in the spool dir (round-5
    follow-up)."""
    try:
        base = os.path.join(_bridge_runtime_dir(), "multipart-spool")
        os.makedirs(base, exist_ok=True)
        now = time.time()
        for name in os.listdir(base):
            path = os.path.join(base, name)
            try:
                if now - os.path.getmtime(path) > \
                        _MULTIPART_SPOOL_MAX_AGE_SECS:
                    os.unlink(path)
            except OSError:
                pass
        return base
    except OSError:
        return None


class _MultipartBody:
    """One multipart upload body, backed by a spooled temp
    file (round-5 review S-6): the old bytearray accumulated
    the whole group in RAM — up to the 100 MB per-group cap —
    even though the file bytes were already read in 1 MiB
    chunks. Small bodies stay in memory (spool threshold
    1 MiB); larger ones spill to disk. http.client streams
    file-like request data in chunks, so the upload never
    holds more than one chunk in RAM. `size` counts every
    byte written: urllib cannot derive a Content-Length from
    a file object, so the caller must send it explicitly —
    without it urllib falls back to chunked transfer
    encoding, which the Bot API does not accept. The spool
    lives under the runtime dir (see _multipart_spool_dir),
    not /tmp, so a spilled body is disk, not RAM."""

    def __init__(self, spool_dir=None):
        if spool_dir is None:
            spool_dir = _multipart_spool_dir()
        self._file = tempfile.SpooledTemporaryFile(
            max_size=_MULTIPART_CHUNK_BYTES, mode="w+b",
            dir=spool_dir)
        self.size = 0

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._file.write(data)
        self.size += len(data)

    def data(self):
        """The request data: the rewound file, readable from
        the start by http.client's chunked sender."""
        self._file.seek(0)
        return self._file

    def close(self):
        self._file.close()


def _append_file_bytes(body, real):
    """Append a file to a multipart body in 1 MiB chunks
    (round-4 review S-6): `body += f.read()` built one whole
    temporary copy of the file next to the body itself, so a
    50 MB upload peaked near 100 MB of file bytes alone.
    Chunked reads keep the extra copy to one chunk. The body
    is a _MultipartBody (round-5 review S-6): its write()
    appends to the spooled file, so no whole-file copy ever
    lands in RAM."""
    with open(real, "rb") as f:
        while True:
            chunk = f.read(_MULTIPART_CHUNK_BYTES)
            if not chunk:
                break
            body.write(chunk)


def call_multipart(method, fields, file_field, file_path, timeout=120,
                   max_bytes=None, require_image=None):
    """Call a Bot API method with a file upload (multipart/form-data).

    fields is a dict of plain form fields; file_field is the name of
    the file part (e.g. "photo" or "document") and file_path the
    local file to send.

    The file must be inside an allow-listed send/outbox directory
    and under the size cap, so a prompt-injected agent cannot upload
    arbitrary files from anywhere on disk. Photos additionally must
    really be images (magic bytes, not extension). The file name is
    escaped before it goes into the multipart header.
    """
    if require_image is None:
        require_image = file_field == "photo"
    if max_bytes is None:
        max_bytes = (bridge_common.MAX_PHOTO_BYTES if require_image
                     else MAX_DOCUMENT_BYTES)
    command = {"photo": "send_photo",
               "voice": "send_voice"}.get(file_field, "send_document")
    allowed = _send_dirs()
    real = None
    for base in allowed:
        try:
            real = bridge_common.validate_inside(base, file_path)
            break
        except ValueError:
            continue
    if real is None:
        raise ValueError(
            "%s refused: %r is outside the allowed directories %s"
            % (command, file_path, allowed))
    if not os.path.isfile(real):
        raise ValueError(
            "%s refused: %r is not a regular file" % (command, file_path))
    if require_image and not bridge_common.is_image_file(real):
        raise ValueError(
            "send_photo refused: %r is not an image file" % file_path)
    size = os.path.getsize(real)
    if size > max_bytes:
        raise ValueError(
            "%s refused: %d bytes exceeds the %d byte cap"
            % (command, size, max_bytes))

    token = get_token()
    url = f"https://api.telegram.org/bot{token}/{method}"
    check_url(url)
    boundary = uuid.uuid4().hex
    body = _MultipartBody()
    try:
        # The body is built inside the try: if the file
        # vanishes mid-build (_append_file_bytes raising),
        # the finally still closes the scratch file
        # (round-5 follow-up — the old build sat before
        # the try and leaked it).
        for name, value in fields.items():
            body.write(f"--{boundary}\r\n".encode("utf-8"))
            body.write((f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                     ).encode("utf-8"))
            body.write(str(value).encode("utf-8") + b"\r\n")
        filename = bridge_common.escape_multipart_filename(
            os.path.basename(real))
        mime, _ = mimetypes.guess_type(real)
        body.write(f"--{boundary}\r\n".encode("utf-8"))
        body.write((f'Content-Disposition: form-data; name="{file_field}"; '
                 f'filename="{filename}"\r\n').encode("utf-8"))
        body.write((f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n"
                 ).encode("utf-8"))
        _append_file_bytes(body, real)
        body.write(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        request = urllib.request.Request(
            url, data=body.data(),
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}",
                     "Content-Length": str(body.size)},
            method="POST")
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout
        ) as response:
            result = read_json_response(response)
            _log_api_call(method, fields, result)
            return result
    except Exception as exc:  # noqa: BLE001 - redacted re-raise
        _redacted_error(exc, token)
    finally:
        body.close()


def call_multipart_media(method, fields, items, timeout=120):
    """Call a Bot API method that uploads several files at once
    (sendMediaGroup). `items` is a list of dicts with "field"
    (the attach name), "path" (local file) and "kind" ("photo"
    or "document"); the caller puts "media" (a JSON string whose
    entries reference attach://<field>) into `fields`. Every
    file must live in an allow-listed send directory and under
    its kind's size cap, exactly like call_multipart, and photo
    items must really be images. Returns (result, [real paths]).
    """
    allowed = _send_dirs()
    resolved = []
    for item in items:
        real = None
        for base in allowed:
            try:
                real = bridge_common.validate_inside(
                    base, item["path"])
                break
            except ValueError:
                continue
        if real is None:
            raise ValueError(
                "send_album refused: %r is outside the allowed "
                "directories %s" % (item["path"], allowed))
        if not os.path.isfile(real):
            raise ValueError(
                "send_album refused: %r is not a regular file"
                % item["path"])
        if item["kind"] == "photo":
            if not bridge_common.is_image_file(real):
                raise ValueError(
                    "send_album refused: %r is not an image file"
                    % item["path"])
            cap = bridge_common.MAX_PHOTO_BYTES
        else:
            cap = MAX_DOCUMENT_BYTES
        size = os.path.getsize(real)
        if size > cap:
            raise ValueError(
                "send_album refused: %d bytes exceeds the %d "
                "byte cap" % (size, cap))
        resolved.append((item, real, size))

    # Per-group cap (round-2 review N2): the multipart body
    # streams from a scratch file (round-5 review S-6), so an
    # uncapped group of ten near-cap files would still need a
    # ~1 GB scratch file. Refuse a group whose TOTAL size
    # exceeds the per-group cap, with a clear error, before a
    # single byte is read.
    total = sum(size for _item, _real, size in resolved)
    if total > ALBUM_MAX_TOTAL_BYTES:
        raise ValueError(
            "send_album refused: the group's total size %d "
            "bytes exceeds the %d byte per-group cap; split "
            "the files into smaller groups"
            % (total, ALBUM_MAX_TOTAL_BYTES))
    resolved = [(item, real) for item, real, _size in resolved]

    token = get_token()
    url = f"https://api.telegram.org/bot{token}/{method}"
    check_url(url)
    boundary = uuid.uuid4().hex
    body = _MultipartBody()
    try:
        # Built inside the try, as in call_multipart: a file
        # vanishing mid-build must still close the scratch
        # file (round-5 follow-up).
        for name, value in fields.items():
            body.write(f"--{boundary}\r\n".encode("utf-8"))
            body.write((f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                     ).encode("utf-8"))
            body.write(str(value).encode("utf-8") + b"\r\n")
        for item, real in resolved:
            filename = bridge_common.escape_multipart_filename(
                os.path.basename(real))
            mime, _ = mimetypes.guess_type(real)
            body.write(f"--{boundary}\r\n".encode("utf-8"))
            body.write((f'Content-Disposition: form-data; '
                     f'name="{item["field"]}"; '
                     f'filename="{filename}"\r\n').encode("utf-8"))
            body.write((f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n"
                     ).encode("utf-8"))
            _append_file_bytes(body, real)
            body.write(b"\r\n")
        body.write(f"--{boundary}--\r\n".encode("utf-8"))
        request = urllib.request.Request(
            url, data=body.data(),
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}",
                     "Content-Length": str(body.size)},
            method="POST")
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout
        ) as response:
            result = read_json_response(response)
            _log_api_call(method, fields, result)
            return result, [real for _item, real in resolved]
    except Exception as exc:  # noqa: BLE001 - redacted re-raise
        _redacted_error(exc, token)
    finally:
        body.close()


ALBUM_MAX_ITEMS = 10  # Telegram media-group limit
# Per-group cap for one media group (round-2 review N2,
# wording round-5 review S-7): the cap is per GROUP, not
# per album — a split file's parts may travel in several
# groups. The multipart body streams from a scratch file
# (round-5 review S-6), so the cap now bounds the scratch
# file, not memory.
ALBUM_MAX_TOTAL_BYTES = 100 * 1024 * 1024


def _album_kind(path):
    """Album item kind for a path: "photo" for a real image,
    else "document". Voice notes can never join an album
    (Telegram limitation), so they are not produced here."""
    return "photo" if bridge_common.is_image_file(path) else "document"


def _album_wire_kind(path):
    """The kind an item can actually go on the wire as.

    An image only qualifies as a Telegram "photo" at or under
    the photo cap; a larger image must travel as a document
    instead of being refused outright (round-2 review B1)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None  # validation below reports the real problem
    if _album_kind(path) == "photo" and size is not None \
            and size <= bridge_common.MAX_PHOTO_BYTES:
        return "photo"
    return "document"


def send_album(chat_id, paths, caption=None, parse_mode=None,
               reply_to=None):
    """Send several files as ONE Telegram media group (album).

    This is the answer to one answer arriving as many separate
    file messages (multi-message audit items 1 and 2): the
    parts of a split large file, or the several files of one
    answer, go out in a single sendMediaGroup call and land as
    one grouped message. Telegram allows 2-10 items per group;
    for more parts the caller sends consecutive albums (see
    send_album_groups, which balances them). The caption (at
    most 1024 visible chars in Telegram, validated up front)
    rides on the FIRST item only. An HTML caption rejected for
    entity parsing retries once as plain stripped text.
    Document items are deleted from the outbox after a
    successful send, like send_document; photos are kept, like
    send_photo. When reply_to names a turn the owner cancelled
    with /stop, the album is suppressed and only the stop
    notice goes out.

    Group types are HOMOGENEOUS (round-2 review B1): the
    sendMediaGroup documentation only allows documents in a
    group with their own kind, and Telegram rejects a mixed
    photo+document group outright. So when any item must go
    as a document, EVERY item goes as a document; only an
    all-photo group (every image within the photo cap) goes
    as photos. An over-photo-cap image degrades to a document
    instead of failing the whole album."""
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    _validate_caption(caption, parse_mode)
    paths = [str(p) for p in paths]
    if not 2 <= len(paths) <= ALBUM_MAX_ITEMS:
        raise ValueError(
            "send_album refused: a media group needs 2-%d items, "
            "got %d" % (ALBUM_MAX_ITEMS, len(paths)))
    wire_kinds = [_album_wire_kind(path) for path in paths]
    if "document" in wire_kinds:
        wire_kinds = ["document"] * len(paths)

    def _build(kinds):
        built_items = []
        built_media = []
        for i, path in enumerate(paths):
            kind = kinds[i]
            _validate_album_item(path, kind)
            field = "file%d" % i
            entry = {"type": kind, "media": "attach://" + field}
            if i == 0 and caption:
                entry["caption"] = (sanitize_html(caption)
                                    if parse_mode == "HTML"
                                    else caption)
                if parse_mode:
                    entry["parse_mode"] = parse_mode
            built_items.append(
                {"field": field, "path": path, "kind": kind})
            built_media.append(entry)
        built_fields = {"chat_id": chat_id,
                        "media": json.dumps(built_media)}
        if reply_to is not None:
            built_fields["reply_to_message_id"] = reply_to
            built_fields["allow_sending_without_reply"] = "true"
        return built_items, built_media, built_fields

    items, media, fields = _build(wire_kinds)
    try:
        result, reals = call_multipart_media(
            "sendMediaGroup", fields, items)
    except urllib.error.HTTPError as exc:
        # Round-5 review N-1: the error body is a stream — read
        # it ONCE and only for 400s (the retry conditions only
        # apply to those), and re-raise a REBUILT error carrying
        # the cached body: the old code read the body for every
        # code and re-raised the drained original, so a caller
        # that needed the body after the re-raise (the CLI's
        # error printer) saw nothing. A bare `raise` here would
        # re-raise the drained original, not the rebuilt one.
        if exc.code != 400:
            raise
        exc, body = _http_error_with_body(exc)
        if "photo" in wire_kinds \
                and is_photo_dimensions_error(exc, body):
            # Round-3 review, item 8: Telegram rejected one
            # photo's dimensions — retry the WHOLE group as
            # documents instead of failing the album.
            wire_kinds = ["document"] * len(paths)
            items, media, fields = _build(wire_kinds)
            stopped = _stopped_reply_result(chat_id, reply_to)
            if stopped is not None:
                return stopped
            result, reals = call_multipart_media(
                "sendMediaGroup", fields, items)
        elif parse_mode == "HTML" and caption \
                and is_parse_entity_error(exc, body):
            media[0]["caption"] = strip_html_tags(caption)
            media[0].pop("parse_mode", None)
            fields["media"] = json.dumps(media)
            stopped = _stopped_reply_result(chat_id, reply_to)
            if stopped is not None:
                return stopped
            result, reals = call_multipart_media(
                "sendMediaGroup", fields, items)
        else:
            raise exc
    if isinstance(result, dict) and result.get("ok"):
        for item, real in zip(items, reals):
            # Cleanup follows the file's NATURAL kind, not the
            # wire type: a photo that had to travel as a
            # document is still kept, like send_photo.
            if _album_kind(item["path"]) == "document":
                try:
                    os.unlink(real)
                except OSError:
                    pass
    return result


def send_album_groups(chat_id, paths, caption=None, parse_mode=None,
                      reply_to=None):
    """Send more than one album's worth of files as consecutive
    media groups, grouped by COUNT and BYTES (round-2 review
    N1, round-3 review BL-1): bridge_common.album_group_plan
    balances the groups (11 files go as 6+5, never 10+1,
    which send_album would refuse) AND keeps every group's
    total size under the per-group cap — grouping by count
    alone let three 50 MB split parts form one 150 MB group
    the transport then refused, breaking the split-then-album
    flow for every file over 100 MB. The caption rides on
    the first item of the FIRST group only. Returns the list
    of per-group results; a stopped reply_to suppresses every
    group and sends only the stop notice."""
    paths = [str(p) for p in paths]
    if len(paths) < 2:
        raise ValueError(
            "send_album_groups refused: need at least 2 files, "
            "got %d" % len(paths))
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return [{"ok": True, "result": {"stopped": True}}]
    sizes = []
    for path in paths:
        try:
            sizes.append(os.path.getsize(path))
        except OSError:
            sizes.append(0)  # send_album reports the real error
    plan = bridge_common.album_group_plan(
        sizes, ALBUM_MAX_ITEMS, ALBUM_MAX_TOTAL_BYTES)
    results = []
    for index, indices in enumerate(plan):
        group = [paths[i] for i in indices]
        # Round-4 review S-4: EVERY group carries the reply_to,
        # not just the first. send_album checks the stop marker
        # for its reply_to, so a /stop landing between groups
        # used to suppress only group one and send the rest
        # anyway; now each group re-checks before sending.
        results.append(send_album(
            chat_id, group,
            caption=caption if index == 0 else None,
            parse_mode=parse_mode,
            reply_to=reply_to))
    return results


def _paths_total_bytes(paths):
    """Total size of the given paths (0 for unreadable ones);
    used to route an album send through the grouping path
    when the per-group cap — not the item count — is what
    forces more than one group."""
    total = 0
    for path in paths:
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def _validate_album_item(path, kind):
    """Up-front validation for one album item, mirroring the
    single-send validators: documents go through the full
    document validator (allow-list, no symlinks, regular file,
    50 MB cap); photos must resolve inside a send directory,
    be real images and fit the photo cap. The transport
    re-validates every file again before upload."""
    if kind == "document":
        return _validate_document_path(path)
    allowed = _send_dirs()
    real = None
    for base in allowed:
        try:
            real = bridge_common.validate_inside(base, path)
            break
        except ValueError:
            continue
    if real is None:
        raise ValueError(
            "send_album refused: %r is outside the allowed "
            "directories %s" % (path, allowed))
    if not bridge_common.is_image_file(real):
        raise ValueError(
            "send_album refused: %r is not an image file" % path)
    if os.path.getsize(real) > bridge_common.MAX_PHOTO_BYTES:
        raise ValueError(
            "send_album refused: %d bytes exceeds the %d byte "
            "photo cap" % (os.path.getsize(real),
                           bridge_common.MAX_PHOTO_BYTES))
    return real


def split_outbox_file(path, part_bytes=DEFAULT_SPLIT_PART_BYTES):
    """Split a file from the send/outbox allow-list into parts
    of at most part_bytes, ready for send_album. The source
    must be a regular non-symlink file inside a send directory
    (same confinement as send_document, minus the size cap —
    splitting is exactly what an over-cap file needs). Parts
    land next to the source. Returns the part paths in order.
    """
    if os.path.islink(path):
        raise ValueError(
            "split_file refused: %r is a symlink" % path)
    allowed = _send_dirs()
    real = None
    for base in allowed:
        try:
            real = bridge_common.validate_inside(base, path)
            break
        except ValueError:
            continue
    if real is None:
        raise ValueError(
            "split_file refused: %r is outside the allowed "
            "directories %s" % (path, allowed))
    if not os.path.isfile(real):
        raise ValueError(
            "split_file refused: %r is not a regular file" % path)
    return bridge_common.split_file_parts(real, part_bytes)


def delete_message(chat_id, message_id, recorded_only=False):
    """Delete one message the bot sent (Bot API deleteMessage).

    Used to clean up transient bridge messages that must not
    linger in the chat — e.g. the stuck watchdog's "still
    working" hint once the turn is handled (multi-message
    audit item 7); the watchdog calls this function directly.

    With recorded_only=True (the CLI path, round-2 review
    N3), the delete is confined to messages the bridge itself
    sent and recorded in the sent-message registry — the same
    style of confinement as the outbox allow-list for sends.
    Without it, a prompt-injected worker could delete ANY
    message in the chat by id, including the owner's own
    messages. Internal bridge callers (the watchdog, the
    placeholder cleanup in edit_rich) already hold ids of
    messages they themselves sent, so they use the plain
    path."""
    message_id = int(message_id)
    if recorded_only and not sent_message_registered(
            chat_id, message_id):
        raise ValueError(
            "delete_message refused: message %d in chat %s is "
            "not in the bridge's sent-message registry; only "
            "messages the bridge itself sent can be deleted "
            "through the CLI" % (message_id, chat_id))
    return call("deleteMessage", {
        "chat_id": chat_id, "message_id": message_id})


def download_dir():
    """The directory downloads are confined to."""
    return os.environ.get(
        "TELEGRAM_DOWNLOAD_DIR",
        os.path.join(_bridge_runtime_dir(), "downloads"))


def download_file(file_id, dest, timeout=120,
                  max_bytes=bridge_common.MAX_DOWNLOAD_BYTES):
    """Download a Telegram file by its file_id.

    `dest` is a directory (a safe file name is generated inside it)
    or a full file path (its directory must be the download dir and
    its name is sanitized). The download is confined to the download
    directory, capped at max_bytes, written to a temp file with
    O_EXCL, then renamed into place. Returns (final_path, bytes).

    The destination is validated BEFORE any network call, so an
    invalid destination never costs a getFile round trip.
    """
    base = os.path.realpath(download_dir())
    os.makedirs(base, exist_ok=True)
    if os.path.isdir(dest) or dest.endswith(os.sep):
        # A directory destination (trailing slash or not) must
        # be the download dir or inside it — never silently
        # reinterpreted when it points somewhere else.
        dest_real = os.path.realpath(dest)
        if dest_real != base:
            bridge_common.validate_inside(base, dest_real)
    else:
        parent = os.path.dirname(os.path.abspath(dest)) or base
        bridge_common.validate_inside(base, parent)
    info = call("getFile", {"file_id": file_id})
    if not info.get("ok"):
        raise RuntimeError(f"getFile failed: {info}")
    result = info.get("result") or {}
    file_path = result.get("file_path")
    if not file_path:
        raise RuntimeError(f"getFile returned no path: {info}")
    file_unique_id = result.get("file_unique_id", "")
    if os.path.isdir(dest) or dest.endswith(os.sep):
        final = bridge_common.safe_download_path(
            base, "file", file_unique_id,
            os.path.basename(file_path))
    else:
        final = bridge_common.safe_download_path(
            base, "file", file_unique_id,
            os.path.basename(dest))
    token = get_token()
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    check_url(url)
    request = urllib.request.Request(url, method="GET")
    total = 0
    fd, tmp_path = tempfile.mkstemp(prefix=".dl-", dir=base)
    try:
        try:
            response_cm = urllib.request.build_opener(NoRedirect()).open(
                request, timeout=timeout)
        except Exception as exc:
            _redacted_error(exc, token)
        try:
            with response_cm as response:
                with os.fdopen(fd, "wb") as f:
                    fd = None
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(
                                "download exceeds the %d byte cap" % max_bytes)
                        f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
        except ValueError:
            # Our own validation error (size cap). It never
            # contains the token, so it propagates unchanged.
            raise
        except Exception as exc:
            _redacted_error(exc, token)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, final)
    finally:
        # Clean up the temp file unless it was renamed into place.
        if os.path.exists(tmp_path):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return final, total


class PartialSendError(RuntimeError):
    """A split send that delivered some chunks and then failed.
    Carries parts_sent (how many chunks reached Telegram) and
    the results so far, so the caller can resume after the last
    delivered chunk instead of re-sending (and duplicating) the
    whole message."""

    def __init__(self, message, parts_sent, parts_total, results):
        super().__init__(message)
        self.parts_sent = parts_sent
        self.parts_total = parts_total
        self.results = results


def _send_chunks(chat_id, chunks, reply_to=None, markup=None,
                 parse_mode=None, protect_content=False,
                 numbered=False):
    """Send pre-split chunks. Only the first chunk carries the
    reply reference and markup. A failure after the first chunk
    raises PartialSendError; a first-chunk failure raises the
    original error, since nothing was delivered. With
    numbered=True and more than one chunk, every chunk is
    prefixed "(i/n) " so the owner can see the split and its
    order instead of guessing which piece follows which
    (multi-message audit item 4); callers split with
    _split_for_send so the prefix never pushes a chunk past
    the Telegram limit."""
    results = []
    total = len(chunks)
    for i, chunk in enumerate(chunks):
        if numbered and total > 1:
            chunk = "(%d/%d) %s" % (i + 1, total, chunk)
        params = {"chat_id": chat_id, "text": chunk,
                  "link_preview_options": {"is_disabled": True}}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if protect_content:
            params["protect_content"] = True
        if reply_to is not None and i == 0:
            params["reply_to_message_id"] = reply_to
            # If the original message was deleted, the reply must
            # not fail the whole send.
            params["allow_sending_without_reply"] = True
        if markup and i == 0:
            params["reply_markup"] = markup
        try:
            results.append(call("sendMessage", params))
        except Exception as exc:  # noqa: BLE001 - partial state
            if i == 0:
                raise
            raise PartialSendError(
                f"send failed at chunk {i + 1}/{len(chunks)}: {exc}",
                parts_sent=i, parts_total=len(chunks),
                results=results) from None
    return results


NUMBERING_RESERVE = 16  # chars reserved for the "(i/n) " prefix


def _split_for_send(text):
    """Split plain text for send_text, reserving room for the
    chunk-numbering prefix when the text must be split at all,
    so a numbered chunk never exceeds Telegram's limit."""
    if len(text) <= bridge_common.MAX_MESSAGE_CHARS:
        return [text] if text else [""]
    return bridge_common.split_text(
        text, limit=bridge_common.MAX_MESSAGE_CHARS
        - NUMBERING_RESERVE)


def send_text(chat_id, text, reply_to=None, markup=None,
              parse_mode=None, protect_content=False,
              strip_urls_flag=False, skip_stop_check=False):
    """Send text, splitting plain text at the 4096-character
    limit. HTML is sanitized first and sent only when its
    visible length fits in one message, so a tag is never split
    across chunks: longer visible text falls back to stripped
    plain text, and only Telegram's explicit can't-parse-
    entities rejection retries once as stripped plain text.
    With strip_urls_flag, bare URLs are removed before any
    sanitizing or splitting, so no chunk can carry one. When
    reply_to names a turn the owner cancelled with /stop, the
    text is suppressed and only the stop notice goes out (the
    notice itself passes skip_stop_check, or it would suppress
    itself)."""
    if reply_to is not None and not skip_stop_check \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return [{"ok": True, "result": {"stopped": True}}]
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    if strip_urls_flag:
        text = strip_urls(text)
    if parse_mode == "HTML":
        sanitized = sanitize_html(text)
        plain = strip_html_tags(sanitized)
        if len(plain) > bridge_common.MAX_MESSAGE_CHARS:
            return _send_chunks(
                chat_id, _split_for_send(plain),
                reply_to=reply_to, markup=markup,
                protect_content=protect_content, numbered=True)
        try:
            return _send_chunks(chat_id, [sanitized],
                                reply_to=reply_to, markup=markup,
                                parse_mode="HTML",
                                protect_content=protect_content)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                exc, body = _http_error_with_body(exc)
            else:
                body = ""
            if not is_parse_entity_error(exc, body):
                raise exc
            return _send_chunks(
                chat_id, _split_for_send(plain),
                reply_to=reply_to, markup=markup,
                protect_content=protect_content, numbered=True)
    return _send_chunks(chat_id, _split_for_send(text),
                        reply_to=reply_to, markup=markup,
                        protect_content=protect_content, numbered=True)


RICH_MAX_CHARS = 32768  # Telegram Rich Message content limit


def _rich_message(text, rtl=False, markdown=False):
    """Build and validate an InputRichMessage (html or markdown)."""
    if not text.strip():
        raise ValueError("rich message refused: empty content")
    if len(text) > RICH_MAX_CHARS:
        raise ValueError(
            f"rich message refused: content is {len(text)} chars, "
            f"over the {RICH_MAX_CHARS} limit")
    rich = {"markdown" if markdown else "html": text}
    if rtl:
        rich["is_rtl"] = True
    return rich


DRAFT_LOG_MAX_BYTES = 1024 * 1024  # rotate the activity log past 1 MB


def _log_draft_update(source, **fields):
    """Append one JSON line to runtime/draft-updates.jsonl.

    The thinking draft has two writers (the poller's animator
    and the worker through this helper); this log is how they
    coordinate (and how an overwrite fight between them gets
    diagnosed). Timestamps are epoch floats. The file rotates
    once past DRAFT_LOG_MAX_BYTES, keeping one .1 rollover
    (finding 5). Best-effort: logging must never break a send."""
    try:
        runtime = _bridge_runtime_dir()
        os.makedirs(runtime, exist_ok=True)
        path = os.path.join(runtime, "draft-updates.jsonl")
        entry = {"ts": time.time(), "src": source}
        entry.update(fields)
        try:
            if os.path.getsize(path) > DRAFT_LOG_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def send_rich(chat_id, html_text, reply_to=None, rtl=False,
              protect_content=False, strip_urls_flag=False,
              markdown=False, draft_id=None):
    """Send a Telegram Rich Message (Bot API 10.1 sendRichMessage).

    Rich HTML goes beyond the sendMessage allow-list: headings,
    lists, real tables, details and media blocks are all allowed,
    so the text is NOT run through sanitize_html; the caller is
    responsible for escaping untrusted text it embeds. With
    strip_urls_flag, bare URLs are removed first, matching the
    data/media-turn rule. rtl sets InputRichMessage.is_rtl so
    Persian renders right-to-left. Raises on API error so the
    caller can fall back to send_text. When this send completes
    a thinking draft, pass draft_id: the activity log records it
    as finalizing THAT draft, so the poller's animator stops for
    it and not for unrelated sends (finding 1)."""
    if draft_id is not None and _key_stopped(f"{chat_id}:{draft_id}"):
        # This send would finalize a cancelled turn's thinking
        # draft: suppress the answer, deliver only the notice.
        _send_stop_notice(chat_id, reply_to=reply_to or draft_id)
        return {"ok": True, "result": {"stopped": True}}
    claim_key = None
    if draft_id is not None:
        # Exactly-once final send: finalizing a turn's draft is THE
        # answer for that key. If another worker already delivered
        # it (or is delivering it right now), do not send a second
        # copy. The claim is released on failure so the caller's
        # own retry is never blocked.
        claim_key = f"{chat_id}:{draft_id}"
        verdict = _claim_final(claim_key)
        if verdict != "ok":
            return {"ok": True, "result": {
                "duplicate_suppressed": True, "reason": verdict}}
    if strip_urls_flag:
        html_text = strip_urls(html_text)
    params = {"chat_id": chat_id,
              "rich_message": _rich_message(html_text, rtl, markdown)}
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = True
    if protect_content:
        params["protect_content"] = True
    try:
        result = call("sendRichMessage", params, timeout=60,
                      finalizes=draft_id)
    except BaseException:
        if claim_key is not None:
            _release_final(claim_key)
        raise
    if claim_key is not None:
        _finish_final(claim_key)
    return result


def _claim_final(key):
    """Claim the final send for a key. Fails OPEN: if the claim
    store itself is unusable the send proceeds (a duplicate is
    better than silence)."""
    try:
        verdict = bridge_common.claim_final_send(
            _bridge_runtime_dir(), key)
        if verdict == "in_flight":
            # Another worker is sending RIGHT NOW. Do not conclude
            # the turn is covered: if that worker dies mid-send the
            # answer would be lost. Wait for it to finish ("sent"),
            # fail ("ok" for us), or for its claim to expire.
            verdict = bridge_common.wait_final_send(
                _bridge_runtime_dir(), key)
        return verdict
    except Exception:  # noqa: BLE001 - never block the answer
        return "ok"


def _finish_final(key):
    try:
        bridge_common.finish_final_send(_bridge_runtime_dir(), key)
    except Exception:  # noqa: BLE001 - best-effort record
        pass


def _release_final(key):
    try:
        bridge_common.release_final_send(_bridge_runtime_dir(), key)
    except Exception:  # noqa: BLE001 - best-effort release
        pass


def _write_draft_sidecar(draft_id, text, rtl, markdown):
    """Mirror a sent draft's full text to
    runtime/draft-last-<draft_id>.html (+ a .json meta sibling),
    so the poller's animator can keep guarding the draft after
    the worker's first write by re-sending this exact content
    when the preview would otherwise expire (finding 3).
    Best-effort: a lost mirror only means the guard falls back
    to status frames."""
    try:
        runtime = _bridge_runtime_dir()
        os.makedirs(runtime, exist_ok=True)
        base = os.path.join(runtime, "draft-last-%d" % int(draft_id))
        tmp = base + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, base + ".html")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"rtl": bool(rtl), "markdown": bool(markdown)}, fh)
        os.replace(tmp, base + ".json")
    except Exception:  # noqa: BLE001 - mirror is best-effort
        pass


def send_rich_draft(chat_id, draft_id, text, rtl=False,
                    markdown=False):
    """Stream a partial Rich Message (sendRichMessageDraft).

    Private chats only. The draft is an ephemeral 30-second
    preview; updates with the same non-zero draft_id animate.
    The caller MUST finalize with send_rich, or the draft simply
    disappears. Drafts may use the draft-only <tg-thinking> block.
    Every successful write is mirrored to a sidecar file so the
    poller's animator can guard the draft (finding 3)."""
    if _key_stopped(f"{int(chat_id)}:{int(draft_id)}"):
        # A cancelled turn stops streaming partials at once.
        return {"ok": True, "result": {"stopped": True}}
    params = {"chat_id": int(chat_id), "draft_id": int(draft_id),
              "rich_message": _rich_message(text, rtl, markdown)}
    result = call("sendRichMessageDraft", params, timeout=30)
    _write_draft_sidecar(draft_id, text, rtl, markdown)
    return result


def edit_rich(chat_id, message_id, text, rtl=False, markdown=False):
    """Replace a message with Rich Message content, via the
    rich_message parameter of editMessageText (Bot API 10.1)."""
    source_key = _placeholder_source_key(chat_id, int(message_id))
    if source_key and _key_stopped(source_key):
        # Editing a cancelled turn's placeholder into its
        # answer: suppress it. The owner gets exactly one stop
        # notice: the key is CLAIMED under the stop lock first
        # (round-2 review B2 — the same claim discipline as
        # _send_stop_notice). If another sender already claimed
        # it, the notice is theirs and the placeholder is
        # deleted rather than turned into a second copy; if we
        # claimed it, the placeholder itself becomes the
        # (single) notice.
        runtime = _bridge_runtime_dir()
        claim_taken = False
        try:
            claimed = bridge_common.claim_stop_notice(
                runtime, _notice_group_keys(runtime, source_key))
            claim_taken = True
        except Exception:  # noqa: BLE001 - fall through to edit
            claimed = [source_key]
        if not claimed:
            # The other sender claimed the notice; the
            # placeholder just goes away. Best-effort
            # (round-3 review, item 3): the placeholder may
            # be undeletable (already deleted, or older than
            # Telegram's 48h delete window) and that must
            # never fail the edit path.
            try:
                delete_message(chat_id, int(message_id))
            except Exception:  # noqa: BLE001 - best-effort
                pass
            return {"ok": True, "result": {"stopped": True}}
        try:
            return edit_text(chat_id, int(message_id),
                             stop_notice())
        except Exception:  # noqa: BLE001 - fall back to a notice
            if claim_taken:
                # Release only a claim this call actually
                # took (round-3 review, item 4).
                try:
                    bridge_common.release_stop_notice(
                        runtime, claimed)
                except Exception:  # noqa: BLE001 - best-effort
                    pass
            _send_stop_notice(chat_id, key=source_key)
            return {"ok": True, "result": {"stopped": True}}
    params = {"chat_id": chat_id, "message_id": int(message_id),
              "rich_message": _rich_message(text, rtl, markdown)}
    return call("editMessageText", params, timeout=60)


MAX_CAPTION_CHARS = 1024  # Telegram's caption limit (visible chars)


def _validate_caption(caption, parse_mode=None):
    """Refuse an over-long caption BEFORE the API call
    (round-2 review N5): Telegram rejects a caption whose
    VISIBLE length exceeds 1024 chars with an opaque 400, so
    check the visible length up front (tags/entities resolved
    for HTML, plain length otherwise) and fail with a clear
    message the worker can act on."""
    if not caption:
        return
    visible = (visible_html_length(caption)
               if parse_mode == "HTML" else len(str(caption)))
    if visible > MAX_CAPTION_CHARS:
        raise ValueError(
            "caption refused: %d visible characters exceeds "
            "Telegram's %d character caption limit; shorten "
            "the caption or send the text as its own message"
            % (visible, MAX_CAPTION_CHARS))


def _caption_fields(chat_id, caption=None, parse_mode=None):
    _validate_caption(caption, parse_mode)
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = (sanitize_html(caption)
                             if parse_mode == "HTML" else caption)
        if parse_mode:
            fields["parse_mode"] = parse_mode
    return fields


def send_photo(chat_id, photo_path, caption=None, parse_mode=None,
               reply_to=None):
    """Send a photo from the send/outbox allow-list. An HTML
    caption rejected for entity parsing retries once as plain
    stripped text, so the photo still arrives. When reply_to
    names a turn the owner cancelled with /stop, the photo is
    suppressed and only the stop notice goes out."""
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    fields = _caption_fields(chat_id, caption, parse_mode)
    if reply_to is not None:
        fields["reply_to_message_id"] = reply_to
        fields["allow_sending_without_reply"] = "true"
    try:
        return call_multipart("sendPhoto", fields, "photo", photo_path)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            exc, body = _http_error_with_body(exc)
        else:
            body = ""
        if parse_mode != "HTML" or not caption \
                or not is_parse_entity_error(exc, body):
            raise exc
        plain_fields = _caption_fields(
            chat_id, strip_html_tags(caption))
        if reply_to is not None:
            plain_fields["reply_to_message_id"] = reply_to
            plain_fields["allow_sending_without_reply"] = "true"
        stopped = _stopped_reply_result(chat_id, reply_to)
        if stopped is not None:
            return stopped
        return call_multipart("sendPhoto", plain_fields, "photo",
                              photo_path)


def _validate_document_path(document_path):
    """Resolve a document path under the send/outbox allow-list.
    Symlinks are refused outright, the resolved path must stay
    under an allow-listed directory (realpath prefix), and the
    target must be a regular file under the 50 MB cap."""
    if os.path.islink(document_path):
        raise ValueError(
            "send_document refused: %r is a symlink" % document_path)
    allowed = _send_dirs()
    real = None
    for base in allowed:
        try:
            real = bridge_common.validate_inside(base, document_path)
            break
        except ValueError:
            continue
    if real is None:
        raise ValueError(
            "send_document refused: %r is outside the allowed "
            "directories %s" % (document_path, allowed))
    try:
        mode = os.lstat(real).st_mode
    except OSError as exc:
        raise ValueError(
            "send_document refused: cannot stat %r" % document_path
        ) from exc
    if not stat.S_ISREG(mode):
        raise ValueError(
            "send_document refused: %r is not a regular file"
            % document_path)
    if os.path.getsize(real) > MAX_DOCUMENT_BYTES:
        raise ValueError(
            "send_document refused: %d bytes exceeds the %d byte cap"
            % (os.path.getsize(real), MAX_DOCUMENT_BYTES))
    return real


def send_document(chat_id, document_path, caption=None,
                  parse_mode=None, reply_to=None):
    """Send a document from the send/outbox allow-list (50 MB
    cap, regular files only, no symlinks). The outbox copy is
    deleted after a successful send so generated files do not
    linger. An HTML caption rejected for entity parsing retries
    once as plain stripped text. When reply_to names a turn the
    owner cancelled with /stop, the document is suppressed and
    only the stop notice goes out."""
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    real = _validate_document_path(document_path)
    fields = _caption_fields(chat_id, caption, parse_mode)
    if reply_to is not None:
        fields["reply_to_message_id"] = reply_to
        fields["allow_sending_without_reply"] = "true"
    try:
        result = call_multipart(
            "sendDocument", fields, "document", real,
            max_bytes=MAX_DOCUMENT_BYTES, require_image=False)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            exc, body = _http_error_with_body(exc)
        else:
            body = ""
        if parse_mode != "HTML" or not caption \
                or not is_parse_entity_error(exc, body):
            raise exc
        plain_fields = _caption_fields(
            chat_id, strip_html_tags(caption))
        if reply_to is not None:
            plain_fields["reply_to_message_id"] = reply_to
            plain_fields["allow_sending_without_reply"] = "true"
        stopped = _stopped_reply_result(chat_id, reply_to)
        if stopped is not None:
            # Return directly: assigning the stopped result to
            # `result` would let the post-send cleanup below
            # delete the outbox file although nothing was sent.
            return stopped
        result = call_multipart(
            "sendDocument", plain_fields, "document", real,
            max_bytes=MAX_DOCUMENT_BYTES, require_image=False)
    if isinstance(result, dict) and result.get("ok"):
        try:
            os.unlink(real)
        except OSError:
            pass
    return result


def _validate_voice_path(voice_path):
    """Resolve a voice path under the send/outbox allow-list.
    Symlinks are refused, the file must be a regular OGG file
    (OggS magic bytes) under the voice size cap."""
    if os.path.islink(voice_path):
        raise ValueError(
            "send_voice refused: %r is a symlink" % voice_path)
    allowed = _send_dirs()
    real = None
    for base in allowed:
        try:
            real = bridge_common.validate_inside(base, voice_path)
            break
        except ValueError:
            continue
    if real is None:
        raise ValueError(
            "send_voice refused: %r is outside the allowed "
            "directories %s" % (voice_path, allowed))
    try:
        mode = os.lstat(real).st_mode
    except OSError as exc:
        raise ValueError(
            "send_voice refused: cannot stat %r" % voice_path
        ) from exc
    if not stat.S_ISREG(mode):
        raise ValueError(
            "send_voice refused: %r is not a regular file"
            % voice_path)
    if os.path.getsize(real) > MAX_VOICE_BYTES:
        raise ValueError(
            "send_voice refused: %d bytes exceeds the %d byte cap"
            % (os.path.getsize(real), MAX_VOICE_BYTES))
    with open(real, "rb") as f:
        magic = f.read(4)
    if magic != b"OggS":
        raise ValueError(
            "send_voice refused: %r is not an OGG file" % voice_path)
    return real


def send_voice(chat_id, voice_path, caption=None, parse_mode=None,
               reply_to=None):
    """Send an OGG/Opus voice note from the send/outbox
    allow-list (10 MB cap, regular files only, no symlinks).
    The outbox copy is deleted after a successful send. An HTML
    caption rejected for entity parsing retries once as plain
    stripped text. When reply_to names a turn the owner
    cancelled with /stop, the voice note is suppressed and only
    the stop notice goes out."""
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    real = _validate_voice_path(voice_path)
    fields = _caption_fields(chat_id, caption, parse_mode)
    if reply_to is not None:
        fields["reply_to_message_id"] = reply_to
        fields["allow_sending_without_reply"] = "true"
    try:
        result = call_multipart(
            "sendVoice", fields, "voice", real,
            max_bytes=MAX_VOICE_BYTES, require_image=False)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            exc, body = _http_error_with_body(exc)
        else:
            body = ""
        if parse_mode != "HTML" or not caption \
                or not is_parse_entity_error(exc, body):
            raise exc
        plain_fields = _caption_fields(
            chat_id, strip_html_tags(caption))
        if reply_to is not None:
            plain_fields["reply_to_message_id"] = reply_to
            plain_fields["allow_sending_without_reply"] = "true"
        stopped = _stopped_reply_result(chat_id, reply_to)
        if stopped is not None:
            # Return directly: assigning the stopped result to
            # `result` would let the post-send cleanup below
            # delete the outbox file although nothing was sent.
            return stopped
        result = call_multipart(
            "sendVoice", plain_fields, "voice", real,
            max_bytes=MAX_VOICE_BYTES, require_image=False)
    if isinstance(result, dict) and result.get("ok"):
        try:
            os.unlink(real)
        except OSError:
            pass
    return result


def _piper_python():
    """Piper interpreter: PIPER_PYTHON, else the piper venv
    under ~/workspace, else the current interpreter."""
    env = os.environ.get("PIPER_PYTHON", "").strip()
    if env:
        return env
    venv = os.path.expanduser(
        "~/workspace/piper-venv/bin/python")
    return venv if os.path.isfile(venv) else sys.executable


def _piper_voice_path(lang):
    """Resolve the Piper voice model for a language."""
    name = PIPER_VOICES.get(lang)
    if name is None:
        raise ValueError(
            "voice_reply refused: unsupported lang %r "
            "(expected fa or en)" % lang)
    voices_dir = os.environ.get(
        "PIPER_VOICES_DIR",
        os.path.expanduser("~/workspace/models/piper"))
    path = os.path.join(voices_dir, name)
    if not os.path.isfile(path):
        raise ValueError(
            "voice_reply refused: Piper voice %r not found in %s"
            % (name, voices_dir))
    return path


def voice_reply(chat_id, lang, text, caption=None, reply_to=None):
    """Synthesize a short voice reply locally with Piper and
    send it as a Telegram voice note. Persian text uses the
    fa voice, English the en voice. Empty or overlong text is
    refused. Temp WAV/OGG files live in the outbox and are
    always cleaned up. When reply_to names a turn the owner
    cancelled with /stop, synthesis never runs and only the
    stop notice goes out."""
    if reply_to is not None \
            and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    if text is None or not str(text).strip():
        raise ValueError("voice_reply refused: empty text")
    text = str(text).strip()
    if len(text) > MAX_VOICE_TEXT_CHARS:
        raise ValueError(
            "voice_reply refused: %d chars exceeds the %d char "
            "cap" % (len(text), MAX_VOICE_TEXT_CHARS))
    voice_path = _piper_voice_path(lang)
    outbox = _send_dirs()[0]
    os.makedirs(outbox, exist_ok=True)
    wav_path = None
    ogg_path = None
    try:
        fd, wav_path = tempfile.mkstemp(
            prefix="voice-", suffix=".wav", dir=outbox)
        os.close(fd)
        fd, ogg_path = tempfile.mkstemp(
            prefix="voice-", suffix=".ogg", dir=outbox)
        os.close(fd)
        piper = subprocess.run(
            [_piper_python(), "-m", "piper", "-m", voice_path,
             "-f", wav_path],
            input=text.encode("utf-8"), capture_output=True,
            timeout=120)
        if piper.returncode != 0 or not os.path.getsize(wav_path):
            raise RuntimeError(
                "voice_reply failed: Piper synthesis failed: %s"
                % piper.stderr.decode("utf-8", "replace")[:500])
        ffmpeg = os.environ.get("FFMPEG_BIN", "ffmpeg")
        conv = subprocess.run(
            [ffmpeg, "-y", "-i", wav_path, "-c:a", "libopus",
             "-b:a", "32k", "-ar", "48000", ogg_path],
            capture_output=True, timeout=60)
        if conv.returncode != 0 or not os.path.getsize(ogg_path):
            raise RuntimeError(
                "voice_reply failed: ffmpeg conversion failed: %s"
                % conv.stderr.decode("utf-8", "replace")[:500])
        return send_voice(chat_id, ogg_path, caption=caption,
                          reply_to=reply_to)
    finally:
        for path in (wav_path, ogg_path):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def set_commands():
    """Register the bot command menu (setMyCommands), scoped to
    the owner's chat so the menu is not a public surface."""
    owner = _configured_owner_chat_id()
    if not owner:
        raise ValueError(
            "set_commands refused: no configured owner chat id")
    return call("setMyCommands", {
        "commands": bot_commands(),
        "scope": {"type": "chat", "chat_id": owner},
    })


def mark_handled(key, handled_path=None):
    """Mark one message handled (see bridge_common.append_handled).
    The path defaults to runtime/handled.txt (or
    TELEGRAM_HANDLED_FILE). Returns True when the key was newly
    added, False when it was already present."""
    path = handled_path or os.environ.get(
        "TELEGRAM_HANDLED_FILE",
        os.path.join(_bridge_runtime_dir(), "handled.txt"))
    return bridge_common.append_handled(path, key)


def mark_ack(key, ack_path=None):
    """Record that work on a message has started (see
    bridge_common.append_ack). While the ack is fresh the scan
    postpones redelivery. The path defaults to the handled
    file's ".ack" sibling (or TELEGRAM_ACK_FILE)."""
    if ack_path:
        path = ack_path
    elif os.environ.get("TELEGRAM_ACK_FILE"):
        path = os.environ["TELEGRAM_ACK_FILE"]
    else:
        handled = os.environ.get(
            "TELEGRAM_HANDLED_FILE",
            os.path.join(_bridge_runtime_dir(), "handled.txt"))
        path = handled + ".ack"
    return bridge_common.append_ack(path, key)


def edit_text(chat_id, message_id, text, markup=None,
              parse_mode=None, strip_urls_flag=False):
    """Edit a sent message. Editing to identical text is a
    Telegram error ('message is not modified'); it is treated as
    success here and reported with unchanged=True. Text over the
    4096-character limit is refused before any network call:
    the worker sends a new message instead of growing one edit
    past Telegram's limit. An HTML entity rejection retries once
    as stripped plain text."""
    if parse_mode not in (None, "HTML"):
        raise ValueError(f"unsupported parse_mode: {parse_mode!r}")
    if strip_urls_flag:
        text = strip_urls(text)
    send_value = text
    plain = text
    if parse_mode == "HTML":
        send_value = sanitize_html(text)
        plain = strip_html_tags(send_value)
    if len(plain) > bridge_common.MAX_MESSAGE_CHARS:
        raise ValueError(
            "edit_message refused: text exceeds the %d character "
            "limit; send a new message instead"
            % bridge_common.MAX_MESSAGE_CHARS)
    params = {"chat_id": chat_id, "message_id": message_id,
              "text": send_value,
              "link_preview_options": {"is_disabled": True}}
    if parse_mode:
        params["parse_mode"] = parse_mode
    if markup:
        params["reply_markup"] = markup
    try:
        return call("editMessageText", params)
    except urllib.error.HTTPError as exc:
        # Round-5 review N-1: the body is a stream — the two
        # checks below already test the cached text, but the
        # final re-raise must carry a rebuilt error whose body
        # is still readable (a bare `raise` re-raises the
        # drained original). Only 400s are inspected.
        if exc.code == 400:
            exc, body = _http_error_with_body(exc)
        else:
            body = ""
        if exc.code == 400 and "message is not modified" in body:
            return {"ok": True, "result": {"message_id": message_id,
                                           "unchanged": True}}
        if parse_mode == "HTML" and exc.code == 400 \
                and ("can't parse entities" in body.lower()
                     or "cannot parse entities" in body.lower()):
            plain_params = {"chat_id": chat_id,
                            "message_id": message_id,
                            "text": plain,
                            "link_preview_options": {
                                "is_disabled": True}}
            if markup:
                plain_params["reply_markup"] = markup
            return call("editMessageText", plain_params)
        raise exc


def _count_handled(handled_path):
    try:
        with open(handled_path, encoding="utf-8",
                  errors="replace") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def _read_scan_failure_count(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            parsed = bridge_common.parse_offset(f.read().strip())
            return parsed if parsed is not None else 0
    except OSError:
        return 0


def bridge_status(runtime_dir=None, now=None):
    """Local bridge health counts as a JSON-safe dict.

    Reads only runtime marker files and returns counts/ages:
    heartbeat age, cycles, errors, pending and dropped counts,
    handled count, scan-failure count, and inbox size. It never
    returns offsets, seen markers, message text, chat IDs, file
    contents, or credentials."""
    runtime = runtime_dir or _bridge_runtime_dir()
    current = time.time() if now is None else float(now)
    heartbeat = bridge_common.load_json_file(
        os.path.join(runtime, "poller-state.json")) or {}
    beat_at = bridge_common.parse_timestamp(heartbeat.get("beat_at"))
    heartbeat_age = None
    if beat_at is not None:
        heartbeat_age = max(0, int(current - beat_at))
    cycles = bridge_common.parse_offset(heartbeat.get("cycles"))
    errors = bridge_common.parse_offset(heartbeat.get("errors"))
    pending_data = bridge_common.load_json_file(
        os.path.join(runtime, "pending.json")) or {}
    entries = pending_data.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    pending_count = 0
    dropped_count = 0
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        pending_count += 1
        if entry.get("dropped"):
            dropped_count += 1
    inbox_path = os.path.join(runtime, "inbox.jsonl")
    try:
        inbox_bytes = os.path.getsize(inbox_path)
    except OSError:
        inbox_bytes = 0
    return {
        "version": bridge_common.bridge_version(),
        "language": bridge_common.current_language(runtime),
        "heartbeat_age_secs": heartbeat_age,
        "poller_alive": heartbeat_age is not None
        and heartbeat_age <= 120,
        "cycles": cycles if cycles is not None else 0,
        "errors": errors if errors is not None else 0,
        "pending_count": pending_count,
        "dropped_count": dropped_count,
        "handled_count": _count_handled(
            os.path.join(runtime, "handled.txt")),
        "scan_failure_count": _read_scan_failure_count(
            os.path.join(runtime, "scan-failures.count")),
        "inbox_bytes": inbox_bytes,
    }


def _payload_hash(data):
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _runtime_file(name, runtime_dir=None, env_name=None):
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    return os.path.join(runtime_dir or _bridge_runtime_dir(), name)


def _write_json_locked(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        bridge_common.atomic_write_json(path, data)
    finally:
        lock_file.close()


def _load_entries(path):
    data = bridge_common.load_json_file(path) or {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


_DAILY_COUNT_KEY_RE = re.compile(
    r"^(confirm|quiz):\d{4}-\d{2}-\d{2}$")


def _load_ui_state(path):
    """Load UI entries plus the persistent daily-cap counters.

    The counters live beside the entries in ui-state.json so
    one atomic write updates both. Entry GC never touches
    them: a daily cap must count creations for the whole
    local day, not only entries still inside their TTL.
    Malformed counter keys/values are dropped rather than
    crashing the helper; the atomic writer keeps a torn
    write from producing a half-valid file in the first
    place."""
    data = bridge_common.load_json_file(path) or {}
    entries = data.get("entries")
    entries = entries if isinstance(entries, dict) else {}
    daily_counts = {}
    raw_counts = data.get("daily_counts")
    if isinstance(raw_counts, dict):
        for key, value in raw_counts.items():
            if isinstance(key, str) \
                    and _DAILY_COUNT_KEY_RE.match(key) \
                    and isinstance(value, int) \
                    and not isinstance(value, bool) and value >= 0:
                daily_counts[key] = value
    return entries, daily_counts


def _save_ui_state(path, entries, daily_counts):
    bridge_common.atomic_write_json(
        path, {"entries": entries, "daily_counts": daily_counts})


def _daily_count_key(kind, current):
    return f"{kind}:{time.strftime('%Y-%m-%d', time.localtime(current))}"


def _seed_daily_count(entries, kind, current):
    """Best-effort upgrade seed from live entries created
    today, used only when no counter exists yet (state
    written before daily counters were stored)."""
    today = time.localtime(current)[:3]
    return sum(
        1 for e in entries.values()
        if isinstance(e, dict) and e.get("kind") == kind
        and isinstance(e.get("created_at"), (int, float))
        and not isinstance(e.get("created_at"), bool)
        and time.localtime(e["created_at"])[:3] == today)


def _gc_ui_entries(entries, now):
    kept = {}
    for entry_id, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        expires = bridge_common.parse_timestamp(entry.get("expires_at"))
        if expires is not None and expires <= now:
            continue
        kept[entry_id] = entry
    return kept


def _entry_bound(entry):
    """True when the entry is bound to the message carrying its
    buttons. Entries written before ui_bind existed have no
    bound flag; they always carried a message id, so a stored
    int id counts as bound for them."""
    if not isinstance(entry, dict):
        return False
    message_id = entry.get("message_id")
    if not isinstance(message_id, int) \
            or isinstance(message_id, bool):
        return False
    if "bound" in entry:
        return entry.get("bound") is True
    return True


def _ui_entry_valid(entry, kind, chat_id, message_id, payload_hash,
                    now, require_bound=False):
    if not isinstance(entry, dict) or entry.get("consumed"):
        return False
    expires = bridge_common.parse_timestamp(entry.get("expires_at"))
    if expires is None or expires <= now:
        return False
    if kind is not None and entry.get("kind") != kind:
        return False
    if chat_id is not None:
        parsed = _parse_any_chat_id(chat_id)
        if parsed is None or entry.get("chat_id") != parsed:
            return False
    if require_bound:
        # The callback must name the exact chat and message the
        # entry was bound to after its preview was sent. A
        # missing id or an unbound entry never validates:
        # omitting the binding must not silently bypass it.
        if chat_id is None:
            return False
        if not _entry_bound(entry):
            return False
        if not isinstance(message_id, int) \
                or isinstance(message_id, bool):
            return False
        if entry.get("message_id") != message_id:
            return False
    elif message_id is not None \
            and entry.get("message_id") != message_id:
        return False
    if payload_hash is not None \
            and entry.get("payload_hash") != payload_hash:
        return False
    return True


MAX_OPEN_CONFIRMS = 3
DAILY_CONFIRM_CAP = 20
DAILY_QUIZ_CAP = 20

# Kinds that execute only through confirm_begin: the plain
# confirmation. (The approvals-mirror approval_action kind
# was deferred in the Claude re-review (N5): it had no
# producer and no consumer, so the "no decisions from
# Telegram" rule for it rested on prompt wording alone. If a
# mirror-originated confirmation is ever needed, re-add it
# with a real producer, its own TTL/daily caps, and tests.)
CONFIRM_KINDS = ("confirm",)
# Two-step confirmation for the sensitive class (W3): the
# first valid tap on a sensitive entry only arms a second
# entry with this TTL; execution needs a tap on that one.
SECOND_STEP_TTL_SECS = 120

# Append-only confirmation audit log (W2): the action ledger
# records reservations and outcomes, but until now nothing
# recorded that a preview was SHOWN, that an entry expired
# undecided, or that an invalid tap was rejected. Every gate
# event lands here as one JSON line — shown / begun /
# committed / failed / expired / rejected_invalid — with the
# entry id and the payload HASH, never the payload itself.
CONFIRM_AUDIT_FILE = "confirm-audit.jsonl"
CONFIRM_AUDIT_EVENTS = ("shown", "first_tap", "begun",
                        "committed", "failed", "expired",
                        "rejected_invalid")


def _audit_command_name(data):
    """The normalized command name of a stored payload, or
    None — the audit log names the command without storing
    the payload (N6)."""
    if not isinstance(data, dict):
        return None
    return bridge_common.normalize_command_name(data.get("command"))


def _confirm_audit(runtime_dir, event, entry_id=None, kind=None,
                   payload_hash=None, detail=None, now=None,
                   step_of=None, command=None):
    """Append one event to runtime/confirm-audit.jsonl.

    Best-effort by design: an audit failure must never break
    the confirmation flow it observes, so OSErrors are
    swallowed — but they are reported on stderr now (N6),
    instead of losing the record invisibly. The line carries
    no payload and no chat data — only the event, the entry
    id, the kind, and the payload hash, which is enough to
    reconstruct what happened from the ledger without storing
    anything sensitive twice. step_of links a second-step
    entry to the first entry it was armed from, and command
    is the normalized command name, so a dispute can be
    reconstructed from the log alone.

    Growth: the file is append-only with no rotation. At the
    20-confirmations-a-day cap each confirmation writes a
    handful of short lines, so growth is a few megabytes a
    year — no rotation is needed now; revisit if the cap or
    the event set grows."""
    if event not in CONFIRM_AUDIT_EVENTS:
        return
    current = time.time() if now is None else float(now)
    record = {"ts": current, "event": event,
              "entry_id": entry_id, "kind": kind,
              "payload_hash": payload_hash}
    if detail:
        record["detail"] = detail
    if step_of is not None:
        record["step_of"] = step_of
    if command is not None:
        record["command"] = command
    path = _runtime_file(CONFIRM_AUDIT_FILE, runtime_dir,
                         "TELEGRAM_CONFIRM_AUDIT_FILE")
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        lock_file = open(path + ".lock", "a", encoding="utf-8")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        finally:
            lock_file.close()
    except OSError as exc:
        # N6: a swallowed audit failure used to be invisible;
        # say so on stderr instead of silently losing the
        # record.
        print(f"confirm audit write failed: {exc}", file=sys.stderr)


def confirm_audit_events(runtime_dir=None):
    """Read the confirmation audit log as a list of event
    dicts (oldest first). A missing or corrupt line never
    breaks the read: bad lines are skipped."""
    path = _runtime_file(CONFIRM_AUDIT_FILE, runtime_dir,
                         "TELEGRAM_CONFIRM_AUDIT_FILE")
    events = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return events
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            events.append(record)
    return events


def _owner_id(runtime_dir=None):
    for env in ("BRIDGE_CHAT_ID", "TELEGRAM_CHAT_ID"):
        parsed = _parse_any_chat_id(os.environ.get(env, ""))
        if parsed is not None:
            return parsed
    config = bridge_common.load_json_file(
        _runtime_file("config.json", runtime_dir,
                      "TELEGRAM_CONFIG_FILE")) or {}
    return _parse_any_chat_id(config.get("chat_id"))


def _derive_source_turn_class(source_key, runtime_dir=None):
    """Derive the turn class of the inbox entry named by
    source_key (``chat:message`` or ``chat:cb:callback_id``)
    by classifying the raw update itself. Returns the class,
    or None when the entry cannot be found or classified.
    The worker never supplies this value: a media/data turn
    is read-only because the update says so, not because the
    worker remembered to pass a flag."""
    if not isinstance(source_key, str) or not source_key.strip():
        return None
    parts = source_key.strip().split(":")
    if len(parts) == 2:
        chat_id = _parse_any_chat_id(parts[0])
        try:
            message_id = int(parts[1])
        except ValueError:
            return None
        callback_id = None
    elif len(parts) == 3 and parts[1] == "cb":
        chat_id = _parse_any_chat_id(parts[0])
        message_id = None
        callback_id = parts[2]
    else:
        return None
    if chat_id is None:
        return None
    owner = _owner_id(runtime_dir)
    if owner is None:
        return None
    path = _runtime_file("inbox.jsonl", runtime_dir,
                         "TELEGRAM_INBOX_FILE")
    try:
        with open(path, "rb") as fh:
            raw_lines = fh.read().splitlines()
    except OSError:
        return None
    for raw in raw_lines:
        try:
            update = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(update, dict):
            continue
        if callback_id is not None:
            cb = update.get("callback_query")
            if not isinstance(cb, dict) \
                    or cb.get("id") != callback_id:
                continue
        else:
            msg = update.get("message")
            if not isinstance(msg, dict) \
                    or msg.get("message_id") != message_id:
                continue
            chat = msg.get("chat")
            if not isinstance(chat, dict) \
                    or chat.get("id") != chat_id:
                continue
        _kind, payload = bridge_common.classify(update, owner)
        if isinstance(payload, dict):
            return payload.get("turn_class")
        return None
    return None


def ui_put(kind, data, chat_id, message_id=None, ttl_secs=1800,
           runtime_dir=None, now=None, source_key=None):
    """Store one short-lived UI-state entry and return it.

    The id is 128 random bits. The entry binds kind, chat,
    payload hash, expiry, and a consumed flag, so a callback
    can be validated and consumed exactly once.

    The message binding is two-phase: the buttons need the
    entry id, so the entry is created before the message that
    carries them exists. Confirm entries therefore start
    unbound and are bound with ui_bind once the preview send
    returns its message id; binding a confirm at creation
    time could only name some other message (for example the
    owner's source message), never the preview. Other kinds
    may still bind at creation when their message already
    exists."""
    if not isinstance(kind, str) or not kind:
        raise ValueError("ui_put refused: kind is required")
    parsed_chat = _parse_any_chat_id(chat_id)
    if parsed_chat is None:
        raise ValueError("ui_put refused: invalid chat binding")
    if message_id is not None and (
            not isinstance(message_id, int)
            or isinstance(message_id, bool) or message_id < 0):
        raise ValueError("ui_put refused: invalid message binding")
    if kind in CONFIRM_KINDS and message_id is not None:
        raise ValueError(
            "ui_put refused: confirm entries bind with ui_bind "
            "after the preview is sent")
    current = time.time() if now is None else float(now)
    derived_turn = None
    if kind in CONFIRM_KINDS:
        if not isinstance(data, dict):
            # B2: a confirm payload that is not an object
            # carries no "command", so no sensitivity could
            # ever be derived from it — a JSON list payload
            # used to execute single-step by default. Refuse
            # it instead of guessing.
            raise ValueError(
                "ui_put refused: confirm payload must be an object")
        if not isinstance(source_key, str) or not source_key.strip():
            raise ValueError(
                "ui_put refused: confirm requires source_key")
        derived_turn = _derive_source_turn_class(
            source_key, runtime_dir)
        if derived_turn in READONLY_TURN_CLASSES:
            raise ValueError(
                "ui_put refused: read-only turn cannot create "
                "a confirmation")
        if derived_turn is None:
            raise ValueError(
                "ui_put refused: unknown source entry")
        if isinstance(data, dict):
            data = dict(data)
            # B1: confirm_step and step_of are server-written
            # only. A sender-supplied confirm_step: 2 used to
            # survive verbatim into the stored payload, so the
            # first tap skipped the first step entirely. Drop
            # both keys: only confirm_begin may write them,
            # when it arms the second-step entry itself.
            data.pop("confirm_step", None)
            data.pop("step_of", None)
            data["source_turn_class"] = derived_turn
            # B2-residual: fail-closed command allow-list.
            # A confirm entry executes exactly one known
            # confirm command. When the payload names a
            # command, the normalized name must be one of
            # them — anything else (a spelling the matcher
            # did not fold, an unknown action, a substring
            # such as "donenow") is refused outright.
            # Defaulting an unknown command to two-step
            # instead would still present an executable
            # confirmation for an action the system does
            # not recognise, and a new command needs a code
            # change to the allow-list, not a silent
            # pass-through. A payload with no "command" at
            # all has no command to classify, so it is
            # sensitive by default (two-step): a done-shaped
            # payload used to execute on the first tap
            # simply by omitting the field.
            raw_command = data.get("command")
            if raw_command is None:
                # B2-residual: no command, no free pass.
                data["sensitive"] = True
            else:
                canonical = bridge_common.normalize_command_name(
                    raw_command)
                if canonical is None or canonical \
                        not in bridge_common.CONFIRM_COMMANDS:
                    raise ValueError(
                        "ui_put refused: unknown confirm command")
                # W3: sensitivity is derived here, never
                # trusted from the caller alone — a payload
                # naming a sensitive-class command is
                # sensitive even when the caller forgot the
                # flag. The key is stamped only when
                # sensitive: payloads are executed verbatim,
                # and an added "sensitive": false would
                # change every ordinary payload (and its hash
                # inputs) for no benefit — absence already
                # means not sensitive to confirm_begin.
                if data.get("sensitive") is True \
                        or bridge_common.command_is_sensitive(
                            canonical):
                    data["sensitive"] = True
    elif source_key is not None:
        derived_turn = _derive_source_turn_class(
            source_key, runtime_dir)
    entry_id = secrets.token_hex(16)
    entry = {
        "id": entry_id,
        "kind": kind,
        "chat_id": parsed_chat,
        "message_id": message_id,
        "bound": message_id is not None,
        "created_at": current,
        "expires_at": current + float(ttl_secs),
        "consumed": False,
        "source_turn_class": derived_turn,
        "payload_hash": _payload_hash(data),
        "data": data,
    }
    path = _runtime_file("ui-state.json", runtime_dir,
                         "TELEGRAM_UI_STATE_FILE")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        loaded_entries, daily_counts = _load_ui_state(path)
        entries = _gc_ui_entries(loaded_entries, current)
        daily_cap = {"confirm": DAILY_CONFIRM_CAP,
                     "quiz": DAILY_QUIZ_CAP}.get(kind)
        daily_key = None
        if daily_cap is not None:
            daily_key = _daily_count_key(kind, current)
            if daily_key not in daily_counts:
                daily_counts[daily_key] = _seed_daily_count(
                    entries, kind, current)
            if daily_counts[daily_key] >= daily_cap:
                _save_ui_state(path, entries, daily_counts)
                raise ValueError(
                    f"ui_put refused: daily {kind} cap reached")
        replaced = []
        if kind in CONFIRM_KINDS:
            open_confirms = sorted(
                (e for e in entries.values()
                 if isinstance(e, dict)
                 and e.get("kind") == kind
                 and not e.get("consumed")),
                key=lambda e: e.get("created_at") or 0)
            while len(open_confirms) >= MAX_OPEN_CONFIRMS:
                oldest = dict(open_confirms.pop(0))
                oldest["expires_at"] = current
                oldest["expired_by_cap"] = True
                entries[oldest["id"]] = oldest
                replaced.append(oldest["id"])
        entries[entry_id] = entry
        if daily_key is not None:
            daily_counts[daily_key] = daily_counts.get(daily_key, 0) + 1
        _save_ui_state(path, entries, daily_counts)
    finally:
        lock_file.close()
    if kind in CONFIRM_KINDS:
        _confirm_audit(runtime_dir, "shown", entry_id=entry_id,
                       kind=kind,
                       payload_hash=entry["payload_hash"],
                       command=_audit_command_name(data),
                       now=current)
        for replaced_id in replaced:
            old = entries.get(replaced_id) or {}
            _confirm_audit(runtime_dir, "expired",
                           entry_id=replaced_id, kind=kind,
                           command=_audit_command_name(
                               old.get("data")),
                           detail="open_cap", now=current)
    result = dict(entry)
    if replaced:
        result["replaced"] = replaced
    return result


def ui_bind(entry_id, message_id, chat_id=None, runtime_dir=None,
            now=None):
    """Bind one UI-state entry to the message carrying its
    buttons, and return the bound entry.

    Call this right after sending the preview message, with
    the message id that send returned. Binding is one-way: a
    live unbound entry binds once, rebinding to the same id
    is an idempotent no-op, and rebinding to a different id,
    or binding a missing, expired, or consumed entry, returns
    None and changes nothing."""
    if not isinstance(entry_id, str) or not entry_id.strip() \
            or any(ch.isspace() for ch in entry_id):
        raise ValueError("ui_bind refused: invalid entry id")
    if not isinstance(message_id, int) \
            or isinstance(message_id, bool) or message_id < 0:
        raise ValueError("ui_bind refused: invalid message binding")
    entry_id = entry_id.strip()
    current = time.time() if now is None else float(now)
    path = _runtime_file("ui-state.json", runtime_dir,
                         "TELEGRAM_UI_STATE_FILE")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        loaded_entries, daily_counts = _load_ui_state(path)
        entries = _gc_ui_entries(loaded_entries, current)
        entry = entries.get(entry_id)
        if not isinstance(entry, dict) or entry.get("consumed"):
            _save_ui_state(path, entries, daily_counts)
            return None
        if chat_id is not None:
            parsed = _parse_any_chat_id(chat_id)
            if parsed is None or entry.get("chat_id") != parsed:
                _save_ui_state(path, entries, daily_counts)
                return None
        if _entry_bound(entry):
            _save_ui_state(path, entries, daily_counts)
            if entry.get("message_id") == message_id:
                return dict(entry)
            return None
        entry = dict(entry)
        entry["message_id"] = message_id
        entry["bound"] = True
        entry["bound_at"] = current
        entries[entry_id] = entry
        _save_ui_state(path, entries, daily_counts)
        return dict(entry)
    finally:
        lock_file.close()


def ui_get(entry_id, kind=None, chat_id=None, message_id=None,
           payload_hash=None, runtime_dir=None, now=None):
    """Return a live UI-state entry copy, or None when it is
    missing, expired, consumed, or bound to another callback."""
    current = time.time() if now is None else float(now)
    path = _runtime_file("ui-state.json", runtime_dir,
                         "TELEGRAM_UI_STATE_FILE")
    entry = _load_entries(path).get(entry_id)
    if not _ui_entry_valid(entry, kind, chat_id, message_id,
                           payload_hash, current):
        return None
    return dict(entry)


def ui_consume(entry_id, kind=None, chat_id=None, message_id=None,
               payload_hash=None, runtime_dir=None, now=None):
    """Atomically consume one non-confirmation UI-state entry.
    The first valid consume returns the entry; replays,
    expired entries, and binding/hash mismatches return None.
    The entry must be bound, and the caller must name the
    callback's chat and message: a consume that omits the
    binding never validates. Confirmation entries are refused
    here entirely; they execute only through confirm_begin,
    which reserves the action ledger."""
    current = time.time() if now is None else float(now)
    path = _runtime_file("ui-state.json", runtime_dir,
                         "TELEGRAM_UI_STATE_FILE")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        loaded_entries, daily_counts = _load_ui_state(path)
        entries = _gc_ui_entries(loaded_entries, current)
        entry = entries.get(entry_id)
        if isinstance(entry, dict) \
                and entry.get("kind") in CONFIRM_KINDS:
            _save_ui_state(path, entries, daily_counts)
            return None
        if chat_id is None or not _ui_entry_valid(
                entry, kind, chat_id, message_id, payload_hash,
                current, require_bound=True):
            _save_ui_state(path, entries, daily_counts)
            return None
        entry = dict(entry)
        entry["consumed"] = True
        entry["consumed_at"] = current
        entries[entry_id] = entry
        _save_ui_state(path, entries, daily_counts)
        return dict(entry)
    finally:
        lock_file.close()


READONLY_TURN_CLASSES = {"media_readonly", "data_readonly"}


def action_reserve(action_key, payload, runtime_dir=None, now=None,
                   turn_class=None):
    """Reserve one action key with its payload hash. Returns
    True only for the first reservation; duplicates return
    False so a confirmed write cannot execute twice. Read-only
    media/data turns can never reserve a write. turn_class is
    required: omitting it refuses the reservation instead of
    reserving with an unknown turn class (T8, Claude APPROVE
    WITH CHANGES 2026-12-09)."""
    if turn_class is None:
        raise ValueError(
            "action_reserve refused: turn_class is required")
    if turn_class in READONLY_TURN_CLASSES:
        raise ValueError(
            "action_reserve refused: read-only turn cannot write")
    key = str(action_key).strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("action_reserve refused: invalid key")
    current = time.time() if now is None else float(now)
    path = _runtime_file("action-ledger.json", runtime_dir,
                         "TELEGRAM_ACTION_LEDGER_FILE")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        entries = _load_entries(path)
        if key in entries:
            return False
        entries[key] = {
            "payload_hash": _payload_hash(payload),
            "state": "reserved",
            "source": "action_reserve",
            "turn_class": turn_class,
            "created_at": current,
        }
        bridge_common.atomic_write_json(path, {"entries": entries})
        return True
    finally:
        lock_file.close()


def action_commit(action_key, payload_hash=None, payload=None,
                  runtime_dir=None, now=None, result="committed"):
    """Commit a reserved action with result committed or failed.
    Returns True only when a reserved entry with the matching
    payload hash transitions; missing, mismatched, or
    already-finished actions return False. A definite tool
    error commits failed so no reservation dangles."""
    if result not in ("committed", "failed"):
        raise ValueError(
            f"action_commit refused: bad result {result!r}")
    key = str(action_key).strip()
    if payload is not None:
        payload_hash = _payload_hash(payload)
    current = time.time() if now is None else float(now)
    path = _runtime_file("action-ledger.json", runtime_dir,
                         "TELEGRAM_ACTION_LEDGER_FILE")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        entries = _load_entries(path)
        entry = entries.get(key)
        if not isinstance(entry, dict) \
                or entry.get("state") != "reserved":
            return False
        # Only a confirm_begin reservation can commit: typed
        # text claiming confirmation creates no execution, and
        # a commit without a confirm_begin reserve fails.
        if entry.get("source") != "confirm_begin" \
                or not key.startswith("confirm:"):
            return False
        if payload_hash is not None \
                and entry.get("payload_hash") != payload_hash:
            return False
        entry = dict(entry)
        entry["state"] = result
        entry["result"] = result
        entry["committed_at" if result == "committed"
              else "failed_at"] = current
        entries[key] = entry
        bridge_common.atomic_write_json(path, {"entries": entries})
        _confirm_audit(
            runtime_dir, result,
            entry_id=key[len("confirm:"):]
            if key.startswith("confirm:") else None,
            kind=entry.get("kind"),
            payload_hash=entry.get("payload_hash"), now=current,
            step_of=entry.get("step_of"),
            command=entry.get("command"))
        return True
    finally:
        lock_file.close()


def confirm_begin(entry_id, kind="confirm", chat_id=None,
                  message_id=None, payload_hash=None,
                  runtime_dir=None, now=None, turn_class=None):
    """Begin one confirmed write exactly once.

    Validates the UI entry (kind, chat/message binding, payload
    hash, expiry, not consumed), reserves the ledger action,
    marks the entry consumed, and returns the exact stored
    payload with its action_id and payload hash. Replays and
    hash mismatches return None. A pre-existing reservation
    returns begun=False with its state (reserved means the
    outcome is unknown and must not be re-executed). Locked
    mode and read-only media/data turns refuse without
    consuming the entry. The returned payload is the stored
    payload, including helper-stamped keys (sensitive,
    source_turn_class, confirm_step on step two) — callers
    compare payloads by hash, never by equality against the
    payload they originally sent (N7).

    The chat and message binding is mandatory: the entry must
    have been bound with ui_bind to the preview message, and
    the callback's chat and message ids must match it. An
    unbound entry, or a call that omits either id, returns
    None instead of silently skipping the binding check."""
    if not isinstance(entry_id, str) or not entry_id.strip() \
            or any(ch.isspace() for ch in entry_id):
        return None
    entry_id = entry_id.strip()
    if kind not in CONFIRM_KINDS:
        # Only confirm kinds execute here: a stale or
        # invented kind (including the deferred
        # approval_action) can never reserve an action.
        return None
    action_id = f"confirm:{entry_id}"
    current = time.time() if now is None else float(now)
    ui_path = _runtime_file("ui-state.json", runtime_dir,
                            "TELEGRAM_UI_STATE_FILE")
    ledger_path = _runtime_file(
        "action-ledger.json", runtime_dir,
        "TELEGRAM_ACTION_LEDGER_FILE")
    for path in (ui_path, ledger_path):
        os.makedirs(os.path.dirname(os.path.abspath(path)),
                    exist_ok=True)
    ui_lock = open(ui_path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(ui_lock, fcntl.LOCK_EX)
        loaded_entries, daily_counts = _load_ui_state(ui_path)
        raw_entry = loaded_entries.get(entry_id)
        entries = _gc_ui_entries(loaded_entries, current)
        entry = entries.get(entry_id)
        payload = entry.get("data") if isinstance(entry, dict) \
            else None
        if not _ui_entry_valid(entry, kind, chat_id, message_id,
                               payload_hash, current,
                               require_bound=True) \
                or _payload_hash(payload) != entry.get(
                    "payload_hash"):
            _save_ui_state(ui_path, entries, daily_counts)
            # W2: an expired entry and an invalid tap are
            # different events in the audit log; the raw
            # (pre-GC) entry is what tells them apart.
            raw_expires = bridge_common.parse_timestamp(
                raw_entry.get("expires_at")) \
                if isinstance(raw_entry, dict) else None
            # N6: the kind is the stored entry's kind, not
            # the caller's argument — the caller may name a
            # different kind, and the log must say what was
            # actually rejected.
            stored_kind = raw_entry.get("kind") \
                if isinstance(raw_entry, dict) else None
            audit_kind = stored_kind or kind
            audit_command = _audit_command_name(
                raw_entry.get("data")) \
                if isinstance(raw_entry, dict) else None
            if raw_expires is not None and raw_expires <= current:
                _confirm_audit(runtime_dir, "expired",
                               entry_id=entry_id, kind=audit_kind,
                               command=audit_command, now=current)
            else:
                _confirm_audit(runtime_dir, "rejected_invalid",
                               entry_id=entry_id, kind=audit_kind,
                               command=audit_command, now=current)
            return None
        if not isinstance(payload, dict):
            # B2: a confirm payload that is not an object
            # carries no command, so no sensitivity could ever
            # be derived from it. ui_put refuses such payloads
            # now; a stored one can only be pre-fix state, and
            # it must never execute single-step by default.
            _save_ui_state(ui_path, entries, daily_counts)
            _confirm_audit(runtime_dir, "rejected_invalid",
                           entry_id=entry_id, kind=kind,
                           now=current)
            return None
        source_turn = entry.get("source_turn_class") or turn_class
        if isinstance(payload, dict) and payload.get(
                "source_turn_class") in READONLY_TURN_CLASSES:
            source_turn = payload.get("source_turn_class")
        if source_turn in READONLY_TURN_CLASSES:
            _save_ui_state(ui_path, entries, daily_counts)
            return {"begun": False, "reason": "media_readonly",
                    "entry_id": entry_id, "action_id": action_id}
        if settings_get(runtime_dir).get("locked"):
            _save_ui_state(ui_path, entries, daily_counts)
            return {"begun": False, "reason": "locked",
                    "entry_id": entry_id, "action_id": action_id}
        if isinstance(payload, dict) \
                and payload.get("sensitive") is True \
                and entry.get("step_of") is None:
            # W3, first tap on a sensitive entry: consume this
            # entry and arm a second-step entry with a short
            # TTL. "Is this step two" is read only from the
            # server-written entry["step_of"] (B1): the
            # payload's own confirm_step is never trusted —
            # ui_put strips any sender-supplied value, and the
            # only entry carrying step_of is the one
            # confirm_begin armed itself below. Nothing is
            # reserved in the ledger yet — the action can only
            # begin from the second entry, and only after the
            # owner taps it on the (edited) preview message it
            # gets bound to.
            step2_id = secrets.token_hex(16)
            step2_data = dict(payload)
            step2_data["confirm_step"] = 2
            step2 = {
                "id": step2_id,
                "kind": entry.get("kind"),
                "chat_id": entry.get("chat_id"),
                "message_id": None,
                "bound": False,
                "created_at": current,
                "expires_at": current + SECOND_STEP_TTL_SECS,
                "consumed": False,
                "source_turn_class": entry.get(
                    "source_turn_class"),
                "payload_hash": _payload_hash(step2_data),
                "data": step2_data,
                "step_of": entry_id,
            }
            consumed = dict(entry)
            consumed["consumed"] = True
            consumed["consumed_at"] = current
            consumed["step2_entry"] = step2_id
            entries[entry_id] = consumed
            entries[step2_id] = step2
            _save_ui_state(ui_path, entries, daily_counts)
            _confirm_audit(runtime_dir, "first_tap",
                           entry_id=entry_id,
                           kind=entry.get("kind"),
                           payload_hash=entry.get("payload_hash"),
                           command=_audit_command_name(payload),
                           detail="second_step", now=current)
            _confirm_audit(runtime_dir, "shown",
                           entry_id=step2_id,
                           kind=entry.get("kind"),
                           payload_hash=step2["payload_hash"],
                           step_of=entry_id,
                           command=_audit_command_name(payload),
                           detail="second_step", now=current)
            return {"begun": False,
                    "reason": "second_step_required",
                    "entry_id": entry_id, "action_id": action_id,
                    "second_entry_id": step2_id,
                    "payload": payload,
                    "payload_hash": step2["payload_hash"],
                    "expires_at": step2["expires_at"]}
        ledger_lock = open(ledger_path + ".lock", "a",
                           encoding="utf-8")
        try:
            fcntl.flock(ledger_lock, fcntl.LOCK_EX)
            ledger = _load_entries(ledger_path)
            existing = ledger.get(action_id)
            consumed = dict(entry)
            consumed["consumed"] = True
            consumed["consumed_at"] = current
            entries[entry_id] = consumed
            if isinstance(existing, dict):
                _save_ui_state(ui_path, entries, daily_counts)
                state = existing.get("state", "reserved")
                return {"begun": False, "entry_id": entry_id,
                        "action_id": action_id,
                        "payload": payload,
                        "payload_hash": entry.get("payload_hash"),
                        "state": state,
                        "unknown": state == "reserved"}
            ledger[action_id] = {
                "payload_hash": entry.get("payload_hash"),
                "state": "reserved",
                "source": "confirm_begin",
                "entry_id": entry_id,
                "kind": entry.get("kind"),
                "turn_class": source_turn,
                "created_at": current,
                # N6: the audit log names the command and
                # links step two to step one without storing
                # the payload.
                "command": _audit_command_name(payload),
                "step_of": entry.get("step_of"),
            }
            # Ledger first: a crash after this write leaves a
            # visible reservation (unknown outcome), never a
            # silent duplicate execution.
            bridge_common.atomic_write_json(
                ledger_path, {"entries": ledger})
            _save_ui_state(ui_path, entries, daily_counts)
            _confirm_audit(runtime_dir, "begun",
                           entry_id=entry_id,
                           kind=entry.get("kind"),
                           payload_hash=entry.get("payload_hash"),
                           step_of=entry.get("step_of"),
                           command=_audit_command_name(payload),
                           now=current)
            return {"begun": True, "entry_id": entry_id,
                    "action_id": action_id, "payload": payload,
                    "payload_hash": entry.get("payload_hash"),
                    "kind": entry.get("kind"),
                    "chat_id": entry.get("chat_id"),
                    "message_id": entry.get("message_id")}
        finally:
            ledger_lock.close()
    finally:
        ui_lock.close()


# --- Approvals mirror flow ----------------------------------------------
# Worker-side flow for the approvals mirror (design section 1).
# The watcher (an agent cron the operator creates) and the
# /approvals answer both drive these helpers; the state itself
# lives in bridge_common (runtime/approvals-mirror.json).
#
# The mirror is notification-only: a mirror message has no
# buttons and no callback, and nothing in this section can
# record or influence a Sentinel decision. The texts are built
# exclusively from the approvals_* locale strings, and only
# three fields ever reach Telegram: the action kind, the
# target at domain/name level, and times — the caller (the
# worker) is responsible for passing only those minimal
# fields; credentials, codes, and content have no parameter
# to travel in.

_FIELD_SENTINEL = "\x00field\x00"


def _approval_field_line(template_key, fmt_key, value, language,
                         runtime):
    """One mirror field line as Telegram HTML: the locale
    label in bold, the free-form value escaped. The label is
    whatever the locale template puts before the placeholder
    (the sentinel finds it without hard-coding either
    language's wording). A template without the placeholder
    (a locale gap) falls back to the escaped composed line,
    so a gap degrades the formatting, never the send."""
    template = bridge_common.get_string(
        template_key, language=language, runtime_dir=runtime,
        **{fmt_key: _FIELD_SENTINEL})
    if _FIELD_SENTINEL not in template:
        return html.escape(template)
    label, _, rest = template.partition(_FIELD_SENTINEL)
    line = "<b>%s</b> %s" % (html.escape(label.strip()),
                             html.escape(value))
    if rest:
        line += html.escape(rest)
    return line


def format_approval_pending(kind_label=None, target=None,
                            time_text=None, language=None,
                            runtime_dir=None):
    """The notification text for one pending approval, as
    Telegram HTML (send it with parse_mode HTML or embed it
    in a rich message — as plain text the tags would show):
    the bold title, the minimal fields that exist (a missing
    field is omitted, never guessed) with bold labels and
    escaped values, the pending status line, and the fixed
    honest notice (design 3-2) — always present, never
    shortened. The free-form fields are sanitized (N3):
    one collapsed line each, length-capped, so a newline or
    a 5000-character value can neither forge a line nor push
    the notice out."""
    runtime = runtime_dir or _bridge_runtime_dir()
    kind_label = bridge_common.sanitize_mirror_field(
        kind_label, bridge_common.MIRROR_FIELD_LIMITS["kind"])
    target = bridge_common.sanitize_mirror_field(
        target, bridge_common.MIRROR_FIELD_LIMITS["target"])
    time_text = bridge_common.sanitize_mirror_field(
        time_text, bridge_common.MIRROR_FIELD_LIMITS["time"])
    lines = ["<b>%s</b>" % html.escape(bridge_common.get_string(
        "approvals_pending_title", language=language,
        runtime_dir=runtime))]
    if kind_label:
        lines.append(_approval_field_line(
            "approvals_field_kind", "kind", kind_label,
            language, runtime))
    if target:
        lines.append(_approval_field_line(
            "approvals_field_target", "target", target,
            language, runtime))
    if time_text:
        lines.append(_approval_field_line(
            "approvals_field_time", "time", time_text,
            language, runtime))
    lines.append(html.escape(bridge_common.get_string(
        "approvals_status_pending", language=language,
        runtime_dir=runtime)))
    lines.append(html.escape(bridge_common.get_string(
        "approvals_notice", language=language,
        runtime_dir=runtime)))
    return "\n".join(lines)


def format_approval_resolved(item, status, time_text=None,
                             language=None, runtime_dir=None):
    """The edit text for a resolved mirror message, as
    Telegram HTML (matching format_approval_pending): the
    bold resolution line for the status, the same minimal
    fields the pending message carried, and the decision
    time. An outcome the history did not establish is
    rendered with the 'unknown' line — never upgraded to a
    guessed decision. The fields are sanitized exactly like
    the pending text (N3) and escaped on the way in."""
    runtime = runtime_dir or _bridge_runtime_dir()
    if status not in bridge_common.MIRROR_STATUSES \
            or status == "pending":
        raise ValueError(
            "format_approval_resolved refused: bad status %r"
            % (status,))
    kind = target = None
    if isinstance(item, dict):
        kind = bridge_common.sanitize_mirror_field(
            item.get("kind"),
            bridge_common.MIRROR_FIELD_LIMITS["kind"])
        target = bridge_common.sanitize_mirror_field(
            item.get("target"),
            bridge_common.MIRROR_FIELD_LIMITS["target"])
    time_text = bridge_common.sanitize_mirror_field(
        time_text, bridge_common.MIRROR_FIELD_LIMITS["time"])
    lines = ["<b>%s</b>" % html.escape(bridge_common.get_string(
        "approvals_resolved_%s" % status, language=language,
        runtime_dir=runtime))]
    if kind:
        lines.append(_approval_field_line(
            "approvals_field_kind", "kind", kind,
            language, runtime))
    if target:
        lines.append(_approval_field_line(
            "approvals_field_target", "target", target,
            language, runtime))
    if time_text:
        lines.append(_approval_field_line(
            "approvals_decision_time", "time", time_text,
            language, runtime))
    return "\n".join(lines)


def _mirror_send_result_id(results):
    """The message id of a send_text result list, or None."""
    if isinstance(results, list) and results:
        first = results[0]
        if isinstance(first, dict):
            result = first.get("result")
            if isinstance(result, dict):
                message_id = result.get("message_id")
                if isinstance(message_id, int) \
                        and not isinstance(message_id, bool):
                    return message_id
    return None


# Cap on the mirror error text kept for classification and
# for the reconcile_error / edit_failed results: a few
# hundred characters always cover Telegram's description,
# and an unbounded proxy error page must not ride into the
# results (round-5 review item 3).
_MIRROR_ERROR_TEXT_LIMIT = 500


def _mirror_edit_error_text(exc):
    """Text to classify an edit error by: str(exc) plus, for
    a 400 HTTPError, the response body. A real Telegram edit
    failure raises HTTPError whose str() is only 'HTTP Error
    400: Bad Request' — the description ('Bad Request:
    message to edit not found') lives in the body (round-4
    review item 1: the classifier never matched a real
    Telegram error, so reconcile_abandoned never fired in
    production). Only a 400 body is appended: Telegram's
    edit descriptions ride on a 400, while any other status
    (a proxy's 502 page, say) can contain the same words by
    accident and must not steer the classifier (round-5
    review item 3) — which is also why the guard lives
    here: both production paths classify on this extracted
    text, not on the exception. The body is a stream, but
    nothing after this point needs it again — the callers
    only keep the text, capped at _MIRROR_ERROR_TEXT_LIMIT."""
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError) \
            and exc.code == 400:
        body = _http_error_body(exc)
        if body:
            text = text + " " + body
    return text[:_MIRROR_ERROR_TEXT_LIMIT]


def _mirror_edit_error_is_gone(exc):
    """True when an edit error means the message is gone for
    good (N4): Telegram's 'message to edit not found' (the
    owner deleted the mirror message) or 'message can't be
    edited' (too old to edit). Any other error is transient
    and retried by the next cycle. `exc` may be an exception
    or the error text already extracted from one — the
    reconcile helper returns text, not the exception, and
    _mirror_edit_error_text passes a string through
    unchanged, so both forms classify the same way. An
    HTTPError only counts on a 400: that is the status
    carrying Telegram's edit descriptions (round-5 review
    item 3)."""
    if isinstance(exc, urllib.error.HTTPError) \
            and exc.code != 400:
        return False
    text = _mirror_edit_error_text(exc).lower()
    return "message to edit not found" in text \
        or "message can't be edited" in text


def _mirror_send(chat_id, text):
    """The mirror's own send: always HTML (the format_*
    builders return HTML), through send_text so the HTML is
    sanitized first and a parse failure still falls back to
    stripped plain text instead of losing the notification."""
    return send_text(chat_id, text, parse_mode="HTML")


def _mirror_edit(chat_id, message_id, text):
    """The mirror's own edit: always HTML, matching
    _mirror_send, so a resolved message renders exactly like
    the pending one it replaces."""
    return edit_text(chat_id, message_id, text, parse_mode="HTML")


def mirror_notify(approval_id, kind_label=None, target=None,
                  requested_at=None, time_text=None, chat_id=None,
                  runtime_dir=None, now=None, send_fn=None):
    """Send the mirror notification for one newly pending
    approval and record the approval_id <-> message_id
    mapping. Claim-first: the mapping is recorded (with no
    message id yet) under the mirror lock BEFORE sending, so
    two overlapping cycles can never both send; a failed send
    discards the claim so a later cycle retries cleanly.

    Returns {"sent": True, "mapped": True, "message_id": ...},
    {"sent": True, "mapped": False, "reason": "mapping_swept",
    ...} when the claim was swept while the send was in
    flight, or {"sent": False, "reason":
    "already_mirrored"|"send_failed", ...}. Only the owner's
    own chat is ever notified.

    Duplicate window (accepted, N2): the claim is recorded
    before the send, so if the send succeeds but the process
    dies before the message id is recorded, the orphaned
    claim is swept after MIRROR_ORPHAN_MAX_AGE_SECS and the
    next cycle sends a second notification for the same
    approval. That duplicate is expected: the timeout window
    after delivery is the price of never sending two
    notifications from overlapping cycles."""
    runtime = runtime_dir or _bridge_runtime_dir()
    owner = _owner_id(runtime)
    if owner is None:
        raise ValueError("mirror_notify refused: owner unknown")
    chat = _parse_any_chat_id(chat_id) if chat_id is not None \
        else owner
    if chat is None or chat != owner:
        raise ValueError(
            "mirror_notify refused: mirror notifies only the "
            "owner's chat")
    current = time.time() if now is None else float(now)
    _item, created = bridge_common.mirror_record_pending(
        runtime, approval_id, chat, None, kind_label, target,
        requested_at, now=current)
    if not created:
        existing = bridge_common.mirror_get(runtime, approval_id)
        return {"sent": False, "reason": "already_mirrored",
                "approval_id": approval_id,
                "message_id": existing.get("message_id")
                if existing else None,
                "status": existing.get("status")
                if existing else None}
    text = format_approval_pending(
        kind_label, target, time_text, runtime_dir=runtime)
    try:
        results = (send_fn or _mirror_send)(chat, text)
    except Exception as exc:  # send failed: release the claim
        bridge_common.mirror_discard(runtime, approval_id)
        return {"sent": False, "reason": "send_failed",
                "approval_id": approval_id, "error": str(exc)}
    message_id = _mirror_send_result_id(results)
    if message_id is None:
        bridge_common.mirror_discard(runtime, approval_id)
        return {"sent": False, "reason": "send_failed",
                "approval_id": approval_id,
                "error": "send returned no message id"}
    filled = bridge_common.mirror_set_message_id(
        runtime, approval_id, message_id, now=current)
    if filled is None:
        # The claim was swept (or re-pointed) while the send
        # was in flight: the message exists, but the mapping
        # does not. Report it honestly — sent with mapped
        # False — instead of claiming a mapping that is not
        # there: this message will never be edited, and the
        # next cycle will notify the approval again (the
        # accepted duplicate window in the docstring).
        return {"sent": True, "mapped": False,
                "approval_id": approval_id,
                "message_id": message_id,
                "reason": "mapping_swept"}
    return {"sent": True, "mapped": True,
            "approval_id": approval_id,
            "message_id": message_id}


def _mirror_reconcile_to_stored(runtime, approval_id, edit_fn):
    """Edit a resolved mirror item's message to its stored
    status, so the message can never disagree with the
    stored outcome. Returns (edited, error): edited is True
    when the edit landed, error is the failure text when it
    did not. Used when a resolve loses the race (N1), when
    a concurrent winner resolved first, and when a flagged
    item is retried."""
    item = bridge_common.mirror_get(runtime, approval_id)
    if item is None or item.get("status") == "pending" \
            or item.get("message_id") is None:
        return False, None
    try:
        (edit_fn or _mirror_edit)(
            item.get("chat_id"), item.get("message_id"),
            format_approval_resolved(
                item, item["status"],
                item.get("decision_time_text"),
                runtime_dir=runtime))
        return True, None
    except Exception as exc:
        # The error text must carry the HTTPError body: the
        # classifier matches on it, and str(exc) alone
        # ('HTTP Error 400: Bad Request') never contains the
        # description (round-4 review item 1).
        return False, _mirror_edit_error_text(exc)


def mirror_resolve(approval_id, status, time_text=None,
                   runtime_dir=None, now=None, edit_fn=None):
    """Resolve one mirrored approval: edit its Telegram
    message to the resolution text and record the final
    status. The edit happens BEFORE the state transition, so
    a failed edit leaves the item pending for the next cycle
    instead of a resolved record pointing at a stale message.
    A concurrent resolve that loses the race re-edits the
    message to the stored (winning) status (N1), so the
    message can never disagree with the stored outcome. If
    that re-edit fails, the item is flagged needs_reconcile:
    a later cycle retries the edit through this same call
    instead of the mismatch standing forever. Returns
    {"updated": True, ...} or {"updated": False, "reason":
    "unknown_approval"|"already_resolved"|"edit_failed",
    ...}, always with "edited" (whether this call wrote the
    message)."""
    runtime = runtime_dir or _bridge_runtime_dir()
    if status not in bridge_common.MIRROR_STATUSES \
            or status == "pending":
        raise ValueError(
            "mirror_resolve refused: bad status %r" % (status,))
    item = bridge_common.mirror_get(runtime, approval_id)
    if item is None:
        return {"updated": False, "reason": "unknown_approval",
                "approval_id": approval_id, "edited": False}
    if item.get("status") != "pending":
        if item.get("needs_reconcile"):
            # A previous resolve lost its re-edit: retry it
            # now, against the stored outcome.
            edited, error = _mirror_reconcile_to_stored(
                runtime, approval_id, edit_fn)
            if edited:
                bridge_common.mirror_clear_needs_reconcile(
                    runtime, approval_id, now=now)
                return {"updated": False,
                        "reason": "already_resolved",
                        "approval_id": approval_id,
                        "status": item.get("status"),
                        "edited": True, "reconciled": True}
            if error is not None \
                    and _mirror_edit_error_is_gone(error):
                # The message is gone for good (deleted, or
                # too old to edit): no later cycle can ever
                # reconcile it, so clear the flag instead of
                # retrying it on every cycle until the
                # 7-day prune.
                bridge_common.mirror_clear_needs_reconcile(
                    runtime, approval_id, now=now)
                return {"updated": False,
                        "reason": "already_resolved",
                        "approval_id": approval_id,
                        "status": item.get("status"),
                        "edited": False,
                        "reconcile_abandoned": True,
                        "reconcile_error": error}
            return {"updated": False,
                    "reason": "already_resolved",
                    "approval_id": approval_id,
                    "status": item.get("status"),
                    "edited": False,
                    "reconcile_error": error}
        return {"updated": False, "reason": "already_resolved",
                "approval_id": approval_id,
                "status": item.get("status"), "edited": False}
    message_id = item.get("message_id")
    edited = False
    if message_id is not None:
        text = format_approval_resolved(
            item, status, time_text, runtime_dir=runtime)
        try:
            (edit_fn or _mirror_edit)(
                item.get("chat_id"), message_id, text)
            edited = True
        except Exception as exc:
            failures = bridge_common.mirror_note_edit_failed(
                runtime, approval_id, now=now)
            # Build the error text once and classify on that
            # same string: _mirror_edit_error_text reads the
            # HTTPError body, which is a stream — asking again
            # would find it drained. The edit_failed result
            # below returns this text, so it carries the body
            # description exactly like the flagged path's
            # reconcile_error (round-5 review item 2: it used
            # to return bare str(exc) and drop the body).
            error_text = _mirror_edit_error_text(exc)
            gone = _mirror_edit_error_is_gone(error_text)
            # A concurrent winner may have resolved the item
            # while this edit was in flight: re-read before
            # concluding the edit failed, or this call would
            # report edit_failed for an item that is already
            # resolved — and no later cycle would retry the
            # message, which still shows the stale text.
            current_item = bridge_common.mirror_get(
                runtime, approval_id)
            if current_item is not None \
                    and current_item.get("status") != "pending":
                edited, error = _mirror_reconcile_to_stored(
                    runtime, approval_id, edit_fn)
                if edited:
                    return {"updated": False,
                            "reason": "already_resolved",
                            "approval_id": approval_id,
                            "status": current_item.get("status"),
                            "edited": True}
                bridge_common.mirror_mark_needs_reconcile(
                    runtime, approval_id, now=now)
                return {"updated": False,
                        "reason": "already_resolved",
                        "approval_id": approval_id,
                        "status": current_item.get("status"),
                        "edited": False,
                        "reconcile_error": error}
            current = time.time() if now is None else float(now)
            first_failed = bridge_common.parse_timestamp(
                current_item.get("edit_first_failed_at")
                if isinstance(current_item, dict) else None)
            window_ok = first_failed is not None \
                and current - first_failed >= \
                bridge_common.MIRROR_MIN_EDIT_FAILURE_WINDOW_SECS
            if gone or (failures is not None and failures
                        >= bridge_common.MIRROR_MAX_EDIT_FAILURES
                        and window_ok):
                # N4: the message is gone, or it has failed
                # to edit on every cycle for N attempts
                # spanning the window — the item must not
                # stay pending forever. Record the resolution
                # without an edit.
                updated = bridge_common.mirror_mark_resolved(
                    runtime, approval_id, status,
                    time_text=time_text, now=now)
                if updated is not None:
                    return {"updated": True,
                            "approval_id": approval_id,
                            "status": status,
                            "message_id": message_id,
                            "edited": False,
                            "message_gone": gone,
                            "edit_failures": failures}
            return {"updated": False, "reason": "edit_failed",
                    "approval_id": approval_id, "error": error_text,
                    "edited": False, "edit_failures": failures}
    updated = bridge_common.mirror_mark_resolved(
        runtime, approval_id, status, time_text=time_text, now=now)
    if updated is None:
        # N1: this call lost the race — another cycle
        # resolved the approval first, after its own edit.
        # This call already edited the message to ITS status
        # above, so re-edit it to the stored (winning)
        # status: the message must never disagree with the
        # stored outcome. The winner's decision time is
        # stored on the item, so the re-edit reproduces the
        # winner's text exactly.
        winner = bridge_common.mirror_get(runtime, approval_id)
        if winner is not None \
                and winner.get("status") != "pending" \
                and winner.get("message_id") is not None:
            edited, error = _mirror_reconcile_to_stored(
                runtime, approval_id, edit_fn)
            if not edited:
                # The message still shows this call's status
                # while the stored outcome is the winner's:
                # flag it, so a later cycle retries the
                # re-edit instead of the mismatch standing
                # forever.
                bridge_common.mirror_mark_needs_reconcile(
                    runtime, approval_id, now=now)
                return {"updated": False,
                        "reason": "already_resolved",
                        "approval_id": approval_id,
                        "status": winner.get("status"),
                        "edited": False,
                        "reconcile_error": error}
        return {"updated": False, "reason": "already_resolved",
                "approval_id": approval_id,
                "status": winner.get("status") if winner else None,
                "edited": edited}
    return {"updated": True, "approval_id": approval_id,
            "status": status, "message_id": message_id,
            "edited": edited}


SETTINGS_MODES = {"short", "deep", "study", "code"}


def chat_rename_record(target_chat_id, old_name, new_name,
                       runtime_dir=None, now=None):
    """Append one chat-rename audit record to
    runtime/chat-renames.jsonl and return it.

    The rename itself is executed by the agent layer
    (chat.rename) through the bridge's confirm gate; this is
    the bridge-side audit the chat-access design asks for, so
    a rename can later be reviewed and undone by hand: old and
    new names are recorded together, next to the target. The
    log is append-only and flock-guarded, like every runtime
    record here; names are sanitized single lines. Raises
    ValueError for a target id that does not validate."""
    cleaned = bridge_common._validate_route_target_id(
        target_chat_id)
    if cleaned is None:
        raise ValueError(
            "chat_rename_record refused: bad target_chat_id")
    runtime = runtime_dir or _bridge_runtime_dir()
    os.makedirs(runtime, exist_ok=True)
    record = {
        "at": time.time() if now is None else float(now),
        "target_chat_id": cleaned,
        "old_name": bridge_common.sanitize_mirror_field(
            old_name, bridge_common.ROUTE_NAME_LIMIT),
        "new_name": bridge_common.sanitize_mirror_field(
            new_name, bridge_common.ROUTE_NAME_LIMIT),
    }
    path = os.path.join(runtime, "chat-renames.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return record


def settings_get(runtime_dir=None):
    """Runtime settings with safe defaults (mode short,
    locked false, language = the install-time config choice or
    the Persian default). Invalid stored values fall back to
    defaults. The language resolves through bridge_common, so
    settings.json wins over config.json exactly like everywhere
    else."""
    path = _runtime_file("settings.json", runtime_dir,
                         "TELEGRAM_SETTINGS_FILE")
    data = bridge_common.load_json_file(path) or {}
    mode = data.get("mode") if data.get("mode") in SETTINGS_MODES \
        else "short"
    locked = data.get("locked") if isinstance(
        data.get("locked"), bool) else False
    runtime = runtime_dir or os.path.dirname(path)
    return {"mode": mode, "locked": locked,
            "language": bridge_common.current_language(runtime)}


def settings_set(mode=None, locked=None, language=None,
                 fast_lane=None, runtime_dir=None):
    """Update runtime settings under a lock with an atomic
    write. Returns the stored settings. A language must be a
    valid code AND have a locale file — /language can never
    strand the bot on a language it has no strings for. The
    fast_lane flag is the owner's /fast choice: it is written
    only when set or already stored, so an unrelated update
    can neither invent it nor drop it."""
    current = settings_get(runtime_dir)
    if mode is not None:
        if mode not in SETTINGS_MODES:
            raise ValueError(f"settings_set refused: bad mode {mode!r}")
        current["mode"] = mode
    if locked is not None:
        if not isinstance(locked, bool):
            raise ValueError("settings_set refused: locked must be bool")
        current["locked"] = locked
    if language is not None:
        code = bridge_common.normalize_language(language)
        if not code or code not in bridge_common.available_languages():
            raise ValueError(
                f"settings_set refused: bad language {language!r}")
        current["language"] = code
    if fast_lane is not None:
        if not isinstance(fast_lane, bool):
            raise ValueError(
                "settings_set refused: fast_lane must be bool")
        current["fast_lane"] = fast_lane
    path = _runtime_file("settings.json", runtime_dir,
                         "TELEGRAM_SETTINGS_FILE")
    stored = bridge_common.load_json_file(path) or {}
    if language is None and "language" not in stored:
        # Do not pin the config/default language into settings
        # as a side effect of an unrelated update: settings only
        # carries a language once one is chosen with /language.
        current.pop("language", None)
    if fast_lane is None \
            and isinstance(stored.get("fast_lane"), bool):
        # Preserve an owner's /fast choice across unrelated
        # updates (the same no-drop rule as language above).
        current["fast_lane"] = stored["fast_lane"]
    _write_json_locked(path, current)
    return settings_get(runtime_dir)


def poller_running(lock_path=None):
    """True when another process holds the poller lock (i.e. the
    poller is running). Used to guard `getupdates`, which would
    otherwise confirm and steal updates before the poller sees
    them."""
    path = lock_path or os.environ.get(
        "TELEGRAM_POLLER_LOCK",
        os.path.join(_bridge_runtime_dir(), "poller.lock"))
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _parse_turn_key(key):
    """Split a handled key into (chat_id, message_id). Keys are
    'chat_id:message_id' for messages and 'chat_id:cb:<id>' for
    callbacks (message_id None there). A malformed chat part is
    a ValueError; a non-numeric message part yields None."""
    chat, _, rest = str(key).partition(":")
    try:
        chat_id = int(chat)
    except ValueError:
        raise ValueError(f"bad turn key: {key!r}") from None
    message_id = None
    if rest and not rest.startswith("cb:"):
        try:
            message_id = int(rest)
        except ValueError:
            message_id = None
    return chat_id, message_id


def turn_begin(key):
    """One-call turn start (fast lane): ack the key AND return
    the effective settings in one helper call, so a simple turn
    needs no separate ack + settings_get round trips. Returns
    {"key", "acked", "settings": {"mode", "locked"}}."""
    mark_ack(key)
    start_ack_keeper(key)
    return {"key": key, "acked": True, "settings": settings_get()}


def start_ack_keeper(key):
    """Start the detached ack keeper for a key when
    BRIDGE_ACK_KEEPER=1 (off by default). The keeper re-acks every
    ~20 s while the machine is alive, so the scan can run a SHORT
    ack TTL (BRIDGE_ACK_TTL_SECS): if the server is replaced the
    keeper dies with it, the ack goes stale in seconds, and the
    message is re-woken in ~1-2 minutes instead of 30. Best-effort:
    a failed spawn only means the long default TTL applies."""
    if os.environ.get("BRIDGE_ACK_KEEPER", "") != "1":
        return None
    try:
        script = os.path.join(REPO_DIR, "poller", "ack_keeper.py")
        ack_path = os.environ.get("TELEGRAM_ACK_FILE") or os.path.join(
            _bridge_runtime_dir(), "handled.txt.ack")
        handled_path = os.environ.get(
            "TELEGRAM_HANDLED_FILE",
            os.path.join(_bridge_runtime_dir(), "handled.txt"))
        return subprocess.Popen(
            [sys.executable, script,
             "--runtime-dir", _bridge_runtime_dir(),
             "--ack-file", ack_path, "--handled-file", handled_path,
             # re-ack at least three times per TTL, but never more
             # often than every 2 s nor less often than every 20 s
             "--interval", str(max(2.0, min(
                 20.0, bridge_common.ACK_TTL_SECS / 3.0))),
             "--", str(key)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
            close_fds=True)
    except Exception:  # noqa: BLE001 - best-effort
        return None


STOP_NOTICE = "⏹ متوقف شد"


def stop_notice(runtime_dir=None):
    """The stop notice in the active language (STOP_NOTICE is
    the Persian default). Read dynamically, so a /language
    change localizes the very next notice."""
    return bridge_common.get_string(
        "stopped_notice",
        runtime_dir=runtime_dir or _bridge_runtime_dir())


def _key_stopped(key):
    """True when the owner cancelled this turn with /stop or
    /stopall (the poller recorded the key in runtime/stop.json).
    Checked on every delivery path that can finalize a turn, so
    a cancelled answer never reaches the chat."""
    try:
        return bridge_common.is_key_stopped(_bridge_runtime_dir(), key)
    except Exception:  # noqa: BLE001 - a bad marker never blocks
        return False


def _reply_stopped(chat_id, reply_to):
    """True when a send threaded to `reply_to` in `chat_id`
    was cancelled — by key OR by media group (round-5 review
    S-1). A late album item that arrived after the stop has a
    key the stop marker never recorded (the stop only knew
    the items that had arrived by then), but the marker does
    record the item's media_group_id, so a send threaded to
    that item is still suppressed. Reads the item's group from
    the runtime inbox; any read failure falls back to the key
    check alone, never to sending."""
    if _key_stopped(f"{chat_id}:{reply_to}"):
        return True
    runtime = _bridge_runtime_dir()
    try:
        marker = bridge_common.load_stop_marker(runtime)
    except Exception:  # noqa: BLE001 - fall back to the key check
        return False
    groups = bridge_common.stopped_media_group_ids(marker)
    if not groups:
        return False
    try:
        lines = bridge_common.read_inbox_lines(
            os.path.join(runtime, "inbox.jsonl"))
    except Exception:  # noqa: BLE001 - fall back to the key check
        return False
    for raw in lines:
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            upd = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, payload = bridge_common.classify(
            upd, chat_id, allow_groups=True)
        if kind is None or not isinstance(payload, dict):
            continue
        if payload.get("chat_id") != chat_id \
                or payload.get("message_id") != reply_to:
            continue
        mgid = payload.get("media_group_id")
        if isinstance(mgid, str) and mgid in groups:
            return True
        return False
    return False


def _stopped_reply_result(chat_id, reply_to):
    """The stopped-result dict when a (re)send threaded to
    `reply_to` was cancelled — and the stop notice has been
    sent — else None. Checked before every retry send, so a
    /stop landing between the first attempt and the retry
    still suppresses it (round-5 review S-4)."""
    if reply_to is not None and _reply_stopped(chat_id, reply_to):
        _send_stop_notice(chat_id, reply_to=reply_to)
        return {"ok": True, "result": {"stopped": True}}
    return None


def _placeholder_source_key(chat_id, placeholder_id):
    """Reverse-lookup a placeholder message id in
    runtime/placeholders.json: returns the source handled key
    ('chat:message') the placeholder belongs to, or None. Used
    so edit_rich on a stopped turn's placeholder is blocked
    just like a direct reply."""
    try:
        path = os.path.join(_bridge_runtime_dir(), "placeholders.json")
        data = bridge_common.load_json_file(path) or {}
    except Exception:  # noqa: BLE001 - best-effort lookup
        return None
    for key, value in data.items():
        if not isinstance(key, str) or not key.startswith(f"{chat_id}:"):
            continue
        if isinstance(value, dict):
            if value.get("placeholder_message_id") == placeholder_id:
                return key
        elif value == placeholder_id:
            return key
    return None


def _notice_group_keys(runtime, key):
    """Every handled key of the media group `key` belongs to,
    read from the runtime inbox (just [key] when the key is
    not an album item or the inbox cannot be read).

    Round-3 review, item 5: the stop notice is claimed per
    GROUP, identically on both sides. The poller claims all
    of a stopped album's keys at once; when this delivery
    path claimed only the primary's key, the poller could
    still claim the siblings and send a SECOND notice for
    the same album. Expanding the claim to the whole group
    here makes the two sides claim the same set, so exactly
    one notice goes out, whoever gets there first."""
    try:
        chat_id = int(str(key).split(":", 1)[0])
    except (ValueError, IndexError):
        return [key]
    inbox_path = os.path.join(runtime, "inbox.jsonl")
    target_group = None
    group_keys = {}
    try:
        lines = bridge_common.read_inbox_lines(inbox_path)
    except Exception:  # noqa: BLE001 - expansion is best-effort
        return [key]
    for raw in lines:
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            upd = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind, payload = bridge_common.classify(
            upd, chat_id, allow_groups=True)
        if kind is None or not isinstance(payload, dict):
            continue
        mgid = payload.get("media_group_id")
        message_id = payload.get("message_id")
        if not isinstance(mgid, str) or not mgid \
                or not isinstance(message_id, int) \
                or isinstance(message_id, bool):
            continue
        item_key = "%s:%s" % (
            payload.get("chat_id") or chat_id, message_id)
        group_keys.setdefault(mgid, []).append(item_key)
        if item_key == key:
            target_group = mgid
    if target_group is None:
        return [key]
    keys = group_keys.get(target_group) or [key]
    if key not in keys:
        keys = [key] + keys
    # Round-4 review S-1: expand ONLY over keys the stop
    # marker recorded. A sibling that arrived AFTER the stop
    # is in the inbox (so the raw group is bigger) but was
    # never claimed by the poller — claiming it here made the
    # helper send a SECOND stop notice for the same album
    # after the poller had already sent the first. The
    # marker's stopped keys are the whole group as stopped;
    # anything outside them gets no new claim and no notice.
    try:
        marker = bridge_common.load_stop_marker(runtime)
    except Exception:  # noqa: BLE001 - marker unreadable
        marker = None
    if marker is None:
        # No marker to consult (absent/corrupt): fall back
        # to the full group rather than dropping a notice
        # the owner is owed.
        return keys
    stopped = bridge_common.stopped_key_set(marker)
    return [k for k in keys if k in stopped]


def _send_stop_notice(chat_id, reply_to=None, key=None):
    """Send the one short notice a stopped turn gets instead of
    its answer. Best-effort: returns True when it was sent.

    Exactly ONE notice per cancelled turn (multi-message audit
    item 5), now race-free (round-2 review B2): the key is
    CLAIMED under the stop lock before sending — whichever side
    (poller or this delivery path) claims it sends the notice,
    and the other side's claim comes back empty so it sends
    nothing. For an album turn the claim covers the WHOLE
    media group (round-3 review, item 5), matching the
    poller's group claim. A failed send releases the claim,
    so the notice is never lost to a transient error — but
    only a claim this call actually took is ever released
    (round-3 review, item 4): when the claim itself raised,
    the keys may belong to the other sender's claim. `key`
    defaults to the reply_to-derived handled key."""
    notice_key = key
    if notice_key is None and reply_to is not None:
        notice_key = f"{chat_id}:{reply_to}"
    runtime = _bridge_runtime_dir()
    claimed = []
    claim_taken = False
    if notice_key is not None:
        try:
            claimed = bridge_common.claim_stop_notice(
                runtime, _notice_group_keys(runtime, notice_key))
            claim_taken = True
        except Exception:  # noqa: BLE001 - dedupe never blocks
            claimed = [notice_key]
        if not claimed:
            return False
    try:
        send_text(chat_id, stop_notice(), reply_to=reply_to,
                  parse_mode="HTML", skip_stop_check=True)
    except Exception:  # noqa: BLE001 - notice is best-effort
        if claimed and claim_taken:
            try:
                bridge_common.release_stop_notice(runtime, claimed)
            except Exception:  # noqa: BLE001 - best-effort release
                pass
        return False
    return True


def reply(key, text, rtl=False, markdown=False, protect_content=False,
          strip_urls_flag=False):
    """One-call turn end (fast lane): send the final rich answer
    for the key's chat and mark the key handled EVEN IF the send
    fails — on failure, one short plain-text fallback send is
    tried first (carrying the same protect_content /
    strip_urls flags as the rich send, so the fallback never
    silently drops a protection the answer was sent with), and
    the key is marked handled either way, so a
    failed final can never strand the turn into a redelivery
    loop or leave the owner with silence. The outcome is
    honest, though: when neither send delivered, the CLI
    reports ok:false and exits non-zero (the key is still
    marked handled — that part is spec). The rich send
    finalizes the key's thinking draft (draft_id == message_id
    by construction) and threads to the source message. Returns
    a dict describing exactly what happened."""
    chat_id, message_id = _parse_turn_key(key)
    outcome = {"key": key, "sent": False, "fallback": False,
               "handled": False, "error": None}
    if _key_stopped(key):
        # The owner cancelled this turn (/stop or /stopall):
        # the answer is suppressed, only the stop notice is
        # delivered, and the key is still marked handled so the
        # turn never redelivers.
        outcome["stopped"] = True
        outcome["notice_sent"] = _send_stop_notice(
            chat_id, reply_to=message_id)
        mark_handled(key)
        outcome["handled"] = True
        return outcome
    try:
        sent = send_rich(chat_id, text, reply_to=message_id, rtl=rtl,
                         protect_content=protect_content,
                         strip_urls_flag=strip_urls_flag,
                         markdown=markdown, draft_id=message_id)
        suppressed = ((sent or {}).get("result") or {}) \
            if isinstance(sent, dict) else {}
        if suppressed.get("duplicate_suppressed"):
            # Another worker already delivered (or is delivering)
            # this turn's answer: do not send a second copy, only
            # make sure the key ends handled.
            outcome["duplicate"] = suppressed.get("reason")
            mark_handled(key)
            outcome["handled"] = True
            return outcome
        outcome["sent"] = True
    except Exception as exc:  # noqa: BLE001 - reported, then fallback
        outcome["error"] = str(exc)
        try:
            plain = strip_html_tags(text).strip()
            if len(plain) > 1000:
                # Mark the cut: a silently truncated fallback
                # reads as a complete (if odd) answer.
                plain = plain[:1000] + "(…)"
            send_text(chat_id, plain or "(empty reply)",
                      reply_to=message_id,
                      protect_content=protect_content,
                      strip_urls_flag=strip_urls_flag)
            outcome["fallback"] = True
        except Exception as exc2:  # noqa: BLE001 - still mark handled
            outcome["error"] = f"{exc}; fallback failed: {exc2}"
    # mark_handled returns False when the key was already there;
    # either way the key is in handled.txt once this returns.
    mark_handled(key)
    outcome["handled"] = True
    return outcome


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("getme", help="Verify the bot token (getMe)")

    p_updates = sub.add_parser("getupdates", help="Poll for new updates")
    p_updates.add_argument("--offset", type=int, default=None)
    p_updates.add_argument("--timeout", type=int, default=0,
                           help="Long-poll seconds (0-50)")
    p_updates.add_argument("--force", action="store_true",
                           help="Run even while the poller holds its lock "
                                "(updates may be stolen from the poller)")

    p_send = sub.add_parser("send", help="Send a text message")
    p_send.add_argument("chat_id")
    p_send.add_argument("text", help="Message text, or - to read stdin")
    p_send.add_argument("--reply-to", type=int, default=None,
                        help="Reply to this message id")
    p_send.add_argument("--markup", default=None,
                        help="JSON reply_markup (e.g. inline keyboard)")
    p_send.add_argument("--menu", default=None, choices=sorted(MENUS),
                        help="Attach a predefined inline keyboard")
    p_send.add_argument("--parse-mode", default=None, choices=["HTML"],
                        help="Format text as Telegram HTML")
    p_send.add_argument("--protect-content", action="store_true",
                        help="Prevent forwarding/saving the message")
    p_send.add_argument("--strip-urls", action="store_true",
                        help="Remove bare URLs from the text")

    p_rich = sub.add_parser(
        "send_rich",
        help="Send a Rich Message (Bot API 10.1): headings, lists, "
             "real tables, up to 32768 chars")
    p_rich.add_argument("chat_id")
    p_rich.add_argument("text", help="Rich HTML, or - to read stdin")
    p_rich.add_argument("--reply-to", type=int, default=None,
                        help="Reply to this message id")
    p_rich.add_argument("--rtl", action="store_true",
                        help="Set is_rtl (use for Persian/Arabic)")
    p_rich.add_argument("--protect-content", action="store_true",
                        help="Prevent forwarding/saving the message")
    p_rich.add_argument("--strip-urls", action="store_true",
                        help="Remove bare URLs from the html")
    p_rich.add_argument("--markdown", action="store_true",
                        help="Content is rich markdown, not rich HTML")
    p_rich.add_argument("--draft-id", type=int, default=None,
                        help="Thinking draft id this send finalizes "
                             "(recorded in the activity log so the "
                             "poller animator stops for this draft)")

    p_richdraft = sub.add_parser(
        "send_rich_draft",
        help="Stream a partial Rich Message draft (30s preview, "
             "private chats only; finalize with send_rich)")
    p_richdraft.add_argument("chat_id")
    p_richdraft.add_argument("draft_id", type=int,
                             help="Non-zero draft identifier")
    p_richdraft.add_argument("text",
                             help="Partial rich content, or - for stdin")
    p_richdraft.add_argument("--rtl", action="store_true",
                             help="Set is_rtl (use for Persian/Arabic)")
    p_richdraft.add_argument("--markdown", action="store_true",
                             help="Content is rich markdown, not rich HTML")

    p_editrich = sub.add_parser(
        "edit_rich",
        help="Edit a message into Rich Message content")
    p_editrich.add_argument("chat_id")
    p_editrich.add_argument("message_id", type=int)
    p_editrich.add_argument("text",
                            help="Rich content, or - to read stdin")
    p_editrich.add_argument("--rtl", action="store_true",
                            help="Set is_rtl (use for Persian/Arabic)")
    p_editrich.add_argument("--markdown", action="store_true",
                            help="Content is rich markdown, not rich HTML")

    p_photo = sub.add_parser("send_photo", help="Send a photo from a file")
    p_photo.add_argument("chat_id")
    p_photo.add_argument("photo_path")
    p_photo.add_argument("caption", nargs="?", default=None)
    p_photo.add_argument("--parse-mode", default=None, choices=["HTML"],
                         help="Format the caption as Telegram HTML")
    p_photo.add_argument("--reply-to", type=int, default=None,
                         help="Message id to reply to")

    p_doc = sub.add_parser("send_document",
                           help="Send a document from a file")
    p_doc.add_argument("chat_id")
    p_doc.add_argument("document_path")
    p_doc.add_argument("caption", nargs="?", default=None)
    p_doc.add_argument("--parse-mode", default=None, choices=["HTML"],
                       help="Format the caption as Telegram HTML")
    p_doc.add_argument("--reply-to", type=int, default=None,
                       help="Message id to reply to")

    p_album = sub.add_parser(
        "send_album",
        help="Send 2-10 files as ONE media group (album): the "
             "parts of a split file, or one answer's files")
    p_album.add_argument("chat_id")
    p_album.add_argument("paths", nargs="+",
                         help="Files to group (2-10)")
    p_album.add_argument("--caption", default=None,
                         help="Caption for the first item only")
    p_album.add_argument("--parse-mode", default=None,
                         choices=["HTML"],
                         help="Format the caption as Telegram HTML")
    p_album.add_argument("--reply-to", type=int, default=None,
                         help="Message id to reply to")

    p_split = sub.add_parser(
        "split_file",
        help="Split an outbox file into numbered parts (for "
             "send_album) and print their paths as JSON")
    p_split.add_argument("path")
    p_split.add_argument("--part-size", type=int,
                         default=DEFAULT_SPLIT_PART_BYTES,
                         help="Max bytes per part (default: "
                              "32 MB, so parts always pack into "
                              "album groups under the 100 MB "
                              "group cap)")

    p_del = sub.add_parser(
        "delete_message", help="Delete one message the bot sent")
    p_del.add_argument("chat_id")
    p_del.add_argument("message_id", type=int)

    p_voice = sub.add_parser("send_voice",
                             help="Send an OGG voice note from a file")
    p_voice.add_argument("chat_id")
    p_voice.add_argument("voice_path")
    p_voice.add_argument("caption", nargs="?", default=None)
    p_voice.add_argument("--parse-mode", default=None,
                         choices=["HTML"],
                         help="Format the caption as Telegram HTML")
    p_voice.add_argument("--reply-to", type=int, default=None,
                         help="Message id to reply to")

    p_vreply = sub.add_parser(
        "voice_reply",
        help="Synthesize a short Piper voice reply and send it")
    p_vreply.add_argument("chat_id")
    p_vreply.add_argument("text",
                          help="Text to speak, or - to read stdin")
    p_vreply.add_argument("--lang", required=True,
                          choices=["fa", "en"],
                          help="fa for Persian, en for English")
    p_vreply.add_argument("--caption", default=None)
    p_vreply.add_argument("--reply-to", type=int, default=None,
                          help="Message id to reply to")

    p_action = sub.add_parser(
        "chat_action",
        help="Show a chat action such as typing (lasts about 5 seconds)")
    p_action.add_argument("chat_id")
    p_action.add_argument("action", nargs="?", default="typing",
                          help="typing, upload_photo, record_video, ...")

    p_react = sub.add_parser("react", help="React to a message with an emoji")
    p_react.add_argument("chat_id")
    p_react.add_argument("message_id", type=int)
    p_react.add_argument("emoji")

    p_cb = sub.add_parser("answer_callback",
                          help="Answer an inline button tap")
    p_cb.add_argument("callback_query_id")
    p_cb.add_argument("text", nargs="?", default=None,
                      help="Short notice shown to the user")

    p_getfile = sub.add_parser("get_file", help="Resolve a file_id to a path")
    p_getfile.add_argument("file_id")

    p_dl = sub.add_parser("download", help="Download a file by file_id")
    p_dl.add_argument("file_id")
    p_dl.add_argument("dest_path",
                      help="Destination directory (safe name generated) "
                           "or file path inside the download dir")
    p_dl.add_argument("--max-bytes", type=int,
                      default=bridge_common.MAX_DOWNLOAD_BYTES,
                      help="Abort above this many bytes")

    p_edit = sub.add_parser("edit_message", help="Edit a sent message")
    p_edit.add_argument("chat_id")
    p_edit.add_argument("message_id", type=int)
    p_edit.add_argument("text")
    p_edit.add_argument("--markup", default=None,
                        help="JSON reply_markup (e.g. inline keyboard)")
    p_edit.add_argument("--parse-mode", default=None, choices=["HTML"],
                        help="Format text as Telegram HTML")
    p_edit.add_argument("--strip-urls", action="store_true",
                        help="Remove bare URLs from the text")

    p_handled = sub.add_parser(
        "mark_handled",
        help="Mark a message handled (chat_id:message_id, or "
             "chat_id:cb:callback_query_id for a button tap)")
    p_handled.add_argument("key", help="Handled key, e.g. 123:456")
    p_handled.add_argument("--handled-file", default=None,
                           help="handled.txt path (default: "
                                "runtime/handled.txt)")

    p_ack = sub.add_parser(
        "ack",
        help="Mark work started on a message (postpones "
             "redelivery while the ack is fresh)")
    p_ack.add_argument("key", help="Handled key, e.g. 123:456")
    p_ack.add_argument("--ack-file", default=None,
                       help="ack file path (default: handled.txt.ack)")

    p_turn = sub.add_parser(
        "turn_begin",
        help="Fast lane turn start: ack a key and print the "
             "effective settings as JSON, in one call")
    p_turn.add_argument("key", help="Handled key, e.g. 123:456")

    p_reply = sub.add_parser(
        "reply",
        help="Fast lane turn end: send the final rich answer for "
             "a key and mark it handled even if the send fails "
             "(one short plain fallback send is tried first; "
             "exits non-zero when nothing was delivered)")
    p_reply.add_argument("key", help="Handled key, e.g. 123:456")
    p_reply.add_argument("text", help="Rich HTML, or - to read stdin")
    p_reply.add_argument("--rtl", action="store_true",
                         help="Set is_rtl (use for Persian/Arabic)")
    p_reply.add_argument("--markdown", action="store_true",
                         help="Content is rich markdown, not rich HTML")
    p_reply.add_argument("--protect-content", action="store_true",
                         help="Prevent forwarding/saving the message")
    p_reply.add_argument("--strip-urls", action="store_true",
                         help="Remove bare URLs from the html")

    p_doctor = sub.add_parser(
        "doctor",
        help="Diagnose why the bridge is not answering (offline; "
             "--online adds two read-only Bot API calls)")
    p_doctor.add_argument("--online", action="store_true")
    p_doctor.add_argument("--json", action="store_true")

    p_probe = sub.add_parser(
        "net_probe",
        help="Measure fresh vs pooled getMe latency (decides whether to "
             "enable BRIDGE_HTTP_KEEPALIVE)")
    p_probe.add_argument("--count", type=int, default=5)

    sub.add_parser("set_commands",
                   help="Register the bot command menu")

    p_status = sub.add_parser(
        "bridge_status",
        help="Print local bridge health counts as JSON")
    p_status.add_argument("--runtime-dir", default=None,
                          help="Bridge runtime directory")

    p_ui_put = sub.add_parser("ui_put", help="Store UI state")
    p_ui_put.add_argument("--kind", required=True)
    p_ui_put.add_argument("--chat-id", required=True)
    p_ui_put.add_argument("--message-id", type=int, default=None,
                          help="Bind now to an existing message "
                               "(not allowed for confirm entries; "
                               "they bind with ui_bind)")
    p_ui_put.add_argument("--data-json", required=True)
    p_ui_put.add_argument("--ttl-secs", type=float, default=1800)
    p_ui_put.add_argument("--source-key", default=None)
    p_ui_put.add_argument("--runtime-dir", default=None)

    p_ui_bind = sub.add_parser(
        "ui_bind", help="Bind UI state to its sent message")
    p_ui_bind.add_argument("entry_id")
    p_ui_bind.add_argument("--message-id", type=int, required=True,
                           help="Message id the preview send returned")
    p_ui_bind.add_argument("--chat-id", default=None)
    p_ui_bind.add_argument("--runtime-dir", default=None)

    p_ui_consume = sub.add_parser("ui_consume",
                                  help="Consume UI state once")
    p_ui_consume.add_argument("entry_id")
    p_ui_consume.add_argument("--kind", default=None)
    p_ui_consume.add_argument("--chat-id", default=None)
    p_ui_consume.add_argument("--message-id", type=int, default=None)
    p_ui_consume.add_argument("--payload-hash", default=None)
    p_ui_consume.add_argument("--runtime-dir", default=None)

    p_reserve = sub.add_parser("action_reserve",
                               help="Reserve an action once")
    p_reserve.add_argument("action_key")
    p_reserve.add_argument("--payload-json", required=True)
    p_reserve.add_argument("--turn-class", default=None)
    p_reserve.add_argument("--runtime-dir", default=None)

    p_confirm = sub.add_parser(
        "confirm_begin",
        help="Consume a confirmation and reserve its action")
    p_confirm.add_argument("entry_id")
    p_confirm.add_argument("--kind", default="confirm")
    p_confirm.add_argument("--chat-id", default=None)
    p_confirm.add_argument("--message-id", type=int, default=None)
    p_confirm.add_argument("--payload-hash", default=None)
    p_confirm.add_argument("--turn-class", default=None)
    p_confirm.add_argument("--runtime-dir", default=None)

    p_commit = sub.add_parser("action_commit",
                              help="Commit a reserved action")
    p_commit.add_argument("action_key")
    p_commit.add_argument("--payload-hash", default=None)
    p_commit.add_argument("--result", default="committed",
                          choices=["committed", "failed"])
    p_commit.add_argument("--runtime-dir", default=None)

    p_mirror_notify = sub.add_parser(
        "mirror_notify",
        help="Send + record the mirror notification for one "
             "newly pending approval (notification only)")
    p_mirror_notify.add_argument("approval_id")
    p_mirror_notify.add_argument("--kind-label", default=None,
                                 help="Action kind, minimal label")
    p_mirror_notify.add_argument("--target", default=None,
                                 help="Target at domain/name level")
    p_mirror_notify.add_argument("--requested-at", default=None)
    p_mirror_notify.add_argument("--time-text", default=None,
                                 help="Preformatted request time")
    p_mirror_notify.add_argument("--chat-id", default=None)
    p_mirror_notify.add_argument("--runtime-dir", default=None)

    p_mirror_resolve = sub.add_parser(
        "mirror_resolve",
        help="Edit a mirror message to its resolution and "
             "record the final status")
    p_mirror_resolve.add_argument("approval_id")
    p_mirror_resolve.add_argument(
        "--status", required=True,
        choices=["allowed", "denied", "expired", "unknown"])
    p_mirror_resolve.add_argument("--time-text", default=None,
                                  help="Preformatted decision time")
    p_mirror_resolve.add_argument("--runtime-dir", default=None)

    p_mirror_list = sub.add_parser(
        "mirror_list", help="Show the approvals mirror mapping")
    p_mirror_list.add_argument("--runtime-dir", default=None)

    p_mirror_sweep = sub.add_parser(
        "mirror_sweep",
        help="Drop stale claim-first mirror records that never "
             "got a message id (N2)")
    p_mirror_sweep.add_argument(
        "--max-age-secs", type=float, default=None,
        help="Drop claims older than this many seconds "
             "(default 300)")
    p_mirror_sweep.add_argument("--runtime-dir", default=None)

    # Chat access (telegram-chats-access design): the worker
    # reads and writes the bridge-side routing state, the
    # open-forwards ledger and the pending rename through
    # these subcommands — the same claim/state pattern as the
    # mirror commands above, metadata only throughout.
    p_route_get = sub.add_parser(
        "chat_route_get",
        help="Show the active chat route (chat-access)")
    p_route_get.add_argument("--runtime-dir", default=None)
    p_route_set = sub.add_parser(
        "chat_route_set",
        help="Set the active chat route (worker flow only: "
             "a bound callback consume or a typed /chats)")
    p_route_set.add_argument("--target-id", required=True)
    p_route_set.add_argument("--target-name", default=None)
    p_route_set.add_argument("--provider", default=None)
    p_route_set.add_argument("--list-key", default=None)
    p_route_set.add_argument("--runtime-dir", default=None)
    p_route_clear = sub.add_parser(
        "chat_route_clear", help="Clear the active chat route")
    p_route_clear.add_argument("--runtime-dir", default=None)
    p_fwd_open = sub.add_parser(
        "chat_forward_open",
        help="Open a forward to an app chat (one open per "
             "chat; a second open returns the existing one)")
    p_fwd_open.add_argument("--target-id", required=True)
    p_fwd_open.add_argument("--target-name", default=None)
    p_fwd_open.add_argument("--owner-key", required=True)
    p_fwd_open.add_argument("--provider", default=None)
    p_fwd_open.add_argument("--submission-id", default=None)
    p_fwd_open.add_argument("--runtime-dir", default=None)
    p_fwd_enqueue = sub.add_parser(
        "chat_forward_enqueue",
        help="Queue a message behind the open forward to "
             "the same chat")
    p_fwd_enqueue.add_argument("--target-id", required=True)
    p_fwd_enqueue.add_argument("--target-name", default=None)
    p_fwd_enqueue.add_argument("--owner-key", required=True)
    p_fwd_enqueue.add_argument("--provider", default=None)
    p_fwd_enqueue.add_argument("--runtime-dir", default=None)
    p_fwd_mark = sub.add_parser(
        "chat_forward_mark_sent",
        help="Promote a queued forward to open once sent")
    p_fwd_mark.add_argument("forward_id")
    p_fwd_mark.add_argument("--submission-id", default=None)
    p_fwd_mark.add_argument("--runtime-dir", default=None)
    p_fwd_close = sub.add_parser(
        "chat_forward_close", help="Close a forward")
    p_fwd_close.add_argument("forward_id")
    p_fwd_close.add_argument(
        "--status", required=True,
        choices=["delivered", "expired", "cancelled", "failed"])
    p_fwd_close.add_argument("--runtime-dir", default=None)
    p_fwd_list = sub.add_parser(
        "chat_forward_list",
        help="List open and queued forwards")
    p_fwd_list.add_argument("--runtime-dir", default=None)
    p_fwd_expire = sub.add_parser(
        "chat_forward_expire",
        help="Expire forwards past the hard age cap")
    p_fwd_expire.add_argument(
        "--max-age-secs", type=float, default=None)
    p_fwd_expire.add_argument("--runtime-dir", default=None)
    p_fwd_warned = sub.add_parser(
        "chat_forward_note_warned",
        help="Mark an open forward as warned (still waiting)")
    p_fwd_warned.add_argument("forward_id")
    p_fwd_warned.add_argument("--runtime-dir", default=None)
    p_rn_set = sub.add_parser(
        "chat_rename_pending_set",
        help="Record that a rename name is being awaited")
    p_rn_set.add_argument("--target-id", required=True)
    p_rn_set.add_argument("--old-name", default=None)
    p_rn_set.add_argument("--runtime-dir", default=None)
    p_rn_get = sub.add_parser(
        "chat_rename_pending_get",
        help="Show the pending rename, if any")
    p_rn_get.add_argument("--runtime-dir", default=None)
    p_rn_clear = sub.add_parser(
        "chat_rename_pending_clear",
        help="Forget the pending rename")
    p_rn_clear.add_argument("--runtime-dir", default=None)
    p_name_validate = sub.add_parser(
        "chat_name_validate",
        help="Validate a proposed chat name (rename rules)")
    p_name_validate.add_argument("--name", required=True)
    p_name_validate.add_argument("--runtime-dir", default=None)
    p_rn_record = sub.add_parser(
        "chat_rename_record",
        help="Append a chat-rename audit record")
    p_rn_record.add_argument("--target-id", required=True)
    p_rn_record.add_argument("--old-name", default=None)
    p_rn_record.add_argument("--new-name", default=None)
    p_rn_record.add_argument("--runtime-dir", default=None)

    p_approvals_format = sub.add_parser(
        "approvals_format",
        help="Print a mirror message text from the locales "
             "(pending notification or a resolution)")
    p_approvals_format.add_argument("--kind-label", default=None)
    p_approvals_format.add_argument("--target", default=None)
    p_approvals_format.add_argument("--time-text", default=None)
    p_approvals_format.add_argument(
        "--status", default=None,
        choices=["allowed", "denied", "expired", "unknown"],
        help="Format a resolution instead of a pending notice")
    p_approvals_format.add_argument("--runtime-dir", default=None)

    p_settings_get = sub.add_parser("settings_get",
                                    help="Read bridge settings")
    p_settings_get.add_argument("--runtime-dir", default=None)

    p_settings_set = sub.add_parser("settings_set",
                                    help="Update bridge settings")
    p_settings_set.add_argument("--mode", default=None,
                                choices=sorted(SETTINGS_MODES))
    p_settings_set.add_argument("--locked", default=None,
                                choices=["true", "false"])
    p_settings_set.add_argument("--language", default=None,
                                help="Bot language code (a locale "
                                     "must exist for it)")
    p_settings_set.add_argument("--runtime-dir", default=None)

    p_setwh = sub.add_parser("setwebhook", help="Register a webhook URL")
    p_setwh.add_argument("url")
    p_setwh.add_argument("--secret", default=None,
                         help="Secret token Telegram sends in a header")

    p_delwh = sub.add_parser("deletewebhook", help="Remove the webhook")
    p_delwh.add_argument("--drop-pending", action="store_true",
                         help="Drop pending updates instead of delivering them")

    sub.add_parser("getwebhookinfo", help="Show webhook status")

    args = parser.parse_args(argv)

    try:
        if args.command == "getme":
            result = call("getMe")
        elif args.command == "getupdates":
            if poller_running() and not args.force:
                print("refusing getupdates: the poller is running and "
                      "holds its lock; this call would confirm and steal "
                      "updates before the poller sees them. Pass --force "
                      "to run it anyway.", file=sys.stderr)
                return 2
            params = {}
            if args.offset is not None:
                params["offset"] = args.offset
            if args.timeout:
                params["timeout"] = args.timeout
            result = call("getUpdates", params or None,
                          timeout=60 if args.timeout else 30)
        elif args.command == "send":
            require_allowed_chat(args.chat_id, "send")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            markup = None
            if args.menu:
                markup = menus()[args.menu]
            elif args.markup:
                markup = json.loads(args.markup)
            try:
                results = send_text(args.chat_id, text,
                                    reply_to=args.reply_to, markup=markup,
                                    parse_mode=args.parse_mode,
                                    protect_content=args.protect_content,
                                    strip_urls_flag=args.strip_urls)
            except PartialSendError as exc:
                # Some chunks went out: report exactly how many,
                # so the caller resumes after them instead of
                # duplicating the whole message.
                print(json.dumps({
                    "ok": False,
                    "error": str(exc),
                    "parts_sent": exc.parts_sent,
                    "parts_total": exc.parts_total,
                    "result": [r.get("result") for r in exc.results],
                }, ensure_ascii=False, indent=2))
                return 1
            result = results[0] if len(results) == 1 else {
                "ok": all(r.get("ok") for r in results),
                "result": [r.get("result") for r in results],
                "parts": len(results),
                "parts_sent": len(results),
            }
        elif args.command == "send_rich":
            require_allowed_chat(args.chat_id, "send_rich")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            result = send_rich(args.chat_id, text,
                               reply_to=args.reply_to, rtl=args.rtl,
                               protect_content=args.protect_content,
                               strip_urls_flag=args.strip_urls,
                               markdown=args.markdown,
                               draft_id=args.draft_id)
        elif args.command == "send_rich_draft":
            require_allowed_chat(args.chat_id, "send_rich_draft")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            result = send_rich_draft(args.chat_id, args.draft_id, text,
                                     rtl=args.rtl,
                                     markdown=args.markdown)
        elif args.command == "edit_rich":
            require_allowed_chat(args.chat_id, "edit_rich")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            result = edit_rich(args.chat_id, args.message_id, text,
                               rtl=args.rtl, markdown=args.markdown)
        elif args.command == "send_photo":
            require_allowed_chat(args.chat_id, "send_photo")
            result = send_photo(args.chat_id, args.photo_path,
                                caption=args.caption,
                                parse_mode=args.parse_mode,
                                reply_to=args.reply_to)
        elif args.command == "send_document":
            require_allowed_chat(args.chat_id, "send_document")
            result = send_document(args.chat_id, args.document_path,
                                   caption=args.caption,
                                   parse_mode=args.parse_mode,
                                   reply_to=args.reply_to)
        elif args.command == "send_album":
            require_allowed_chat(args.chat_id, "send_album")
            if len(args.paths) > ALBUM_MAX_ITEMS \
                    or _paths_total_bytes(args.paths) \
                    > ALBUM_MAX_TOTAL_BYTES:
                # More than one group: balanced consecutive
                # albums (never a lone final item), grouped by
                # count AND total bytes.
                groups = send_album_groups(
                    args.chat_id, args.paths,
                    caption=args.caption,
                    parse_mode=args.parse_mode,
                    reply_to=args.reply_to)
                result = {"ok": all(
                    isinstance(g, dict) and g.get("ok")
                    for g in groups), "result": groups}
            else:
                result = send_album(args.chat_id, args.paths,
                                    caption=args.caption,
                                    parse_mode=args.parse_mode,
                                    reply_to=args.reply_to)
        elif args.command == "split_file":
            parts = split_outbox_file(args.path,
                                      part_bytes=args.part_size)
            result = {"ok": True, "result": {"parts": parts,
                                             "count": len(parts)}}
        elif args.command == "delete_message":
            require_allowed_chat(args.chat_id, "delete_message")
            result = delete_message(args.chat_id, args.message_id,
                                    recorded_only=True)
        elif args.command == "send_voice":
            require_allowed_chat(args.chat_id, "send_voice")
            result = send_voice(args.chat_id, args.voice_path,
                                caption=args.caption,
                                parse_mode=args.parse_mode,
                                reply_to=args.reply_to)
        elif args.command == "voice_reply":
            require_allowed_chat(args.chat_id, "voice_reply")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            result = voice_reply(args.chat_id, args.lang, text,
                                 caption=args.caption,
                                 reply_to=args.reply_to)
        elif args.command == "chat_action":
            require_allowed_chat(args.chat_id, "chat_action")
            result = call("sendChatAction",
                          {"chat_id": args.chat_id, "action": args.action})
        elif args.command == "react":
            require_allowed_chat(args.chat_id, "react")
            result = call("setMessageReaction", {
                "chat_id": args.chat_id,
                "message_id": args.message_id,
                "reaction": [{"type": "emoji", "emoji": args.emoji}],
            })
        elif args.command == "answer_callback":
            params = {"callback_query_id": args.callback_query_id}
            if args.text:
                params["text"] = args.text
            result = call("answerCallbackQuery", params)
        elif args.command == "get_file":
            result = call("getFile", {"file_id": args.file_id})
        elif args.command == "download":
            final, total = download_file(
                args.file_id, args.dest_path, max_bytes=args.max_bytes)
            result = {"ok": True, "result": {"path": final,
                                             "bytes": total}}
        elif args.command == "edit_message":
            require_allowed_chat(args.chat_id, "edit_message")
            markup = json.loads(args.markup) if args.markup else None
            result = edit_text(args.chat_id, args.message_id, args.text,
                               markup=markup,
                               parse_mode=args.parse_mode,
                               strip_urls_flag=args.strip_urls)
        elif args.command == "mark_handled":
            added = mark_handled(args.key,
                                 handled_path=args.handled_file)
            result = {"ok": True, "result": {"key": args.key,
                                             "added": added}}
        elif args.command == "ack":
            mark_ack(args.key, ack_path=args.ack_file)
            start_ack_keeper(args.key)
            result = {"ok": True, "result": {"key": args.key,
                                             "acked": True}}
        elif args.command == "turn_begin":
            result = {"ok": True, "result": turn_begin(args.key)}
        elif args.command == "reply":
            chat_id, _mid = _parse_turn_key(args.key)
            require_allowed_chat(chat_id, "reply")
            text = args.text
            if text == "-":
                text = sys.stdin.read()
            outcome = reply(
                args.key, text, rtl=args.rtl, markdown=args.markdown,
                protect_content=args.protect_content,
                strip_urls_flag=args.strip_urls)
            # Honest result: ok only when something was actually
            # delivered (rich send or plain fallback). When both
            # failed the key is still marked handled (see reply),
            # but the CLI must not claim success.
            result = {"ok": bool(outcome.get("sent")
                                 or outcome.get("fallback")
                                 or outcome.get("notice_sent")
                                 or outcome.get("duplicate")),
                      "result": outcome}
        elif args.command == "doctor":
            import doctor
            return doctor.cli(online=args.online, as_json=args.json,
                              telegram_module=sys.modules[__name__])
        elif args.command == "net_probe":
            result = {"ok": True,
                      "result": net_probe(max(1, min(args.count, 20)))}
        elif args.command == "set_commands":
            result = set_commands()
        elif args.command == "bridge_status":
            result = {"ok": True,
                      "result": bridge_status(args.runtime_dir)}
        elif args.command == "ui_put":
            entry = ui_put(args.kind, json.loads(args.data_json),
                           args.chat_id, args.message_id,
                           ttl_secs=args.ttl_secs,
                           runtime_dir=args.runtime_dir,
                           source_key=args.source_key)
            result = {"ok": True, "result": {
                "id": entry["id"],
                "payload_hash": entry["payload_hash"],
                "expires_at": entry["expires_at"],
                "bound": entry["bound"],
                "replaced": entry.get("replaced", []),
            }}
        elif args.command == "ui_bind":
            entry = ui_bind(args.entry_id, args.message_id,
                            chat_id=args.chat_id,
                            runtime_dir=args.runtime_dir)
            result = {"ok": entry is not None, "result": entry}
        elif args.command == "ui_consume":
            entry = ui_consume(args.entry_id, kind=args.kind,
                               chat_id=args.chat_id,
                               message_id=args.message_id,
                               payload_hash=args.payload_hash,
                               runtime_dir=args.runtime_dir)
            result = {"ok": entry is not None, "result": entry}
        elif args.command == "action_reserve":
            reserved = action_reserve(
                args.action_key, json.loads(args.payload_json),
                runtime_dir=args.runtime_dir,
                turn_class=args.turn_class)
            result = {"ok": True, "result": {"reserved": reserved}}
        elif args.command == "confirm_begin":
            begun = confirm_begin(
                args.entry_id, kind=args.kind, chat_id=args.chat_id,
                message_id=args.message_id,
                payload_hash=args.payload_hash,
                runtime_dir=args.runtime_dir,
                turn_class=args.turn_class)
            result = {"ok": bool(begun and begun.get("begun")),
                      "result": begun}
        elif args.command == "action_commit":
            committed = action_commit(
                args.action_key, payload_hash=args.payload_hash,
                runtime_dir=args.runtime_dir, result=args.result)
            result = {"ok": True, "result": {"committed": committed}}
        elif args.command == "mirror_notify":
            result = {"ok": True, "result": mirror_notify(
                args.approval_id, kind_label=args.kind_label,
                target=args.target, requested_at=args.requested_at,
                time_text=args.time_text, chat_id=args.chat_id,
                runtime_dir=args.runtime_dir)}
        elif args.command == "mirror_resolve":
            result = {"ok": True, "result": mirror_resolve(
                args.approval_id, args.status,
                time_text=args.time_text,
                runtime_dir=args.runtime_dir)}
        elif args.command == "mirror_list":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "items": bridge_common.load_approvals_mirror(
                    runtime)["items"],
                "pending": bridge_common.mirror_pending_items(
                    runtime)}}
        elif args.command == "mirror_sweep":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "swept": bridge_common.mirror_sweep_orphans(
                    runtime, max_age_secs=args.max_age_secs)}}
        elif args.command == "chat_route_get":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "route": bridge_common.route_get(runtime)}}
        elif args.command == "chat_route_set":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "route": bridge_common.route_set(
                    runtime, args.target_id, args.target_name,
                    provider=args.provider,
                    list_key=args.list_key)}}
        elif args.command == "chat_route_clear":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "cleared": bridge_common.route_clear(runtime)}}
        elif args.command == "chat_forward_open":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            forward, created = bridge_common.forward_open(
                runtime, args.target_id, args.target_name,
                args.owner_key, provider=args.provider,
                submission_id=args.submission_id)
            result = {"ok": True, "result": {
                "forward": forward, "created": created}}
        elif args.command == "chat_forward_enqueue":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "forward": bridge_common.forward_enqueue(
                    runtime, args.target_id, args.target_name,
                    args.owner_key, provider=args.provider)}}
        elif args.command == "chat_forward_mark_sent":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "forward": bridge_common.forward_mark_sent(
                    runtime, args.forward_id,
                    args.submission_id)}}
        elif args.command == "chat_forward_close":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "forward": bridge_common.forward_close(
                    runtime, args.forward_id, args.status)}}
        elif args.command == "chat_forward_list":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True,
                      "result": bridge_common.forward_list(
                          runtime)}
        elif args.command == "chat_forward_expire":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "expired": bridge_common.forward_expire_stale(
                    runtime, max_age_secs=args.max_age_secs)}}
        elif args.command == "chat_forward_note_warned":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "forward": bridge_common.forward_note_warned(
                    runtime, args.forward_id)}}
        elif args.command == "chat_rename_pending_set":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "pending": bridge_common.rename_pending_set(
                    runtime, args.target_id, args.old_name)}}
        elif args.command == "chat_rename_pending_get":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "pending": bridge_common.rename_pending_get(
                    runtime)}}
        elif args.command == "chat_rename_pending_clear":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            result = {"ok": True, "result": {
                "cleared": bridge_common.rename_pending_clear(
                    runtime)}}
        elif args.command == "chat_name_validate":
            name, error = bridge_common.validate_chat_name(
                args.name)
            if error is None:
                outcome = {"ok": True, "name": name}
            else:
                outcome = {"ok": False, "error": error}
            result = {"ok": True, "result": outcome}
        elif args.command == "chat_rename_record":
            result = {"ok": True, "result": chat_rename_record(
                args.target_id, args.old_name, args.new_name,
                runtime_dir=args.runtime_dir)}
        elif args.command == "approvals_format":
            runtime = args.runtime_dir or _bridge_runtime_dir()
            if args.status:
                text = format_approval_resolved(
                    {"kind": args.kind_label,
                     "target": args.target}, args.status,
                    time_text=args.time_text, runtime_dir=runtime)
            else:
                text = format_approval_pending(
                    args.kind_label, args.target, args.time_text,
                    runtime_dir=runtime)
            result = {"ok": True, "result": {"text": text}}
        elif args.command == "settings_get":
            result = {"ok": True,
                      "result": settings_get(args.runtime_dir)}
        elif args.command == "settings_set":
            locked = None
            if args.locked is not None:
                locked = args.locked == "true"
            result = {"ok": True, "result": settings_set(
                mode=args.mode, locked=locked,
                language=args.language,
                runtime_dir=args.runtime_dir)}
        elif args.command == "setwebhook":
            params = {"url": args.url}
            if args.secret:
                params["secret_token"] = args.secret
            result = call("setWebhook", params)
        elif args.command == "deletewebhook":
            params = {}
            if args.drop_pending:
                params["drop_pending_updates"] = True
            result = call("deleteWebhook", params or None)
        elif args.command == "getwebhookinfo":
            result = call("getWebhookInfo")
    except DynamicCredentialError as exc:
        print(f"credential error: {exc}", file=sys.stderr)
        return 1
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - body unreadable
            body = ""
        print(f"HTTP {exc.code}: {body}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError, ValueError,
            json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - no tracebacks to the user
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
