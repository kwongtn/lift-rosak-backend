from typing import Any

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from reporting.services import faults


# The sender is named by string, so neither app imports the other.
@receiver(pre_delete, sender="common.User")
def unlink_deleted_account(sender: type, instance: Any, **kwargs: Any) -> None:
    """A deleted account's reports, votes and resolutions stay, unlinked.

    `pre_delete` runs in the delete's transaction on every ORM path (one account, a
    queryset, both Django admin deletes), before `SET_NULL` empties the user.
    """
    faults.unlink_account(instance.pk)
