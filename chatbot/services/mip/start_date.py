"""
Save a MIP's start date (Saathi 1.5.0). The set_mip_start_date bot tool (chatbot/services/mip/tools.py)
reads the LLM's arguments, checks the chat and user own the MIP, calls save_start_date and relays its answer.

The rules (scope 1.5.0, "Start Date Management"):
- The start date must be a valid date on or after the day the MIP was generated
  (Mip.created_at, local date). Any such date is accepted, past or future.
- It can be changed as long as the MIP is not completed. Paused and closed MIPs can
  still change it; they keep their status and so are asked nothing.
- "Already started, can't remember the day" (start_date_unknown) saves the creation date.
- While no start date is saved, a reply with no usable date (unreadable, not a real date, before the
  creation date, or no_usable_date: the user answered the question but gave no date) counts as one
  attempt. At MIP_START_DATE_MAX_INVALID_ATTEMPTS the creation date is saved as the start date
  ("defaulted"); before that, nothing else changes and the question goes on. The result keeps the refusal
  of that last reply (defaulted_reason), so the acknowledgement can name the real reason.
- Once a start date is saved, an unusable new date is only refused: nothing changes, nothing is counted.
- With allow_change=False a saved start date is never replaced (MIP_START_DATE_REFUSED_ALREADY_SET). This is checked
  under the row lock, so two messages saving at once can't overwrite the first date. The set_mip_start_date tool
  allows a change only after the user chose "Change it" (chatbot/services/mip/tools.py).

On a new date: planned_end_date = start + duration - 1, GENERATED becomes STARTED, and the
check-in engine picks the next question (the first timeline check-in, or one missed
question due today). One save, with the history reason "user set start date" (first),
"user changed start date" or "start date defaulted to creation date". The end date is never touched here.
"""
import logging
from datetime import date
from typing import NamedTuple

from django.db import transaction
from django.utils import timezone

from chatbot.constants.constants import (
    LOGGER_NAME, MIP_HISTORY_REASON_START_DATE_CHANGED, MIP_HISTORY_REASON_START_DATE_DEFAULTED,
    MIP_HISTORY_REASON_START_DATE_INVALID, MIP_HISTORY_REASON_START_DATE_SET, MIP_START_DATE_MAX_INVALID_ATTEMPTS,
    MIP_START_DATE_REFUSED_ALREADY_SET, MIP_START_DATE_REFUSED_BEFORE_CREATION, MIP_START_DATE_REFUSED_COMPLETED,
    MIP_START_DATE_REFUSED_INVALID,
)
from chatbot.constants.messages import (
    MIP_MSG_START_DATE_BEFORE_CREATION, MIP_MSG_START_DATE_COMPLETED, MIP_MSG_START_DATE_INVALID,
)
from chatbot.models import Mip
from chatbot.models.enums import MipStatus
from chatbot.services.mip import check_in_engine
from chatbot.services.mip.common import created_day, format_day, locked_mip, parse_iso_date

logger = logging.getLogger(LOGGER_NAME)

_REFUSAL_MESSAGES = {
    MIP_START_DATE_REFUSED_COMPLETED: MIP_MSG_START_DATE_COMPLETED,
    MIP_START_DATE_REFUSED_INVALID: MIP_MSG_START_DATE_INVALID,
    MIP_START_DATE_REFUSED_BEFORE_CREATION: MIP_MSG_START_DATE_BEFORE_CREATION,
}
# Refusals that count as an attempt while no start date is saved (a completed MIP's refusal never counts).
_COUNTED_REFUSALS = (MIP_START_DATE_REFUSED_INVALID, MIP_START_DATE_REFUSED_BEFORE_CREATION)


class StartDateResult(NamedTuple):
    """What save_start_date did."""
    mip: Mip | None                  # the MIP after the save; None when the date was refused
    reason: str | None = None        # MIP_START_DATE_REFUSED_* when refused
    defaulted: bool = False          # the creation date was saved after the last allowed attempt
    previous_start: date | None = None  # the start date before this call (None: this was the first)
    attempts_left: int | None = None    # refused while no start date is saved: attempts before the default
    defaulted_reason: str | None = None  # defaulted: the refusal (MIP_START_DATE_REFUSED_*) of the last reply


def check_start_date(*, status, start_date, start_date_unknown, created_on):
    """Why this start date is refused (a MIP_START_DATE_REFUSED_* code), or None when it is accepted."""
    if status == MipStatus.COMPLETED:
        return MIP_START_DATE_REFUSED_COMPLETED
    if start_date_unknown:
        return None
    day = parse_iso_date(start_date)
    if day is None:
        return MIP_START_DATE_REFUSED_INVALID
    if day < created_on:
        return MIP_START_DATE_REFUSED_BEFORE_CREATION
    return None


def refusal_message(reason, *, created_on, given=None):
    """The English reply the bot relays for a refused first start date (`given`: the date the user gave, YYYY-MM-DD).
    Once a start date is saved, a day before the creation day gets a reply the model writes from the dates instead
    (mip/tools.py)."""
    day = parse_iso_date(given)
    # "15 November"; the year only when it differs from the creation year, so "25 November 2025" is not read as
    # the creation day.
    date_given = '' if day is None else format_day(day) if day.year != created_on.year else f'{day.day} {day:%B}'
    return _REFUSAL_MESSAGES[reason].format(created_on=format_day(created_on), date_given=date_given,
                                            created_day_month=f'{created_on.day} {created_on:%B}')


def save_start_date(mip_id, *, start_date=None, start_date_unknown=False, no_usable_date=False, today=None,
                    allow_change=True):
    """
    Save the MIP's start date and work out its next question; returns a StartDateResult.
    `no_usable_date`: the user answered the start-date question without a date that can be read.
    `allow_change`: False refuses to replace a start date that is already saved.
    """
    now = timezone.now()
    today = today or timezone.localdate()
    with transaction.atomic():
        mip = locked_mip(mip_id)
        created_on = created_day(mip)
        previous = mip.start_date
        reason = check_start_date(status=mip.status, start_date=None if no_usable_date else start_date,
                                  start_date_unknown=start_date_unknown and not no_usable_date,
                                  created_on=created_on)
        if reason and (previous is not None or reason not in _COUNTED_REFUSALS):
            logger.info('[mip] start date %r for MIP %s refused: %s', start_date, mip_id, reason)
            return StartDateResult(None, reason, previous_start=previous)

        if reason:
            mip.start_date_invalid_attempts += 1
            left = MIP_START_DATE_MAX_INVALID_ATTEMPTS - mip.start_date_invalid_attempts
            if left > 0:
                mip._change_reason = MIP_HISTORY_REASON_START_DATE_INVALID
                mip.save(update_fields=['start_date_invalid_attempts', 'updated_at'])
                logger.info('[mip] start date %r for MIP %s refused: %s (%s attempts left)',
                            start_date, mip_id, reason, left)
                return StartDateResult(None, reason, attempts_left=left)
            new_start, history_reason, defaulted = created_on, MIP_HISTORY_REASON_START_DATE_DEFAULTED, True
        else:
            new_start = created_on if start_date_unknown else parse_iso_date(start_date)
            if previous == new_start:
                return StartDateResult(mip, previous_start=previous)
            if previous is not None and not allow_change:
                logger.info('[mip] start date %s for MIP %s not saved: %s is already saved', new_start, mip_id,
                            previous)
                return StartDateResult(None, MIP_START_DATE_REFUSED_ALREADY_SET, previous_start=previous)
            history_reason = MIP_HISTORY_REASON_START_DATE_SET if previous is None \
                else MIP_HISTORY_REASON_START_DATE_CHANGED
            defaulted = False

        mip.start_date = new_start
        mip.planned_end_date = check_in_engine.planned_end_date(new_start, mip.details.duration_days)
        if mip.status == MipStatus.GENERATED:
            mip.status = MipStatus.STARTED
            mip.status_changed_at = now
        check_in_engine.update_next_check_in(mip, today=today)
        mip._change_reason = history_reason
        mip.save()

    logger.info('[mip] MIP %s start date %s%s (planned end %s); next %s on %s', mip_id, new_start,
                ' (defaulted to the creation date)' if defaulted else '', mip.planned_end_date,
                mip.next_check_in_rule.code if mip.next_check_in_rule else None, mip.next_check_in_on)
    return StartDateResult(mip, defaulted=defaulted, defaulted_reason=reason, previous_start=previous)
