"""Station equipment faults, phase 1b: the pure note rules (`reporting/services/notes.py`).

The filter refuses what product spec 8.4 and build notes 5.6 name (links, @handles,
seven or more digits once spaces and hyphens are removed, more than 280 characters),
and who may read a note's text follows spec 8.4 and 7.4.
"""

from itertools import product

from django.test import SimpleTestCase

from reporting.services import lifecycle, notes
from reporting.services.notes import NoteState


class TidyTests(SimpleTestCase):
    def test_trims_and_keeps_line_breaks(self):
        self.assertEqual(
            notes.tidy("  Lift stuck.\r\nSince 9am.  \r\n"), "Lift stuck.\nSince 9am."
        )
        self.assertEqual(notes.tidy(" \n\t "), "")
        self.assertEqual(notes.tidy(""), "")


class LengthTests(SimpleTestCase):
    def test_at_most_the_served_length(self):
        self.assertEqual(lifecycle.NOTE_MAX_LENGTH, 280)
        self.assertTrue(notes.is_acceptable("a" * 280))
        self.assertFalse(notes.is_acceptable("a" * 281))
        # counted in code points, so an emoji is one
        self.assertTrue(notes.is_acceptable("\U0001f6d7" * 280))


class FilterTests(SimpleTestCase):
    def assert_refused(self, *samples: str) -> None:
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertFalse(notes.is_acceptable(sample))

    def assert_accepted(self, *samples: str) -> None:
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(notes.is_acceptable(sample))

    def test_ordinary_notes_pass(self):
        self.assert_accepted(
            "The doors will not close.",
            "Stuck at 5.30pm, staff say 2 days.",
            "No.3 lift is fine, the other is not.",
            "Broken since last week, e.g. yesterday at 9 a.m.",
            "Platform 2.The door is jammed",
            "Out of order.Use the stairs",
            "It is broken.To be fixed",
            "Lif rosak sejak pagi.Sila guna tangga.",
            "RM2.50 and 123456 steps",
            "Ask at the counter (Level 1/2)",
            "meet @ 5 near the gate",
            "Button 4 and 5 broken; alarm rings 3 times",
        )

    def test_links_are_refused(self):
        self.assert_refused(
            "see http://example.org/x",
            "HTTPS://EXAMPLE.ORG",
            "ftp://files.example",
            "mailto:someone@example.org",
            "call tel:0123",
            "go to www.example",
            "WWW.Example.Com",
            "visit example.com today",
            "visit Example.COM",
            "details at example.com.my",
            "EXAMPLE.MY",
            "news at community.mlptf.org.my/station/1",
            "bit.ly/abc",
            "t.me/somewhere",
            "wa.me/6",
            "short.xx/path",
            "name@example.org",
        )

    def test_disguised_links_are_refused(self):
        self.assert_refused(
            "exam​ple.com",  # a zero-width space inside
            "ｗｗｗ．ｅｘａｍｐｌｅ．ｃｏｍ",  # full width
            "example。com",  # ideographic full stop, a dot to a browser
            "evil ‮moc.elpmaxe",  # right-to-left override
        )

    def test_handles_are_refused(self):
        self.assert_refused("@rapidkl help", "ask @ali_99", "＠ali", "(@staff)")

    def test_long_numbers_are_refused(self):
        self.assert_refused(
            "1234567",
            "call 012-345 6789",
            "012 345 67 89",
            "+60 12 345 6789",
            "03-7625 6789",
            "since 05-12-2026",
            "0 1 2 3 4 5 6",
            "012–345–6789",  # en dashes
            "012 345 6789",  # no-break spaces
            "012\n345\n6789",
            "0​1234567",
        )

    def test_unstorable_or_hidden_characters_are_refused(self):
        self.assert_refused("a\x00b", "bell\x07", "lone \ud800 surrogate", "⁦x⁩")


class SeenByTests(SimpleTestCase):
    """Who reads a note's text, over every combination."""

    def view(self, **over: object) -> tuple[NoteState, str | None]:
        facts = dict(
            text="Doors jam",
            removed=False,
            hidden=False,
            team_claim=False,
            notes_on=True,
            withheld=False,
            is_writer=False,
            moderator=False,
        )
        facts.update(over)
        return notes.seen_by(**facts)

    def test_no_note(self):
        for moderator in (False, True):
            self.assertEqual(
                self.view(text="", moderator=moderator), (NoteState.NONE, None)
            )

    def test_removed_text_goes_to_nobody(self):
        for moderator, is_writer in product((False, True), repeat=2):
            self.assertEqual(
                self.view(removed=True, moderator=moderator, is_writer=is_writer),
                (NoteState.REMOVED, None),
            )

    def test_moderators_read_everything_else(self):
        for hidden, team_claim, notes_on, withheld in product((False, True), repeat=4):
            state, text = self.view(
                moderator=True,
                hidden=hidden,
                team_claim=team_claim,
                notes_on=notes_on,
                withheld=withheld,
            )
            self.assertEqual(text, "Doors jam")
            self.assertEqual(state, NoteState.HIDDEN if hidden else NoteState.SHOWN)

    def test_riders(self):
        self.assertEqual(self.view(), (NoteState.SHOWN, "Doors jam"))
        for writer in (False, True):
            for fact in ("hidden", "team_claim"):
                with self.subTest(fact=fact, writer=writer):
                    self.assertEqual(
                        self.view(**{fact: True}, is_writer=writer),
                        (NoteState.HIDDEN, None),
                    )
            self.assertEqual(
                self.view(notes_on=False, is_writer=writer), (NoteState.HIDDEN, None)
            )
        # a step-free "works" note on an open issue: its writer only
        self.assertEqual(self.view(withheld=True), (NoteState.HIDDEN, None))
        self.assertEqual(
            self.view(withheld=True, is_writer=True), (NoteState.SHOWN, "Doors jam")
        )
