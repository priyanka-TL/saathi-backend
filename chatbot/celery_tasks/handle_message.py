from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from chatbot.constants.constants import (
    MIP_ACTION_CARRY_TEXT_KEY, MIP_ACTION_KEY, WS_CHANNEL_PROFILE_KEY, WS_CHANNEL_SESSION_KEY,
)
from chatbot.constants.provider_slugs import CHIP_JOINED_TRANSLATION_PROVIDER_SLUGS
from chatbot.models import RouteLanguageChoices, Voice, VoiceType
from chatbot.utils.audio_provider_utils import text_translate_provider
import logging


channel_layer = get_channel_layer()
logger = logging.getLogger('django')


def _translate_chips(extra_content, voice_provider, route):
    if not extra_content or not voice_provider:
        return extra_content
    chips = extra_content.get('quick_reply_chips')
    if not chips:
        return extra_content
    texts = [chip for chip in chips if isinstance(chip, str)]
    translated = None
    numbered = sum(1 for text in texts if any(ch.isdigit() for ch in text))
    if numbered > 1 and not any('\n' in text for text in texts) \
            and getattr(voice_provider, 'provider_slug', None) in CHIP_JOINED_TRANSLATION_PROVIDER_SLUGS:
        translated = _translate_chips_joined(chips, texts, voice_provider, route)
    if translated is None:
        translated = _translate_each_chip(chips, voice_provider, route)
    extra_content['quick_reply_chips'] = translated
    return extra_content


def _translate_chips_joined(chips, texts, voice_provider, route):
    """
    The chips translated in one request, one per line, so the provider sees them together. None when that can't
    be used: the request failed, or it didn't return one non-empty line per text chip. Non-text chips keep their
    place.
    """
    try:
        resp = text_translate_provider(
            voice_provider=voice_provider, message_body='\n'.join(texts), target_language=route, source_language='en'
        )
    except Exception as e:
        logger.error('[_translate_chips] joined chip translation exception: %s — translating one by one', e)
        return None
    status = resp.get('status') if isinstance(resp, dict) else None
    content = resp.get('content') if status == 200 else None
    lines = [line.strip() for line in content.strip().split('\n')] if isinstance(content, str) else []
    if len(lines) != len(texts) or not all(lines):
        logger.info('[_translate_chips] joined chip translation unusable (status=%s, %s lines for %s chips) '
                    '— translating one by one', status, len(lines), len(texts))
        return None
    next_line = iter(lines)
    return [next(next_line) if isinstance(chip, str) else chip for chip in chips]


def _translate_each_chip(chips, voice_provider, route):
    """One translation request per chip; a chip whose translation fails stays in English."""
    translated = []
    for chip in chips:
        if not isinstance(chip, str):
            translated.append(chip)
            continue
        try:
            resp = text_translate_provider(
                voice_provider=voice_provider, message_body=chip,
                target_language=route, source_language='en'
            )
            if resp.get('status') == 200:
                translated.append(resp.get('content') or chip)
            else:
                logger.error('[_translate_chips] chip translation failed status=%s — using original', resp.get('status'))
                translated.append(chip)
        except Exception as e:
            logger.error('[_translate_chips] chip translation exception: %s — using original', e)
            translated.append(chip)
    return translated


def _translate_action(extra_content, voice_provider, route):
    """The "Start a new chat" action's carry_text (written in English, like the reply) in the chat's language:
    it becomes the leader's own first message in the new chat. Kept in English if translation fails."""
    action = extra_content.get(MIP_ACTION_KEY) if isinstance(extra_content, dict) else None
    carry_text = action.get(MIP_ACTION_CARRY_TEXT_KEY) if isinstance(action, dict) else None
    if not voice_provider or not isinstance(carry_text, str) or not carry_text.strip():
        return extra_content
    try:
        resp = text_translate_provider(
            voice_provider=voice_provider, message_body=carry_text, target_language=route, source_language='en'
        )
    except Exception as e:
        logger.error('[_translate_action] carry_text translation exception: %s — using original', e)
        return extra_content
    if resp.get('status') != 200 or not resp.get('content'):
        logger.error('[_translate_action] carry_text translation failed status=%s — using original', resp.get('status'))
        return extra_content
    extra_content[MIP_ACTION_KEY] = {**action, MIP_ACTION_CARRY_TEXT_KEY: resp.get('content')}
    return extra_content


def _needs_translation(route, accumulated_message):
    return route != 'en' and accumulated_message and accumulated_message != ''


def translate_bot_message(accumulated_message, route, company_bot, extra_content=None,
                          is_bot_vernacular_message=False):
    """
    The translated text of a bot message and its extra_content with the quick-reply chips translated.
    Returns (None, extra_content) when there is nothing to translate (English or an empty message).
    Split from translate_and_send_message so a caller can save the translated message before sending it.
    """
    if not _needs_translation(route, accumulated_message):
        return None, extra_content

    logger.info("target_language_code: %s", route)

    if is_bot_vernacular_message:
        # Message is already in the target language — skip translation entirely.
        translated_messages = accumulated_message
        voice_provider = None
    else:
        voice_provider = Voice.objects.filter(
            company_bot=company_bot, type=VoiceType.TextToText, language=route
        ).first()

        response = text_translate_provider(
            voice_provider=voice_provider, message_body=accumulated_message, target_language=route,
            source_language='en'
        )
        if response.get('status') == 200:
            translated_messages = response.get('content')
        else:
            translated_messages = accumulated_message

    extra_content = _translate_chips(extra_content, voice_provider, route)
    return translated_messages, _translate_action(extra_content, voice_provider, route)


def send_bot_message(current_channel_name, message, finish_reason, current_step_number, extra_content=None,
                     session_id=None, profile_id=None):
    """
    Send a bot message, as it is, to the chat's WebSocket channel. `session_id` / `profile_id` (MIP check-ins) name
    the chat and profile the message is for; the socket drops it if it now serves another chat. They are not sent
    to the client.
    """
    event = {
        "type": "chat.message",
        "text": {
            "msg": message,
            "source": "bot",
            "finish_reason": finish_reason,
            "step": current_step_number,
            "extra_content": extra_content
        },
    }
    if session_id is not None:
        event[WS_CHANNEL_SESSION_KEY] = session_id
    if profile_id is not None:
        event[WS_CHANNEL_PROFILE_KEY] = profile_id
    async_to_sync(channel_layer.send)(current_channel_name, event)


def translate_and_send_message(
        accumulated_message, current_channel_name, current_step_number, finish_reason, route, company_bot,
        extra_content=None, is_bot_vernacular_message=False
):

    if _needs_translation(route, accumulated_message):
        translated_messages, extra_content = translate_bot_message(
            accumulated_message, route, company_bot, extra_content, is_bot_vernacular_message
        )
        send_bot_message(current_channel_name, translated_messages, finish_reason, current_step_number, extra_content)
        logger.info(f"Translated message: %s", translated_messages)
        return translated_messages
    else:
        logger.info(f"Sending  accumulated_message: %s", accumulated_message)
        send_bot_message(current_channel_name, accumulated_message, finish_reason, current_step_number, extra_content)
        return None

def get_language_code_from_route(route):
    route = route.strip()
    for choice in RouteLanguageChoices:
        if choice.value == route:
            return choice.value
    return RouteLanguageChoices.ENGLISH.value
