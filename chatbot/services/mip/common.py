"""
Small helpers shared by the MIP services in this package: reading and writing out dates, the day a MIP was
made, and locking a MIP row. The rules of each MIP operation stay in that operation's own module
(start_date.py, completion.py, creation.py).
"""
from datetime import date, datetime

from django.utils import timezone

from chatbot.models import Mip


def parse_iso_date(value):
    """A date from a date or an ISO 'YYYY-MM-DD' string; None when it isn't one."""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def format_day(value):
    """A date written out in full, e.g. '9 December 2026'."""
    return f'{value.day} {value:%B %Y}'


def created_day(mip):
    """The day the MIP was made, in the server's time zone (no start or completion date can be earlier)."""
    return timezone.localtime(mip.created_at).date()


def locked_mip(mip_id):
    """The MIP with its row locked until the transaction ends (call inside transaction.atomic)."""
    # mip.details is not joined here: it loads after the lock, in its own query. A joined row is read as it
    # was when this query started, so a change committed while it waited for the lock would be missed.
    return (Mip.objects.select_for_update(of=('self',))
            .select_related('chat_session', 'next_check_in_rule')
            .get(pk=mip_id))
