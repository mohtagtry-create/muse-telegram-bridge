"""Optional keep-alive HTTPS transport for the Bot API
(BRIDGE_HTTP_KEEPALIVE=1; off by default).

Why: every call used to open a fresh connection (TCP + TLS + HTTP =
about three round trips). In the long-lived poller, a pool of warm
connections turns a send into ONE round trip. Short-lived helper
processes gain nothing from a pool, so the benefit comes from running
sends inside the poller (see relay.py).

Safety rules, because a retried send could be a duplicated message:

* an idle connection is reused only if it was used < IDLE_MAX seconds
  ago AND is verifiably still open (a readable idle socket means the
  server closed it or sent junk: never reuse);
* a failure on a REUSED connection is retried once on a fresh one only
  for methods that are safe to repeat (SAFE_RETRY_METHODS); a send is
  never retried here, the caller decides;
* proxies are honoured exactly like urllib does (https_proxy / no_proxy
  environment, CONNECT tunnel, proxy basic auth), so a Muse egress
  proxy keeps working. This could not be verified inside Muse from the
  sandbox: run `bin/telegram.py net_probe` there before enabling.
"""

import base64
import http.client
import os
import select
import ssl
import threading
import time
import urllib.parse
import urllib.request

IDLE_MAX = 20.0
POOL_MAX = 4
SAFE_RETRY_METHODS = frozenset({
    "getUpdates", "getMe", "setMessageReaction", "sendRichMessageDraft",
    "sendChatAction", "answerCallbackQuery", "getFile",
})

_lock = threading.Lock()
_idle = []          # [(connection, last_used_monotonic)]
_stats = {"new": 0, "reused": 0, "dropped_stale": 0, "retried": 0}


def enabled():
    return os.environ.get("BRIDGE_HTTP_KEEPALIVE", "") == "1"


def stats():
    with _lock:
        out = dict(_stats)
        out["idle"] = len(_idle)
    return out


def _new_connection(host, timeout):
    """A fresh HTTPS connection to host:443, through the environment's
    https proxy when one applies (same rules as urllib)."""
    ctx = ssl.create_default_context()
    proxy = urllib.request.getproxies().get("https")
    if proxy and not urllib.request.proxy_bypass(host):
        parsed = urllib.parse.urlparse(proxy if "//" in proxy
                                       else "//" + proxy)
        conn = http.client.HTTPSConnection(
            parsed.hostname, parsed.port or 8080, timeout=timeout,
            context=ctx)
        headers = {}
        if parsed.username is not None:
            raw = "%s:%s" % (urllib.parse.unquote(parsed.username),
                             urllib.parse.unquote(parsed.password or ""))
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(
                raw.encode("utf-8")).decode("ascii")
        conn.set_tunnel(host, 443, headers=headers)
        return conn
    return http.client.HTTPSConnection(host, 443, timeout=timeout,
                                       context=ctx)


def _alive(conn):
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    # Nothing should arrive on an idle connection: readable means
    # EOF / close_notify / junk. Either way, do not reuse it.
    return not readable


def _close(conn):
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _acquire(host, timeout):
    now = time.monotonic()
    while True:
        with _lock:
            if not _idle:
                break
            conn, last = _idle.pop()
        if now - last <= IDLE_MAX and _alive(conn):
            with _lock:
                _stats["reused"] += 1
            return conn, True
        with _lock:
            _stats["dropped_stale"] += 1
        _close(conn)
    with _lock:
        _stats["new"] += 1
    return _new_connection(host, timeout), False


def _release(conn):
    with _lock:
        if len(_idle) < POOL_MAX:
            _idle.append((conn, time.monotonic()))
            return
    _close(conn)


def close_all():
    with _lock:
        conns = [c for c, _ in _idle]
        del _idle[:]
    for c in conns:
        _close(c)


def request(host, path, data, headers, timeout, method_name):
    """One Bot API request. Returns (status, reason, headers, body).
    Raises OSError / http.client.HTTPException on transport failure."""
    verb = "POST" if data is not None else "GET"
    attempts = 0
    while True:
        attempts += 1
        conn, reused = _acquire(host, timeout)
        try:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request(verb, path, body=data, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
        except (OSError, http.client.HTTPException):
            _close(conn)
            if (reused and attempts == 1
                    and method_name in SAFE_RETRY_METHODS):
                with _lock:
                    _stats["retried"] += 1
                continue
            raise
        keep = not (resp.will_close
                    or (resp.getheader("Connection") or "").lower()
                    == "close")
        if keep:
            _release(conn)
        else:
            _close(conn)
        return resp.status, resp.reason, resp.msg, body


def warm(host, path_getme, count=2, timeout=10):
    """Make sure `count` idle connections exist, by running a cheap
    getMe on each (in parallel). Best-effort."""
    with _lock:
        have = len(_idle)
    need = max(0, count - have)
    if need == 0:
        return 0
    done = []

    def one():
        conn = None
        try:
            conn = _new_connection(host, timeout)
            with _lock:
                _stats["new"] += 1
            conn.request("GET", path_getme)
            resp = conn.getresponse()
            resp.read()
            _release(conn)
            done.append(1)
        except Exception:  # noqa: BLE001 - best-effort
            if conn is not None:
                _close(conn)

    threads = [threading.Thread(target=one, daemon=True)
               for _ in range(need)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 1)
    return len(done)
