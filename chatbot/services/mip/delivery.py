"""
Save, then send, a bot message about a MIP (Saathi 1.5.0). Used for the start-date question sent
after a plan download (common_handler) and for the check-ins sent when a chat opens
(due_check_ins.py).

The steps are the two halves of handle_message.translate_and_send_message with the save in
between: translate the English text and its chips to the chat language (translate_bot_message),
save the bot message in the chat (save_in_company_db, other_params.extra_content), then send it to
the chat's socket (send_bot_message) when there is one. The message is saved first because the
chat shows saved messages when it is opened, so a failed send loses nothing. Each step fails on its
own without stopping the next one, except with only_if_saved: a message that was not saved is then not
sent (the completion-date question, which is asked again when it was not saved).

send_check_ins_done tells the chat's socket that the chat-open check-in task has ended (see
WS_EVENT_MIP_CHECK_INS_DONE).
"""
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from chatbot.celery_tasks.common_chat_tasks import save_in_company_db
from chatbot.celery_tasks.handle_message import send_bot_message, translate_bot_message
from chatbot.constants.constants import (
    EXTRA_CONTENT_KEY, FINISH_REASON_STOP, INITIATED_BY_AI, LOGGER_NAME, WS_CHANNEL_SESSION_KEY,
    WS_CHANNEL_TYPE_MIP_CHECK_INS_DONE,
)
from chatbot.models import ChatStatus

logger = logging.getLogger(LOGGER_NAME)


def save_and_send_bot_message(*, message, extra_content, session_id, profile_id, language, company_bot,
                              channel_name=None, step=None, what='MIP message', only_if_saved=False):
    """
    Translate, save and (with a channel_name) send one bot message. `message` is English;
    `extra_content` is saved and sent with it (its chips translated). `what` names the message in
    the logs. With `only_if_saved`, a message whose save failed is not sent. Returns True when the
    message was saved, whether or not the send worked. Never raises.
    """
    translated_message = None
    try:
        translated_message, extra_content = translate_bot_message(message, language, company_bot, extra_content)
    except Exception:
        logger.exception('[mip] translating the %s failed; saving and sending it in English', what)

    saved = False
    try:
        save_in_company_db(
            session_id=session_id,
            profile_id=profile_id,
            initiated_by=INITIATED_BY_AI,
            message=message,
            chunks=None,
            status=ChatStatus.IN_PROGRESS,
            translated_message=translated_message,
            stage=None,
            other_params={EXTRA_CONTENT_KEY: extra_content},
        )
        saved = True
    except Exception:
        logger.exception('[mip] saving the %s failed', what)

    if channel_name and (saved or not only_if_saved):
        try:
            # Tagged with its chat and profile: a socket that now serves another chat drops it.
            send_bot_message(channel_name, translated_message or message, FINISH_REASON_STOP, step, extra_content,
                             session_id=session_id, profile_id=profile_id)
        except Exception:
            logger.exception('[mip] sending the %s failed; the chat shows the saved message when it is opened '
                             'again', what)
    return saved


def send_check_ins_done(channel_name, count, session_id=None):
    """
    Tell the socket that the chat-open check-in task has ended and how many check-ins it saved (0
    when nothing was due or it failed). AsyncBaseConsumer.mip_check_ins_done sends it on as a
    top-level system frame. `session_id` is the task's chat: a socket that now serves another chat
    drops it. Never raises.
    """
    if not channel_name:
        return
    event = {"type": WS_CHANNEL_TYPE_MIP_CHECK_INS_DONE, "count": count}
    if session_id is not None:
        event[WS_CHANNEL_SESSION_KEY] = session_id
    try:
        async_to_sync(get_channel_layer().send)(channel_name, event)
    except Exception:
        logger.exception('[mip] telling socket %s that the check-ins are done failed', channel_name)
