"""`bin/telegram.py doctor`: explain WHY a bridge does not answer.

`bridge_status` reports raw counts. When a fresh install stays silent the
first question is "which part is broken?", and /status in Telegram cannot
help because Telegram is exactly what is not working. The doctor runs
offline (add --online for two read-only Bot API calls) and returns one
line per check with a level and a fix hint:

    OK    worked as expected
    WARN  works, but something looks wrong or risky
    FAIL  the bridge cannot work until this is fixed
    INFO  context

Privacy: like bridge_status, it never prints the bot token, a chat id,
message text, offsets or file contents. Only counts, ages and names of
settings. It never writes anything and never takes a lock (taking the
poller lock even briefly could make a starting poller think another
instance is running).
"""

import json
import os
import socket
import stat
import sys
import time

POLLER_STALE_DEFAULT = 120
UNHANDLED_WARN_SECS = 120
UNHANDLED_FAIL_SECS = 1800
HOOK_STALE_SECS = 60
TUNABLES = (
    "BRIDGE_HOOK_WATCH_SECS", "BRIDGE_HOOK_WATCH_POLL",
    "BRIDGE_RETRY_AFTER", "BRIDGE_ACK_TTL_SECS",
    "BRIDGE_MAX_RETRY_ATTEMPTS", "BRIDGE_ACK_KEEPER",
    "BRIDGE_HTTP_KEEPALIVE", "BRIDGE_RELAY",
    "BRIDGE_POLLER_STALE_SECS", "BRIDGE_ALLOW_GROUPS")


def _check(cid, level, title, detail="", hint=""):
    out = {"id": cid, "level": level, "title": title}
    if detail:
        out["detail"] = detail
    if hint:
        out["hint"] = hint
    return out


def _paths(env, repo_dir):
    runtime = env.get("BRIDGE_DIR") or os.path.join(repo_dir, "runtime")
    config = (env.get("BRIDGE_CONFIG") or env.get("TELEGRAM_CONFIG_FILE")
              or os.path.join(runtime, "config.json"))
    state = env.get("BRIDGE_SEEN_DIR") or runtime
    return runtime, config, state


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _pid_is_poller(pid):
    """True if `pid` is alive and (where /proc exists) is a poller."""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (OSError, ValueError, TypeError):
        return False
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return b"poller" in f.read()
    except OSError:
        return True  # no /proc: alive is the best we can say


def _env_number(env, name):
    raw = (env.get(name) or "").strip()
    if not raw:
        return None, False
    try:
        return float(raw), True
    except ValueError:
        return None, True


def check_environment(env, version_info=None):
    import shutil
    checks = []
    vi = version_info or sys.version_info
    if tuple(vi[:2]) >= (3, 10):
        checks.append(_check("python", "OK", "Python %d.%d" % tuple(vi[:2])))
    else:
        checks.append(_check(
            "python", "FAIL", "Python %d.%d is too old" % tuple(vi[:2]),
            hint="The bridge needs Python 3.10 or newer."))
    for tool in ("flock", "bash"):
        if shutil.which(tool):
            checks.append(_check("tool_" + tool, "OK", tool + " found"))
        else:
            checks.append(_check(
                "tool_" + tool, "FAIL", tool + " not found",
                hint="Install util-linux (flock) and bash; macOS does "
                     "not ship flock (see README limitations)."))
    return checks


def check_runtime(runtime):
    if not os.path.isdir(runtime):
        return [_check("runtime", "FAIL", "runtime directory missing",
                       hint="Run setup.sh (or create it) and make sure "
                            "BRIDGE_DIR points at the right place.")]
    checks = []
    if not os.access(runtime, os.W_OK):
        checks.append(_check("runtime_write", "FAIL",
                             "runtime directory is not writable",
                             hint="Fix ownership: chown -R $USER runtime/"))
    else:
        checks.append(_check("runtime", "OK", "runtime directory writable"))
    try:
        mode = stat.S_IMODE(os.stat(runtime).st_mode)
        if mode & 0o077:
            checks.append(_check(
                "runtime_perms", "WARN",
                "runtime directory is readable by other users (%o)" % mode,
                detail="It holds your messages and state.",
                hint="chmod 700 runtime"))
    except OSError:
        pass
    return checks


def check_config(config_path, locales_dir):
    import bridge_common
    data = _load_json(config_path)
    if data is None:
        return [_check(
            "config", "FAIL", "config file missing or not valid JSON",
            hint="Create it from config.example.json and set your chat "
                 "id (see the README setup steps).")]
    checks = []
    if bridge_common.parse_chat_id(data.get("chat_id")) is None:
        checks.append(_check(
            "chat_id", "FAIL", "owner chat id is not set to a valid value",
            detail="It must be a positive integer (0 is the example value).",
            hint="Message your bot, then run: python3 bin/telegram.py "
                 "getupdates   to read your numeric chat id."))
    else:
        checks.append(_check("chat_id", "OK", "owner chat id is configured"))
    lang = data.get("language")
    if lang and os.path.isdir(locales_dir):
        if not os.path.exists(os.path.join(locales_dir, "%s.json" % lang)):
            checks.append(_check(
                "language", "WARN", "language '%s' has no locale file" % lang,
                hint="Use one of: " + ", ".join(sorted(
                    f[:-5] for f in os.listdir(locales_dir)
                    if f.endswith(".json")))))
    return checks


def check_token(telegram_module):
    if telegram_module is None:
        return []
    try:
        telegram_module.get_token()
    except Exception as exc:  # noqa: BLE001 - reported without detail
        return [_check(
            "token", "FAIL", "no bot token available",
            detail=type(exc).__name__,
            hint="Set TELEGRAM_BOT_TOKEN, or run inside Muse with the "
                 "custom.telegram connection configured.")]
    return [_check("token", "OK", "a bot token is available")]


def check_poller(runtime, env, now):
    stale_after = POLLER_STALE_DEFAULT
    value, present = _env_number(env, "BRIDGE_POLLER_STALE_SECS")
    if present and value and value > 0:
        stale_after = value
    heartbeat = _load_json(os.path.join(runtime, "poller-state.json"))
    if heartbeat is None:
        return [_check(
            "poller", "FAIL", "poller has never written a heartbeat",
            hint="The hook starts the poller on its next tick; if it "
                 "never does, check that the Muse hook exists and run "
                 "poller/hook-script.sh once by hand, then read "
                 "runtime/poller.log.")]
    try:
        beat_at = float(heartbeat.get("beat_at"))
    except (TypeError, ValueError):
        return [_check("poller", "FAIL", "heartbeat file is unreadable",
                       hint="Delete runtime/poller-state.json; the hook "
                            "restarts the poller.")]
    age = max(0, now - beat_at)
    alive = _pid_is_poller(heartbeat.get("pid"))
    if not alive:
        return [_check(
            "poller", "WARN", "poller is not running",
            detail="last heartbeat %d s ago" % age,
            hint="The hook restarts it on its next tick. If it stays "
                 "down, read runtime/poller.log.")]
    if age > stale_after:
        return [_check(
            "poller", "FAIL", "poller is running but hung",
            detail="heartbeat is %d s old (limit %d s)" % (age, stale_after),
            hint="The hook kills and restarts a hung poller; if it "
                 "does not, kill the pid manually.")]
    checks = [_check("poller", "OK", "poller running",
                     detail="heartbeat %d s old" % age)]
    errors = heartbeat.get("errors")
    cycles = heartbeat.get("cycles")
    if isinstance(errors, int) and isinstance(cycles, int) and cycles >= 20 \
            and errors * 2 > cycles:
        checks.append(_check(
            "poller_errors", "WARN",
            "more than half of the poll cycles failed",
            detail="%d errors in %d cycles" % (errors, cycles),
            hint="Check network access to api.telegram.org and "
                 "runtime/poller.log."))
    return checks


def check_hook(state_dir, now):
    lock = os.path.join(state_dir, "hook.lock")
    try:
        age = now - os.stat(lock).st_mtime
    except OSError:
        return [_check(
            "hook", "FAIL", "the hook has never run",
            hint="Create the Muse hook that runs poller/hook-script.sh "
                 "every 5 seconds (see the README), or run the script "
                 "once by hand to see its error.")]
    if age > HOOK_STALE_SECS:
        return [_check(
            "hook", "FAIL", "the hook stopped running",
            detail="last run %d s ago" % age,
            hint="The Muse hook is paused or deleted; replies cannot "
                 "start without it.")]
    return [_check("hook", "OK", "hook is running",
                   detail="last run %d s ago" % age)]


def _count_lines(path):
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def check_messages(runtime, state_dir, now):
    import bridge_common
    checks = []
    handled = set()
    try:
        with open(os.path.join(runtime, "handled.txt"),
                  encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if parts:
                    handled.add(parts[0])
    except OSError:
        pass
    oldest = None
    unhandled = 0
    for raw in bridge_common.read_inbox_lines(
            os.path.join(runtime, "inbox.jsonl")):
        try:
            update = json.loads(bridge_common.decode_inbox_line(raw))
            message = update.get("message") or update.get("edited_message")
            key = "%s:%s" % (message["chat"]["id"], message["message_id"])
            received = float(update.get("received_at")
                             or message.get("date") or now)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if key in handled:
            continue
        unhandled += 1
        if oldest is None or received < oldest:
            oldest = received
    if unhandled == 0:
        checks.append(_check("messages", "OK", "no unanswered messages"))
    else:
        age = max(0, now - oldest)
        level = ("FAIL" if age > UNHANDLED_FAIL_SECS
                 else "WARN" if age > UNHANDLED_WARN_SECS else "OK")
        checks.append(_check(
            "messages", level,
            "%d message(s) waiting for an answer" % unhandled,
            detail="oldest is %d s old" % age,
            hint=("" if level == "OK" else
                  "The poller received them but no agent answered. "
                  "Check that the hook wakes the worker and that the "
                  "worker prompt is installed (docs/worker-prompt.md).")))
    pending = _load_json(os.path.join(state_dir, "pending.json")) or {}
    entries = pending.get("entries")
    if isinstance(entries, dict):
        dropped = sum(1 for e in entries.values()
                      if isinstance(e, dict) and e.get("dropped"))
        if dropped:
            checks.append(_check(
                "dropped", "WARN",
                "%d message(s) were dropped after repeated retries" % dropped,
                hint="The agent did not answer them in time. See "
                     "docs/performance-tuning.md for the retry settings."))
    failures = 0
    try:
        with open(os.path.join(state_dir, "scan-failures.count")) as f:
            failures = int(f.read().strip() or 0)
    except (OSError, ValueError):
        pass
    if failures:
        checks.append(_check(
            "scan", "FAIL", "the inbox scan failed %d time(s) in a row"
            % failures,
            hint="Read runtime/scan.err; a corrupt seen.json or "
                 "pending.json is the usual cause."))
    return checks


def check_tunables(env, runtime):
    checks = []
    active = [n for n in TUNABLES if (env.get(n) or "").strip()]
    if active:
        checks.append(_check(
            "tunables", "INFO", "optional settings in use",
            detail=", ".join(
                "%s=%s" % (n, env[n].strip()) for n in active)))
    ttl, ttl_set = _env_number(env, "BRIDGE_ACK_TTL_SECS")
    if ttl_set and (ttl is None or ttl < 30):
        checks.append(_check(
            "ack_ttl", "WARN", "BRIDGE_ACK_TTL_SECS is ignored",
            detail="it must be a number of at least 30",
            hint="Unset it or use 30 or more."))
    elif ttl_set and ttl < 300 and env.get("BRIDGE_ACK_KEEPER") != "1":
        checks.append(_check(
            "ack_ttl", "WARN",
            "a short ack TTL without the ack keeper",
            detail="a worker that runs longer than %d s will be woken "
                   "again" % ttl,
            hint="Set BRIDGE_ACK_KEEPER=1 together with a short TTL."))
    retry, retry_set = _env_number(env, "BRIDGE_RETRY_AFTER")
    attempts, _ = _env_number(env, "BRIDGE_MAX_RETRY_ATTEMPTS")
    if retry_set and retry is not None and retry < 120 \
            and (attempts is None or attempts <= 4):
        checks.append(_check(
            "retry", "WARN",
            "a short BRIDGE_RETRY_AFTER shrinks how long a message is retried",
            detail="the delays double: about %d s in total with 4 attempts"
                   % int(retry * 15),
            hint="Also set BRIDGE_MAX_RETRY_ATTEMPTS=8."))
    watch, watch_set = _env_number(env, "BRIDGE_HOOK_WATCH_SECS")
    if watch_set and (watch is None or watch <= 0 or watch > 50):
        checks.append(_check(
            "watch", "WARN", "BRIDGE_HOOK_WATCH_SECS is ignored",
            detail="it must be a number above 0 and at most 50"))
    elif watch_set and watch >= 5:
        checks.append(_check(
            "watch", "WARN", "the hook watch window is not below the tick",
            detail="%g s watch with a 5 s hook makes every other tick "
                   "exit at the lock" % watch,
            hint="Use 3 or 4."))
    if env.get("BRIDGE_HTTP_KEEPALIVE") == "1" \
            and env.get("BRIDGE_RELAY") != "1":
        checks.append(_check(
            "keepalive", "INFO",
            "keep-alive without the relay only speeds up the poller's own calls",
            hint="Add BRIDGE_RELAY=1 to put the worker's final send on a "
                 "warm connection."))
    if env.get("BRIDGE_RELAY") == "1":
        checks.extend(check_relay(runtime))
    return checks


def check_relay(runtime):
    path = os.path.join(runtime, "relay.sock")
    if not os.path.exists(path):
        return [_check(
            "relay", "WARN", "BRIDGE_RELAY=1 but the poller has no relay socket",
            hint="Restart the poller (kill it; the hook restarts it) so it "
                 "picks the variable up. Without the socket, calls simply "
                 "run locally.")]
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(2)
        conn.connect(path)
        conn.sendall(b"{}\n")
        data = conn.recv(4096)
    except OSError as exc:
        return [_check(
            "relay", "WARN", "relay socket exists but does not answer",
            detail=type(exc).__name__,
            hint="A stale socket from a dead poller; it is replaced at "
                 "the next poller start.")]
    finally:
        conn.close()
    if b"reject" in data:
        return [_check("relay", "OK", "relay answers")]
    return [_check("relay", "WARN", "relay answered unexpectedly")]


def check_online(telegram_module):
    checks = []
    try:
        me = telegram_module.call("getMe", timeout=15)
        name = ((me or {}).get("result") or {}).get("username")
        checks.append(_check(
            "api", "OK", "Telegram API reachable",
            detail=("bot @%s" % name) if name else ""))
    except Exception as exc:  # noqa: BLE001 - reported without detail
        return [_check(
            "api", "FAIL", "cannot reach the Telegram API",
            detail=type(exc).__name__,
            hint="Check the token, the network, and that "
                 "api.telegram.org is allowed.")]
    try:
        info = telegram_module.call("getWebhookInfo", timeout=15)
        url = ((info or {}).get("result") or {}).get("url") or ""
        if url:
            checks.append(_check(
                "webhook", "FAIL", "a webhook is set on this bot",
                detail="Telegram refuses getUpdates (HTTP 409) while a "
                       "webhook exists.",
                hint="Run: python3 bin/telegram.py deletewebhook   (or "
                     "use another bot for the bridge)."))
        else:
            checks.append(_check("webhook", "OK", "no webhook set"))
    except Exception:  # noqa: BLE001 - non-fatal
        pass
    return checks


def collect(env=None, repo_dir=None, now=None, online=False,
            telegram_module=None, version_info=None):
    env = os.environ if env is None else env
    repo_dir = repo_dir or os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))
    now = time.time() if now is None else float(now)
    runtime, config, state = _paths(env, repo_dir)
    checks = []
    checks.extend(check_environment(env, version_info))
    checks.extend(check_runtime(runtime))
    if os.path.isdir(runtime):
        checks.extend(check_config(config, os.path.join(repo_dir, "locales")))
        checks.extend(check_token(telegram_module))
        checks.extend(check_poller(runtime, env, now))
        checks.extend(check_hook(state, now))
        checks.extend(check_messages(runtime, state, now))
        checks.extend(check_tunables(env, runtime))
        if online and telegram_module is not None:
            checks.extend(check_online(telegram_module))
    return checks


def exit_code(checks):
    return 1 if any(c["level"] == "FAIL" for c in checks) else 0


def render_text(checks):
    lines = []
    for c in checks:
        line = "[%-4s] %s" % (c["level"], c["title"])
        if c.get("detail"):
            line += " - " + c["detail"]
        lines.append(line)
        if c.get("hint") and c["level"] in ("WARN", "FAIL", "INFO"):
            lines.append("       -> " + c["hint"])
    fails = sum(1 for c in checks if c["level"] == "FAIL")
    warns = sum(1 for c in checks if c["level"] == "WARN")
    lines.append("")
    lines.append("%d problem(s), %d warning(s)." % (fails, warns))
    return "\n".join(lines)


def cli(online=False, as_json=False, telegram_module=None, env=None,
        repo_dir=None, now=None, out=None):
    out = out or sys.stdout
    checks = collect(env=env, repo_dir=repo_dir, now=now, online=online,
                     telegram_module=telegram_module)
    if as_json:
        out.write(json.dumps({"ok": exit_code(checks) == 0,
                              "checks": checks}, ensure_ascii=False) + "\n")
    else:
        out.write(render_text(checks) + "\n")
    return exit_code(checks)
