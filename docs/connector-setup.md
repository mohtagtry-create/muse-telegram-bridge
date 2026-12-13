# The `custom.telegram` connection

The bridge's helper (`bin/telegram.py`) never handles the raw
bot token. In Muse, the token is registered once as an API
connection named `custom.telegram`, and at call time the helper
receives a short-lived **credential surrogate** from Muse's
secure storage, which it places into the Bot API URL.

## Registration values

| Field | Value |
|---|---|
| Connection name | `custom.telegram` |
| Host | `api.telegram.org` |
| Credential placement | `url_path_segment:/bot{}` |

With that placement, a Bot API call goes to
`https://api.telegram.org/bot<surrogate>/<method>`, and Muse's
credential layer substitutes the real token for the surrogate
on the way out. The token itself never appears in the bridge's
code, config, logs, or process arguments.

## The one gotcha: keep the surrogate unencoded

The surrogate must be placed into the URL path **exactly as
issued — percent-encoding it breaks the substitution**. The
symptom is distinctive:

- Surrogate percent-encoded (or otherwise mangled): Telegram
  answers **404** — the path no longer matches a bot.
- Well-formed but wrong token: Telegram answers **401**.

So if every call returns 404 while the token is known-good,
check the encoding of the path segment before anything else.
`bin/telegram.py` builds the URL with the raw surrogate for
exactly this reason.

## Installer substitutions

The owner chat id and bridge paths in `docs/worker-prompt.md`
and `docs/hook-prompt.md` must be replaced with your own at
install time: the chat id in the core's first paragraph and in
the hook prompt's bindings, and `<BRIDGE_ROOT>` in the hook
prompt.

## Outside Muse

Without Muse there is no vault; set `TELEGRAM_BOT_TOKEN` in the
environment and the helper uses it directly. This standalone
mode covers the helper CLI only — the full bridge (poller,
hook, worker) requires Muse.
