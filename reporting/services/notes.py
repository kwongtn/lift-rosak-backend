"""Public notes: pure rules, no ORM, no Django (product spec 8.4, build notes 5.6).

`tidy` and `is_acceptable` are the filter a note passes before it is stored (the
write also needs `ASSET_NOTES`); `seen_by` says who may read it.
"""

import re
import unicodedata
from enum import StrEnum

from reporting.services.lifecycle import NOTE_MAX_LENGTH

# Directional embeddings, overrides and isolates: they can show other text than the
# one the filter reads.
_BIDI = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))

# A dot and one of these makes a link, in any case.
_ENDINGS = frozenset(
    "asia au biz br cc cf cn com cyou edu fr ga gg gl gov gq hk icu info io jp kr ly "
    "ml mobi net org ph pw ru sg su th tk tw uk vip vn ws xyz".split()
)
# These are also words: a link only as a last part in lower case or all capitals, so
# a missing space after a full stop ("broken.To") is not taken for one.
# shortcut: two lists, not the public suffix list; add endings as spam shows them.
_WORD_ENDINGS = frozenset(
    "ai app be click club co de dev fun id in link live me my news online page shop "
    "site store tech to top tv".split()
)
_LINK_START = re.compile(
    r"\b(?:[a-z][a-z0-9+.-]*://|www\d?\.|(?:data|file|geo|intent|javascript|magnet|"
    r"mailto|market|skype|sms|tel|tg|viber|whatsapp):(?=\S))",
    re.IGNORECASE,
)
# a.b, a.b.c, with the slash of a path if one follows
_DOTTED = re.compile(r"[^\W_][\w-]*(?:\.[^\W_][\w-]*)+(/?)")
_HANDLE = re.compile(r"@\w")
_SPACES_AND_HYPHENS = re.compile(r"[\s\-‐-―−]")
_LONG_NUMBER = re.compile(r"\d{7}")


def tidy(raw: str) -> str:
    """The note as stored: line breaks as "\\n", no surrounding space. A note of only
    spaces and invisible format characters would show blank: it is no note, ""."""
    note = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if all(c.isspace() or unicodedata.category(c) == "Cf" for c in note):
        return ""
    return note


def _unstorable(char: str) -> bool:
    if char in _BIDI:
        return True
    # control characters (the database refuses NUL) and lone surrogates
    return char not in "\n\t" and unicodedata.category(char) in ("Cc", "Cs")


def _is_link(match: re.Match[str]) -> bool:
    token, slash = match.group(0), match.group(1)
    parts = token.removesuffix("/").split(".")
    last = parts[-1]
    if slash and last.isalpha() and len(last) > 1:
        return True
    if any(part.lower() in _ENDINGS for part in parts[1:]):
        return True
    return last.lower() in _WORD_ENDINGS and (last.islower() or token.isupper())


def is_acceptable(note: str) -> bool:
    """At most 280 characters, and no link, @handle or run of seven or more digits
    (spaces and hyphens ignored). Read as a browser would show it: full-width and
    other compatibility forms folded, invisible characters dropped."""
    if len(note) > NOTE_MAX_LENGTH or any(map(_unstorable, note)):
        return False
    folded = unicodedata.normalize("NFKC", note).replace("。", ".")
    read = "".join(c for c in folded if unicodedata.category(c) != "Cf")
    return not (
        _LINK_START.search(read)
        or any(map(_is_link, _DOTTED.finditer(read)))
        or _HANDLE.search(read)
        or _LONG_NUMBER.search(_SPACES_AND_HYPHENS.sub("", read))
    )


def withheld(*, issue_open: bool, step_free: bool, says_works: bool) -> bool:
    """On step-free equipment an "it works" note waits while the issue is open."""
    return issue_open and step_free and says_works


class NoteState(StrEnum):
    NONE = "NONE"
    SHOWN = "SHOWN"
    HIDDEN = "HIDDEN"
    REMOVED = "REMOVED"


def seen_by(
    *,
    text: str,
    removed: bool,
    hidden: bool,
    team_claim: bool,
    notes_on: bool,
    withheld: bool,
    is_writer: bool,
    moderator: bool,
) -> tuple[NoteState, str | None]:
    """What this viewer gets of one note. A removed note's text goes to nobody.
    Moderators read every other one; the state tells them whether it was hidden.
    Riders get no hidden note, none while notes are switched off, no team claim's
    note ("Only moderators see this note"), and a `withheld` one (a step-free
    "works" while the issue is open) only if they wrote it."""
    if not text:
        return NoteState.NONE, None
    if removed:
        return NoteState.REMOVED, None
    if moderator:
        return (NoteState.HIDDEN if hidden else NoteState.SHOWN), text
    if hidden or team_claim or not notes_on or (withheld and not is_writer):
        return NoteState.HIDDEN, None
    return NoteState.SHOWN, text
