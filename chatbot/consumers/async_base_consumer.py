import asyncio
import json
import os
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from django.db.models import Max
from chatbot.constants.constants import (
    EXTRA_CONTENT_KEY, MIP_CHECK_IN_KEY, WS_CHANNEL_PROFILE_KEY, WS_CHANNEL_SESSION_KEY, WS_EVENT_MIP_CHECK_INS_DONE,
)
from chatbot.models import ChatSession, CompanyChat, ChatStatus, CompanyBotTypeChoices
from chatbot.models.company_models import CompanyStateMachine
import logging
import traceback

logger = logging.getLogger('django')


class AsyncBaseConsumer(AsyncWebsocketConsumer):
    IDLE_TIMEOUT_SECONDS = int(os.getenv('WEBSOCKET_IDLE_TIMEOUT', '60'))
    IDLE_POLL_INTERVAL = int(os.getenv('WEBSOCKET_IDLE_POLL_INTERVAL', '10'))

    async def connect(self):
        await self.accept()
        self.last_activity = asyncio.get_running_loop().time()
        self._idle_task = asyncio.create_task(self._idle_timeout_monitor())

    async def _idle_timeout_monitor(self):
        try:
            while True:
                await asyncio.sleep(self.IDLE_POLL_INTERVAL)
                idle_seconds = asyncio.get_running_loop().time() - self.last_activity
                if idle_seconds >= self.IDLE_TIMEOUT_SECONDS:
                    logger.info('Idle timeout on channel %s after %.1fs', self.channel_name, idle_seconds)
                    await self.send(text_data=json.dumps({
                        "msg": "Connection closed due to inactivity.",
                        "source": "system",
                        "error": False,
                        "event": "idle_timeout"
                    }))
                    await self.close()
                    return
        except asyncio.CancelledError:
            pass

    async def disconnect(self, code):
        if hasattr(self, '_idle_task') and self._idle_task:
            self._idle_task.cancel()
        try:
            # Only the chat a successful authenticate took on (owner-checked). Not a
            # 'sessionid' cookie: a client can set that to any chat.
            session_id = getattr(self, 'session_id', None)

            if session_id:
                await self.save_chat_session(session_id)
                # The bot the same authenticate checked (set whenever session_id is).
                company_bot = getattr(self, 'company_bot', None)
                if company_bot:
                    company_chat_status = await self.determine_company_chat_status_async(
                        session_id=session_id,
                        company_bot=company_bot,
                        is_disconnected=True,
                    )
                    await self.update_last_chat_status_async(chat_status=company_chat_status)
        except Exception as e:
            traceback.print_exc()
            logger.error('Receive Error: %s', e, exc_info=True)

        finally:
            try:
                await self.close()
            except Exception:
                pass

    async def receive(self, text_data):
        raise NotImplementedError("receive method must be implemented in subclass")

    async def chat_message(self, event):
        self.last_activity = asyncio.get_running_loop().time()
        text = event["text"]
        if self._is_check_in(event) and not self._check_in_is_for_this_chat(event, 'check-in'):
            return
        await self.send(text_data=json.dumps({"text": text}))

    async def mip_check_ins_done(self, event):
        """
        The chat-open MIP check-in task has ended (channel type WS_CHANNEL_TYPE_MIP_CHECK_INS_DONE, sent
        by services/mip/delivery.send_check_ins_done). Sent as a top-level system frame, like idle_timeout,
        not inside "text": clients that don't know the event ignore it.
        """
        self.last_activity = asyncio.get_running_loop().time()
        if not self._check_in_is_for_this_chat(event, 'check-ins done'):
            return
        await self.send(text_data=json.dumps({
            "source": "system",
            "error": False,
            "event": WS_EVENT_MIP_CHECK_INS_DONE,
            "count": event.get("count", 0),
        }))

    @staticmethod
    def _is_check_in(event):
        """A MIP check-in message: tagged with its chat, or (untagged) with a check-in in its extra_content."""
        if WS_CHANNEL_SESSION_KEY in event:
            return True
        text = event.get("text")
        extra_content = text.get(EXTRA_CONTENT_KEY) if isinstance(text, dict) else None
        return isinstance(extra_content, dict) and bool(extra_content.get(MIP_CHECK_IN_KEY))

    def _check_in_is_for_this_chat(self, event, what):
        """
        True when a MIP check-in event (a check-in message or the done frame) may go to the client. A socket can
        authenticate again, to another chat or as another user, while a check-in task of its earlier chat is still
        running; that task's events must not reach the new chat. Its check-in is already saved in its own chat,
        which shows it when opened, so dropping the event loses nothing.
        - Tagged events (WS_CHANNEL_SESSION_KEY, and WS_CHANNEL_PROFILE_KEY when given) pass only when they match
          the chat and profile this socket serves now.
        - Untagged events (from a worker still on older code during a deploy) don't say their chat: they pass only
          when this socket has served no other chat (served_session_ids).
        Logs a warning for each dropped event.
        """
        session_id = getattr(self, 'session_id', None)
        tagged_session = event.get(WS_CHANNEL_SESSION_KEY)
        if WS_CHANNEL_SESSION_KEY in event:
            allowed = session_id is not None and str(tagged_session) == str(session_id)
            tagged_profile = event.get(WS_CHANNEL_PROFILE_KEY)
            if allowed and tagged_profile is not None:
                allowed = str(tagged_profile) == str(getattr(self, 'profile_id', None))
        else:
            served = getattr(self, 'served_session_ids', None)
            # No served_session_ids: a consumer that doesn't track them keeps the old behaviour.
            allowed = served is None or (session_id is not None and served == {session_id})
        if not allowed:
            logger.warning(
                '[mip] %s event for chat %s (profile %s) not sent: socket %s now serves chat %s (profile %s)',
                what, tagged_session if tagged_session is not None else 'unknown (untagged)',
                event.get(WS_CHANNEL_PROFILE_KEY), self.channel_name, session_id, getattr(self, 'profile_id', None)
            )
        return allowed

    @database_sync_to_async
    def save_chat_session(self, session_id):
        from chatbot.celery_tasks.title_tasks import generate_session_title
        session = ChatSession.objects.filter(session=session_id).first()
        if session and not session.title:
            language = getattr(self, 'route', 'en') or 'en'
            generate_session_title.delay(session_id, language)

    @database_sync_to_async
    def determine_company_chat_status(self, session_id, company_bot, is_disconnected=False):
        """
        Status for the next message of the chat. `company_bot` is the bot the socket's authenticate
        checked; it is not looked up again by route (a route is not unique across companies).
        """
        if not session_id:
            return None
        chat_session = ChatSession.objects.filter(session=session_id).first()
        if not chat_session:
            return None

        try:
            existing_chats = CompanyChat.objects.filter(session=session_id)

            if company_bot.bot_type == CompanyBotTypeChoices.SIMPLE:
                if existing_chats.exclude(sender_id=1).count() == 0:
                    return ChatStatus.STARTED
                if is_disconnected:
                    return ChatStatus.PAUSED
                last_chat = existing_chats.last()
                if last_chat and last_chat.status == ChatStatus.PAUSED:
                    return ChatStatus.RESUME
                return ChatStatus.IN_PROGRESS

            state_machine = CompanyStateMachine.objects.filter(
                company_bot=company_bot, step=chat_session.current_step
            ).first()

            max_step = CompanyStateMachine.objects.filter(
                company_bot=company_bot
            ).aggregate(Max('step'))['step__max']
            is_last_step = state_machine and state_machine.step == max_step

            if existing_chats.exclude(sender_id=1).count() == 0:
                return ChatStatus.STARTED
            elif state_machine and not is_last_step and is_disconnected:
                return ChatStatus.PAUSED
            elif existing_chats.exists():
                last_chat = existing_chats.last()
                if last_chat and last_chat.status == ChatStatus.PAUSED:
                    return ChatStatus.RESUME
            elif chat_session and chat_session.session_status == ChatStatus.COMPLETED:
                return ChatStatus.COMPLETED

            return ChatStatus.IN_PROGRESS
        except Exception as e:
            logger.info('Error in determine_company_chat_status: %s', e, exc_info=True)

            return ChatStatus.PAUSED  # Default safe value

    async def determine_company_chat_status_async(self, session_id, company_bot, is_disconnected=False):
        return await self.determine_company_chat_status(session_id, company_bot, is_disconnected)

    @database_sync_to_async
    def update_last_chat_status(self, chat_status):
        if not hasattr(self, 'session_id') or not self.session_id:
            return

        try:
            existing_chat = CompanyChat.objects.filter(session=self.session_id).last()
            if not existing_chat:
                return

            if existing_chat.status != ChatStatus.COMPLETED:
                existing_chat.status = chat_status
                existing_chat.save()

            chat_session = ChatSession.objects.filter(session=self.session_id).first()
            if chat_session and chat_session.session_status != ChatStatus.COMPLETED:
                chat_session.session_status = chat_status
                chat_session.save(update_fields=['session_status', 'updated_at'])
        except Exception as e:
            logger.info('Error in update_last_chat_status: %s', e, exc_info=True)

    async def update_last_chat_status_async(self, chat_status):
        await self.update_last_chat_status(chat_status)

    @database_sync_to_async
    def update_session_status(self, chat_status):
        if not hasattr(self, 'session_id') or not self.session_id:
            return
        try:
            chat_session = ChatSession.objects.filter(session=self.session_id).first()
            if chat_session and chat_session.session_status != ChatStatus.COMPLETED:
                chat_session.session_status = chat_status
                chat_session.save(update_fields=['session_status', 'updated_at'])
        except Exception as e:
            logger.info('Error in update_session_status: %s', e, exc_info=True)
