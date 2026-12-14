"""
Celery tasks for MIP tracking (Saathi 1.5.0).

send_due_mip_messages (BE-05) is queued by the WebSocket consumer after the authenticate of an
existing chat (chatbot/consumers/async_consumer.py). It sends the chat's due MIP check-ins to that
socket in the chat language and saves them in the chat (chatbot/services/mip/due_check_ins.py), then
tells the socket it is done (delivery.send_check_ins_done), also when it sent nothing or failed. When
another socket's task of the same chat is still writing a check-in (a second tab, or the page before a
reload), it waits for that message and counts it in the done frame, so this client loads it. The
frontend opens the socket when a chat with a due check-in is opened, and shows that one is coming
until the done frame. Older frontends get the check-in from the chat-history API instead; the check-in
engine's claim makes sure only one of them sends a given question.

Its events to the socket carry the chat they are for: if the socket has since authenticated to another chat (or as
another user), the consumer drops them (AsyncBaseConsumer._check_in_is_for_this_chat). The check-in is saved in its
own chat either way.

No retries, on purpose: the claim is recorded before the message is written, so a retry would claim
nothing, and the writer already falls back to the rule's template.
"""
import logging
import time

from celery import shared_task
from django.utils import timezone

from chatbot.constants.constants import (
    LOGGER_NAME, MIP_CHECK_IN_MAX_QUEUE_WAIT_SECONDS, MIP_CHECK_IN_QUEUE_WAIT_WARN_SECONDS,
)
from chatbot.services.mip.delivery import send_check_ins_done
from chatbot.services.mip.due_check_ins import (
    chat_was_quiet, send_due_check_ins, wait_for_check_ins_being_written,
)

logger = logging.getLogger(LOGGER_NAME)


@shared_task
def send_due_mip_messages(session_id, channel_name, language, queued_at=None):
    """
    Send this chat's due MIP check-ins to its socket, then the done frame. `queued_at` is the
    time.time() at which the consumer queued it. Returns the done frame's count: the check-ins this
    task saved, or, when it had nothing to claim, those another socket's task was writing and saved
    while it waited (sent to that socket only; this client loads them).

    Sends nothing (and claims nothing, so the check-in stays due) when the task waited in the queue
    longer than MIP_CHECK_IN_MAX_QUEUE_WAIT_SECONDS, or when the chat is not quiet: in both cases the
    user may already be in a conversation the check-in would interrupt.
    """
    started = time.time()
    queue_wait = started - queued_at if queued_at else None
    saved = 0
    try:
        if queue_wait is not None and queue_wait > MIP_CHECK_IN_MAX_QUEUE_WAIT_SECONDS:
            logger.warning('[mip] check-in task chat %s skipped: queued %.1fs ago', session_id, queue_wait)
        elif chat_was_quiet(session_id):
            claims_at = timezone.now()   # the time this task's claims carry
            saved = send_due_check_ins(session_id, language=language, channel_name=channel_name, now=claims_at)
            if not saved:
                saved = wait_for_check_ins_being_written(session_id, own_claims_at=claims_at)
    except Exception:
        logger.exception('[mip] check-in task chat %s failed', session_id)
    finally:
        send_check_ins_done(channel_name, saved, session_id)
        _log_timing(session_id, queue_wait, time.time() - started, saved)
    return saved


def _log_timing(session_id, queue_wait, ran, saved):
    """One line per task: Celery queue wait (warning when long), run time and check-ins saved."""
    slow = queue_wait is not None and queue_wait > MIP_CHECK_IN_QUEUE_WAIT_WARN_SECONDS
    wait = f'{queue_wait:.2f}s' if queue_wait is not None else 'unknown'
    logger.log(logging.WARNING if slow else logging.INFO,
               '[mip] check-in task chat %s: queue wait %s, ran %.2fs, saved %s', session_id, wait, ran, saved)
