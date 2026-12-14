"""
Send the MIP check-ins that are due in a chat when the user opens it (Saathi 1.5.0, BE-05).

Two deliveries of the same check-ins, both for an existing chat:
- The Celery task mip_tasks.send_due_mip_messages, queued after the WebSocket authenticate of an
  existing chat (chatbot/consumers/async_consumer.py). It sends the check-in to the socket too.
  The current frontend asks the history API with ?mip_check_ins=socket: the API then only tells it
  whether a check-in is due (has_due_check_in), and the frontend opens the socket to receive it, so
  the history is not held up by the writer.
- The chat-history API (GET /api/companychat/?session=, chatbot/views/drf_views.py) without that
  parameter (older frontends). The check-in is saved before the history is read, so it comes back
  as the chat's latest message with its chips; no socket is open at that point.
Both send only when chat_was_quiet() (see there), so a check-in never lands mid-conversation.
A client that opens the chat while another socket's task is still writing its check-in (a second tab,
or the page before a reload) is told it is due too; its task finds nothing to claim, waits for that
message (wait_for_check_ins_being_written) and counts it in its done frame, so the client loads it.

A MIP's next question is picked on the day it is scheduled. When the user stays away, it can be
overdue (next_check_in_on before today) while a more important question came due since, e.g. a weekly
progress question still waiting on the plan's end day. So due_mips first works an overdue MIP's
question out again for today (_recalculate_overdue_mips): the engine then picks the one missed
question that matters most (the end check-in there), not the one that has waited longest. A stored
question the rules don't owe yet but whose stored date has passed (a date moved earlier in admin) is
left as it is: the claim asks it as stored (check_in_engine.stored_question_due).

For each of the chat's MIPs whose next question is due (next_check_in_on is today or earlier),
oldest MIP first:
1. Skip it when a check-in for it was already saved today: at most one ask per MIP per day, also
   when the claim at creation failed and the MIP still looks due.
2. Claim the ask: check_in_engine.claim_check_in picks, under the MIP lock, the question owed
   today (it can differ from the stored one, e.g. the end check-in instead of a midpoint stored
   for the end day), records it and moves the MIP to its next question. Nothing is sent when it
   returns None (already asked today, no longer this question, nothing owed today, or the MIP no
   longer takes it: paused, closed or tracking declined since it was stored). This lock is what
   stops the two callers from both sending it.
3. Write the text for the claimed rule: check_in_messages.compose_check_in (the check-in writer
   bot, else the rule's template; the chips always come from the rule).
4. Translate, save and send it (delivery.save_and_send_bot_message) with extra_content
   {quick_reply_chips, mip_ids, check_in}, as check_in_messages.check_in_extra_content builds it.
5. The completion-date question (check_in_engine.COUNTED_ON_DELIVERY) counts only when its message
   was saved: check_in_engine.confirm_check_in_delivered marks it asked; when nothing was saved,
   check_in_engine.release_check_in_claim gives the claim back, so it is asked at the next opening,
   and nothing is sent to the socket (else the user would see it twice). Every other question stays
   claimed, and is sent, whether or not its message was saved.

MIPs made before check-ins existed (drop1) have no next question stored, so due_mips first works
it out for them (_schedule_unscheduled_mips): their start-date question then comes like any other.
That happens once: a MIP that ever had a next question (its History shows one) is left alone, so a
schedule an admin cleared stays cleared.

Report check-ins (rules triggered by MIP_COMPLETED or STORY_LEFT) stay due and are not sent while
settings.MIP_SEND_STORY_CHECK_INS is off: their replies (Share now / Later / Continue) belong to the
story work.
"""
import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from chatbot.constants.constants import (
    DEFAULT_LANGUAGE_CODE, LOGGER_NAME, MIP_CHECK_IN_WRITING_POLL_SECONDS, MIP_CHECK_IN_WRITING_SECONDS,
    MIP_DUE_CHECK_QUIET_SECONDS, MIP_HISTORY_REASON_CHECK_INS_RECALCULATED, MIP_HISTORY_REASON_CHECK_INS_SCHEDULED,
)
from chatbot.models import CompanyChat, Mip
from chatbot.models.enums import MipCheckInTrigger, MipStatus
from chatbot.services.mip.check_in_engine import (
    check_in_rows, claim_check_in, confirm_check_in_delivered, counted_on_delivery, load_state, next_check_in,
    release_check_in_claim, rules_for_mip, stored_question_due, update_next_check_in,
)
from chatbot.services.mip.check_in_messages import check_in_extra_content, compose_check_in
from chatbot.services.mip.delivery import save_and_send_bot_message

logger = logging.getLogger(LOGGER_NAME)

# Triggers of the report (story) check-ins, sent only when settings.MIP_SEND_STORY_CHECK_INS is on.
STORY_TRIGGERS = (MipCheckInTrigger.MIP_COMPLETED, MipCheckInTrigger.STORY_LEFT)

# Statuses a MIP made before check-ins can be in while it still takes questions.
_UNSCHEDULED_STATUSES = (MipStatus.GENERATED, MipStatus.STARTED)
# Fields _schedule_unscheduled_mips writes.
_SCHEDULE_FIELDS = ['check_in_count', 'next_check_in_rule', 'next_check_in_on', 'updated_at']


def due_mips(session_id, today):
    """The chat's MIPs whose next question is due on or before `today`, oldest first."""
    _schedule_unscheduled_mips(session_id, today)
    _recalculate_overdue_mips(session_id, today)
    mips = (Mip.objects
            .filter(chat_session__session=session_id, next_check_in_rule__isnull=False,
                    next_check_in_on__lte=today)
            .select_related('next_check_in_rule', 'chat_session', 'chat_session__company_bot')
            .order_by('created_at', 'pk'))
    if not settings.MIP_SEND_STORY_CHECK_INS:
        mips = mips.exclude(next_check_in_rule__trigger__in=STORY_TRIGGERS)
    return list(mips)


def _schedule_unscheduled_mips(session_id, today):
    """
    Work out the next question of this chat's MIPs that have none stored but may still take one:
    MIPs made before check-ins existed (drop1 never set it), so due_mips would never find them.
    The check-in engine decides, as for every other MIP: a MIP still waiting for its start date gets
    the start-date question today. Saved only when the engine finds a question, so a MIP with nothing
    to ask stays as it is. The row lock makes the history API and the socket task schedule a MIP once.
    A MIP that ever had a next question is skipped: its History has a row with one, so an empty
    next question there was cleared on purpose (e.g. by an admin) or left by the engine, not never set.
    Never raises.
    """
    try:
        ever_scheduled = Exists(Mip.history.model.objects.filter(id=OuterRef('pk'), next_check_in_rule__isnull=False))
        with transaction.atomic():
            mips = (Mip.objects.select_for_update(of=('self',))
                    .filter(chat_session__session=session_id, next_check_in_rule__isnull=True,
                            status__in=_UNSCHEDULED_STATUSES, is_tracking_declined=False)
                    .exclude(ever_scheduled)
                    .select_related('chat_session'))
            for mip in mips:
                if not update_next_check_in(mip, today=today) or mip.next_check_in_rule_id is None:
                    continue
                mip._change_reason = MIP_HISTORY_REASON_CHECK_INS_SCHEDULED
                mip.save(update_fields=_SCHEDULE_FIELDS)
                logger.info('[mip] MIP %s had no next question (made before check-ins); next %s on %s',
                            mip.pk, mip.next_check_in_rule.code, mip.next_check_in_on)
    except Exception:
        logger.exception('[mip] scheduling MIPs with no next question in chat %s failed', session_id)


def _recalculate_overdue_mips(session_id, today):
    """
    Work out again, for today, the next question of this chat's MIPs whose question is overdue
    (next_check_in_on before today). The stored question was picked on an earlier day; the engine
    picks the one missed question owed today (a higher-priority one may have come due since).
    Saved only when the question changes or is no longer due today, so a MIP that only waited keeps
    its row and its history. When the rules owe nothing today but the stored question can still be
    asked (its date was moved earlier, e.g. in admin), it is left as stored for the claim to ask.
    The row lock makes the history API and the socket task do this once.
    Never raises.
    """
    try:
        with transaction.atomic():
            mips = (Mip.objects.select_for_update(of=('self',))
                    .filter(chat_session__session=session_id, next_check_in_rule__isnull=False,
                            next_check_in_on__lt=today)
                    .select_related('chat_session', 'next_check_in_rule'))
            for mip in mips:
                old_code, old_on = mip.next_check_in_rule.code, mip.next_check_in_on
                old_rule_id = mip.next_check_in_rule_id
                rules, state = rules_for_mip(mip), load_state(mip, today=today)
                if stored_question_due(mip, state, next_check_in(state, rules, today), today):
                    continue   # the rules owe nothing today; the stored question is due by its date
                update_next_check_in(mip, today=today, rules=rules, state=state)
                if mip.next_check_in_rule_id == old_rule_id and mip.next_check_in_on <= today:
                    continue   # same question, still due: nothing to save
                mip._change_reason = MIP_HISTORY_REASON_CHECK_INS_RECALCULATED
                mip.save(update_fields=_SCHEDULE_FIELDS)
                logger.info('[mip] MIP %s: overdue %s (due %s) recalculated for today; next %s on %s', mip.pk,
                            old_code, old_on, mip.next_check_in_rule.code if mip.next_check_in_rule else None,
                            mip.next_check_in_on)
    except Exception:
        logger.exception('[mip] recalculating overdue check-ins in chat %s failed', session_id)


def chat_was_quiet(session_id, *, now=None):
    """
    True when the chat's latest message is older than MIP_DUE_CHECK_QUIET_SECONDS (or it has none).
    The frontend calls the history API when a chat is opened, but also 0.6 s after every bot reply
    and from the feedback modal; a check-in saved then would not be shown, and the reply-id lookup
    would take it for the reply. The socket task applies the same test, so a socket that reconnects
    mid-conversation doesn't drop a check-in into it; it is sent at the next quiet opening.
    """
    now = now or timezone.now()
    latest = (CompanyChat.objects.filter(session=session_id)
              .order_by('-created_at').values_list('created_at', flat=True).first())
    return latest is None or latest <= now - timedelta(seconds=MIP_DUE_CHECK_QUIET_SECONDS)


def send_due_check_ins(session_id, *, language=None, channel_name=None, now=None):
    """
    Send the check-ins due in this chat. `language` is the chat language (default: the chat's
    saved language); with `channel_name` each check-in is also sent to that socket. Returns the
    number of check-ins saved. Never raises.
    """
    try:
        now = now or timezone.now()
        today = timezone.localtime(now).date()
        mips = due_mips(session_id, today)
    except Exception:
        logger.exception('[mip] looking up due check-ins for chat %s failed', session_id)
        return 0
    saved = 0
    for mip in mips:
        if _send_check_in(mip, today=today, now=now, language=language, channel_name=channel_name):
            saved += 1
    if mips:
        logger.info('[mip] chat %s: %s due MIP(s), %s check-in(s) saved', session_id, len(mips), saved)
    return saved


def has_due_check_in(session_id, *, now=None):
    """
    True when opening this chat now would bring a check-in: the chat is quiet and one of its due MIPs
    has no check-in saved today (the same tests send_due_check_ins runs before it claims), or another
    socket's task is writing one right now (check_ins_being_written). The claim stays the only
    authority: a stale True just sends nothing. Never raises.
    """
    try:
        now = now or timezone.now()
        if not chat_was_quiet(session_id, now=now):
            return False
        today = timezone.localtime(now).date()
        return (any(not _saved_today(mip, today) for mip in due_mips(session_id, today))
                or bool(check_ins_being_written(session_id, now=now)))
    except Exception:
        logger.exception('[mip] checking for due check-ins in chat %s failed', session_id)
        return False


def check_ins_being_written(session_id, *, now=None, own_claims_at=None):
    """
    This chat's MIPs whose check-in was claimed less than MIP_CHECK_IN_WRITING_SECONDS ago and is
    not saved yet: another socket's task (a second tab, or the page before a reload) is writing it.
    Claims made at `own_claims_at` (the `now` the caller passed to send_due_check_ins) are the
    caller's own and are left out.
    """
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    claimed = Mip.objects.filter(
        chat_session__session=session_id, last_check_in_at__lte=now,
        last_check_in_at__gt=now - timedelta(seconds=MIP_CHECK_IN_WRITING_SECONDS)).select_related('chat_session')
    if own_claims_at is not None:
        claimed = claimed.exclude(last_check_in_at=own_claims_at)
    return [mip for mip in claimed if not _saved_today(mip, today)]


def wait_for_check_ins_being_written(session_id, *, own_claims_at=None):
    """
    Wait until the check-ins another socket's task is writing in this chat are saved (at most until
    MIP_CHECK_IN_WRITING_SECONDS after their claim). Returns how many were saved, for this socket's
    done frame: the client loads them from the history API. `own_claims_at`: see
    check_ins_being_written. Never raises.
    """
    try:
        writing = check_ins_being_written(session_id, own_claims_at=own_claims_at)
        if not writing:
            return 0
        today = timezone.localdate()
        deadline = max(mip.last_check_in_at for mip in writing) + timedelta(seconds=MIP_CHECK_IN_WRITING_SECONDS)
        while True:
            saved = sum(1 for mip in writing if _saved_today(mip, today))
            if saved == len(writing) or timezone.now() >= deadline:
                break
            time.sleep(MIP_CHECK_IN_WRITING_POLL_SECONDS)
        logger.info('[mip] chat %s: waited for %s check-in(s) another socket was writing, %s saved',
                    session_id, len(writing), saved)
        return saved
    except Exception:
        logger.exception('[mip] waiting for check-ins being written in chat %s failed', session_id)
        return 0


def _saved_today(mip, today):
    """True when a check-in of this MIP was already saved today: at most one ask per MIP per day."""
    return check_in_rows(mip).filter(created_at__date=today).exists()


def _send_check_in(mip, *, today, now, language, channel_name):
    """Claim, write, save and send the question owed today. True when it was saved. Never raises."""
    rule = mip.next_check_in_rule
    claim, saved = None, False
    try:
        if _saved_today(mip, today):
            logger.info('[mip] MIP %s already has a check-in saved today; %s not sent', mip.pk, rule.code)
            return False
        claim = claim_check_in(mip.pk, rule.code, now=now)
        if claim is None:
            return False
        rule = claim.rule   # the question owed today, which may differ from the stored one
        written = compose_check_in(mip, rule, today=today)
        if not written.text:
            logger.error('[mip] check-in %s for MIP %s has no text (empty rule template); not sent',
                         rule.code, mip.pk)
        else:
            chat_session = mip.chat_session
            saved = save_and_send_bot_message(
                message=written.text,
                extra_content=check_in_extra_content(mip, rule.code, written.chips),
                session_id=chat_session.session,
                profile_id=mip.profile_id,
                language=language or chat_session.language or _plan_language(mip),
                company_bot=chat_session.company_bot,
                channel_name=channel_name,
                step=chat_session.current_step,
                what=f'{rule.code} check-in for MIP {mip.pk}',
                only_if_saved=counted_on_delivery(rule),
            )
    except Exception:
        logger.exception('[mip] sending check-in %s for MIP %s failed', rule.code, mip.pk)
    if claim is not None and counted_on_delivery(claim.rule):
        # The completion-date question counts as asked only when its message was saved.
        if saved:
            confirm_check_in_delivered(claim)
        else:
            release_check_in_claim(claim)
    return saved


def _plan_language(mip):
    """The language the plan was made in (MipDetails.language), else English."""
    try:
        return mip.details.language or DEFAULT_LANGUAGE_CODE
    except ObjectDoesNotExist:
        return DEFAULT_LANGUAGE_CODE
