"""What Django admin chose for the account delete in progress.

`reporting.signals` unlinks an account's equipment reports from inside the delete,
which takes no arguments, so the admin's "keep its equipment notes showing" choice
reaches it here. Every other delete finds the default, which hides the notes.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_KEEP_NOTES: ContextVar[bool] = ContextVar("keep_equipment_notes", default=False)


def keeps_notes() -> bool:
    """Whether the delete in progress leaves the account's notes showing."""
    return _KEEP_NOTES.get()


@contextmanager
def keeping_notes(keep: bool) -> Iterator[None]:
    """Set the choice for the deletes inside this block only."""
    token = _KEEP_NOTES.set(keep)
    try:
        yield
    finally:
        _KEEP_NOTES.reset(token)
