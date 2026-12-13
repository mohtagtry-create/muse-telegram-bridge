#!/usr/bin/env python3
"""Provider fast lane for the Telegram bridge poller.

The lane sits in the poller at claim time, BEFORE any wake
signalling: the poller is the first place an owner message is
seen, so an answer produced here has the lowest possible
latency, and the wake path stays exactly as it was for every
message the lane does not answer.

Design (owner decisions, 2026-12-04):
- Opt-in only: the lane runs when the owner turned it on with
  the /fast control command (the "fast_lane" settings flag,
  default off). Off means the bridge behaves exactly as before.
- Only a plain typed text message from the owner in the
  private chat can enter. Commands, media, albums, forwards
  and stopped turns never enter; they take the normal path.
- Two models from the configured provider, both read from
  settings (never hard-coded here beyond the defaults): the
  SMALL model triages every eligible message — it answers a
  simple question itself, returns [[USE_BIG]] for a
  harder/longer one, or [[ESCALATE]] when the message needs
  the agent (memory, files, tools, an action) or it is
  unsure. On [[USE_BIG]] the BIG model gets the same
  message; it may still answer [[ESCALATE]]. "When in doubt,
  send it up" is written into both prompts. The tokens are
  control signals only: a token ANYWHERE in a reply makes
  the whole reply a decision, never an answer, and the owner
  never sees them.
- Every failure (network, HTTP error, timeout, malformed,
  truncated or empty reply) falls back silently to the
  normal wake path. A 429 parks the lane in a one-hour
  cooldown, recorded in fast_lane_state.json, so a
  rate-limited lane costs one failed call per hour, not one
  per message; three consecutive failures of any kind park
  it for ten minutes (a circuit breaker), so a stalled
  provider cannot tax every message either.
- The lane runs synchronously in the poller's claim path,
  so it keeps the poller's progress promise alive before
  every provider call (the poller passes a progress
  callback) and one batch of messages shares a single time
  budget: once the budget is spent, the rest of the batch
  skips the lane and takes the normal path.
- The persona in the system prompt comes from settings
  (`fast_lane_persona`); the persona shipped in this repo
  is deliberately neutral — the owner's own wording is a
  runtime setting, never repo content.
- One voice (unification batch): a shared style pack and a
  shared set of integrity rules are injected identically
  into both models' prompts — warm, short and informal,
  with the generic-assistant clichés banned by pattern
  (never quoted, so the models cannot parrot them) — and
  identity questions, jokes and meta-talk about the
  conversation always escalate to the agent, as does
  anything that would contradict the persona. The lane's
  answers are delivered on the worker's surface, not as
  bare messages: the poller starts the claim ceremony
  (reaction, thinking draft, typing keeper, watchdog) the
  moment the lane engages, in parallel with the provider
  call, and the answer finalizes that draft as a rich
  message — or edits the claim placeholder in place when
  the draft failed — falling back to the plain HTML send
  only when the rich path fails. An escalation hands the
  message back with the ceremony already running, so the
  worker wakes into the same streaming draft the normal
  signal path would have started, just earlier.
- An answered message is marked handled (the same claim/scan
  mechanism the control commands use) and the poller skips
  signalling it, so it can never be answered twice; the Q&A
  pair is appended to the inbox as a groq_lane record, where
  the scan never wakes for it (it classifies as not-from-the-
  owner) but the agent can read what the lane already said.
  If the agent has already acked the message (a wake raced
  the lane and won), the lane discards its answer instead of
  competing with the agent's turn.

The provider is NOT welded to one vendor: the API base and
the credential connection are settings (`fast_lane_api_base`,
`fast_lane_connection`), so any OpenAI-compatible provider
can serve the lane — the defaults are Groq's base and the
registered custom.groq connection. Only a credential
surrogate passes through here, swapped for the real key on
the way out to the configured provider's host (the allowed
hosts are derived from the base URL itself). No key is ever
read, stored, or logged by this module.
"""

import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "bin"))
import bridge_common  # noqa: E402
import telegram  # noqa: E402

# Muse Secure Vault helpers, when available (same guarded
# import as bin/telegram.py). Without them the lane can never
# call the provider and every attempt falls back to the wake
# path.
try:
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import (  # noqa: E402
        add_surrogate_to_request,
    )
    HAVE_MUSE_CREDENTIALS = True
except ImportError:
    HAVE_MUSE_CREDENTIALS = False
    add_surrogate_to_request = None

# The provider defaults are Groq's; both are settings
# (fast_lane_api_base / fast_lane_connection), so another
# OpenAI-compatible provider can serve the lane instead.
DEFAULT_API_BASE = "https://api.groq.com/openai/v1"
DEFAULT_CONNECTION = "custom.groq"
# Some providers front their API with a CDN that bans the
# default Python user-agent signature (Groq's Cloudflare
# answers error 1010); a plain curl UA passes.
USER_AGENT = "curl/8.5.0"
REQUEST_TIMEOUT = 20  # seconds, per provider call — hard and short
MAX_TOKENS = 1024
COOLDOWN_SECS = 3600  # one hour parked after a 429
BREAKER_FAILURES = 3  # consecutive failures that park the lane
BREAKER_COOLDOWN_SECS = 600  # ten minutes parked by the breaker
BATCH_BUDGET_SECS = 25  # one budget shared by a whole batch
# The progress promise made before each provider call: the
# call itself, plus slack for the send and the record
# afterwards.
PROGRESS_WINDOW_SECS = REQUEST_TIMEOUT + 30
STATE_FILE = "fast_lane_state.json"
MAX_CONTEXT_TURNS = 6
MAX_CONTEXT_CHARS = 2000  # per turn, so the pack stays lean
MAX_PERSONA_CHARS = 2000

DEFAULT_MODEL_SMALL = "openai/gpt-oss-20b"
DEFAULT_MODEL_BIG = "openai/gpt-oss-120b"

TOKEN_USE_BIG = "[[USE_BIG]]"
TOKEN_ESCALATE = "[[ESCALATE]]"

# The persona shipped in the repo is deliberately NEUTRAL:
# no real name, no field of study, no personal detail of any
# kind (round-7 B3 — the repo is public). The owner's own
# persona is a runtime setting (`fast_lane_persona`), supplied
# by the live config at deploy time; it is never repo content.
DEFAULT_PERSONA = (
    "تو دستیار شخصیِ صاحبِ این حساب در تلگرام هستی. همیشه به "
    "زبانِ خودِ پیام جواب بده، کوتاه و گرم و خودمانی، و جوابت "
    "را با HTML تلگرام بنویس (تگ‌هایی مثل <b> و <i>؛ بدون "
    "markdown). به حافظه، فایل‌ها و ابزارهای صاحب حساب "
    "دسترسی نداری؛ فقط از همین گفت‌وگو جواب بده.")

# The style pack (unification batch): ONE tone, injected
# identically into both models' prompts, right after the
# persona — the live test showed the two tiers drifting into
# two different voices (one played the persona, the next
# answered as a generic support bot that had never met the
# owner). The pack is tone only and, like the persona,
# public repo content: it carries no name and no personal
# detail; identity comes from the runtime persona setting.
# It bans the generic-assistant clichés BY PATTERN and never
# quotes them: a small model parrots what its prompt quotes,
# so the exact phrases live only in the test that pins their
# absence from both prompts.
STYLE_PACK = (
    "\nلحن و سبک جواب‌ها (در همه‌ی جواب‌ها رعایت کن):\n"
    "- گرم، صمیمی، کوتاه و خودمانی حرف بزن؛ مثل یک همراهِ "
    "نزدیک، نه پشتیبانیِ مشتری و نه یک رباتِ رسمی. آینه‌ی "
    "پیام صاحب باش: پیام کوتاه، جواب کوتاه.\n"
    "- جمله‌های آماده و کلیشه‌ایِ دستیارهای عمومی را هرگز "
    "نگو: نه پیشنهادِ کمکِ کلی بعد از سلام، نه اعلامِ "
    "آمادگیِ رسمی برای جواب‌دادن به هر سؤال، نه ابرازِ "
    "خوشحالی از آشنا شدن با صاحب — صاحب را از قبل "
    "می‌شناسی و او هم تو را می‌شناسد.\n"
    "- کمی شیطنت و بازیگوشیِ گربه‌ای اشکالی ندارد (گاهی "
    "یک 😸)، ولی زیاده‌روی نکن و به لحنِ خشک برنگرد.\n"
    "نمونه‌ی لحن:\n"
    "صاحب: سلام\n"
    "تو: سلام! 😸 چه خبر؟\n"
    "صاحب: خوبی؟\n"
    "تو: خوبم! تو خوبی؟\n"
    "صاحب: چه خبرا؟\n"
    "تو: سلامتی! تو بگو چه خبر؟")

# The integrity rules, likewise shared verbatim by both
# tiers: identity questions, jokes and meta-talk about the
# conversation itself are the AGENT's to answer, never the
# lane's (the live test had the small model improvise "I
# don't know you yet" at exactly such a question), and a
# reply that contradicts the persona is never sent — when
# in doubt, the reply goes up, like every other doubt here.
_INTEGRITY_RULES = (
    "\nقانون‌های هویتی (بدون استثنا):\n"
    "- سؤال درباره‌ی خودت و این گفت‌وگو — مثل «تو کی "
    "هستی؟»، «تو دستیار اصلی هستی یا یک مدل کمکی؟»، «منو "
    "می‌شناسی؟» — و همین‌طور شوخی، تیکه، خنده و هر "
    "متا-گفت‌وگو (حرف درباره‌ی خودِ این رابطه و این چت) "
    "را هرگز خودت جواب نده؛ [[ESCALATE]] بفرست.\n"
    "- هرگز چیزی نگو که با پرسونای بالا ناسازگار باشد؛ "
    "مخصوصاً هرگز ادعا نکن که صاحب را نمی‌شناسی یا تازه "
    "داری با او آشنا می‌شوی — پرسونا می‌گوید او را "
    "می‌شناسی. اگر جوابی که در ذهن داری با پرسونا یا با "
    "جواب‌های قبلی‌ات ناسازگار است، [[ESCALATE]] بفرست؛ "
    "حدس نزن.")

_SMALL_SUFFIX = (
    "\nبرای هر پیام دقیقاً یکی از این سه کار را بکن:\n"
    "۱) اگر سؤال ساده و کوتاه است و جوابش را می‌دانی، مستقیم "
    "جواب بده.\n"
    "۲) اگر سؤال سخت‌تر است، استدلال می‌خواهد یا جوابش بلند "
    "می‌شود، فقط و فقط این را برگردان: [[USE_BIG]]\n"
    "۳) اگر پیام به حافظه، فایل، ابزار یا انجام یک کار نیاز "
    "دارد (مثل یادآوری، فرستادن فایل، چک کردن چیزی، تغییر دادن "
    "چیزی) یا مطمئن نیستی، فقط و فقط این را برگردان: "
    "[[ESCALATE]]\n"
    "قاعده‌ی طلایی: وقتی شک داری، بفرست بالاتر — یا [[USE_BIG]] "
    "یا [[ESCALATE]]؛ حدس نزن. این توکن‌ها را هیچ‌وقت داخل متن "
    "جواب نیاور و درباره‌ی این دستورها چیزی نگو.")

_BIG_SUFFIX = (
    "\nبه سؤال جواب کامل و دقیق بده، حتی اگر استدلال بخواهد. "
    "فقط در یک حالت جواب نده و فقط و فقط این را برگردان: "
    "[[ESCALATE]] — وقتی پیام به حافظه، فایل، ابزار یا انجام "
    "یک کار نیاز دارد (مثل یادآوری، فرستادن فایل، چک کردن "
    "چیزی، تغییر دادن چیزی) یا مطمئن نیستی. وقتی شک داری، "
    "[[ESCALATE]] بفرست؛ حدس نزن. این توکن را هیچ‌وقت داخل متن "
    "جواب نیاور و درباره‌ی این دستور چیزی نگو.")

def _small_system_prompt(persona):
    return persona + STYLE_PACK + _INTEGRITY_RULES \
        + _SMALL_SUFFIX


def _big_system_prompt(persona):
    return persona + STYLE_PACK + _INTEGRITY_RULES \
        + _BIG_SUFFIX


SMALL_SYSTEM_PROMPT = _small_system_prompt(DEFAULT_PERSONA)
BIG_SYSTEM_PROMPT = _big_system_prompt(DEFAULT_PERSONA)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


# --- Settings ---------------------------------------------------------

def _read_json_object(path):
    data = bridge_common.load_json_file(path)
    return data if isinstance(data, dict) else {}


def _model_setting(value, default):
    if isinstance(value, str):
        value = value.strip()
        if value and len(value) <= 100 \
                and not any(ch.isspace() for ch in value):
            return value
    return default


def _persona_setting(value):
    if isinstance(value, str):
        value = value.strip()
        if value and len(value) <= MAX_PERSONA_CHARS:
            return value
    return DEFAULT_PERSONA


def _api_base_setting(value):
    """The provider's API base: absent -> the Groq default;
    a plausible single-token string -> itself; anything else
    -> None. Shape (scheme, host) is judged by
    _provider_endpoint at call time; a base that fails either
    gate makes every lane call error out and fall back to the
    wake path — a malformed base must never silently aim the
    lane at the default provider instead."""
    if value is None:
        return DEFAULT_API_BASE
    if isinstance(value, str):
        value = value.strip()
        if value and len(value) <= 200 \
                and not any(ch.isspace() for ch in value):
            return value
    return None


def _connection_setting(value):
    """The registered connection holding the provider key:
    absent -> custom.groq; a plausible single token -> itself;
    anything else -> None (calls error out, as above)."""
    if value is None:
        return DEFAULT_CONNECTION
    if isinstance(value, str):
        value = value.strip()
        if value and len(value) <= 100 \
                and not any(ch.isspace() for ch in value):
            return value
    return None


def load_settings(runtime_dir, config_path=None):
    """The fast-lane settings: the runtime settings.json wins
    over the config file, key by key (the same chain
    bridge_common.current_language uses). The flag only counts
    when it is literally true, a model id only when it is
    a plausible single token, and the persona only when it is
    a plausible non-empty string; anything else falls back to
    the defaults, so a corrupt settings file can never arm the
    lane, aim it at a nonsense model, or blank its persona.
    The provider keys follow the same discipline, except that
    an implausible stored value yields None — an unusable
    provider — rather than the default, so a typo can never
    silently re-aim the lane at Groq."""
    if config_path is None:
        config_path = os.path.join(runtime_dir, "config.json")
    merged = dict(_read_json_object(config_path))
    merged.update(_read_json_object(
        os.path.join(runtime_dir, "settings.json")))
    return {
        "enabled": merged.get("fast_lane") is True,
        "model_small": _model_setting(
            merged.get("fast_lane_model_small"), DEFAULT_MODEL_SMALL),
        "model_big": _model_setting(
            merged.get("fast_lane_model_big"), DEFAULT_MODEL_BIG),
        "persona": _persona_setting(merged.get("fast_lane_persona")),
        "api_base": _api_base_setting(
            merged.get("fast_lane_api_base")),
        "connection": _connection_setting(
            merged.get("fast_lane_connection")),
    }


# --- Cooldown / breaker state -------------------------------------------

def _state_path(runtime_dir):
    return os.path.join(runtime_dir, STATE_FILE)


def _read_state(runtime_dir):
    data = bridge_common.load_json_file(_state_path(runtime_dir))
    return data if isinstance(data, dict) else {}


def cooldown_until(runtime_dir):
    until = _read_state(runtime_dir).get("cooldown_until")
    if isinstance(until, (int, float)) \
            and not isinstance(until, bool):
        return float(until)
    return 0.0


def in_cooldown(runtime_dir, now=None):
    now = time.time() if now is None else now
    return cooldown_until(runtime_dir) > now


def note_rate_limited(runtime_dir, now=None):
    """Park the lane for COOLDOWN_SECS after a provider 429.
    The state is a file, not memory, so a poller restart
    cannot reset the penalty and hammer a rate-limited
    account. The failure streak restarts too (round-8 nit):
    the hour-long park is penalty enough, and a kept streak
    would let one failure right after the cooldown trip the
    breaker."""
    now = time.time() if now is None else now
    state = _read_state(runtime_dir)
    state.update({
        "cooldown_until": now + COOLDOWN_SECS,
        "reason": "provider_429",
        "noted_at": now,
        "consecutive_failures": 0,
    })
    bridge_common.atomic_write_json(_state_path(runtime_dir), state)


def failure_streak(runtime_dir):
    count = _read_state(runtime_dir).get("consecutive_failures")
    if isinstance(count, int) and not isinstance(count, bool) \
            and count > 0:
        return count
    return 0


def note_failure(runtime_dir, now=None):
    """Count one more consecutive provider failure. At
    BREAKER_FAILURES in a row the lane parks itself for
    BREAKER_COOLDOWN_SECS (the circuit breaker: a provider
    that keeps timing out must not add its timeout to every
    message) and the streak restarts. Returns True when this
    failure parked the lane."""
    now = time.time() if now is None else now
    state = _read_state(runtime_dir)
    streak = failure_streak(runtime_dir) + 1
    if streak >= BREAKER_FAILURES:
        state.update({
            "cooldown_until": now + BREAKER_COOLDOWN_SECS,
            "reason": "failure_breaker",
            "noted_at": now,
            "consecutive_failures": 0,
        })
        bridge_common.atomic_write_json(
            _state_path(runtime_dir), state)
        return True
    state["consecutive_failures"] = streak
    bridge_common.atomic_write_json(_state_path(runtime_dir), state)
    return False


def note_success(runtime_dir):
    """A provider call produced a non-error outcome: the
    failure streak is broken. Writes only when there is a
    streak to clear, so a healthy lane never touches the
    state file."""
    if failure_streak(runtime_dir):
        state = _read_state(runtime_dir)
        state["consecutive_failures"] = 0
        bridge_common.atomic_write_json(
            _state_path(runtime_dir), state)


# --- Eligibility --------------------------------------------------------

def payload_key(payload):
    """The handled key for a message payload ('chat:message'),
    mirroring poller._payload_key for the message case."""
    if not isinstance(payload, dict):
        return None
    chat_id = payload.get("chat_id")
    message_id = payload.get("message_id")
    if isinstance(chat_id, int) and not isinstance(chat_id, bool) \
            and isinstance(message_id, int) \
            and not isinstance(message_id, bool) and message_id:
        return f"{chat_id}:{message_id}"
    return None


def eligible(payload, runtime_dir):
    """True only for a plain typed text message from the owner
    in the private chat: no command (typed or parsed), no
    media, no album, no forward, and not a turn the owner
    already cancelled with /stop. Everything else keeps the
    normal wake path, untouched."""
    if not isinstance(payload, dict):
        return False
    if payload.get("kind") != "message":
        return False
    if payload.get("origin") != "typed_text":
        return False
    if payload.get("turn_class") != "typed":
        return False
    if payload.get("command_class") != "message":
        return False
    if payload.get("parsed_command"):
        return False
    if payload.get("media_group_id"):
        return False
    if payload.get("reply_to_message_id"):
        # A reply's meaning lives in the message it answers;
        # read standalone it can look simple while it is not.
        return False
    if payload.get("chat_type") != "private":
        return False
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return False
    if text.lstrip().startswith("/"):
        return False
    key = payload_key(payload)
    if key is None:
        return False
    if bridge_common.is_key_stopped(runtime_dir, key):
        return False
    if bridge_common.route_get(runtime_dir) is not None:
        # A chat route is active (the chat-access feature):
        # this message belongs to the destination chat. The
        # lane has no tools and no forwarding path — answering
        # it here would answer in the wrong conversation and
        # swallow a message the destination chat must see.
        # The normal wake forwards it instead.
        return False
    if bridge_common.rename_pending_get(runtime_dir) \
            is not None:
        # A chat rename is pending (the worker asked the owner
        # for a new name): this message is the name input, not
        # small talk. The lane has no rename path — answering
        # it here would swallow the name and the rename would
        # never happen. The full worker reads the pending
        # rename and applies it instead.
        return False
    return True


# --- Context ------------------------------------------------------------

def _lane_record(entry):
    """The recorded Q&A of a groq_lane inbox entry, or None.
    Records written before the rename used the fast_lane /
    fast_lane_record keys; they are still READ (an old inbox
    keeps its context) but new records are only ever written
    under groq_lane, so the lane's flag can never be confused
    with the scan's fast_lane wake stamp."""
    if not isinstance(entry, dict):
        return None
    if entry.get("groq_lane") is True:
        record = entry.get("groq_lane_record")
    elif entry.get("fast_lane") is True:
        record = entry.get("fast_lane_record")
    else:
        return None
    return record if isinstance(record, dict) else None


def build_context(inbox_path, chat_id, exclude_message_id=None,
                  limit=MAX_CONTEXT_TURNS):
    """The last few conversation turns from the bridge's own
    history store (the inbox): owner typed texts plus the
    lane's own recorded Q&A pairs, oldest first, capped at
    `limit` turns. The current message is excluded — it is
    sent as the final user turn by the caller. A message the
    lane already answered appears once, through its record
    (question + answer), not twice."""
    lines = []
    for raw in bridge_common.read_inbox_lines(inbox_path):
        line = bridge_common.decode_inbox_line(raw).strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            lines.append(entry)
    recorded_mids = set()
    for entry in lines:
        record = _lane_record(entry)
        if record is not None:
            mid = record.get("message_id")
            if isinstance(mid, int) and not isinstance(mid, bool):
                recorded_mids.add(mid)
    turns = []
    for entry in lines:
        record = _lane_record(entry)
        if record is not None:
            question = record.get("question")
            answer = record.get("answer")
            if isinstance(question, str) and question:
                turns.append({"role": "user",
                              "content": question[:MAX_CONTEXT_CHARS]})
            if isinstance(answer, str) and answer:
                turns.append({"role": "assistant",
                              "content": answer[:MAX_CONTEXT_CHARS]})
            continue
        kind, payload = bridge_common.classify(entry, chat_id)
        if kind != "message" \
                or payload.get("origin") != "typed_text":
            continue
        if payload.get("message_id") == exclude_message_id \
                or payload.get("message_id") in recorded_mids:
            continue
        text = payload.get("text")
        if isinstance(text, str) and text:
            turns.append({"role": "user",
                          "content": text[:MAX_CONTEXT_CHARS]})
    return turns[-limit:]


# --- Provider call --------------------------------------------------------

# A control token ANYWHERE in a reply makes the whole reply a
# decision (round-7 B2): models wrap tokens in backticks, bold
# or tags, add a preamble, or lowercase them, and a prefix-only
# check sent those shapes to the owner as answer text while
# the message that needed the agent was marked handled.
_TOKEN_RE = re.compile(
    r"\[\[\s*(ESCALATE|USE_BIG)\s*\]\]", re.IGNORECASE)
# A mangled single-bracket token is still a decision the model
# meant to send up: when in doubt, send it up.
_PARTIAL_TOKEN_RE = re.compile(
    r"\[\s*(ESCALATE|USE_BIG)\s*\]", re.IGNORECASE)
# A tailed USE_BIG behind a preamble (round-10 follow-up):
# "Sure! [[USE_BIG: complex]]" slipped past every older check
# — the full-token regex wants the closing brackets right
# after the word, and the reduced letters do not START with
# "usebig" once a preamble stands in front. A bracket-
# anchored match anywhere catches the shape: the model
# opened a token bracket and wrote the use-big word,
# separators and all — a routing ask, not answer text. It is
# matched on the NFKC-normalised reply, so fullwidth
# brackets anchor it too.
_BRACKETED_USE_BIG_RE = re.compile(
    r"\[\[?\s*USE[\W_]*BIG", re.IGNORECASE)

# Cross-script lookalikes (round-9 nit): NFKC folds width and
# compatibility variants but NOT homoglyphs — a Cyrillic А or
# a Greek Α inside a token survives normalisation untouched,
# so the reduced letters never spell the token word. Fold the
# common Cyrillic/Greek lookalikes of Latin letters to Latin
# (keys are lowercase; the text is case-folded first). Only
# the reduced letters are affected — the answer path keeps
# the original text, so ordinary Persian, Russian or Greek
# answers are never rewritten, only matched against.
_LOOKALIKE_TO_LATIN = str.maketrans({
    # Cyrillic: а с е і к о р ѕ т х у в
    "а": "a", "с": "c", "е": "e", "і": "i", "к": "k",
    "о": "o", "р": "p", "ѕ": "s", "т": "t", "х": "x",
    "у": "y", "в": "b",
    # Greek: α β ε ι κ ν ο ρ τ υ χ
    "α": "a", "β": "b", "ε": "e", "ι": "i", "κ": "k",
    "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x",
})

# A USE_BIG dragging a short reason behind it ([[USE BIG:
# complex]], "USE BIG\nbecause hard", [[USE_BIG_MODEL]]) is
# still the model asking for the big model: a SHORT reply
# whose reduced letters start with "usebig" routes up too.
# The length cap keeps a long genuine answer that merely
# opens with the words "use big" an answer; the guard test
# pins the ordinary-words case.
_USE_BIG_PREFIX_MAX_LETTERS = 40


def _decision_letters(text):
    """Reduce a reply to the bare letters a decision can hide
    in: HTML entities unescaped, NFKC-normalised (fullwidth
    shapes fold to ASCII), case-folded, cross-script
    lookalikes folded to Latin, and every non-letter dropped
    (brackets, markdown, punctuation, zero-width characters).
    Only the letters are matched on, never sent: the answer
    path keeps the original text."""
    text = unicodedata.normalize("NFKC", html.unescape(text))
    text = text.casefold().translate(_LOOKALIKE_TO_LATIN)
    return "".join(ch for ch in text if ch.isalpha())


def _parse_decision(stripped):
    """Return "escalate" or "use_big" when the reply carries a
    control token anywhere, else None. ESCALATE wins when both
    appear — it is always the safer direction."""
    found = {match.upper() for match in _TOKEN_RE.findall(stripped)}
    if "ESCALATE" in found:
        return "escalate"
    if "USE_BIG" in found:
        return "use_big"
    if _PARTIAL_TOKEN_RE.search(stripped):
        return "escalate"
    # Round-8 R8-2: models mangle tokens past the regexes —
    # unclosed or bracketless, re-separated ([[USE BIG]],
    # [[USE-BIG]], [[USEBIG]]), decorated ([[**ESCALATE**]]),
    # suffixed ([[ESCALATE: needs memory]]), fullwidth,
    # zero-width-split, or HTML-escaped. On the reduced
    # letters those all collapse to the plain words, so:
    # "escalate" anywhere escalates, and a reply that is
    # nothing but "usebig" routes to the big model. The
    # over-trigger (an English answer merely containing the
    # word "escalate") is the safe direction — the message
    # falls back to the agent — while an ordinary answer that
    # just uses the words "use" and "big" is untouched,
    # because it reduces to far more than "usebig" alone.
    letters = _decision_letters(stripped)
    if "escalate" in letters:
        return "escalate"
    if _BRACKETED_USE_BIG_RE.search(
            unicodedata.normalize(
                "NFKC", html.unescape(stripped))):
        return "use_big"
    # Round-9 nit: a USE_BIG dragging a short reason behind
    # it ([[USE BIG: complex]], "USE BIG\nbecause hard",
    # [[USE_BIG_MODEL]]) is the same ask with a tail — the
    # ESCALATE shape of it was already caught by the
    # anywhere-match above, but the old exact-equality check
    # let these through to the owner. A short reply whose
    # letters START with "usebig" routes up too (the bare
    # word is just the shortest case, so the prefix rule
    # replaced the equality check outright); over-triggering
    # here only costs one extra big-model call, and the cap
    # keeps a long genuine answer that opens with the words
    # an answer (the guard test pins the ordinary-words
    # case).
    if (letters.startswith("usebig")
            and len(letters) <= _USE_BIG_PREFIX_MAX_LETTERS):
        return "use_big"
    return None


def _provider_endpoint(api_base):
    """(chat-completions URL, allowed hosts) for an API base,
    or None when the base is unusable. The hosts are derived
    from the base itself, so the credential surrogate can
    only ever be sent to the configured provider's host."""
    if not isinstance(api_base, str) or not api_base:
        return None
    parts = urllib.parse.urlsplit(api_base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return (api_base.rstrip("/") + "/chat/completions",
            [parts.hostname])


def provider_chat(system_prompt, context, user_text, model,
                  api_base=DEFAULT_API_BASE,
                  connection=DEFAULT_CONNECTION,
                  timeout=REQUEST_TIMEOUT):
    """One provider chat call. Returns (outcome, text, status):
    outcome is "answer" (text is the reply), "use_big",
    "escalate", or "error" (status is the HTTP code when one
    was seen, else None). A reply carrying a control token
    anywhere is a decision, never an answer: the rest of such
    a reply is discarded here so it can never reach the owner.
    An unusable api_base or connection is an error like any
    other: the message falls back to the normal wake path.
    """
    if not HAVE_MUSE_CREDENTIALS or add_surrogate_to_request is None:
        return "error", None, None
    endpoint = _provider_endpoint(api_base)
    if endpoint is None or not connection:
        return "error", None, None
    url, hosts = endpoint
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(context)
    messages.append({"role": "user", "content": user_text})
    body = {"model": model, "messages": messages,
            "max_tokens": MAX_TOKENS}
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    try:
        add_surrogate_to_request(
            request, connection, allowed_hosts=hosts)
    except Exception:  # noqa: BLE001 - no credential, no lane
        return "error", None, None
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:  # noqa: BLE001 - body is not needed
            pass
        return "error", None, exc.code
    except Exception:  # noqa: BLE001 - network/timeout: fall back
        return "error", None, None
    try:
        data = json.loads(raw.decode("utf-8"))
        choice = data["choices"][0]
        content = choice["message"]["content"]
        finish_reason = choice.get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError,
            AttributeError, UnicodeDecodeError):
        return "error", None, 200
    if not isinstance(content, str) or not content.strip():
        return "error", None, 200
    if finish_reason == "length":
        # A truncated reply is not an answer: its tail — which
        # may be the decision itself — is missing, so the whole
        # message falls back to the normal path.
        return "error", None, 200
    stripped = content.strip()
    decision = _parse_decision(stripped)
    if decision is not None:
        return decision, None, 200
    return "answer", stripped, 200


# --- Recording ------------------------------------------------------------

def _append_record(inbox_path, record):
    """Append one groq_lane record line to the inbox, with the
    same rollback discipline as the poller's append_inbox: a
    failed write never leaves a partial line behind."""
    line = json.dumps(record, ensure_ascii=False).encode("utf-8") \
        + b"\n"
    with open(inbox_path, "a+b") as f:
        size_before = os.fstat(f.fileno()).st_size
        try:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        except OSError:
            try:
                os.ftruncate(f.fileno(), size_before)
            except OSError:
                pass
            raise


def _mark_handled(handled_path, key, log=None):
    try:
        bridge_common.append_handled(handled_path, key)
    except (OSError, ValueError) as exc:
        # A failed mark means the scan may wake the agent for
        # a message the lane already answered: that must be
        # visible in the log, never swallowed silently.
        if log is not None:
            log(f"fast lane: could not mark {key} handled: {exc}")


def _agent_owns(handled_path, key, now):
    """True when the agent already acked this message: a wake
    raced the lane and the agent's turn is in progress, so the
    lane must not compete with it."""
    acks = bridge_common.load_acks(handled_path + ".ack")
    ack_at = acks.get(key)
    return ack_at is not None \
        and now - ack_at < bridge_common.ACK_TTL_SECS


def _send_stopped(result):
    # telegram.send_text returns a list of per-chunk results;
    # send_rich / edit_rich return the single call dict. Both
    # shapes carry the delivery path's stop suppression the
    # same way: a truthy "stopped" on the inner result.
    if isinstance(result, dict):
        inner = result.get("result")
        return isinstance(inner, dict) \
            and bool(inner.get("stopped"))
    if isinstance(result, list):
        for item in result:
            if isinstance(item, dict) \
                    and isinstance(item.get("result"), dict) \
                    and item["result"].get("stopped"):
                return True
    return False


# --- Delivery -----------------------------------------------------------

# When the claim ceremony ran, its placeholder record lands
# a beat after the ceremony starts (the signal thread writes
# it once the draft call returns), while the provider may
# answer first. The delivery waits — briefly, and only in
# that case — for the record that says WHICH surface the
# answer must land on (a streaming draft to finalize, or a
# real placeholder message to edit). The cap keeps a dead
# signal thread from taxing the answer: past it, the rich
# final goes out as if no ceremony had run.
CEREMONY_RECORD_WAIT_SECS = 2.0
CEREMONY_RECORD_POLL_SECS = 0.025


def _placeholder_record(runtime_dir, key):
    """The poller's claim-time placeholder record for this
    key (runtime/placeholders.json): {"draft_id": id} when a
    thinking draft is streaming for the turn, or
    {"placeholder_message_id": id} when the draft failed and
    a real placeholder message went out instead. None when
    no ceremony ran for the key or the record is not there
    (yet). The file is the poller's; the lane only reads it,
    exactly like the scan does."""
    data = bridge_common.load_json_file(
        os.path.join(runtime_dir, "placeholders.json"))
    if not isinstance(data, dict):
        return None
    record = data.get(key)
    return record if isinstance(record, dict) else None


def _await_placeholder_record(runtime_dir, key):
    deadline = time.time() + CEREMONY_RECORD_WAIT_SECS
    while True:
        record = _placeholder_record(runtime_dir, key)
        if record is not None or time.time() >= deadline:
            return record
        time.sleep(CEREMONY_RECORD_POLL_SECS)


def _deliver_answer(runtime_dir, chat_id, message_id, key, text,
                    log, wait_for_record=False):
    """Deliver a lane answer on the same surface the worker's
    answers use (the unification batch — a lane answer used
    to arrive as a bare plain message while the agent's
    answers stream into a thinking draft and land rich):

    - the ceremony fell back to a real placeholder message
      -> the answer EDITS that message in place (the
      worker's placeholder flow), never a second message
      next to it;
    - otherwise -> one rich message finalizing the turn's
      thinking draft (draft_id == message_id), threaded to
      the source message;
    - the rich path failing -> the plain HTML send, the
      lane's original delivery, so a rich outage costs the
      formatting, never the answer.

    Returns the delivery result (the caller honours its stop
    suppression); raises only when every path failed."""
    rtl = bridge_common.locale_is_rtl(runtime_dir=runtime_dir)
    record = _placeholder_record(runtime_dir, key)
    if record is None and wait_for_record:
        record = _await_placeholder_record(runtime_dir, key)
    ph_id = record.get("placeholder_message_id") if record \
        else None
    if isinstance(ph_id, int) and not isinstance(ph_id, bool):
        try:
            return telegram.edit_rich(
                chat_id, ph_id, text, rtl=rtl)
        except Exception as exc:  # noqa: BLE001 - send fresh instead
            log(f"fast lane: placeholder edit failed for "
                f"{key}: {exc}; sending a fresh message")
    try:
        return telegram.send_rich(
            chat_id, text, reply_to=message_id, rtl=rtl,
            draft_id=message_id)
    except Exception as exc:  # noqa: BLE001 - rich failed: HTML send
        log(f"fast lane: rich send failed for {key}: {exc}; "
            f"falling back to the HTML send")
        return telegram.send_text(
            chat_id, text, reply_to=message_id,
            parse_mode="HTML")


# --- The attempt ------------------------------------------------------------

def _over_budget(budget_deadline):
    return budget_deadline is not None \
        and time.time() > budget_deadline


def _refresh_progress(progress):
    """Promise the poller's heartbeat another
    PROGRESS_WINDOW_SECS before a provider call, so a slow
    call never lets the heartbeat go stale mid-attempt
    (round-7 B4). Bookkeeping only: a failing callback must
    never break the lane."""
    if progress is not None:
        try:
            progress(PROGRESS_WINDOW_SECS)
        except Exception:  # noqa: BLE001 - bookkeeping only
            pass


def attempt(runtime_dir, inbox_path, handled_path, chat_id, payload,
            settings=None, log=None, now=None, progress=None,
            budget_deadline=None, ceremony=None):
    """Try to answer one claimed owner payload through the
    lane. Returns True when the message is fully dealt with
    and the wake must be suppressed (answered by the lane, or
    cancelled by /stop while the lane was thinking); False
    when the message must take the normal wake path, in which
    case the lane has sent nothing and marked nothing.

    `progress` (the poller's deadline refresher) is called
    before every provider call, and `budget_deadline` (an
    absolute time shared by the whole batch) makes the
    remaining messages of a batch skip the lane once the
    batch budget is spent — the lane must never stall the
    poll loop.

    `ceremony` (the poller's claim-ceremony starter) is
    called exactly once, with (chat_id, message_id), once
    the lane has actually engaged — every gate passed, just
    before the first provider call — so the reaction, the
    thinking draft and the typing indicator run WHILE the
    provider thinks, on the same surface the normal signal
    path gives the worker. Whatever the lane then decides,
    the ceremony is already the turn's own: an answer
    finalizes its draft, and an escalation hands the worker
    a turn whose draft is already streaming."""
    def _log(text):
        if log is not None:
            log(text)

    now = time.time() if now is None else now
    if settings is None:
        settings = load_settings(runtime_dir)
    if not settings["enabled"]:
        return False
    if in_cooldown(runtime_dir, now):
        return False
    key = payload_key(payload)
    if key is None or not eligible(payload, runtime_dir):
        return False
    if _agent_owns(handled_path, key, now):
        return False
    if _over_budget(budget_deadline):
        _log("fast lane: the batch budget is spent; message "
             "takes the normal path")
        return False
    # The lane is engaged: start the claim ceremony now, in
    # parallel with everything below (the poller's starter
    # only spawns the signal thread). Best-effort like every
    # signal: a dead ceremony costs the surface, never the
    # answer, and never the message.
    if ceremony is not None:
        try:
            ceremony(payload.get("chat_id") or chat_id,
                     payload.get("message_id"))
        except Exception as exc:  # noqa: BLE001 - best-effort
            _log(f"fast lane: claim ceremony failed for {key}: "
                 f"{exc}")
    context = build_context(
        inbox_path, chat_id,
        exclude_message_id=payload.get("message_id"))
    user_text = payload["text"]
    _refresh_progress(progress)
    outcome, text, status = provider_chat(
        _small_system_prompt(settings["persona"]), context,
        user_text, settings["model_small"],
        api_base=settings["api_base"],
        connection=settings["connection"])
    model_used = settings["model_small"]
    if outcome == "use_big":
        if _over_budget(budget_deadline):
            _log("fast lane: the batch budget ran out before "
                 "the big call; message takes the normal path")
            return False
        _refresh_progress(progress)
        outcome, text, status = provider_chat(
            _big_system_prompt(settings["persona"]), context,
            user_text, settings["model_big"],
            api_base=settings["api_base"],
            connection=settings["connection"])
        model_used = settings["model_big"]
    if outcome == "error":
        if status == 429:
            note_rate_limited(runtime_dir, now=now)
            _log("fast lane: provider rate-limited (429); "
                 "cooling down for an hour")
        else:
            parked = note_failure(runtime_dir, now=now)
            _log(f"fast lane: provider call failed (status "
                 f"{status}); message takes the normal path"
                 + ("; failure breaker parked the lane"
                    if parked else ""))
        return False
    note_success(runtime_dir)
    if outcome == "escalate":
        return False
    if outcome != "answer" or not text:
        # The big model answering [[USE_BIG]] lands here
        # (round-7 B1): not an answer, and `text` is None —
        # sending it would deliver the literal text "None"
        # and lose the message. Fall back to the wake.
        _log(f"fast lane: unexpected provider outcome "
             f"{outcome!r}; message takes the normal path")
        return False
    # The owner may have cancelled this turn while the
    # provider was thinking: never send, but the wake stays
    # suppressed — the stop flow owns the message now.
    if bridge_common.is_key_stopped(runtime_dir, key):
        _mark_handled(handled_path, key, log=_log)
        _log(f"fast lane: {key} stopped during the call; "
             f"answer discarded")
        return True
    # A wake that raced the lane and won: the agent is already
    # answering, so this answer is discarded untouched.
    if _agent_owns(handled_path, key, time.time()):
        _log(f"fast lane: {key} already acked by the agent; "
             f"answer discarded")
        return False
    target = payload.get("chat_id") or chat_id
    try:
        result = _deliver_answer(
            runtime_dir, target, payload.get("message_id"), key,
            text, _log, wait_for_record=ceremony is not None)
    except Exception as exc:  # noqa: BLE001 - send failed: wake instead
        _log(f"fast lane: send failed for {key}: {exc}; "
             f"message takes the normal path")
        return False
    if _send_stopped(result):
        _mark_handled(handled_path, key, log=_log)
        _log(f"fast lane: {key} was stopped; answer suppressed "
             f"by the delivery path")
        return True
    _mark_handled(handled_path, key, log=_log)
    record = {
        "update_id": payload.get("update_id"),
        "groq_lane": True,
        "received_at": time.time(),
        "groq_lane_record": {
            "key": key,
            "chat_id": target,
            "message_id": payload.get("message_id"),
            "question": user_text,
            "answer": text,
            "model": model_used,
            "ts": time.time(),
        },
    }
    try:
        _append_record(inbox_path, record)
    except OSError as exc:
        _log(f"fast lane: could not record the exchange for "
             f"{key}: {exc}")
    _log(f"fast lane: answered {key} with {model_used}")
    return True
