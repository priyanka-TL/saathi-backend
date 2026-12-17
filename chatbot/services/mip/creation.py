"""
Save a MIP when its plan is downloaded (Saathi 1.5.0, BE-03a).

Called from CommonResponseHandler._handle_freeflow_function_call as soon as the
download_file tool arrives (the user clicked Download), before the PDF and DOCX
are translated and rendered. The MIP never depends on its files: it is saved
even when rendering fails (e.g. Gotenberg is down). save_mip_files then adds
the files that were rendered; a file that failed stays None in MipDetails.files
until a later download of the plan renders it (update_mip_from_download finds the MIP).

A MIP is created only when the plan is complete (goal, objective, duration,
action steps and the success indicators field, which may be an empty list because
the user can remove every indicator; an absent field means an in-progress
download, which is not saved), the chat belongs to the
profile (services/session_ownership.py), the chat has no open MIP (none yet, or its latest
MIP has its end date), and the chat is below its MIP limit (CompanyBot.other_params.mip.max_per_chat;
when the bot sets none, settings.MIP_DEFAULT_MAX_PER_CHAT from env MIP_DEFAULT_MAX_PER_CHAT, 1 when
unset). The plan
is stored in English, from the LLM's original tool arguments, the same
internal language as CompanyChat.message; MipDetails.language records the
chat language, and the rendered files are in that language.
Mip.title is the tool's `title` ("[challenge], [school or organisation]") with
any leading plan label such as "Improvement Plan — " removed; the goal when empty.

The first question is set in the same save (BE-03b): the check-in engine picks the flow's
MIP_CREATED rule, ASK_START_DATE, due today, so the "MIP generated" history row already shows
it. The caller (common_handler) then claims the first ask through the engine and sends the
question; the engine moves the next question to ASK_START_DATE tomorrow.
A later complete download in a chat whose latest MIP is still open (or that is at its MIP limit) is
an edit of that chat's MIP, even when the limit leaves room for another
(update_mip_from_download; scope 1.5.0: a MIP's details can be changed until it is completed),
also saved before the files are rendered: its title and details are replaced, a step whose
action text is unchanged keeps its status, and a new length moves the planned end date and the
next check-in. When the plan or title changed, the saved file links are cleared (they show the
old plan) and save_mip_files adds the new ones; the unchanged plan downloaded again keeps its
links until a new file replaces one. A MIP with its end date (completed) is not changed.
Two downloads in one chat can render at the same time: save_mip_files saves a download's files only
while the saved plan is still the plan they show, so an older render never replaces a newer plan's files.
Mip.company is the company of the chat's bot (`company_bot`), set once here; the
admin filters and moderator scoping read it.
Mip.user_id is the chat's user_id, else the owner profile's Elevate userid
(Profile.userid, from Elevate's verified response). A chat signed in through Elevate
can have no user_id of its own, e.g. when the local token decode gave none.
"""
import json
import logging
from collections import Counter
from typing import NamedTuple

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from chatbot.constants.constants import (
    DAYS_PER_MONTH, DAYS_PER_WEEK, DEFAULT_LANGUAGE_CODE, DOWNLOAD_FILE_NAME_KEY, DOWNLOAD_KEY,
    DURATION_UNIT_MONTH_PREFIX, DURATION_UNIT_WEEK_PREFIX, EXTRA_CONTENT_KEY, LOGGER_NAME, MIP_ARG_ACTION_PLAN,
    MIP_ARG_DURATION, MIP_ARG_GOAL, MIP_ARG_OBJECTIVE, MIP_ARG_SUCCESS_INDICATORS,
    MIP_ARG_TITLE, MIP_BARE_NUMBER_RE, MIP_DURATION_DAYS_MAX, MIP_DURATION_DAYS_MIN, MIP_DURATION_JOIN_RE,
    MIP_DURATION_PLUS_JOIN_RE, MIP_DURATION_RE, MIP_FIELDS, MIP_FILE_DOCX, MIP_FILE_PDF, MIP_HISTORY_REASON_CREATED,
    MIP_HISTORY_REASON_PLAN_EDITED,
    MIP_IDS_KEY, MIP_MAX_PER_CHAT_KEY, MIP_NUMBER_RE, MIP_OTHER_PARAMS_KEY, MIP_RULE_PLACEHOLDER_END_DATE,
    MIP_RULE_PLACEHOLDER_START_DATE, MIP_RULE_PLACEHOLDER_TITLE, MIP_STEP_ACTION, MIP_STEP_STATUS,
    MIP_STEP_STATUS_PENDING, MIP_STEP_WEEK, MIP_TITLE_LABEL_RE,
)
from chatbot.models import ChatSession, CompanyChat, Mip, MipDetails, Profile
from chatbot.models.enums import MipStatus
from chatbot.services.mip import check_in_engine
from chatbot.services.mip.common import format_day
from chatbot.services.session_ownership import is_session_owner

logger = logging.getLogger(LOGGER_NAME)

# Read from the schema, so they follow the model if a max_length changes.
_TITLE_MAX = Mip._meta.get_field('title').max_length
_LANGUAGE_MAX = MipDetails._meta.get_field('language').max_length


class MipFollowup(NamedTuple):
    """What the download handler sends after it saved a MIP, or saved a later download of the chat's MIP."""
    mip: Mip
    question: tuple | None   # (message, chips) of the first question; None when there is nothing to send
    extra: dict              # extra_content: mip_ids and the chat's MIP tag in the sidebar (mip_indicator)
    check_in: str | None = None   # code of the rule the question asks (its extra_content.check_in)
    created: bool = True     # False: a later download of the chat's MIP (update_mip_from_download)
    edited: bool = False     # with created=False: the download changed the saved plan or title
    plan: dict | None = None   # the plan content this download saved and renders (save_mip_files checks it)


def is_mip_download(arguments):
    """True when the download_file call carries any MIP-only field (knowledge downloads carry none)."""
    if not isinstance(arguments, dict):
        return False
    return any(arguments.get(field) not in (None, '', [], {}) for field in MIP_FIELDS)


def _valid_days(days):
    return days if days is not None and MIP_DURATION_DAYS_MIN <= days <= MIP_DURATION_DAYS_MAX else None


def _unit_days(unit):
    """Days in one duration unit ("week" -> 7, "month" -> 30, "day" -> 1)."""
    unit = unit.lower()
    if unit.startswith(DURATION_UNIT_WEEK_PREFIX):
        return DAYS_PER_WEEK
    if unit.startswith(DURATION_UNIT_MONTH_PREFIX):
        return DAYS_PER_MONTH
    return 1


def _duration_text_days(text):
    """
    Days in a duration's text, adding up the parts of a compound duration:
    "5 weeks and 5 days" -> 40, "1 month, 2 weeks" -> 44.
    An explicit "plus" or "+" between two parts states a sum, so the next part is always added,
    whatever its unit or size: "1 week plus 10 days" -> 17, "10 days + 1 week" -> 17.
    After any other joiner (space, comma, and, &) a next part is added only when its unit is smaller
    and it is a remainder (fewer units than fit in one of the previous unit: under 7 days after
    weeks, under 4 weeks after months). Anything else between the parts stops the count. So a
    restatement such as "35 days (5 weeks)", "5 weeks (35 days)" or "5 weeks, 35 days total" is not
    counted twice (-> 35).
    Returns None when the text has no number with a unit.
    """
    total = prev_size = prev_end = None
    for match in MIP_DURATION_RE.finditer(text):
        count, size = int(match.group(1)), _unit_days(match.group(2))
        if total is not None:
            explicit_sum = MIP_DURATION_PLUS_JOIN_RE.fullmatch(text, prev_end, match.start())
            remainder = (size < prev_size and count < prev_size // size
                         and MIP_DURATION_JOIN_RE.fullmatch(text, prev_end, match.start()))
            if not (explicit_sum or remainder):
                break
        total = (total or 0) + count * size
        prev_size, prev_end = size, match.end()
    return total


def parse_duration_days(duration, action_plan=None):
    """
    Plan length in days: "30 days" -> 30, "4 weeks" -> 28, "1 month" -> 30, "30" -> 30,
    "5 weeks and 5 days" -> 40, "1 week plus 10 days" -> 17 (the same length the downloaded files show).
    Falls back to the last action step's week label x 7 ("Week 3–4" -> 28).
    Returns None when neither can be read (the plan then counts as incomplete).
    """
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        return _valid_days(int(duration))
    if isinstance(duration, str):
        days = _duration_text_days(duration)
        if days is not None:
            return _valid_days(days)
        bare = MIP_BARE_NUMBER_RE.match(duration)
        if bare:
            return _valid_days(int(bare.group(1)))

    if isinstance(action_plan, list) and action_plan:
        last = action_plan[-1]
        week = last.get(MIP_STEP_WEEK) if isinstance(last, dict) else None
        numbers = [int(n) for n in MIP_NUMBER_RE.findall(str(week or ''))]
        if numbers:
            return _valid_days(max(numbers) * DAYS_PER_WEEK)
    return None


def _text(value):
    """Non-empty stripped string, joining a list of strings; otherwise None."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        parts = [str(v).strip() for v in value if isinstance(v, (str, int, float)) and str(v).strip()]
        return '\n'.join(parts) or None
    return None


def _clean_title(title):
    """
    The MIP title without a leading plan label: "Improvement Plan — Basic Mathematics Concepts, LFGHS"
    -> "Basic Mathematics Concepts, LFGHS". None when nothing is left (the caller then uses the goal).
    """
    if not title:
        return None
    cleaned = MIP_TITLE_LABEL_RE.sub('', title, count=1).strip()
    if cleaned != title:
        logger.info('[mip] removed the plan label from title %r', title)
    return cleaned or None


def build_mip_content(arguments):
    """
    Validated MIP content from the original (English) download_file arguments.
    Returns (content, None) or (None, reason).
    """
    if not isinstance(arguments, dict):
        return None, 'arguments are not an object'

    goal = _text(arguments.get(MIP_ARG_GOAL))
    objective = _text(arguments.get(MIP_ARG_OBJECTIVE))
    if not goal:
        return None, 'goal is missing'
    if not objective:
        return None, 'objective is missing'

    raw_steps = arguments.get(MIP_ARG_ACTION_PLAN)
    if not isinstance(raw_steps, list) or not raw_steps:
        return None, 'action_plan is missing'
    steps = []
    for i, step in enumerate(raw_steps, start=1):
        if isinstance(step, dict):
            action = _text(step.get(MIP_STEP_ACTION))
            week = _text(step.get(MIP_STEP_WEEK)) or ''
        else:
            action, week = _text(step), ''
        if not action:
            return None, f'action step {i} has no action'
        steps.append({MIP_STEP_ACTION: action, MIP_STEP_WEEK: week, MIP_STEP_STATUS: MIP_STEP_STATUS_PENDING})

    # Absent means an in-progress download (the tool passes only the sections done so far).
    # Present but empty is a compiled plan: the Saathi prompt lets the user remove every indicator.
    raw_indicators = arguments.get(MIP_ARG_SUCCESS_INDICATORS)
    if raw_indicators is None:
        return None, 'success_indicators is missing'
    if isinstance(raw_indicators, str):
        raw_indicators = [raw_indicators]
    if not isinstance(raw_indicators, list):
        return None, 'success_indicators is not a list'
    indicators = [s.strip() for s in raw_indicators if isinstance(s, str) and s.strip()]

    duration_days = parse_duration_days(arguments.get(MIP_ARG_DURATION), raw_steps)
    if duration_days is None:
        return None, (f'duration {arguments.get(MIP_ARG_DURATION)!r} could not be read and no week label to '
                      f'fall back on')

    title = _clean_title(_text(arguments.get(MIP_ARG_TITLE))) or goal
    return {
        'title': title[:_TITLE_MAX],
        'goal': goal,
        'objective': objective,
        'duration_days': duration_days,
        'action_steps': steps,
        'success_indicators': indicators,
    }, None


def plan_to_save(arguments):
    """(content, None) when these download_file arguments carry a complete plan, which is saved as the chat's MIP
    or as an edit of it; else (None, reason)."""
    if not is_mip_download(arguments):
        return None, 'not a MIP download'
    return build_mip_content(arguments)


class PreparedDownload(NamedTuple):
    """A download_file call's arguments, ready to save and render (prepare_download)."""
    arguments: object      # parsed, with the goal of the chat's MIP
    content: dict | None   # the complete plan to save, or None when nothing would be saved
    goal_checked: bool     # False: the saved goal could not be read, so `content` can't be relied on

    @property
    def may_save_mip(self):
        return self.content is not None or not self.goal_checked


def prepare_download(raw_arguments, chat_session):
    """
    Parse download_file arguments, set the goal of the chat's MIP on a plan (the goal never changes once the MIP
    is created, whatever the model sent), and work out the plan to save.

    The one place that decides whether a download saves a MIP. The tool loop uses it to refuse a download in a
    turn holding retrieved text (tools.refuse_untrusted_download), and the download handler to save and render
    the download, so the two can't read the same call differently. Example: a plan sent without its goal looks
    partial, but the saved goal completes it. The saved MIP's state can still turn a save into no save (its end
    date is given, the chat is at its limit), never the other way round.
    """
    arguments = raw_arguments
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except Exception:
            import json_repair
            arguments = json_repair.repair_json(arguments, return_objects=True)
    goal_checked = True
    if is_mip_download(arguments):
        arguments = dict(arguments)
        try:
            goal = saved_mip_goal(chat_session)
        except Exception:
            logger.exception('[download_file] reading the saved MIP goal failed; the goal is not checked')
            goal, goal_checked = None, False
        if goal and arguments.get(MIP_ARG_GOAL) != goal:
            logger.info('[download_file] the goal differs from the saved MIP goal; the saved goal is used')
            arguments[MIP_ARG_GOAL] = goal
    content, _ = plan_to_save(arguments)
    return PreparedDownload(arguments, content, goal_checked)


def get_max_per_chat(company_bot):
    """
    MIPs allowed in one chat: CompanyBot.other_params.mip.max_per_chat when it is a positive whole number
    (a numeric string such as "2" is converted), otherwise settings.MIP_DEFAULT_MAX_PER_CHAT
    (env MIP_DEFAULT_MAX_PER_CHAT, 1 when unset).
    """
    params = getattr(company_bot, 'other_params', None)
    mip_config = params.get(MIP_OTHER_PARAMS_KEY) if isinstance(params, dict) else None
    value = mip_config.get(MIP_MAX_PER_CHAT_KEY) if isinstance(mip_config, dict) else None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return settings.MIP_DEFAULT_MAX_PER_CHAT
    return value


def _mip_files(files=None):
    """
    MipDetails.files: the saved dict (other keys kept) with both "pdf" and "docx" keys, as the DB constraint
    requires. A file not rendered yet is None.
    """
    result = dict(files) if isinstance(files, dict) else {}
    for key in (MIP_FILE_PDF, MIP_FILE_DOCX):
        result[key] = result.get(key) or None
    return result


def create_mip_from_download(*, chat_session, profile_id, company_bot, content, language, files=None, flow=None,
                             now=None):
    """
    Create the Mip and its MipDetails in one transaction. Returns the Mip, or None when the chat's
    latest MIP is still open (no end date: the download is an edit of it), the chat is already at its
    MIP limit, or required data is missing.

    Called before the plan's files are rendered, so `files` is usually None: MipDetails.files then
    starts as {"pdf": None, "docx": None} and save_mip_files adds the rendered links.

    With the chat's `flow`, the MIP is saved with its first question (ASK_START_DATE, due
    today) from the check-in engine; without it, the next question stays empty.
    """
    if not chat_session:
        logger.warning('[mip] no chat; MIP not saved')
        return None
    if not profile_id:
        logger.warning('[mip] no profile for chat %s; MIP not saved', chat_session.session)
        return None

    max_per_chat = get_max_per_chat(company_bot)
    today = timezone.localtime(now).date() if now else timezone.localdate()
    rules = check_in_engine.active_rules(flow)
    with transaction.atomic():
        # Lock the chat row so two downloads at once can't both pass the limit check. The owner
        # is checked on this locked row, not on the copy loaded earlier in the turn, so a chat
        # that changed hands meanwhile gets no MIP and keeps its quota.
        locked = ChatSession.objects.select_for_update().only('id', 'profile', 'user_id').get(pk=chat_session.pk)
        profile = Profile.objects.only('id', 'userid').filter(pk=profile_id).first()
        if not is_session_owner(locked, profile):
            logger.warning('[mip] profile %s does not own chat %s (owner profile %s); MIP not saved',
                           profile_id, chat_session.session, locked.profile_id)
            return None
        # The chat's own user_id first (unchanged for chats that have one), else the owner's
        # verified Elevate userid. Safe: the owner was just checked on this locked row.
        user_id = locked.user_id or profile.userid
        if not user_id:
            logger.warning('[mip] chat %s and its profile %s have no user_id; MIP not saved',
                           chat_session.session, profile_id)
            return None
        # A chat whose latest MIP is still open (no end date) is editing that MIP, even with room for
        # another: the caller saves this download on it (update_mip_from_download, same MIP). Checked on
        # the locked row, so two downloads at once can't both create one.
        latest = (Mip.objects.filter(chat_session_id=chat_session.pk)
                  .order_by('-created_at', '-pk').values_list('pk', 'end_date').first())
        if latest and latest[1] is None:
            logger.info('[mip] chat %s has open MIP %s; this download edits it, no new MIP',
                        chat_session.session, latest[0])
            return None
        existing = Mip.objects.filter(chat_session_id=chat_session.pk).count()
        if existing >= max_per_chat:
            logger.info('[mip] chat %s already has %s MIP(s) (max_per_chat=%s); not creating another',
                        chat_session.session, existing, max_per_chat)
            return None

        mip = Mip(
            profile_id=profile_id,
            user_id=user_id,
            chat_session=chat_session,
            company_id=getattr(company_bot, 'company_id', None),
            title=content['title'],
            status=MipStatus.GENERATED,
        )
        if rules:
            check_in_engine.update_next_check_in(mip, today=today, rules=rules)
        mip._change_reason = MIP_HISTORY_REASON_CREATED
        mip.save()

        details = MipDetails(
            mip=mip,
            goal=content['goal'],
            objective=content['objective'],
            duration_days=content['duration_days'],
            action_steps=content['action_steps'],
            success_indicators=content['success_indicators'],
            files=_mip_files(files),
            language=(language or DEFAULT_LANGUAGE_CODE)[:_LANGUAGE_MAX],
        )
        details._change_reason = MIP_HISTORY_REASON_CREATED
        details.save()

    logger.info('[mip] created MIP %s for chat %s (%s days, %s steps, language=%s)',
                mip.pk, chat_session.session, content['duration_days'], len(content['action_steps']), language)
    return mip


class MipEdit(NamedTuple):
    """A later complete download saved on the chat's MIP (update_mip_from_download)."""
    mip: Mip
    edited: bool   # the plan or the title changed; False: the unchanged plan downloaded again


def update_mip_from_download(*, chat_session, profile_id, content, now=None):
    """
    Save a later complete download of the chat's plan as an edit of the chat's latest MIP. Returns a
    MipEdit(mip, edited), or None when the download can't change the MIP: no MIP in the chat, the profile
    doesn't own the chat, or the MIP's end date is given (from then on its plan is final).

    Called, like create_mip_from_download, when the user clicks Download, before the plan's files are
    rendered, so the edit never depends on them; the caller adds the rendered files with save_mip_files.

    The goal never changes once the MIP is created: the saved goal stays (the download path also renders
    the files with it, see saved_mip_goal). The title and every other MipDetails field from the plan are
    replaced; the language stays. A step whose action text is unchanged keeps its own status (done or
    pending), also when the same text is in more than one step (see _keep_step_status); a new or reworded
    step, and a new copy of a repeated step, is pending. When the plan or title changed, the saved file links are
    cleared, because they show the old plan (history reason "user edited plan"). The unchanged plan
    downloaded again changes nothing here: its links stay until save_mip_files replaces one. When the
    plan's length changes and the MIP has a start date, the planned end date and the next check-in are
    worked out again.
    """
    if not chat_session or not profile_id:
        return None
    today = timezone.localtime(now).date() if now else timezone.localdate()
    with transaction.atomic():
        locked = ChatSession.objects.select_for_update().only('id', 'profile', 'user_id').get(pk=chat_session.pk)
        profile = Profile.objects.only('id', 'userid').filter(pk=profile_id).first()
        if not is_session_owner(locked, profile):
            logger.warning('[mip] profile %s does not own chat %s; MIP not updated', profile_id, chat_session.session)
            return None
        # details loads after the lock, so a step update committed while this waited is seen (see common.locked_mip).
        mip = (Mip.objects.select_for_update(of=('self',))
               .select_related('next_check_in_rule')
               .filter(chat_session_id=chat_session.pk)
               .order_by('-created_at', '-pk')
               .first())
        if mip is None:
            return None
        if mip.end_date:
            logger.info('[mip] MIP %s has its end date; its plan is not changed', mip.pk)
            return None

        details = mip.details
        if content['goal'] != details.goal:
            logger.info('[mip] MIP %s: the download changed the goal; the saved goal is kept', mip.pk)
        plan = {
            'objective': content['objective'], 'duration_days': content['duration_days'],
            'action_steps': _keep_step_status(details.action_steps, content['action_steps']),
            'success_indicators': content['success_indicators'],
        }
        plan_changed = any(getattr(details, field) != value for field, value in plan.items())
        length_changed = details.duration_days != content['duration_days']
        mip_changed = mip.title != content['title']
        edited = plan_changed or mip_changed
        if edited:
            for field, value in plan.items():
                setattr(details, field, value)
            # The saved links show the old plan; save_mip_files adds this download's files.
            details.files = {**_mip_files(details.files), MIP_FILE_PDF: None, MIP_FILE_DOCX: None}
            details._change_reason = MIP_HISTORY_REASON_PLAN_EDITED
            details.save()

        mip.title = content['title']
        if length_changed and mip.start_date:
            mip.planned_end_date = check_in_engine.planned_end_date(mip.start_date, content['duration_days'])
            check_in_engine.update_next_check_in(mip, today=today)
            mip_changed = True
        if mip_changed:
            mip._change_reason = MIP_HISTORY_REASON_PLAN_EDITED
            mip.save()

    logger.info('[mip] %s MIP %s for chat %s (%s days, %s steps)',
                'edited' if edited else 'unchanged plan downloaded again for', mip.pk, chat_session.session,
                content['duration_days'], len(content['action_steps']))
    return MipEdit(mip=mip, edited=edited)


def save_mip_files(*, mip_id, pdf_url, docx_url, reason, plan):
    """
    Save a download's rendered files on MIP `mip_id` and return its files dict. A rendered file replaces
    the saved link; a file that failed this time (None) keeps the saved link, so a failed render never
    removes a working one. Saved, with history reason `reason`, only when a link changed.

    `plan` is the content the files were rendered from (MipFollowup.plan). Two downloads in one chat can
    run at once, and the older one can finish rendering last: when the saved plan is no longer `plan`,
    nothing is saved, so an older plan's files never replace the newer plan's.
    """
    with transaction.atomic():
        details = MipDetails.objects.select_for_update().get(mip_id=mip_id)
        # Read after the lock, so a title edited by the newer download is seen.
        title = Mip.objects.values_list('title', flat=True).get(pk=mip_id)
        if _plan_key(title, details) != _plan_key(plan['title'], plan):
            logger.info('[mip] files of MIP %s not saved: the plan changed while they were rendered', mip_id)
            return _mip_files(details.files)
        files = _mip_files(details.files)
        for key, url in ((MIP_FILE_PDF, pdf_url), (MIP_FILE_DOCX, docx_url)):
            if url:
                files[key] = url
        if files != details.files:
            details.files = files
            details._change_reason = reason
            details.save()
    missing = [key for key in (MIP_FILE_PDF, MIP_FILE_DOCX) if not files[key]]
    logger.info('[mip] files of MIP %s: %s', mip_id,
                f'{", ".join(missing)} not generated yet' if missing else 'pdf and docx saved')
    return files


def saved_mip_goal(chat_session):
    """
    The goal of the chat's MIP, or None when the chat has no MIP. A MIP's goal never changes once it is
    created, so a later plan download in the chat is rendered and saved with this goal.
    """
    if not chat_session:
        return None
    return (MipDetails.objects.filter(mip__chat_session_id=chat_session.pk)
            .order_by('-mip__created_at', '-mip__pk')
            .values_list('goal', flat=True)
            .first())


def first_download_file_name(session_id, mip_id):
    """
    The file name the user got on this MIP's first download that had files (from that download's saved chat
    message), or None. Later downloads of the MIP reuse it, so the files keep one name: the model makes up a new
    `filename` on each download_file call. Looked up per MIP, so another MIP in the same chat keeps its own name.
    """
    extra = f'other_params__{EXTRA_CONTENT_KEY}'
    return (CompanyChat.objects
            .filter(session=session_id, **{f'{extra}__{MIP_IDS_KEY}__contains': [mip_id],
                                           f'{extra}__{DOWNLOAD_KEY}__has_key': DOWNLOAD_FILE_NAME_KEY})
            .order_by('created_at', 'pk')
            .values_list(f'{extra}__{DOWNLOAD_KEY}__{DOWNLOAD_FILE_NAME_KEY}', flat=True)
            .first())


def _keep_step_status(old_steps, new_steps):
    """
    The new steps, each with the status of one old step with the same action text (else pending). Each old
    step is used once, in list order: first one in the same week, then one in another week (a step moved
    to another week). So steps that share their text keep their own status.
    The other-week match is only for an action in exactly one old and one new step. When the action is
    repeated, a copy in a new week can be a moved copy or a new one (steps have no id), so it starts
    pending and never takes a removed copy's status.
    """
    unused = {}   # action text -> old steps with that text not matched yet
    for step in old_steps or []:
        if isinstance(step, dict):
            unused.setdefault(_step_key(step), []).append(step)
    old_counts = {key: len(steps) for key, steps in unused.items()}
    new_counts = Counter(_step_key(step) for step in new_steps)
    matched = [None] * len(new_steps)
    for same_week in (True, False):
        for i, step in enumerate(new_steps):
            if matched[i] is not None:
                continue
            key = _step_key(step)
            if not same_week and not (old_counts.get(key) == 1 and new_counts[key] == 1):
                continue
            candidates = unused.get(key, [])
            old = next((s for s in candidates if not same_week or _week_key(s) == _week_key(step)), None)
            if old is not None:
                matched[i] = old
                candidates.remove(old)
    for step, old in zip(new_steps, matched):
        if old is not None and old.get(MIP_STEP_STATUS):
            step[MIP_STEP_STATUS] = old[MIP_STEP_STATUS]
    return new_steps


def _plan_key(title, plan):
    """
    What a plan's files show: title, goal, objective, length, each step's action and week, and the success
    indicators. `plan` is MipDetails or a content dict. Step status is left out: the files don't show it,
    and marking a step done must not stop a download's files being saved.
    """
    def get(field):
        return plan.get(field) if isinstance(plan, dict) else getattr(plan, field)
    steps = tuple((step.get(MIP_STEP_ACTION), step.get(MIP_STEP_WEEK))
                  for step in (get('action_steps') or []) if isinstance(step, dict))
    return (title, get('goal'), get('objective'), get('duration_days'), steps,
            tuple(get('success_indicators') or []))


def _step_key(step):
    return ' '.join(str(step.get(MIP_STEP_ACTION) or '').split()).casefold()


def _week_key(step):
    return ' '.join(str(step.get(MIP_STEP_WEEK) or '').split()).casefold()


_RULE_DATE_PLACEHOLDERS = (MIP_RULE_PLACEHOLDER_START_DATE, MIP_RULE_PLACEHOLDER_END_DATE)


class _DateNotSaved(Exception):
    """A rule template names a date the MIP has not saved yet."""


class _BlankDefault(dict):
    def __missing__(self, key):
        if key in _RULE_DATE_PLACEHOLDERS:
            raise _DateNotSaved(key)
        return ''


def render_rule_message(template, mip):
    """
    Fill a check-in rule's English template for `mip`: {title}, and {start_date} / {end_date} as the MIP's saved
    start and completion dates written out ('9 December 2026'). When the template names a date the MIP has not
    saved yet, it can't be used: '' is returned (the writer still writes the check-in), never 'You started on .'.
    The completion-date question then uses a date-free question instead (check_in_messages.compose_check_in).
    Unknown placeholders become '' and a broken template is sent as is.
    """
    values = _BlankDefault({MIP_RULE_PLACEHOLDER_TITLE: mip.title or ''})
    for name, day in ((MIP_RULE_PLACEHOLDER_START_DATE, mip.start_date),
                      (MIP_RULE_PLACEHOLDER_END_DATE, mip.end_date)):
        if day is not None:
            values[name] = format_day(day)
    try:
        return (template or '').format_map(values)
    except _DateNotSaved as missing:
        logger.warning('[mip] check-in template names {%s} but MIP %s has no such date saved; template not used',
                       missing, mip.pk)
        return ''
    except (ValueError, IndexError, AttributeError, KeyError):
        return template or ''


def rule_chips(rule):
    """A check-in rule's quick-reply chips, without blanks and non-strings; [] when it has none."""
    return [c for c in (rule.quick_reply_chips or []) if isinstance(c, str) and c.strip()]


def first_question(rule, mip):
    """
    (message, chips) of the MIP's first question (its next-question rule, ASK_START_DATE), or None
    without a rule or with an empty message (also when it names a date the MIP has not saved). This is
    the first ask, sent right after the download, so it is the rule's fixed template; later asks are
    written by check_in_messages.compose_check_in.
    """
    if rule is None:
        return None
    message = render_rule_message(rule.message_template, mip).strip()
    if not message:
        return None
    return message, rule_chips(rule)
