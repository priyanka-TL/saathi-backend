"""
The Saathi bot's MIP tools (BE-07), run by the tool loop in
chatbot/services/response_handlers/base_response_handler.py. Their schemas are in
chatbot/scripts/bot_setup/saathi_bot.py TOOL_CONTEXT.

- set_mip_start_date {mip_id, start_date | start_date_unknown | no_usable_date | change_choice}: saves or
  defaults the start date (start_date.save_start_date). The result gives the model a ready
  acknowledgement built from the MIP title and the saved date, so the reply states exactly what was saved.
  Once a start date is saved it is never changed directly: an unusable date (or start_date_unknown after
  "Change it") keeps it; a new date asks
  "Keep it" / "Change it" first (marked extra_content.start_date_change_asked); change_choice "change" asks for the
  new date only while that question is open (a typed "change my start date" gets the Keep it / Change it question
  first) and marks that bot message (extra_content.start_date_new_date_asked); only a date given in reply to it,
  while it is still the chat's latest bot message, is saved. A guessed new date (start_date_guessed: a day worked out
  from the user's words, such as "next Monday") is not saved: the reply proposes it ("Did you mean ...?",
  extra_content.start_date_proposed) and keeps the question open; a date sent without the flag in a later turn (their
  yes, or a calendar date they wrote) is saved. A date with no single day (start_date_vague) is never guessed: the
  reply asks for an exact date. Within one turn, no date is saved after another start-date reply of that turn
  (`turn_extra`), so a proposal is never confirmed by the model's own second call. If the bot wrote one of these
  questions itself (no markers), a date given right after it gets a confirmation that names the change instead of
  "Keep it" / "Change it" again (_question_before_own_reply). A real day before the MIP's creation day gets no
  message: the result gives the dates and the model writes the reply (asking again, or Keep it / Change it when no
  question was open). Every saved-date reply sets its chips itself
  (quick_reply_chips: the Keep it / Change it pair, or none), so the model can't add its own.
- claim_mip_completion {mip_id, withdraw?}: the user said the MIP is complete (or not, after all);
  completion.claim_completion. The result says whether the start date is still needed.
- complete_mip {mip_id, end_date | end_date_unknown | no_usable_date}: saves the completion date in one step, with no
  confirmation question: the day the user gave, or (they don't remember it) the day they said it was complete;
  completion.complete_mip, which needs their completion claim first. The result carries the congratulation the
  bot relays. The tag becomes Completed. A future day is refused with wording that fits how they said it was
  complete: the check-in wording when a progress check-in was sent that day or the day before
  (_claim_answered_check_in), else the wording for telling Saathi on their own.
- close_mip {mip_id, challenges}: the user can't complete it; completion.close_mip. The tag goes.
- update_mip_progress {mip_id, step_numbers, done}: marks steps done or not done; completion.update_steps.
- suggest_new_chat {new_challenge, known_details?}: the user wants a new challenge or plan in a chat that
  already has its MIP. Nothing is saved. With other_params.mip.on_limit NEW_CHAT_BUTTON (the default) the reply
  gets extra_content.action {type: NEW_CHAT, label, carry_text}: saathi-frontend shows a "Start a new chat"
  button that opens a new chat and sends carry_text (the request plus those details) as its first message.

In a turn that holds retrieved text (KB chunks, web results: `untrusted_context`) every tool that can change a MIP
is refused, so text from a document or web page can't change one: Saathi can propose the change there, and the
user's reply starts the turn that saves it. Only MIP_TOOLS_ALLOWED_WITH_RETRIEVED_TEXT run there (they save
nothing). download_file, which saves a complete plan, is refused the same way by refuse_untrusted_download.
This is not proof of approval: a turn without retrieved text only shows that no such text could ask for the
change. That the user really said or confirmed it still depends on the model following its prompt.

Every tool checks first that the chat belongs to the signed-in profile and the MIP to the chat; the
model's mip_id is never trusted on its own. Without a mip_id, the chat's latest MIP is used (one MIP per
chat). A tool that changes the MIP's sidebar tag returns mip_indicator in `extra`, which the tool loop
adds to the turn's reply. A tool never raises: a failure is reported to the model as nothing saved.
"""
import datetime
import json
import logging
from typing import NamedTuple

from django.utils import timezone

from chatbot.constants.constants import (
    BOT_SENDER_PROFILE_ID, EXTRA_CONTENT_KEY, LOGGER_NAME, MIP_ACTION_CARRY_TEXT_KEY, MIP_ACTION_KEY,
    MIP_ACTION_LABEL_KEY, MIP_ACTION_LABEL_NEW_CHAT,
    MIP_ACTION_NEW_CHAT, MIP_ACTION_TYPE_KEY, MIP_NEW_CHAT_CARRY_MAX_CHARS, MIP_ON_LIMIT_MESSAGE,
    MIP_START_DATE_CHANGE_ASKED_KEY, MIP_START_DATE_CHOICE_CHANGE, MIP_START_DATE_CHOICE_KEEP,
    MIP_START_DATE_CHIP_CHANGE, MIP_START_DATE_CHIP_KEEP, MIP_CONTEXT_START_DATE_OPEN_CHANGE,
    MIP_CONTEXT_START_DATE_OPEN_DATE, MIP_CONTEXT_START_DATE_OPEN_PROPOSAL,
    MIP_START_DATE_NEW_DATE_ASKED_KEY, MIP_START_DATE_PROPOSED_KEY, MIP_TOOL_ARG_START_DATE_GUESSED,
    MIP_START_DATE_EXAMPLE_DAYS_AHEAD, MIP_TOOL_ARG_START_DATE_VAGUE, MIP_TOOL_NEXT_START_DATE_ASK_EXACT, MIP_TOOL_NEXT_START_DATE_VAGUE_FIRST_TIME,
    MIP_TOOL_RESULT_ASK_EXACT_DATE, QUICK_REPLY_CHIPS_KEY,
    MIP_TOOL_ARG_CHALLENGES, MIP_TOOL_ARG_CHANGE_CHOICE, MIP_TOOL_ARG_DONE, MIP_TOOL_ARG_END_DATE,
    MIP_TOOL_ARG_END_DATE_UNKNOWN,
    MIP_TOOL_ARG_MIP_ID, MIP_TOOL_ARG_NO_USABLE_DATE, MIP_TOOL_ARG_START_DATE, MIP_TOOL_ARG_START_DATE_UNKNOWN,
    MIP_TOOL_ARG_KNOWN_DETAILS, MIP_TOOL_ARG_NEW_CHALLENGE, MIP_TOOL_ARG_STEP_NUMBERS, MIP_TOOL_ARG_WITHDRAW, MIP_TOOL_CLAIM_COMPLETION, MIP_TOOL_CLOSE, MIP_TOOL_COMPLETE,
    MIP_CHECK_IN_CLAIM_REPLY_DAYS, MIP_CHECK_IN_KEY, MIP_COMPLETION_REFUSED_FUTURE, MIP_TOOL_NEXT_END_DATE_FUTURE,
    MIP_COMPLETION_REFUSED_NOT_CLAIMED, MIP_START_DATE_REFUSED_ALREADY_SET, MIP_START_DATE_REFUSED_COMPLETED, MIP_DOWNLOAD_NEXT_NEEDS_FRESH_REPLY, MIP_TOOLS_ALLOWED_WITH_RETRIEVED_TEXT,
    MIP_TOOL_NAMES, MIP_TOOL_NEXT_CLAIM_ASK_END_DATE, MIP_TOOL_NEXT_CLAIM_ASK_START_DATE, MIP_TOOL_NEXT_CLAIM_FIRST,
    MIP_TOOL_NEXT_CLAIM_WITHDRAWN, MIP_TOOL_NEXT_CLOSED, MIP_TOOL_NEXT_COMPLETED,
    MIP_TOOL_NEXT_NEEDS_FRESH_REPLY, MIP_TOOL_NEXT_NEW_CHAT_BUTTON,
    MIP_TOOL_NEXT_NEW_CHAT_MESSAGE, MIP_TOOL_NEXT_NOT_SAVED,
    MIP_TOOL_NEXT_REFUSED, MIP_TOOL_NEXT_START_DATE_ASK_NEW, MIP_TOOL_NEXT_START_DATE_CONFIRM_CHANGE,
    MIP_TOOL_NEXT_START_DATE_CONFIRM_DATE, MIP_TOOL_NEXT_START_DATE_GUESS_FIRST_TIME,
    MIP_TOOL_NEXT_START_DATE_KEPT, MIP_TOOL_NEXT_START_DATE_NONE_SAVED,
    MIP_TOOL_NEXT_START_DATE_REFUSED, MIP_TOOL_NEXT_START_DATE_SAVED,
    MIP_START_DATE_REFUSED_BEFORE_CREATION, MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_ASK,
    MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_CONFIRM, MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_FIRST,
    MIP_TOOL_NEXT_START_DATE_SAVED_BEFORE_COMPLETION, MIP_TOOL_NEXT_STEPS_SAVED,
    MIP_TOOL_RESULT_ASK_NEW_DATE, MIP_TOOL_RESULT_CONFIRM_CHANGE, MIP_TOOL_RESULT_CONFIRM_DATE, MIP_TOOL_RESULT_ERROR,
    MIP_TOOL_RESULT_KEPT,
    MIP_TOOL_RESULT_REFUSED, MIP_TOOL_RESULT_SAVED, MIP_TOOL_SET_START_DATE,
    MIP_TOOL_SUGGEST_NEW_CHAT, MIP_TOOL_UPDATE_PROGRESS,
)
from chatbot.constants.messages import (
    MIP_MSG_START_DATE_ASK_EXACT, MIP_MSG_START_DATE_ASK_NEW, MIP_MSG_START_DATE_CHANGED,
    MIP_MSG_START_DATE_CONFIRM_CHANGE, MIP_MSG_START_DATE_CONFIRM_CHANGE_TO, MIP_MSG_START_DATE_CONFIRM_GUESS,
    MIP_MSG_START_DATE_SAME_AS_SAVED,
    MIP_MSG_START_DATE_DEFAULTED, MIP_MSG_START_DATE_DEFAULTED_TODAY, MIP_MSG_START_DATE_KEEP_EXISTING,
    MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION, MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION_TODAY,
    MIP_MSG_START_DATE_KEPT, MIP_MSG_START_DATE_UPDATE_FAILED, MIP_MSG_START_DATE_SET,
    MIP_MSG_START_DATE_SET_BEFORE_COMPLETION, MIP_MSG_START_DATE_SET_PAST,
    MIP_MSG_START_DATE_UNKNOWN, MIP_MSG_START_DATE_UNKNOWN_KEEP_EXISTING,
    MIP_MSG_COMPLETED, MIP_MSG_COMPLETED_REPORTED_DAY, MIP_MSG_END_DATE_FUTURE_AFTER_CHECK_IN, MIP_MSG_TOOL_FAILED,
    MIP_MSG_TOOL_NEEDS_USER_REPLY,
    MIP_MSG_TOOL_NO_MIP, MIP_MSG_TOOL_NOT_ALLOWED,
)
from chatbot.models import ChatSession, CompanyChat, Mip, Profile
from chatbot.models.enums import MipCheckInTrigger, MipStatus
from chatbot.services.mip import completion
from chatbot.services.mip.check_in_engine import check_in_rows, rules_for_mip
from chatbot.services.mip.common import created_day, format_day, parse_iso_date
from chatbot.services.mip.creation import prepare_download
from chatbot.services.mip.indicator import mip_indicator_extra, mip_tag
from chatbot.services.mip.start_date import check_start_date, refusal_message, save_start_date
from chatbot.services.session_ownership import is_session_owner

logger = logging.getLogger(LOGGER_NAME)

_TRUE_TEXT = ('true', 'yes', '1')


class MipToolResult(NamedTuple):
    text: str     # the tool result the model reads (a JSON object)
    extra: dict   # extra_content for the turn's reply (mip_indicator when the sidebar tag changed), or {}


class _Call(NamedTuple):
    """Who and when, from the turn (never from the model's arguments)."""
    session_id: str
    profile_id: int
    today: datetime.date
    untrusted_context: bool   # the turn already holds retrieved text (KB chunks, web results)
    turn_extra: dict          # extra_content of the MIP tools already run this turn (read only)


def is_mip_tool(name):
    return name in MIP_TOOL_NAMES


def execute_mip_tool(name, arguments, *, session_id, profile_id, today=None, on_limit=None, untrusted_context=False,
                     turn_extra=None):
    """Run one MIP tool call for this chat and profile; returns a MipToolResult.

    `on_limit` is the bot's other_params.mip.on_limit, read by suggest_new_chat only. `untrusted_context`: the
    turn already holds retrieved text, so every tool that can change a MIP is refused. `turn_extra`: the tool loop's
    extra_content of this turn so far, read (never changed) by set_mip_start_date only.
    """
    arguments = arguments if isinstance(arguments, dict) else {}
    try:
        mip, problem = _mip_for_chat(session_id, profile_id, arguments.get(MIP_TOOL_ARG_MIP_ID))
        if mip is None:
            logger.warning('[mip] tool %s refused for session %s profile %s: %s', name, session_id, profile_id,
                           problem)
            return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, message=problem, next=MIP_TOOL_NEXT_NOT_SAVED), {})
        if untrusted_context and name not in MIP_TOOLS_ALLOWED_WITH_RETRIEVED_TEXT:
            logger.warning('[mip] tool %s refused for session %s MIP %s: the turn holds retrieved text', name,
                           session_id, mip.pk)
            return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk, message=MIP_MSG_TOOL_NEEDS_USER_REPLY,
                                         next=MIP_TOOL_NEXT_NEEDS_FRESH_REPLY), {})
        if name == MIP_TOOL_SUGGEST_NEW_CHAT:
            return _suggest_new_chat(mip, arguments, on_limit)
        handler = _HANDLERS.get(name)
        if handler is not None:
            call = _Call(session_id, profile_id, today or timezone.localdate(), untrusted_context,
                         dict(turn_extra or {}))
            return handler(mip, arguments, call)
        logger.error('[mip] unknown MIP tool %s', name)
    except Exception:
        logger.exception('[mip] tool %s failed for session %s', name, session_id)
    return MipToolResult(_result(MIP_TOOL_RESULT_ERROR, message=MIP_MSG_TOOL_FAILED, next=MIP_TOOL_NEXT_NOT_SAVED), {})


def refuse_untrusted_download(arguments, *, session_id):
    """The refusal the model reads for a download_file call in a turn holding retrieved text, or None when the
    download saves no MIP (a partial plan, a knowledge download) and may go on. An unchanged plan is refused too:
    its files, rendered from the model's own arguments, would replace the saved ones. Refuses when it can't tell."""
    try:
        chat = ChatSession.objects.filter(session=session_id).first()
        if not prepare_download(arguments, chat).may_save_mip:
            return None
    except Exception:
        logger.exception('[mip] checking a download for session %s failed; it is refused', session_id)
    logger.warning('[mip] download_file refused for session %s: the turn holds retrieved text', session_id)
    return _result(MIP_TOOL_RESULT_REFUSED, message=MIP_MSG_TOOL_NEEDS_USER_REPLY,
                   next=MIP_DOWNLOAD_NEXT_NEEDS_FRESH_REPLY)


def _set_start_date(mip, arguments, call):
    session_id, today = call.session_id, call.today
    status_before = mip.status
    unknown = _flag(arguments.get(MIP_TOOL_ARG_START_DATE_UNKNOWN))
    no_usable_date = _flag(arguments.get(MIP_TOOL_ARG_NO_USABLE_DATE))
    choice = _choice(arguments.get(MIP_TOOL_ARG_CHANGE_CHOICE))
    date_question = (None, None)
    if mip.start_date is not None and mip.status != MipStatus.COMPLETED:
        # Read once, before any save, so a failed save below doesn't need the DB again.
        date_question = _date_question(session_id)
        gated = _saved_start_date_gate(mip, arguments, call, choice=choice, unknown=unknown,
                                       no_usable_date=no_usable_date, date_question=date_question)
        if gated is not None:
            return gated
    elif mip.start_date is None and choice:
        # Nothing to keep or change; don't let it count as an unusable reply.
        return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk,
                                     next=MIP_TOOL_NEXT_START_DATE_NONE_SAVED), {})
    elif mip.start_date is None and _flag(arguments.get(MIP_TOOL_ARG_START_DATE_VAGUE)) and not no_usable_date:
        # The first start date keeps its own rules: the flag is for a saved date only. Not saved, not counted.
        return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk,
                                     next=MIP_TOOL_NEXT_START_DATE_VAGUE_FIRST_TIME), {})
    elif mip.start_date is None and _guessed(arguments, no_usable_date):
        # The first start date has no proposal step here: the model confirms a guess itself, then sends the date
        # without the flag. A flagged (unconfirmed) date is never saved and doesn't count as an unusable reply.
        return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk,
                                     next=MIP_TOOL_NEXT_START_DATE_GUESS_FIRST_TIME), {})
    try:
        # A saved date is replaced only when the gate let it through ("Change it", then this date). Checked again
        # under the row lock, so a date saved meanwhile by another message is never overwritten.
        result = save_start_date(
            mip.pk, start_date=arguments.get(MIP_TOOL_ARG_START_DATE), start_date_unknown=unknown,
            no_usable_date=no_usable_date, today=today, allow_change=mip.start_date is not None,
        )
    except Exception:
        if mip.start_date is None:
            raise   # the first date: execute_mip_tool reports the general failure
        # A confirmed change failed: the transaction rolled back, so the old date is still saved. The question
        # (and a proposed date, if there was one) stays open, so trying the same date again saves it.
        logger.exception('[mip] changing the start date of MIP %s failed (session %s)', mip.pk, session_id)
        asked_mip, proposed = date_question
        return _start_date_reply(MIP_TOOL_RESULT_ERROR, mip, MIP_MSG_START_DATE_UPDATE_FAILED,
                                 MIP_TOOL_NEXT_START_DATE_KEPT,
                                 extra=_new_date_question(mip, proposed=proposed if asked_mip == mip.pk else None))
    if result.mip is None:
        if result.previous_start is not None and result.reason != MIP_START_DATE_REFUSED_COMPLETED:
            # A start date was saved by another message while this one was read: the same answers as the gate.
            if result.reason == MIP_START_DATE_REFUSED_ALREADY_SET:
                return _start_date_reply(MIP_TOOL_RESULT_CONFIRM_CHANGE, mip, MIP_MSG_START_DATE_CONFIRM_CHANGE,
                                         MIP_TOOL_NEXT_START_DATE_CONFIRM_CHANGE, start=result.previous_start)
            if result.reason == MIP_START_DATE_REFUSED_BEFORE_CREATION:
                return _before_creation_confirm_reply(mip, arguments.get(MIP_TOOL_ARG_START_DATE),
                                                      result.previous_start)
            return _start_date_reply(MIP_TOOL_RESULT_REFUSED, mip, MIP_MSG_START_DATE_KEEP_EXISTING,
                                     MIP_TOOL_NEXT_START_DATE_KEPT, start=result.previous_start)
        fields = {'mip_id': mip.pk, 'message': refusal_message(result.reason, created_on=created_day(mip),
                                                               given=arguments.get(MIP_TOOL_ARG_START_DATE))}
        # A day before the creation day: the message already asks again, so it is relayed as it is.
        next_line = MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_FIRST \
            if result.reason == MIP_START_DATE_REFUSED_BEFORE_CREATION else MIP_TOOL_NEXT_START_DATE_REFUSED
        if result.attempts_left is not None:
            fields['attempts_left_before_creation_date_is_used'] = result.attempts_left
        return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, next=next_line, **fields), {})

    saved = result.mip
    claimed = saved.completion_reported_on is not None and saved.end_date is None
    text = _result(
        MIP_TOOL_RESULT_SAVED, mip_id=saved.pk, start_date=saved.start_date.isoformat(),
        start_date_text=format_day(saved.start_date), defaulted_to_creation_date=result.defaulted,
        acknowledgement=_acknowledgement(saved, result, unknown, today),
        next=MIP_TOOL_NEXT_START_DATE_SAVED_BEFORE_COMPLETION if claimed else MIP_TOOL_NEXT_START_DATE_SAVED,
    )
    extra = mip_indicator_extra(session_id, mip_tag(saved.status)) if saved.status != status_before else {}
    if result.previous_start is not None:
        extra = {**extra, **_change_question_ended()}
    return MipToolResult(text, extra)


def _saved_start_date_gate(mip, arguments, call, *, choice, unknown, no_usable_date, date_question):
    """
    The reply for a MIP that already has a start date, or None when the new date may be saved now (the user chose
    "Change it" and this is their reply to the question that asked for the date, or their unflagged yes to the date
    proposed there). Nothing is saved here. `date_question` is _date_question() of this chat.
    """
    vague = _flag(arguments.get(MIP_TOOL_ARG_START_DATE_VAGUE)) and not no_usable_date
    # A vague reply has no day: a date sent with the flag is ignored, never guessed.
    start_date = None if (no_usable_date or vague) else arguments.get(MIP_TOOL_ARG_START_DATE)
    gave_date = bool(start_date) or unknown or no_usable_date or vague
    # The chat's latest bot message: did it ask this MIP's new date ("What date ...?" or "Did you mean ...?")?
    asked_mip, _ = date_question
    question_open = asked_mip == mip.pk
    # A date given in reply to "What date ...?" is that answer, even if a choice was sent with it.
    asked = (gave_date or not choice) and question_open
    if choice == MIP_START_DATE_CHOICE_KEEP and not asked:
        return _start_date_reply(MIP_TOOL_RESULT_KEPT, mip, MIP_MSG_START_DATE_KEPT, MIP_TOOL_NEXT_START_DATE_KEPT)
    if choice == MIP_START_DATE_CHOICE_CHANGE and not asked:
        if not (_change_question_open(call.session_id, mip.pk) or question_open):
            # Typed "change my start date" with no Keep it / Change it question open: ask that question first.
            logger.info('[mip] MIP %s: change requested; asked whether to change %s (session %s)', mip.pk,
                        mip.start_date, call.session_id)
            return _start_date_reply(MIP_TOOL_RESULT_CONFIRM_CHANGE, mip, MIP_MSG_START_DATE_CONFIRM_CHANGE,
                                     MIP_TOOL_NEXT_START_DATE_CONFIRM_CHANGE)
        logger.info('[mip] MIP %s: user chose to change the start date; new date asked (session %s)', mip.pk,
                    call.session_id)
        text = _result(MIP_TOOL_RESULT_ASK_NEW_DATE, mip_id=mip.pk,
                       message=MIP_MSG_START_DATE_ASK_NEW.format(title=mip.title),
                       next=MIP_TOOL_NEXT_START_DATE_ASK_NEW)
        return MipToolResult(text, _new_date_question(mip))
    if vague:
        if asked or _question_before_own_reply(call.session_id, mip):
            logger.info('[mip] MIP %s: new start date with no single day; exact date asked (session %s)', mip.pk,
                        call.session_id)
            return _ask_exact_reply(mip, call.today)
        return _start_date_reply(MIP_TOOL_RESULT_CONFIRM_CHANGE, mip, MIP_MSG_START_DATE_CONFIRM_CHANGE,
                                 MIP_TOOL_NEXT_START_DATE_CONFIRM_CHANGE)
    created_on = created_day(mip)
    refused = check_start_date(status=mip.status, start_date=start_date,
                               start_date_unknown=unknown and not no_usable_date, created_on=created_on)
    if refused == MIP_START_DATE_REFUSED_BEFORE_CREATION:
        # A real day before the creation day: no message, the model writes the reply from the dates. Nothing is
        # saved or counted.
        if asked or _question_before_own_reply(call.session_id, mip):
            logger.info('[mip] MIP %s: start date %s is before the creation day; new date asked again (session %s)',
                        mip.pk, start_date, call.session_id)
            return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, **_before_creation_fields(mip, start_date),
                                         next=MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_ASK),
                                 _new_date_question(mip))
        logger.info('[mip] MIP %s: start date %s is before the creation day; asked whether to change %s '
                    '(session %s)', mip.pk, start_date, mip.start_date, call.session_id)
        return _before_creation_confirm_reply(mip, start_date, mip.start_date)
    if refused:
        # Unreadable or not a real date: the saved date stays, nothing is counted.
        logger.info('[mip] start date %r for MIP %s refused; saved start date %s kept', start_date, mip.pk,
                    mip.start_date)
        return _start_date_reply(MIP_TOOL_RESULT_REFUSED, mip, MIP_MSG_START_DATE_KEEP_EXISTING,
                                 MIP_TOOL_NEXT_START_DATE_KEPT)
    new_start = created_on if unknown else parse_iso_date(start_date)
    guessed = _guessed(arguments, no_usable_date)
    if new_start == mip.start_date:
        if asked and guessed and not unknown:
            # A day worked out from the user's words that is already the saved date: ask for another date.
            return _same_as_saved_reply(mip)
        return _start_date_reply(MIP_TOOL_RESULT_KEPT, mip, MIP_MSG_START_DATE_KEPT, MIP_TOOL_NEXT_START_DATE_KEPT)
    if asked:
        if unknown:
            # "Can't remember the day" gives no new date: the creation-day fallback is only for the first start date.
            logger.info('[mip] MIP %s: start_date_unknown after Change it; saved start date %s kept', mip.pk,
                        mip.start_date)
            return _start_date_reply(MIP_TOOL_RESULT_REFUSED, mip, MIP_MSG_START_DATE_UNKNOWN_KEEP_EXISTING,
                                     MIP_TOOL_NEXT_START_DATE_KEPT)
        # A flagged guess is only proposed, even when it is the date proposed before. An unflagged date (the user's
        # yes to the proposal, or a calendar date they wrote) is saved, but never after another start-date reply in
        # this same turn: the model's own second call is not the user's confirmation.
        if guessed or _start_date_replied_this_turn(call):
            logger.info('[mip] MIP %s: new start date %s proposed, not saved (session %s)', mip.pk, new_start,
                        call.session_id)
            return _proposal_reply(mip, new_start)
        return None
    if not unknown and _question_before_own_reply(call.session_id, mip):
        # The bot asked the date question in its own words (no markers): confirm this exact change, save nothing.
        logger.info('[mip] MIP %s: new start date %s after a start-date question without the tool; change confirmed '
                    'first (session %s)', mip.pk, new_start, call.session_id)
        return _proposal_reply(mip, new_start, template=MIP_MSG_START_DATE_CONFIRM_CHANGE_TO)
    logger.info('[mip] MIP %s: new start date %s not saved; asked whether to change %s', mip.pk, new_start,
                mip.start_date)
    return _start_date_reply(MIP_TOOL_RESULT_CONFIRM_CHANGE, mip, MIP_MSG_START_DATE_CONFIRM_CHANGE,
                             MIP_TOOL_NEXT_START_DATE_CONFIRM_CHANGE)


_KEEP_OR_CHANGE_CHIPS = (MIP_START_DATE_CHIP_KEEP, MIP_START_DATE_CHIP_CHANGE)


def _confirm_change_extra(mip):
    """extra of a reply that asks "Would you like to change it?" for this MIP (chips Keep it / Change it)."""
    return {**_change_question_ended(), MIP_START_DATE_CHANGE_ASKED_KEY: mip.pk,
            QUICK_REPLY_CHIPS_KEY: list(_KEEP_OR_CHANGE_CHIPS)}


def _before_creation_fields(mip, given):
    """The facts of a real day before the creation day (no message: the model writes the reply)."""
    return {'mip_id': mip.pk, 'title': mip.title, 'date_given': format_day(parse_iso_date(given)),
            'plan_created_on': format_day(created_day(mip))}


def _before_creation_confirm_reply(mip, given, saved_start):
    """A day before the creation day given with no start-date question open: the model says it can't be the start
    date and asks whether to change the saved one (Keep it / Change it). Nothing is saved."""
    return MipToolResult(_result(MIP_TOOL_RESULT_CONFIRM_CHANGE, **_before_creation_fields(mip, given),
                                 saved_start_date_text=format_day(saved_start),
                                 next=MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_CONFIRM),
                         _confirm_change_extra(mip))

# extra of a reply that ends both start-date questions ("Would you like to change it?" and "What date ...?"): a later
# call in the same turn (the tool loop merges every call's extra into the reply) can't leave either question open on a
# reply that kept the saved date. Every reply about an already saved start date sets all three keys, and its chips
# (none here), which replace any chips the model sends.
def _change_question_ended():
    return {MIP_START_DATE_NEW_DATE_ASKED_KEY: None, MIP_START_DATE_CHANGE_ASKED_KEY: None,
            MIP_START_DATE_PROPOSED_KEY: None, QUICK_REPLY_CHIPS_KEY: []}


def _new_date_question(mip, *, proposed=None):
    """extra of a reply that asks (or keeps asking) "What date ...?" for this MIP; `proposed` (YYYY-MM-DD) when it
    proposes a guessed date that the user still has to confirm. No chips."""
    return {MIP_START_DATE_NEW_DATE_ASKED_KEY: mip.pk, MIP_START_DATE_CHANGE_ASKED_KEY: None,
            MIP_START_DATE_PROPOSED_KEY: proposed, QUICK_REPLY_CHIPS_KEY: []}


def _day_text(day):
    """ "Monday, 21 December 2026" """
    return f'{day:%A}, {format_day(day)}'


def _proposal_reply(mip, new_start, *, template=MIP_MSG_START_DATE_CONFIRM_GUESS):
    """ "Did you mean <day>?" for a guessed new start date (or, with MIP_MSG_START_DATE_CONFIRM_CHANGE_TO, "Do you
    want to change ... to <day>?"); nothing is saved and the date question stays open with that date proposed."""
    text = _result(MIP_TOOL_RESULT_CONFIRM_DATE, mip_id=mip.pk, start_date=new_start.isoformat(),
                   saved_start_date=mip.start_date.isoformat(),
                   message=template.format(start_date=_day_text(new_start), title=mip.title),
                   next=MIP_TOOL_NEXT_START_DATE_CONFIRM_DATE)
    return MipToolResult(text, _new_date_question(mip, proposed=new_start.isoformat()))


def _same_as_saved_reply(mip):
    """A day worked out from the user's words is already the saved date: ask for another; the question stays open."""
    text = _result(MIP_TOOL_RESULT_ASK_NEW_DATE, mip_id=mip.pk, start_date=mip.start_date.isoformat(),
                   message=MIP_MSG_START_DATE_SAME_AS_SAVED.format(start_date=_day_text(mip.start_date),
                                                                   title=mip.title),
                   next=MIP_TOOL_NEXT_START_DATE_ASK_NEW)
    return MipToolResult(text, _new_date_question(mip))


def _example_date(mip, today):
    """The example in "Please provide a specific date, such as ...": a week from today, or the day after when that is
    the saved start date (one saved date can't be both), so it is never the saved date and always after today."""
    example = today + datetime.timedelta(days=MIP_START_DATE_EXAMPLE_DAYS_AHEAD)
    return example + datetime.timedelta(days=1) if example == mip.start_date else example


def _ask_exact_reply(mip, today):
    """A new date with no single day ("early January"): no day is picked; the user is asked for an exact date and
    the question stays open (an earlier proposal ends). Nothing is counted."""
    text = _result(MIP_TOOL_RESULT_ASK_EXACT_DATE, mip_id=mip.pk, start_date=mip.start_date.isoformat(),
                   message=MIP_MSG_START_DATE_ASK_EXACT.format(example=format_day(_example_date(mip, today))),
                   next=MIP_TOOL_NEXT_START_DATE_ASK_EXACT)
    return MipToolResult(text, _new_date_question(mip))


def _start_date_replied_this_turn(call):
    """True when an earlier set_mip_start_date call of this turn already gave a reply about the saved start date
    (its extra holds the start-date keys): no date is saved after that in the same turn."""
    return MIP_START_DATE_NEW_DATE_ASKED_KEY in call.turn_extra


def _plain_bot_reply(extra, question_chips=None):
    """True when a bot message's extra_content is that of a reply the model wrote itself while a start-date question
    was open: nothing but quick_reply_chips, and those none, exactly Keep it / Change it, or the same chips as the
    question row (`question_chips`: in a translated chat both rows hold the translated pair). Check-ins, downloads,
    answers with sources, tool replies with a tag, a new-chat button or start-date keys, and side answers with their
    own chips don't qualify."""
    if extra is None:
        return True
    if not isinstance(extra, dict) or set(extra) - {QUICK_REPLY_CHIPS_KEY}:
        return False
    chips = extra.get(QUICK_REPLY_CHIPS_KEY)
    return chips in (None, [], list(_KEEP_OR_CHANGE_CHIPS)) or (bool(question_chips) and chips == question_chips)


def _question_before_own_reply(session_id, mip):
    """True when the chat's latest bot message is one plain reply the model wrote itself (see _plain_bot_reply) and
    the bot message before it asked this MIP's "Would you like to change it?", "What date ...?" or "Did you mean
    ...?". That reply re-asked or skipped a start-date step without the tool, so a date given now is confirmed with
    the change named instead of starting over with Keep it / Change it."""
    rows = list(CompanyChat.objects.filter(session=session_id, sender_id=BOT_SENDER_PROFILE_ID).order_by('-id')
                .values_list(f'other_params__{EXTRA_CONTENT_KEY}', flat=True)[:2])
    if len(rows) < 2:
        return False
    before = rows[1] if isinstance(rows[1], dict) else {}
    if mip.pk not in (before.get(MIP_START_DATE_NEW_DATE_ASKED_KEY), before.get(MIP_START_DATE_CHANGE_ASKED_KEY)):
        return False
    # The Keep it / Change it row's chips as saved (translated in a non-English chat), for a re-ask with the same pair.
    question_chips = before.get(QUICK_REPLY_CHIPS_KEY) if before.get(MIP_START_DATE_CHANGE_ASKED_KEY) == mip.pk else None
    return _plain_bot_reply(rows[0], question_chips if isinstance(question_chips, list) else None)


def start_date_question_line(session_id, mip):
    """The MIP facts block's line naming the saved-date question still open for this MIP, or None: the proposal or
    "What date ...?" only while it is the chat's latest bot message (after a message the model wrote itself,
    _question_before_own_reply takes over), "Would you like to change it?" also after a side answer. Never raises."""
    try:
        asked_mip, proposed = _date_question(session_id)
        if asked_mip == mip.pk:
            day = parse_iso_date(proposed) if proposed else None
            if day is not None:
                return MIP_CONTEXT_START_DATE_OPEN_PROPOSAL.format(day=_day_text(day), iso=day.isoformat())
            return MIP_CONTEXT_START_DATE_OPEN_DATE
        if _change_question_open(session_id, mip.pk):
            return MIP_CONTEXT_START_DATE_OPEN_CHANGE
    except Exception:
        logger.exception('[mip] start-date question line for session %s failed', session_id)
    return None


def _guessed(arguments, no_usable_date):
    """True when the model marked a given start date as its guess (start_date_guessed). Any true-like value counts
    (also 1), so an odd flag never lets a guess be saved unconfirmed."""
    value = arguments.get(MIP_TOOL_ARG_START_DATE_GUESSED)
    flagged = _flag(value) if isinstance(value, str) else bool(value)
    return flagged and bool(arguments.get(MIP_TOOL_ARG_START_DATE)) and not no_usable_date


def _start_date_reply(result, mip, template, next_line, *, start=None, extra=None):
    """A start-date reply that names the MIP and its saved start date (`start`, default mip.start_date); nothing
    was saved. It ends the "What date ...?" question unless `extra` keeps it open."""
    start = start or mip.start_date
    if extra is None:
        # The Keep it / Change it question stays open on its own reply; every other reply ends both questions.
        extra = _confirm_change_extra(mip) if result == MIP_TOOL_RESULT_CONFIRM_CHANGE else _change_question_ended()
    return MipToolResult(_result(result, mip_id=mip.pk, start_date=start.isoformat(),
                                 message=template.format(title=mip.title, start_date=format_day(start)),
                                 next=next_line), extra)


def _choice(value):
    """The user's choice ("keep" / "change"), also when the chip text came through ("Keep it"); else ''."""
    words = str(value or '').strip().lower().split()
    first = words[0] if words else ''
    return first if first in (MIP_START_DATE_CHOICE_KEEP, MIP_START_DATE_CHOICE_CHANGE) else ''


def _date_question(session_id):
    """(MIP id, proposed date) of the new-start-date question asked by the chat's latest bot message, or
    (None, None). Any later bot message (another reply, a check-in) ends that question and its proposal."""
    row = (CompanyChat.objects.filter(session=session_id, sender_id=BOT_SENDER_PROFILE_ID).order_by('-id')
           .values_list(f'other_params__{EXTRA_CONTENT_KEY}__{MIP_START_DATE_NEW_DATE_ASKED_KEY}',
                        f'other_params__{EXTRA_CONTENT_KEY}__{MIP_START_DATE_PROPOSED_KEY}')
           .first())
    return row if row else (None, None)


def _change_question_open(session_id, mip_id):
    """True when the chat's latest start-date reply (the latest bot message with the start-date keys) asked this MIP's
    "Would you like to change it?". A side answer written by the model carries no keys, so it doesn't close it."""
    asked = (CompanyChat.objects.filter(session=session_id, sender_id=BOT_SENDER_PROFILE_ID,
                                        **{f'other_params__{EXTRA_CONTENT_KEY}__has_key':
                                           MIP_START_DATE_NEW_DATE_ASKED_KEY})
             .order_by('-id')
             .values_list(f'other_params__{EXTRA_CONTENT_KEY}__{MIP_START_DATE_CHANGE_ASKED_KEY}', flat=True)
             .first())
    return asked == mip_id


def _acknowledgement(mip, result, unknown, today):
    """The sentence the bot relays once a start date is saved."""
    if result.previous_start is not None and result.previous_start != mip.start_date:
        # A confirmed change (also when the completion date is asked next).
        template = MIP_MSG_START_DATE_CHANGED
    elif mip.completion_reported_on is not None and mip.end_date is None:
        # The user said it is complete: the completion date is asked next, so no check-in line.
        template = MIP_MSG_START_DATE_SET_BEFORE_COMPLETION
    elif result.defaulted:
        # The creation day is saved; say "today" only when the MIP was made today.
        today_text = mip.start_date == today
        if result.defaulted_reason == MIP_START_DATE_REFUSED_BEFORE_CREATION:
            template = (MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION_TODAY if today_text
                        else MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION)
        else:
            template = MIP_MSG_START_DATE_DEFAULTED_TODAY if today_text else MIP_MSG_START_DATE_DEFAULTED
    elif unknown:
        template = MIP_MSG_START_DATE_UNKNOWN
    elif mip.start_date < today:
        template = MIP_MSG_START_DATE_SET_PAST
    else:
        template = MIP_MSG_START_DATE_SET
    return template.format(title=mip.title, start_date=format_day(mip.start_date))


def _claim_completion(mip, arguments, call):
    today = call.today
    withdraw = _flag(arguments.get(MIP_TOOL_ARG_WITHDRAW))
    result = completion.claim_completion(mip.pk, withdraw=withdraw, today=today)
    if result.mip is None:
        return _refused(mip, result)
    saved = result.mip
    if withdraw:
        next_line = MIP_TOOL_NEXT_CLAIM_WITHDRAWN
    elif saved.start_date is None:
        next_line = MIP_TOOL_NEXT_CLAIM_ASK_START_DATE
    else:
        next_line = MIP_TOOL_NEXT_CLAIM_ASK_END_DATE
    reported = saved.completion_reported_on
    return MipToolResult(_result(
        MIP_TOOL_RESULT_SAVED, mip_id=saved.pk,
        said_complete_on=reported.isoformat() if reported else None,
        said_complete_on_text=format_day(reported) if reported else None,
        start_date_needed=saved.start_date is None, next=next_line,
    ), {})


def _complete(mip, arguments, call):
    """Save the completion date in one step: the day the user gave, or the day they said it was complete."""
    status_before = mip.status
    unknown = _flag(arguments.get(MIP_TOOL_ARG_END_DATE_UNKNOWN))
    no_usable_date = _flag(arguments.get(MIP_TOOL_ARG_NO_USABLE_DATE))
    result = completion.complete_mip(mip.pk, end_date=arguments.get(MIP_TOOL_ARG_END_DATE), end_date_unknown=unknown,
                                     no_usable_date=no_usable_date, today=call.today, require_claim=True)
    if result.mip is None:
        if result.reason == MIP_COMPLETION_REFUSED_NOT_CLAIMED:
            return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk, message=result.message,
                                         next=MIP_TOOL_NEXT_CLAIM_FIRST), {})
        if result.reason == MIP_COMPLETION_REFUSED_FUTURE:
            message = MIP_MSG_END_DATE_FUTURE_AFTER_CHECK_IN if _claim_answered_check_in(mip) else result.message
            return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk, message=message,
                                         next=MIP_TOOL_NEXT_END_DATE_FUTURE), {})
        return _refused(mip, result)
    saved = result.mip
    end_date_text = format_day(saved.end_date)
    reported_day = (unknown and not no_usable_date) or result.defaulted
    template = MIP_MSG_COMPLETED_REPORTED_DAY if reported_day else MIP_MSG_COMPLETED
    logger.info('[mip] MIP %s completed on %s%s (session %s)', mip.pk, saved.end_date,
                ', the day the user said it was complete' if reported_day else '', call.session_id)
    text = _result(MIP_TOOL_RESULT_SAVED, mip_id=saved.pk, title=saved.title, end_date=saved.end_date.isoformat(),
                   end_date_text=end_date_text, defaulted_to_reported_day=reported_day,
                   congratulation=template.format(title=saved.title, end_date=end_date_text),
                   next=MIP_TOOL_NEXT_COMPLETED)
    return MipToolResult(text, _tag_extra(call.session_id, status_before, saved.status))


# Check-ins that ask how the MIP is going or whether it is complete (progress, midpoint, planned end, after the
# end): their chips include "I've completed it". The date and report questions have other triggers.
_PROGRESS_CHECK_IN_TRIGGERS = (MipCheckInTrigger.START_DATE_SET, MipCheckInTrigger.TIMELINE_ENDED)


def _claim_answered_check_in(mip):
    """Whether the user's completion claim answered a Saathi check-in: a progress check-in was sent on the day
    they said it was complete, or up to MIP_CHECK_IN_CLAIM_REPLY_DAYS before. Only picks the wording of a
    refused future day; a same-day claim made without replying to it gets that wording too, which still fits.
    It never raises: the refusal is already counted, so a failure here only falls back to the other wording."""
    claimed_on = mip.completion_reported_on
    if claimed_on is None:
        return False
    try:
        progress = {rule.code for rule in rules_for_mip(mip) if rule.trigger in _PROGRESS_CHECK_IN_TRIGGERS}
        if not progress:
            return False
        for created_at, other_params in check_in_rows(mip).values_list('created_at', 'other_params'):
            extra = other_params.get(EXTRA_CONTENT_KEY) if isinstance(other_params, dict) else None
            code = extra.get(MIP_CHECK_IN_KEY) if isinstance(extra, dict) else None
            days_before = (claimed_on - timezone.localtime(created_at).date()).days
            if code in progress and 0 <= days_before <= MIP_CHECK_IN_CLAIM_REPLY_DAYS:
                return True
    except Exception:
        logger.exception('[mip] reading the check-ins of MIP %s failed; future-day wording for a claim on '
                         'their own is used', mip.pk)
    return False


def _close(mip, arguments, call):
    status_before = mip.status
    result = completion.close_mip(mip.pk, challenges=arguments.get(MIP_TOOL_ARG_CHALLENGES), today=call.today)
    if result.mip is None:
        return _refused(mip, result)
    text = _result(MIP_TOOL_RESULT_SAVED, mip_id=result.mip.pk, next=MIP_TOOL_NEXT_CLOSED)
    return MipToolResult(text, _tag_extra(call.session_id, status_before, result.mip.status))


def _update_progress(mip, arguments, call):
    done = arguments.get(MIP_TOOL_ARG_DONE)
    result = completion.update_steps(mip.pk, step_numbers=arguments.get(MIP_TOOL_ARG_STEP_NUMBERS),
                                     done=True if done is None else _flag(done))
    if result.mip is None:
        return _refused(mip, result)
    return MipToolResult(_result(
        MIP_TOOL_RESULT_SAVED, mip_id=result.mip.pk, steps_done=result.done, steps_total=result.total,
        all_done=result.total > 0 and result.done == result.total,
        mip_completed=result.mip.status == MipStatus.COMPLETED, next=MIP_TOOL_NEXT_STEPS_SAVED,
    ), {})


def _suggest_new_chat(mip, arguments, on_limit):
    """The one-MIP-per-chat reply: nothing is saved; the reply carries the NEW_CHAT action unless on_limit is
    MESSAGE or there is no request to carry."""
    carry_text = _carry_text(arguments.get(MIP_TOOL_ARG_NEW_CHALLENGE), arguments.get(MIP_TOOL_ARG_KNOWN_DETAILS))
    if on_limit == MIP_ON_LIMIT_MESSAGE or not carry_text:
        return MipToolResult(_result(MIP_TOOL_RESULT_SAVED, mip_id=mip.pk, new_chat_button=False,
                                     next=MIP_TOOL_NEXT_NEW_CHAT_MESSAGE), {})
    action = {
        MIP_ACTION_TYPE_KEY: MIP_ACTION_NEW_CHAT,
        MIP_ACTION_LABEL_KEY: MIP_ACTION_LABEL_NEW_CHAT,
        MIP_ACTION_CARRY_TEXT_KEY: carry_text,
    }
    return MipToolResult(_result(MIP_TOOL_RESULT_SAVED, mip_id=mip.pk, new_chat_button=True,
                                 next=MIP_TOOL_NEXT_NEW_CHAT_BUTTON), {MIP_ACTION_KEY: action})


def _carry_text(new_challenge, known_details):
    """The new chat's first message: the request, then a blank line and the details (blank parts dropped)."""
    request = new_challenge.strip() if isinstance(new_challenge, str) else ''
    if not request:
        return ''
    details = known_details.strip() if isinstance(known_details, str) else ''
    if details and _plain(details) in _plain(request):
        details = ''   # the model already put the details in the request: don't repeat them
    text = f'{request}\n\n{details}' if details else request
    return text[:MIP_NEW_CHAT_CARRY_MAX_CHARS].strip()


def _plain(text):
    return ' '.join(text.split()).casefold()


def _refused(mip, result):
    return MipToolResult(_result(MIP_TOOL_RESULT_REFUSED, mip_id=mip.pk, message=result.message,
                                 next=MIP_TOOL_NEXT_REFUSED), {})


def _tag_extra(session_id, status_before, status_after):
    """The mip_indicator entry when the MIP's status (and so its sidebar tag) changed, else {}."""
    if status_after == status_before:
        return {}
    return mip_indicator_extra(session_id, mip_tag(status_after))


_HANDLERS = {
    MIP_TOOL_SET_START_DATE: _set_start_date,
    MIP_TOOL_CLAIM_COMPLETION: _claim_completion,
    MIP_TOOL_COMPLETE: _complete,
    MIP_TOOL_CLOSE: _close,
    MIP_TOOL_UPDATE_PROGRESS: _update_progress,
}


def _mip_for_chat(session_id, profile_id, mip_id):
    """(mip, None) when this profile owns the chat and the MIP is in it, else (None, why)."""
    chat = ChatSession.objects.only('id', 'session', 'profile', 'user_id').filter(session=session_id).first()
    profile = Profile.objects.only('id', 'userid').filter(pk=profile_id).first() if profile_id else None
    if chat is None or not is_session_owner(chat, profile):
        return None, MIP_MSG_TOOL_NOT_ALLOWED
    mips = Mip.objects.filter(chat_session=chat).order_by('-created_at', '-pk')
    if mip_id in (None, ''):
        mip = mips.first()
        return (mip, None) if mip else (None, MIP_MSG_TOOL_NO_MIP)
    try:
        mip = mips.filter(pk=int(str(mip_id).strip())).first()
    except ValueError:
        mip = None
    return (mip, None) if mip else (None, MIP_MSG_TOOL_NOT_ALLOWED)


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_TEXT
    return value is True


def _result(result, **fields):
    return json.dumps({'result': result, **fields}, ensure_ascii=False)
