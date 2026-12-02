"""API filters for messages' core application."""

from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.db.models.lookups import IContains


def mailbox_search_filter(search: str, prefix: str = "") -> Q:
    """Match the mailboxes whose address or contact name contains ``search``.

    ``prefix`` is the path to the mailbox from the filtered model, such as
    ``"mailbox__"``. The whole address is only compared once ``search`` holds
    an "@": the mailboxes of a domain all share its name, so any piece of it
    would otherwise match every one of them.
    """
    matching = Q(**{f"{prefix}local_part__icontains": search}) | Q(
        **{f"{prefix}contact__name__icontains": search}
    )
    if "@" in search:
        address = Concat(f"{prefix}local_part", Value("@"), f"{prefix}domain__name")
        matching |= Q(IContains(address, search))
    return matching
