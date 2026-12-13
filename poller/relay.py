"""In-poller relay for the worker's turn commands (BRIDGE_RELAY=1).

The worker normally runs `bin/telegram.py turn_begin|reply|mark_handled|
ack` as a fresh process: ~90 ms of interpreter and import start-up plus
a new TLS connection per call. With the relay on, the poller (already
running, connections warm when BRIDGE_HTTP_KEEPALIVE=1) executes the
SAME command in-process through the SAME `telegram.main()`, so output,
exit codes, exactly-once claims, stop checks and handled marking are
identical by construction. `bin/telegram.py` forwards the call over a
private unix socket and falls back to running locally if anything is
off, so the relay can only make a call faster, never fail it.

Security:
* the socket lives in the runtime dir, mode 0600, and every peer is
  checked with SO_PEERCRED: only the same uid is served;
* only the four whitelisted commands run, nothing else;
* the client's TELEGRAM_*/BRIDGE_DIR environment must match the
  poller's, otherwise the request is rejected (the client then runs the
  command itself), so a custom handled/ack/config file is never
  silently redirected to other files;
* the bot token never crosses the socket.
"""

import io
import json
import os
import socket
import struct
import sys
import threading

WHITELIST = ("turn_begin", "reply", "mark_handled", "ack")
MAX_REQUEST_BYTES = 8 * 1024 * 1024
ENV_KEYS = ("BRIDGE_DIR", "TELEGRAM_HANDLED_FILE", "TELEGRAM_ACK_FILE",
            "TELEGRAM_CONFIG_FILE", "TELEGRAM_SETTINGS_FILE")
SOCKET_NAME = "relay.sock"
_MAX_SUN_PATH = 100


class _ThreadStream:
    """A stdout/stderr/stdin stand-in that is per-thread while a relay
    request runs and the real stream otherwise, so concurrent requests
    (and the poller's own prints) never mix."""

    def __init__(self, real):
        self._real = real
        self._local = threading.local()

    def capture(self, stream):
        self._local.stream = stream

    def release(self):
        self._local.stream = None

    def _target(self):
        return getattr(self._local, "stream", None) or self._real

    def write(self, s):
        return self._target().write(s)

    def flush(self):
        return self._target().flush()

    def read(self, *a):
        return self._target().read(*a)

    def readline(self, *a):
        return self._target().readline(*a)

    def __getattr__(self, name):
        return getattr(self._target(), name)


_installed = {}


def _install_streams():
    if _installed:
        return _installed
    for name in ("stdout", "stderr", "stdin"):
        real = getattr(sys, name)
        if isinstance(real, _ThreadStream):
            _installed[name] = real
            continue
        proxy = _ThreadStream(real)
        setattr(sys, name, proxy)
        _installed[name] = proxy
    return _installed


def socket_path(runtime_dir):
    return os.path.join(runtime_dir, SOCKET_NAME)


def check_env(request_env, server_env=None):
    """None when every variable the client sent matches the server's
    effective value, else the name of the first mismatch."""
    server_env = os.environ if server_env is None else server_env
    for key in ENV_KEYS:
        theirs = (request_env or {}).get(key)
        if not theirs:
            continue
        ours = server_env.get(key)
        if not ours or os.path.realpath(theirs) != os.path.realpath(ours):
            return key
    return None


def execute(request, telegram_module):
    """Run one request. Returns the reply dict."""
    argv = request.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) for a in argv)
            or argv[0] not in WHITELIST):
        return {"reject": "command not allowed"}
    if "--handled-file" in argv or "--ack-file" in argv:
        return {"reject": "custom file argument"}
    mismatch = check_env(request.get("env"))
    if mismatch:
        return {"reject": "environment differs: " + mismatch}
    streams = _install_streams()
    out, err = io.StringIO(), io.StringIO()
    stdin_text = request.get("stdin")
    streams["stdout"].capture(out)
    streams["stderr"].capture(err)
    streams["stdin"].capture(io.StringIO(stdin_text or ""))
    rc = 0
    try:
        try:
            # main() RETURNS the exit code (the script does
            # sys.exit(main())): forward it, or a refusal would look
            # like success to the worker.
            returned = telegram_module.main(argv)
            rc = returned if isinstance(returned, int) else 0
        except SystemExit as exc:
            code = exc.code
            rc = code if isinstance(code, int) else (0 if code is None
                                                     else 1)
            if isinstance(code, str):
                err.write(code + "\n")
        except Exception as exc:  # noqa: BLE001 - reported to client
            err.write("relay error: %s\n" % exc)
            rc = 1
    finally:
        for stream in streams.values():
            stream.release()
    return {"rc": rc, "out": out.getvalue(), "err": err.getvalue()}


def _peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                            struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def _serve_one(conn, telegram_module, log):
    try:
        conn.settimeout(10)
        if _peer_uid(conn) != os.getuid():
            return
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
            if len(buf) > MAX_REQUEST_BYTES:
                return
        try:
            request = json.loads(buf.decode("utf-8"))
        except ValueError:
            reply = {"reject": "bad request"}
        else:
            conn.settimeout(None)
            reply = execute(request, telegram_module)
        conn.sendall((json.dumps(reply, ensure_ascii=False)
                      + "\n").encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - one bad client never kills the server
        try:
            log("relay request failed: %s" % exc)
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def start(runtime_dir, telegram_module, log=lambda text: None):
    """Bind the socket and serve in daemon threads. Returns the server
    socket, or None when the relay cannot run (never raises)."""
    path = socket_path(runtime_dir)
    if len(path) > _MAX_SUN_PATH:
        log("relay disabled: socket path too long")
        return None
    try:
        _install_streams()
        try:
            os.unlink(path)  # a stale socket from a killed poller
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            server.bind(path)
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)
        server.listen(16)
    except OSError as exc:
        log("relay disabled: %s" % exc)
        return None

    def loop():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=_serve_one,
                             args=(conn, telegram_module, log),
                             daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    log("relay listening on %s" % path)
    return server


def stop(server, runtime_dir):
    try:
        server.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        os.unlink(socket_path(runtime_dir))
    except OSError:
        pass
