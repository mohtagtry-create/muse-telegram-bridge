"""Guards for the split worker prompt (round 17).

The full worker prompt used to be one 52,943-byte file the
worker read in full on every wake. It is now a core file
(docs/worker-prompt.md) holding only what every wake needs,
plus on-demand section files under docs/worker-sections/
that the core's section index names with an explicit trigger
for each. These tests pin the shape of that split:

- the core carries a section index with a trigger line for
  EVERY section file on disk, and names no file that does
  not exist (no orphaned sections, no dangling pointers);
- every section file points back at the core, so the pair
  is reachable from both directions;
- the core stays dramatically smaller than the old
  monolith, and no section file grows into a second
  monolith.
"""
import os
import re
import unittest

DOCS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "docs")
CORE_PATH = os.path.join(DOCS, "worker-prompt.md")
SECTIONS_DIR = os.path.join(DOCS, "worker-sections")

# Size of docs/worker-prompt.md the day before the split
# (tip d383a08). The core must stay well under it.
PRE_SPLIT_BYTES = 52943
MAX_CORE_BYTES = 20000
MAX_SECTION_BYTES = 12288

SECTION_REF = re.compile(r"docs/worker-sections/([a-z0-9-]+)\.md")


def _core_text():
    with open(CORE_PATH, encoding="utf-8") as f:
        return f.read()


def _section_text(name):
    path = os.path.join(SECTIONS_DIR, name + ".md")
    with open(path, encoding="utf-8") as f:
        return f.read()


def _index_line(core, name):
    """The core's index line for one section file."""
    path = f"docs/worker-sections/{name}.md"
    for ln in core.splitlines():
        if ln.startswith(f"- `{path}`"):
            return ln
    raise AssertionError(f"core has no index line for {path}")


def _section_names():
    if not os.path.isdir(SECTIONS_DIR):
        return []
    return sorted(
        name[:-3] for name in os.listdir(SECTIONS_DIR)
        if name.endswith(".md"))


class TestSectionIndex(unittest.TestCase):
    def test_core_index_names_every_section_file(self):
        core = _core_text()
        named = set(SECTION_REF.findall(core))
        on_disk = set(_section_names())
        self.assertTrue(
            on_disk,
            "no section files found under docs/worker-sections/")
        self.assertEqual(
            named, on_disk,
            "core section index and docs/worker-sections/ "
            f"disagree: index names {sorted(named)}, disk has "
            f"{sorted(on_disk)}")

    def test_every_index_entry_carries_a_trigger(self):
        # Each index line must say WHEN to read the file —
        # a bare path with no trigger wording is an index a
        # literal reader cannot act on.
        core = _core_text()
        for name in _section_names():
            path = f"docs/worker-sections/{name}.md"
            lines = [ln for ln in core.splitlines()
                     if path in ln]
            self.assertTrue(
                lines, f"core never mentions {path}")
            self.assertTrue(
                any("read it" in ln.lower() for ln in lines),
                f"index entry for {path} carries no 'read it' "
                f"trigger: {lines!r}")

    def test_index_states_the_default(self):
        # The index must say what happens when nothing
        # matches: no section file is read.
        core = _core_text()
        self.assertIn(
            "if no trigger matches, do not read any section "
            "file", core)


class TestSectionFiles(unittest.TestCase):
    def test_every_section_points_back_at_the_core(self):
        for name in _section_names():
            path = os.path.join(SECTIONS_DIR, name + ".md")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn(
                "docs/worker-prompt.md", text,
                f"{path} does not point back at the core "
                "prompt")

    def test_section_sizes_stay_sane(self):
        for name in _section_names():
            path = os.path.join(SECTIONS_DIR, name + ".md")
            size = os.path.getsize(path)
            self.assertLessEqual(
                size, MAX_SECTION_BYTES,
                f"{path} grew to {size} bytes (cap "
                f"{MAX_SECTION_BYTES}); it is becoming a "
                "second monolith")
            self.assertGreater(
                size, 400,
                f"{path} shrank to {size} bytes; its rules "
                "are probably gone")


class TestCoreSize(unittest.TestCase):
    def test_core_is_dramatically_smaller_than_the_monolith(self):
        size = os.path.getsize(CORE_PATH)
        self.assertLessEqual(
            size, MAX_CORE_BYTES,
            f"core prompt grew to {size} bytes (cap "
            f"{MAX_CORE_BYTES}); the split is leaking rules "
            "back into the always-read file")
        self.assertLess(
            size, PRE_SPLIT_BYTES * 2 // 5,
            f"core prompt is {size} bytes, not dramatically "
            f"smaller than the pre-split {PRE_SPLIT_BYTES}")


class TestRound18TriggerReachability(unittest.TestCase):
    """Round-18 review fixes. The round-17 split was
    faithful, but four wakes could not reach the section
    holding the rule they needed, because no index trigger
    fired for them:

    - B1: a wake whose only route/rename signal is
      `rename_pending: true` never triggered chat-access,
      so the pending-rename check had no reachable home;
    - B2: the minimal execution turn after `confirm_begin`
      returns a payload did not know which section owns
      the action it is about to execute;
    - B3: no trigger covered a returned-handoff wake or a
      forwards-watcher cycle, both chat-access topics;
    - B4: the escape-before-embedding rule applies to
      EVERY send but lived only in formatting.md, which
      most wakes never read — it belongs in the core; and
      media.md never named `--strip-urls` for its own
      photo/document/transcript replies.

    Plus the small trigger/pointer fixes from the same
    review: the formatting trigger names /chat, /search
    and /chats entries; the commands trigger covers
    pagination and quiz-reveal callbacks; the /chats
    bullet in commands.md carries `--strip-urls`; and the
    confirm-set list in confirmations.md includes
    `remind` (a doc-accuracy fix — the helper's
    CONFIRM_COMMANDS has always gated /remind).
    """

    def test_chat_access_trigger_covers_rename_pending(self):
        line = _index_line(_core_text(), "chat-access")
        self.assertIn(
            "`rename_pending` flag is true or absent", line)

    def test_state_flags_paragraph_points_true_flag_at_chat_access(self):
        # B1's other half: the State flags paragraph itself
        # must say a true flag means read that file, not
        # only run the helper.
        core = _core_text()
        self.assertIn(
            "a `true` flag means read the chat-access "
            "section file and run the matching helper", core)

    def test_chat_access_trigger_covers_returned_handoff(self):
        line = _index_line(_core_text(), "chat-access")
        self.assertIn(
            "this wake is a returned handoff from a routed "
            "chat", line)

    def test_chat_access_trigger_covers_forwards_watcher(self):
        line = _index_line(_core_text(), "chat-access")
        self.assertIn(
            "a forwards-watcher cycle (you are about to run "
            "`chat_forward_expire` or `chat_forward_list`)",
            line)

    def test_confirmations_trigger_covers_follow_on_reads(self):
        line = _index_line(_core_text(), "confirmations")
        self.assertIn(
            "After `confirm_begin` returns a payload, also "
            "read the section that owns its action", line)
        self.assertIn(
            "`docs/worker-sections/commands.md` for `note`, "
            "`progress`, `done`, `cancelreminder` and "
            "`remind`", line)
        self.assertIn(
            "`docs/worker-sections/chat-access.md` for "
            "`chat_rename`", line)

    def test_formatting_trigger_covers_chat_search_chats(self):
        line = _index_line(_core_text(), "formatting")
        self.assertIn(
            "any entry is a `/chat`, `/search` or `/chats` "
            "entry", line)

    def test_commands_trigger_covers_pagination_and_reveal(self):
        line = _index_line(_core_text(), "commands")
        self.assertIn(
            "a pagination tap (`ui:<id>:next`)", line)
        self.assertIn(
            "a quiz-reveal tap (`ui:<id>:reveal`)", line)

    def test_escape_rule_lives_in_the_core(self):
        # B4: the rule every send obeys must sit in the
        # always-read file, and formatting.md must not keep
        # a second copy of the sentence.
        core = _core_text()
        self.assertIn(
            "Rich HTML is not sanitized by the helper, so "
            "escape owner/file text before embedding it and "
            "never embed raw document text as HTML", core)
        formatting = _section_text("formatting")
        self.assertNotIn(
            "escape owner/file text before embedding it",
            formatting)

    def test_media_replies_carry_strip_urls(self):
        media = _section_text("media")
        self.assertIn(
            "send photo, document and transcript replies "
            "with `--strip-urls`", media)

    def test_chats_bullet_carries_strip_urls(self):
        commands = _section_text("commands")
        self.assertIn(
            "route by it exactly as the chat-access section "
            "file says, and send it with `--strip-urls`",
            commands)

    def test_confirm_set_list_includes_remind(self):
        confirmations = _section_text("confirmations")
        self.assertIn(
            "confirm set (note, progress, done, "
            "cancelreminder, remind)", confirmations)


if __name__ == "__main__":
    unittest.main()
