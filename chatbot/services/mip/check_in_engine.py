"""
MIP check-in engine (Saathi 1.5.0, BE-04): which question Saathi owes a MIP next, and when.

The answer is worked out from the MIP's state and its flow's check-in rules
(MipCheckInRule, set up by chatbot/scripts/bot_setup/mip_check_in_rules.py), and is
stored on the MIP as next_check_in_rule + next_check_in_on. The engine only decides
*which* question and *when*; the wording comes from check_in_messages.compose_check_in.

Callers change the MIP's fields and then call update_next_check_in(mip) before their one
save, with their own history reason. One function covers every event: creation, a start
date set or changed, a completion claim, completion, reopen, pause/resume, tracking
switched off or on, and story events. claim_check_in records an ask (the claim, made before
the question is saved and sent) and moves to the next question. Under the MIP lock it asks the
question owed today, which can differ from the stored one, and it refuses a question the MIP's
current state no longer takes, or whose stored date is now later than today, so a caller that skipped the
recalculation, or found the date due before it was moved, sends nothing. When the
rules owe nothing today but the stored date has come (a date moved earlier in admin), it asks the
stored question (stored_question_due).

The rules (design Plans/SAATHI_1.5.0_MIP_Tracking_README.md sections 4.6 and 6.2):
- Phase: only the rules whose trigger fits the MIP's state apply (_phase_triggers).
  Nothing is asked while the MIP is paused or closed, or tracking is declined. A completion
  claim (completion_reported_on, chatbot/services/mip/completion.py) on a started MIP leaves
  only the end-date question, daily from the day after the claim; a MIP with no start date
  keeps asking the start date first.
- EVERY_N_DAYS counts from the trigger day, first ask on day N. MIP_CREATED and
  MIP_COMPLETED also ask on the trigger day itself (the start-date question sent with
  the download, the report offer sent at completion). DAY_OFFSETS are days after the
  trigger; PERCENT_OF_TIMELINE is one day of the plan (timeline_day). START_DATE_SET
  rules stop at the planned end date; the others repeat until their phase ends.
- max_asks is the total number of asks of a rule over the MIP's life, not per day.
- Missed dates are not made up: a rule with a due date after the phase's last ask and
  on or before today is due today (at most one such question is asked), and the rest
  continue from their next future date.
- The earliest date wins; on the same day the lower priority number, then (for missed
  dates) the latest missed date, then the code. So a weekly progress check-in that falls
  on the midpoint or end day is skipped, not moved.
- At most one ask per MIP per day.

Asks per rule are counted from the check-in messages saved in the MIP's chat
(extra_content.check_in = rule code), as the design says; Mip.check_in_count and
last_check_in_at are kept by record_check_in_ask. An ask whose message failed to save is
missing from the per-rule count. Editing a rule in admin applies from each MIP's next ask
or event: dates already stored on MIPs are not moved.

The completion-date question (COMPLETION_CLAIMED, COUNTED_ON_DELIVERY) counts as asked only once
its message is saved. Its claim is recorded as "claimed, not delivered yet". The sender then calls
confirm_check_in_delivered, which relabels that History row "Check-in asked", or, when nothing was
saved, release_check_in_claim, which gives the claim back so the question is due again. Every other
question counts as asked when it is claimed.
"""
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Mapping, NamedTuple

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone

from chatbot.constants.constants import (
    EXTRA_CONTENT_KEY, LOGGER_NAME, MIP_CHECK_IN_KEY, MIP_HISTORY_REASON_CHECK_IN_ASKED,
    MIP_HISTORY_REASON_CHECK_IN_CLAIMED, MIP_HISTORY_REASON_CHECK_IN_RELEASED,
    MIP_HISTORY_REASON_CHECK_INS_RECALCULATED, MIP_IDS_KEY,
)
from chatbot.models import CompanyChat, Flow, Mip, MipCheckInRule
from chatbot.models.enums import MipCheckInSchedule, MipCheckInTrigger, MipStatus, MipStoryStatus

logger = logging.getLogger(LOGGER_NAME)

# Triggers whose question is also asked on the trigger day itself (k = 0 of an EVERY_N_DAYS rule).
ASKED_ON_TRIGGER_DAY = (MipCheckInTrigger.MIP_CREATED, MipCheckInTrigger.MIP_COMPLETED)
# Triggers whose question counts as asked only once its message is saved (see the module docstring).
COUNTED_ON_DELIVERY = (MipCheckInTrigger.COMPLETION_CLAIMED,)

# Fields record_check_in_ask writes.
_ASK_FIELDS = ['check_in_count', 'last_check_in_at', 'next_check_in_rule', 'next_check_in_on', 'updated_at']
_NEXT_FIELDS = ['check_in_count', 'next_check_in_rule', 'next_check_in_on', 'updated_at']


class RuleAsks(NamedTuple):
    """How often one rule was asked for a MIP, and the last day it was asked."""
    count: int
    last_on: date | None


@dataclass(frozen=True)
class MipState:
    """What the engine needs to know about a MIP (load_state builds it from the database)."""
    status: str
    created_on: date
    start_date: date | None = None
    duration_days: int | None = None
    planned_end_date: date | None = None
    completion_reported_on: date | None = None
    completed_on: date | None = None
    story_status: str | None = None
    story_left_on: date | None = None
    tracking_declined: bool = False
    last_check_in_on: date | None = None
    asks: Mapping[str, RuleAsks] = field(default_factory=dict)


class NextCheckIn(NamedTuple):
    """The question Saathi owes next: a check-in rule and the day it is due."""
    rule: MipCheckInRule
    due_on: date


# ── Pure layer: no database ──────────────────────────────────────────────────

def planned_end_date(start, duration_days):
    """The plan's last day: the start date plus the plan's duration, counting the start day."""
    return start + timedelta(days=duration_days - 1)


def timeline_day(start, duration_days, percent):
    """
    The day `percent` of the way through the plan, counting the start day as day 1:
    a 30-day plan from 5 Nov gives 19 Nov at 50% and 4 Dec (its last day) at 100%.
    """
    offset = max(math.ceil(duration_days * percent / 100), 1) - 1
    return start + timedelta(days=offset)


def _phase_triggers(state):
    """The triggers whose rules apply to a MIP in this state (empty: nothing to ask)."""
    if state.tracking_declined or state.status in (MipStatus.PAUSED, MipStatus.CLOSED):
        return ()
    if state.status == MipStatus.GENERATED:
        return (MipCheckInTrigger.MIP_CREATED,)
    if state.status == MipStatus.STARTED:
        if state.completion_reported_on:
            return (MipCheckInTrigger.COMPLETION_CLAIMED,)
        return (MipCheckInTrigger.START_DATE_SET, MipCheckInTrigger.TIMELINE_ENDED)
    if state.status == MipStatus.COMPLETED:
        if state.story_status in (MipStoryStatus.GENERATED, MipStoryStatus.DECLINED):
            return ()
        if state.story_status == MipStoryStatus.IN_PROGRESS:
            return (MipCheckInTrigger.STORY_LEFT,)
        return (MipCheckInTrigger.MIP_COMPLETED,)
    return ()


def _planned_end(state):
    if state.planned_end_date:
        return state.planned_end_date
    if state.start_date and state.duration_days:
        return planned_end_date(state.start_date, state.duration_days)
    return None


def _trigger_day(trigger, state):
    """The day a rule's clock starts, or None when the MIP has no such day yet."""
    if trigger == MipCheckInTrigger.MIP_CREATED:
        return state.created_on
    if trigger == MipCheckInTrigger.START_DATE_SET:
        return state.start_date
    if trigger == MipCheckInTrigger.TIMELINE_ENDED:
        return _planned_end(state)
    if trigger == MipCheckInTrigger.COMPLETION_CLAIMED:
        # The claim day, even before the planned end: the end date is asked daily from the next day
        # (scope 1.5.0 check-in table, "End date follow-up").
        return state.completion_reported_on
    if trigger == MipCheckInTrigger.MIP_COMPLETED:
        return state.completed_on
    if trigger == MipCheckInTrigger.STORY_LEFT:
        return state.story_left_on
    return None


class _Schedule(NamedTuple):
    """A rule's due dates for one MIP: first and last on either side of a day, within an optional end."""
    rule: MipCheckInRule
    trigger_day: date
    end: date | None
    state: MipState

    def _fixed_dates(self):
        """DAY_OFFSETS and PERCENT_OF_TIMELINE dates, ascending, within the end."""
        rule = self.rule
        if rule.schedule_type == MipCheckInSchedule.DAY_OFFSETS:
            offsets = {o for o in (rule.day_offsets or []) if isinstance(o, int) and not isinstance(o, bool) and o >= 0}
            dates = [self.trigger_day + timedelta(days=o) for o in offsets]
        elif rule.schedule_type == MipCheckInSchedule.PERCENT_OF_TIMELINE:
            start, days = self.state.start_date, self.state.duration_days
            if not (start and days and rule.percent_of_timeline):
                return []
            dates = [timeline_day(start, days, rule.percent_of_timeline)]
        else:
            return []
        return sorted(d for d in dates if self.end is None or d <= self.end)

    def _every(self):
        """(N, smallest k) of an EVERY_N_DAYS rule, or None."""
        n = self.rule.every_n_days
        if self.rule.schedule_type != MipCheckInSchedule.EVERY_N_DAYS or not n or n < 1:
            return None
        return n, (0 if self.rule.trigger in ASKED_ON_TRIGGER_DAY else 1)

    def first_on_or_after(self, day):
        every = self._every()
        if every is None:
            return next((d for d in self._fixed_dates() if d >= day), None)
        n, k_min = every
        k = max(k_min, math.ceil((day - self.trigger_day).days / n))
        found = self.trigger_day + timedelta(days=k * n)
        return found if self.end is None or found <= self.end else None

    def last_on_or_before(self, day):
        every = self._every()
        if every is None:
            return next((d for d in reversed(self._fixed_dates()) if d <= day), None)
        n, k_min = every
        limit = min(day, self.end) if self.end else day
        if limit < self.trigger_day:
            return None
        k = (limit - self.trigger_day).days // n
        return self.trigger_day + timedelta(days=k * n) if k >= k_min else None


def next_check_in(state, rules, today):
    """
    The question a MIP in `state` owes next, from `rules` (its flow's rules), or None when
    there is nothing to ask. Pure: reads only its arguments.
    """
    triggers = _phase_triggers(state)
    if not triggers:
        return None
    phase_rules = [r for r in rules if r.is_active and r.trigger in triggers]
    asked = [state.asks[r.code].last_on for r in phase_rules
             if r.code in state.asks and state.asks[r.code].last_on]
    since = max(asked) if asked else None

    candidates = []
    for rule in phase_rules:
        asks = state.asks.get(rule.code)
        if rule.max_asks and asks and asks.count >= rule.max_asks:
            continue
        trigger_day = _trigger_day(rule.trigger, state)
        if trigger_day is None:
            continue
        end = _planned_end(state) if rule.trigger == MipCheckInTrigger.START_DATE_SET else None
        schedule = _Schedule(rule, trigger_day, end, state)
        missed = schedule.last_on_or_before(today)
        if missed is not None and (since is None or missed > since):
            # Due now. A later missed date ranks first among rules of the same priority.
            candidates.append((today, rule.priority, -missed.toordinal(), rule.code, rule))
            continue
        upcoming = schedule.first_on_or_after(today + timedelta(days=1))
        if upcoming is not None:
            candidates.append((upcoming, rule.priority, 0, rule.code, rule))
    if not candidates:
        return None

    due_on, *_, rule = min(candidates, key=lambda c: c[:4])
    if state.last_check_in_on == today:
        due_on = max(due_on, today + timedelta(days=1))   # at most one ask per MIP per day
    return NextCheckIn(rule, due_on)


# ── Database layer ───────────────────────────────────────────────────────────

def _local_day(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    return value


def _related(mip, name):
    if mip.pk is None:
        return None
    try:
        return getattr(mip, name)
    except ObjectDoesNotExist:
        return None


def active_rules(flow):
    """The flow's active check-in rules ([] without a flow)."""
    if flow is None:
        return []
    return list(MipCheckInRule.objects.filter(flow=flow, is_active=True).order_by('priority', 'code'))


def rules_for_mip(mip):
    """
    The active rules of the MIP's flow: the chat's flow (ChatSession.session_type is the flow
    route), else the flow of the MIP's current next-question rule. [] when neither is known.
    """
    route = getattr(mip.chat_session, 'session_type', None) if mip.chat_session_id else None
    flow = Flow.objects.filter(flow_route=route).first() if route else None
    if flow is None and mip.next_check_in_rule_id:
        flow = Flow.objects.filter(mip_check_in_rules__pk=mip.next_check_in_rule_id).first()
    if flow is None:
        logger.warning('[mip] no flow found for MIP %s (chat flow %r); no check-in rules', mip.pk, route)
    return active_rules(flow)


def check_in_rows(mip):
    """Saved check-in messages about this MIP in its chat."""
    return CompanyChat.objects.filter(**{
        'session': mip.chat_session.session,
        f'other_params__{EXTRA_CONTENT_KEY}__has_key': MIP_CHECK_IN_KEY,
        f'other_params__{EXTRA_CONTENT_KEY}__{MIP_IDS_KEY}__contains': [mip.pk],
    })


def check_in_asks(mip):
    """{rule code: RuleAsks} from the check-in messages saved for this MIP ({} for an unsaved MIP)."""
    if mip.pk is None:
        return {}
    asks = {}
    for created_at, other_params in check_in_rows(mip).values_list('created_at', 'other_params'):
        code = ((other_params or {}).get(EXTRA_CONTENT_KEY) or {}).get(MIP_CHECK_IN_KEY)
        if not code:
            continue
        on = _local_day(created_at)   # CompanyChat.created_at is always set
        previous = asks.get(code)
        asks[code] = RuleAsks(1, on) if previous is None else RuleAsks(previous.count + 1, max(previous.last_on, on))
    return asks


def load_state(mip, *, today, asks=None):
    """The MipState of a MIP (saved or not). `asks` replaces the counts read from the chat."""
    details = _related(mip, 'details')
    story = _related(mip, 'story')
    story_status = story.status if story is not None else None
    return MipState(
        status=mip.status,
        created_on=_local_day(mip.created_at) or today,
        start_date=mip.start_date,
        duration_days=details.duration_days if details is not None else None,
        planned_end_date=mip.planned_end_date,
        completion_reported_on=mip.completion_reported_on,
        completed_on=_local_day(mip.status_changed_at) if mip.status == MipStatus.COMPLETED else None,
        story_status=story_status,
        story_left_on=_local_day(story.updated_at) if story_status == MipStoryStatus.IN_PROGRESS else None,
        tracking_declined=bool(mip.is_tracking_declined),
        last_check_in_on=_local_day(mip.last_check_in_at),
        asks=check_in_asks(mip) if asks is None else asks,
    )


def update_next_check_in(mip, *, today=None, rules=None, state=None):
    """
    Set the MIP's next question (next_check_in_rule + next_check_in_on) from its current state.
    Does not save: the caller saves once, with its own history reason. Both fields are set or
    both emptied; check_in_count restarts at 0 when the rule changes. Returns True when the
    next question changed.
    """
    today = today or timezone.localdate()
    if rules is None:
        rules = rules_for_mip(mip)
    if state is None:
        state = load_state(mip, today=today)
    found = next_check_in(state, rules, today)
    new_rule, new_on = (found.rule, found.due_on) if found else (None, None)
    new_rule_id = new_rule.pk if new_rule is not None else None
    changed = (new_rule_id, new_on) != (mip.next_check_in_rule_id, mip.next_check_in_on)
    if new_rule_id != mip.next_check_in_rule_id:
        mip.check_in_count = 0
    mip.next_check_in_rule = new_rule
    mip.next_check_in_on = new_on
    return changed


def stored_question_due(mip, state, owed, today):
    """
    True when the rules owe nothing today (`owed`, next_check_in's answer for today, is None or later) but
    the MIP's stored next question has come due by its stored date, e.g. a date moved earlier in admin. It is
    then asked as stored, if its rule is on, the MIP's phase takes it and it is under its max asks.
    """
    rule = mip.next_check_in_rule
    if rule is None or mip.next_check_in_on is None or mip.next_check_in_on > today:
        return False
    if owed is not None and owed.due_on <= today:
        return False   # the rules owe a question today: that one is asked (highest priority)
    asks = state.asks.get(rule.code)
    return (rule.is_active and rule.trigger in _phase_triggers(state)
            and not (rule.max_asks and asks and asks.count >= rule.max_asks))


class CheckInClaim(NamedTuple):
    """A recorded ask: the MIP after it, and the rule asked (the question owed today)."""
    mip: Mip
    rule: MipCheckInRule
    previous_ask_at: datetime | None = None   # the MIP's last_check_in_at before this claim
    history_id: int | None = None   # the claim's History row; set only for a COUNTED_ON_DELIVERY rule


def counted_on_delivery(rule):
    """True when an ask of `rule` counts only once its message is saved (the completion-date question)."""
    return rule is not None and rule.trigger in COUNTED_ON_DELIVERY


def record_check_in_ask(mip_id, rule_code, *, now=None):
    """claim_check_in, returning only the MIP (or None)."""
    claim = claim_check_in(mip_id, rule_code, now=now)
    return claim.mip if claim else None


def claim_check_in(mip_id, rule_code, *, now=None):
    """
    Record that the MIP's stored next question (`rule_code`) is being asked now, and move on to
    the next one. This is the claim: call it before saving and sending, and send only the rule it
    returns. The stored date is read under the MIP lock: a date later than today is never asked early.
    On a stored date of today or earlier the engine picks the question owed today (one missed question, the
    highest priority); it can differ from the stored one, which was picked on an earlier day (e.g. a
    midpoint stored for the end day, when the end check-in is owed). When the rules owe nothing today
    but the stored date has come (moved earlier in admin), the stored question is asked as stored.
    Returns CheckInClaim(mip, rule asked), or None (nothing to send) when the stored question is no
    longer `rule_code`, the MIP was already asked today, the stored date is now later, the rule was
    switched off, the MIP no longer takes it (paused, closed, tracking declined or in another phase),
    or nothing is owed today and the stored question can't be asked (e.g. its max asks reached); in
    the last three cases the next question is recalculated.
    """
    now = now or timezone.now()
    today = _local_day(now)
    with transaction.atomic():
        # Nothing joined: a joined row is read as it was when the query started, so after waiting for the
        # lock it could be the old next question. The rule and chat load after the lock, in their own queries.
        mip = Mip.objects.select_for_update(of=('self',)).get(pk=mip_id)
        rule = mip.next_check_in_rule
        if rule is None or rule.code != rule_code:
            logger.info('[mip] MIP %s: next question is %s, not %s; ask not recorded',
                        mip_id, rule.code if rule else None, rule_code)
            return None
        if _local_day(mip.last_check_in_at) == today:
            logger.info('[mip] MIP %s was already asked today; %s not recorded', mip_id, rule_code)
            return None

        rules = rules_for_mip(mip)
        if not rule.is_active:
            if update_next_check_in(mip, today=today, rules=rules):
                mip._change_reason = MIP_HISTORY_REASON_CHECK_INS_RECALCULATED
                mip.save(update_fields=_NEXT_FIELDS)
            logger.warning('[mip] MIP %s: rule %s is switched off; not asked, next question recalculated',
                           mip_id, rule_code)
            return None

        state = load_state(mip, today=today)
        if rule.trigger not in _phase_triggers(state):
            # The MIP changed after this question was stored (e.g. paused, closed or tracking declined
            # in admin): it no longer takes it.
            if update_next_check_in(mip, today=today, rules=rules, state=state):
                mip._change_reason = MIP_HISTORY_REASON_CHECK_INS_RECALCULATED
                mip.save(update_fields=_NEXT_FIELDS)
            logger.warning('[mip] MIP %s (status %s, tracking declined %s) no longer takes %s; not asked, '
                           'next question recalculated', mip_id, mip.status, mip.is_tracking_declined, rule_code)
            return None

        if mip.next_check_in_on > today:
            # Read under the lock: the date was moved later after the caller found it due (e.g. in admin).
            # Left as stored and asked on that day, even when the rules owe a question today.
            logger.info('[mip] MIP %s: %s is now due on %s; not asked today', mip_id, rule_code, mip.next_check_in_on)
            return None

        # The question owed today. Not asked today yet (checked above), so it is never moved to tomorrow here.
        owed = next_check_in(state, rules, today)
        if owed is not None and owed.due_on <= today:
            asked = owed.rule
        elif stored_question_due(mip, state, owed, today):
            # The rules owe nothing today, but the stored date has come (e.g. moved earlier in admin).
            asked = rule
            logger.info('[mip] MIP %s: nothing owed by the rules today; stored %s (due %s) asked',
                        mip_id, rule_code, mip.next_check_in_on)
        else:
            # Nothing is owed today (e.g. the stored question reached its max asks): the stored one is not sent.
            if update_next_check_in(mip, today=today, rules=rules, state=state):
                mip._change_reason = MIP_HISTORY_REASON_CHECK_INS_RECALCULATED
                mip.save(update_fields=_NEXT_FIELDS)
            logger.warning('[mip] MIP %s: nothing is owed today (stored %s); not asked, next question recalculated',
                           mip_id, rule_code)
            return None
        if asked.pk != rule.pk:
            logger.info('[mip] MIP %s: stored %s, owed today %s; %s asked', mip_id, rule_code, asked.code, asked.code)
            mip.next_check_in_rule = asked   # the ask counts for the rule asked
            mip.check_in_count = 0

        asks = dict(state.asks)
        previous = asks.get(asked.code)
        if previous is None or previous.last_on != today:   # count this ask once, saved message or not
            asks[asked.code] = RuleAsks((previous.count if previous else 0) + 1, today)
        previous_ask_at = mip.last_check_in_at
        mip.check_in_count += 1
        mip.last_check_in_at = now
        update_next_check_in(mip, today=today, rules=rules, state=load_state(mip, today=today, asks=asks))
        counted_later = counted_on_delivery(asked)
        mip._change_reason = MIP_HISTORY_REASON_CHECK_IN_CLAIMED if counted_later else MIP_HISTORY_REASON_CHECK_IN_ASKED
        mip.save(update_fields=_ASK_FIELDS)
        history_id = (mip.history.order_by('-history_id').values_list('history_id', flat=True).first()
                      if counted_later else None)

    logger.info('[mip] MIP %s: %s %s; next %s on %s', mip_id, asked.code, 'claimed' if counted_later else 'asked',
                mip.next_check_in_rule.code if mip.next_check_in_rule else None, mip.next_check_in_on)
    return CheckInClaim(mip, asked, previous_ask_at, history_id)


def confirm_check_in_delivered(claim):
    """
    The message of a COUNTED_ON_DELIVERY claim was saved: its History row, still "claimed, not delivered yet",
    becomes "Check-in asked". Returns True when relabelled. Never raises.
    """
    if not counted_on_delivery(claim.rule) or claim.history_id is None:
        return False
    try:
        relabelled = (Mip.history
                      .filter(history_id=claim.history_id, history_change_reason=MIP_HISTORY_REASON_CHECK_IN_CLAIMED)
                      .update(history_change_reason=MIP_HISTORY_REASON_CHECK_IN_ASKED))
    except Exception:
        logger.exception('[mip] MIP %s: marking %s as delivered in its History failed', claim.mip.pk, claim.rule.code)
        return False
    return bool(relabelled)


def release_check_in_claim(claim):
    """
    Give back a COUNTED_ON_DELIVERY claim whose message was not saved (no text, or the save failed). Under the MIP
    lock, and only while the MIP still holds this claim: last_check_in_at goes back to its value before the claim,
    check_in_count down by one, and the next question is worked out again from the MIP's current state. So the
    question is due again (asked at the next chat opening), and a completion saved meanwhile is kept. The claim's
    History row keeps "claimed, not delivered yet"; a "claim released" row follows. Any other claim is refused: it
    counts as asked when claimed. Returns True when given back. Never raises.
    """
    if not counted_on_delivery(claim.rule):
        logger.warning('[mip] MIP %s: %s counts as asked when claimed; claim not released',
                       claim.mip.pk, claim.rule.code)
        return False
    claimed_at = claim.mip.last_check_in_at
    try:
        with transaction.atomic():
            mip = Mip.objects.select_for_update(of=('self',)).get(pk=claim.mip.pk)
            if mip.last_check_in_at != claimed_at:
                logger.warning('[mip] MIP %s changed after the %s claim (last ask %s, not %s); claim not released',
                               mip.pk, claim.rule.code, mip.last_check_in_at, claimed_at)
                return False
            mip.last_check_in_at = claim.previous_ask_at
            mip.check_in_count = max(mip.check_in_count - 1, 0)
            update_next_check_in(mip, today=_local_day(claimed_at))
            mip._change_reason = MIP_HISTORY_REASON_CHECK_IN_RELEASED
            mip.save(update_fields=_ASK_FIELDS)
    except Exception:
        # The claim stays used: the question is asked again on the next date the claim stored, not today.
        logger.exception('[mip] MIP %s (chat %s): releasing the %s claim failed; not delivered today, next %s. Claimed '
                         'at %s, asked before at %s, History row %s', claim.mip.pk, claim.mip.chat_session.session,
                         claim.rule.code, claim.mip.next_check_in_on, claimed_at, claim.previous_ask_at, claim.history_id)
        return False
    logger.warning('[mip] MIP %s: %s not delivered; claim released, next %s on %s', mip.pk, claim.rule.code,
                   mip.next_check_in_rule.code if mip.next_check_in_rule else None, mip.next_check_in_on)
    return True
