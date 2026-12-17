from celery import shared_task
from chatbot.constants.constants import (
    LLM_ROLE_ASSISTANT, SESSION_TITLE_MAX_CHARS, SESSION_TITLE_QUOTE_CHARS, SESSION_TITLE_REJECT_MARKERS,
)
from chatbot.models import ChatSession, CompanyChat, Voice, VoiceType
from chatbot.models.company_models import Flow
from chatbot.llm_models.llm_gateway import (
    build_call_metadata, build_gateway_params, call_llm_gateway, get_effective_provider_model,
)
from chatbot.utils.chat_utils import get_guided_chat
from chatbot.utils.audio_provider_utils import text_translate_provider
from chatbot.utils.usage_utils import track_session_usage
import json_repair
import logging

logger = logging.getLogger('django')


def _clean_title(raw):
    """
    The title to save, or None when the model's value is not a real title.
    The model sometimes copies its reply format into the title: '""' for "no title yet", or the whole
    {"title": ..., "reason": ...} JSON with tool-call markup. Those are not saved, so the chat keeps no
    title and the next user message asks again.
    """
    if not isinstance(raw, str):
        return None
    title = raw.strip().strip(SESSION_TITLE_QUOTE_CHARS).strip()
    if not title or len(title) > SESSION_TITLE_MAX_CHARS:
        return None
    if any(marker in title for marker in SESSION_TITLE_REJECT_MARKERS):
        return None
    return title


@shared_task
def generate_session_title(session_id, language='en'):
    session = ChatSession.objects.filter(session=session_id).first()
    if not session or session.title:
        return

    flow = Flow.objects.filter(bot=session.company_bot).first()
    if not flow or not flow.title_bot:
        logger.info("No title bot configured for session %s", session_id)
        return

    company_bot = flow.title_bot
    logger.info("Generating title for session %s using bot %s", session_id, company_bot.id)

    company_chats = (
        CompanyChat.objects
        .select_related('sender', 'receiver')
        .filter(session=session_id)
        .order_by('created_at')
        .values("receiver", "receiver__id", "translated_message", "message", "status", "created_at")
    )
    messages = get_guided_chat(company_bot=company_bot, company_chats=company_chats)
    # The task runs after the bot's last reply. Models without assistant prefill (Haiku 5.5)
    # reject a conversation that ends with an assistant turn; the title comes from user messages only.
    while messages and messages[-1].get('role') == LLM_ROLE_ASSISTANT:
        messages.pop()

    tools = company_bot.tool_context
    if tools and isinstance(tools, str):
        tools = json_repair.repair_json(tools, return_objects=True)

    tool_choice = None
    if isinstance(tools, dict):
        tool_choice = tools.get('tool_choice', 'auto')
        tools = tools.get('tools') or tools.get('tool')
    elif isinstance(tools, list):
        tool_choice = 'auto'

    system_msg = {'role': 'system', 'content': company_bot.context}
    effective_provider, effective_model = get_effective_provider_model(company_bot)

    response = call_llm_gateway(
        messages=[system_msg] + list(messages),
        provider=effective_provider,
        model=effective_model,
        params=build_gateway_params(company_bot),
        tools=tools or None,
        tool_choice=tool_choice,
        metadata=build_call_metadata(session_id, company_bot, 'title', language=language),
    )

    if not response:
        logger.error("LLM gateway returned no response for title generation, session %s", session_id)
        return

    track_session_usage(session_id, response, 'title')

    try:
        import json as _json
        choice = response.get('choices', [{}])[0]
        message = choice.get('message', {})
        tool_calls = message.get('tool_calls') or []
        title_tc = next(
            (tc for tc in tool_calls if tc.get('function', {}).get('name') == 'generate_title'),
            None,
        )
        if not title_tc:
            logger.error("generate_title tool call missing in response for session %s", session_id)
            return
        raw_args = title_tc.get('function', {}).get('arguments', '{}')
        arguments = _json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        output_title = arguments.get('title')
    except Exception as e:
        logger.error("Error extracting title for session %s: %s", session_id, e)
        return

    raw_title = output_title
    output_title = _clean_title(raw_title)
    if not output_title:
        # Not saved: the chat has no qualifying topic yet, or the value is not a title.
        logger.warning("No usable title for session %s (model value %r), not saved",
                       session_id, str(raw_title)[:200])
        return

    if language != 'en':
        voice_provider = Voice.objects.filter(
            company_bot=company_bot, type=VoiceType.TextToText, language=language
        ).first()
        translated = text_translate_provider(
            voice_provider=voice_provider, message_body=output_title, target_language=language,
            source_language='en'
        )
        if translated.get('status') == 200:
            # An empty or junk translation keeps the checked title instead.
            output_title = _clean_title(translated.get('content')) or output_title

    session.save_title(output_title)
    logger.info("Title saved for session %s: %s", session_id, output_title)