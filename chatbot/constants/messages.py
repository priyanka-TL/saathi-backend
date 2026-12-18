"""
Messages for the chatbot app: text sent to users or returned in API responses.

New code defines such text here and imports it from this module. Other constant
values (keys, event names, codes) live in chatbot/constants/constants.py; log
messages stay inline where they are logged.

Like constants.py, this module imports nothing from chatbot or Django.
"""

# ── chat session ownership ───────────────────────────────────────────────────
# WebSocket system message (event WS_EVENT_SESSION_FORBIDDEN) when a session ID belongs to another user's chat.
WS_MSG_SESSION_FORBIDDEN = 'This chat is not available. Please start a new chat.'
# Sent instead of a bot reply if a chat request reaches the orchestrator for a chat the profile doesn't own.
CHAT_MSG_SESSION_FORBIDDEN = 'This chat is not available.'
# WebSocket system message (event WS_EVENT_BOT_NOT_AVAILABLE) when bot_route is not the main bot of an active flow.
WS_MSG_BOT_NOT_AVAILABLE = 'This chat is not available. Please reload the page and try again.'

# ── MIP download (chatbot/services/response_handlers/common_handler.py) ─────
# Download message of a MIP download when no file could be rendered (e.g. Gotenberg down and the DOCX upload failed).
# The MIP (or the edit of it) is saved anyway; a later download renders the files and saves them on it. When at
# least one file is rendered, the message is MIP_READY_MESSAGE or MSG_MIP_PLAN_UPDATED and a missing file is not
# mentioned.
MSG_MIP_DOWNLOAD_UNAVAILABLE = 'Download is not available right now. Please try again later.'
# Download message of a later download that changed the chat's saved MIP (creation.update_mip_from_download).
# The first download of a plan, and the unchanged plan downloaded again, get MIP_READY_MESSAGE (constants.py).
MSG_MIP_PLAN_UPDATED = 'Your plan is updated and ready to download.'

# ── MIP admin: file links (chatbot/admin/mip_admin.py _file_links) ──────────
# Shown for a MipDetails.files / MipStory.files entry whose file was not rendered (yet).
ADMIN_MSG_MIP_FILE_NOT_GENERATED = 'not generated'

# ── MIP story (chatbot/models/mip_models.py MipStory) ───────────────────────
# Error when a story is started or created (IN_PROGRESS / GENERATED) for a MIP that isn't COMPLETED.
MSG_MIP_STORY_NEEDS_COMPLETED_MIP = 'A story can be created only for a completed MIP.'

# ── MIP admin: check-in rule form (chatbot/admin/mip_admin.py) ──────────────
ADMIN_MSG_MIP_RULE_SYNC_NOTE = (
    'Rules whose code is in chatbot/scripts/bot_setup/mip_check_in_rules.py are rewritten by the next '
    'sync_saathi_bot.py --apply, so change those there. A rule with any other code is kept as it is. '
    'The check-in engine schedules every active rule; a change applies from each MIP\'s next question or event.'
)

# ── MIP start date: replies the bot relays when a start date is refused (chatbot/services/mip/start_date.py) ──
MIP_MSG_START_DATE_COMPLETED = 'This MIP is already completed, so its start date can no longer be changed.'
# No example date and no ask: the bot asks again in its own words (MIP_TOOL_NEXT_START_DATE_REFUSED).
MIP_MSG_START_DATE_INVALID = "I couldn't confirm the start date from your reply."
# A day before the creation day, at the first start date ({date_given}: the day the user gave, "15 November", with
# the year only when it differs from the creation year; {created_day_month}: "25 November"). It asks again itself.
# Once a start date is saved, the model writes this reply instead.
MIP_MSG_START_DATE_BEFORE_CREATION = ('You said {date_given}. But this plan was made on {created_day_month}. Please '
                                      'choose {created_day_month} or a later day. Which day would you like to choose?')
# ── MIP start date: the acknowledgement the bot relays once a start date is saved (chatbot/services/mip/tools.py) ──
# {title} is Mip.title, {start_date} the date written out ("9 December 2026").
MIP_MSG_START_DATE_SET = "Got it! Your {title} MIP starts {start_date}. I'll check in with you from here."
MIP_MSG_START_DATE_SET_PAST = "Got it! Your {title} MIP started {start_date}. I'll check in with you from here."
MIP_MSG_START_DATE_UNKNOWN = ("Got it! Your {title} MIP started {start_date}, the day it was made. "
                              "I'll check in with you from here.")
# A saved start date is changed only after the user chose "Change it" and then gave a valid date.
MIP_MSG_START_DATE_CHANGED = "Updated! I’ve changed your **{title}** MIP start date to **{start_date}**."
# While a start date is saved (given by the user or the creation-day default): an unreadable or impossible date keeps
# it (a real day before the creation day gets a reply the model writes, MIP_TOOL_NEXT_START_DATE_BEFORE_CREATION_*),
MIP_MSG_START_DATE_KEEP_EXISTING = ("That date doesn’t look right. Let’s stick with your existing start date, "
                                    "**{start_date}**, for **{title}**.")
# after "Change it", "can't remember the day" is no new date: the saved one stays,
MIP_MSG_START_DATE_UNKNOWN_KEEP_EXISTING = ("No problem if you can't remember the exact date. We'll keep your "
                                           "existing start date for now. You can change it later if you remember "
                                           "the date.")
# a valid new date is not saved yet: the user is asked first (chips "Keep it" / "Change it"),
MIP_MSG_START_DATE_CONFIRM_CHANGE = ("Your **{title}** MIP start date is already set to **{start_date}**. "
                                     "Would you like to change it?")
MIP_MSG_START_DATE_KEPT = "Okay! Your **{title}** MIP will continue with the start date **{start_date}**."
MIP_MSG_START_DATE_ASK_NEW = "Sure! What date would you like to change your **{title}** MIP start date to?"
# a guessed new date (e.g. "early next month") is proposed first; only a yes to it saves it ({start_date}: the
# weekday and the day, e.g. "Monday, 4 January 2027"),
MIP_MSG_START_DATE_CONFIRM_GUESS = "Did you mean **{start_date}**?"
# a new date with no single day ("early January") is never guessed: the user is asked for an exact date ({example}:
# a date a week from today, never the saved one),
MIP_MSG_START_DATE_ASK_EXACT = "Please provide a specific date, such as **{example}**."
# a day worked out from the user's words that is already the saved date asks for another date ({start_date}: the
# weekday and the day),
MIP_MSG_START_DATE_SAME_AS_SAVED = ("**{start_date}** is already your **{title}** MIP start date. What other date "
                                    "would you like to change it to?")
# a date given right after a start-date question that the bot wrote itself (without the tool) is confirmed with the
# change named, never saved directly (tools._question_before_own_reply),
MIP_MSG_START_DATE_CONFIRM_CHANGE_TO = "Do you want to change your **{title}** MIP start date to **{start_date}**?"
# and a change that fails to save keeps the old date ({start_date}).
MIP_MSG_START_DATE_UPDATE_FAILED = ("I couldn’t update your start date just now. Your existing start date is still "
                                    "**{start_date}**. Please try again in a moment.")
# After the last allowed unusable reply, the creation day is saved as the start date. The MIP was made today:
MIP_MSG_START_DATE_DEFAULTED_TODAY = ("That didn't look like a real date, so I set the start date for **{title}** to "
                                      "today (**{start_date}**). You can change it anytime before the MIP is "
                                      "completed. I'll check in with you from here.")
# The same, when the MIP was made on an earlier day (the user came back later): the creation day is named.
MIP_MSG_START_DATE_DEFAULTED = ("That didn't look like a real date, so I set the start date for **{title}** to "
                                "**{start_date}**, the day this MIP was created. You can change it anytime before "
                                "the MIP is completed. I'll check in with you from here.")
# The same two, when the last unusable reply was a real day before the creation day: the real reason is named.
MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION_TODAY = (
    "Your plan was created today (**{start_date}**), so I've set today as the start date for **{title}**. You can "
    "change it anytime before the MIP is completed. I'll check in with you from here.")
MIP_MSG_START_DATE_DEFAULTED_BEFORE_CREATION = (
    "Your plan was created on **{start_date}**, so I've set that day as the start date for **{title}**. You can "
    "change it anytime before the MIP is completed. I'll check in with you from here.")
# The same, once the user has said the MIP is complete: the completion date is asked next, so no check-in line.
MIP_MSG_START_DATE_SET_BEFORE_COMPLETION = 'Got it! Your {title} MIP started {start_date}.'
# ── MIP completion, close and step progress: replies the bot relays when a change is refused
# (chatbot/services/mip/completion.py). {end_date} / {start_date} are dates written out ("9 December 2026").
MIP_MSG_COMPLETION_COMPLETED = 'This MIP was already completed on {end_date}, so it can no longer be changed.'
MIP_MSG_COMPLETION_NO_START_DATE = 'I need the day you started this MIP before I can save the day you completed it.'
MIP_MSG_END_DATE_INVALID = "I couldn't confirm the completion date from your reply."
# A completion day after today. The user has already finished, so these ask again in plain words: the first when
# they told Saathi on their own, the second when they said it in reply to a check-in (picked in mip/tools.py).
MIP_MSG_END_DATE_FUTURE = ("Since you've already completed your MIP, please share the date you finished it. You can "
                           "choose today or any day before today, but not a future date.")
MIP_MSG_END_DATE_FUTURE_AFTER_CHECK_IN = ("You said you've already completed it, so the day you finished will be today "
                                          "or any day before today, not a future date. Which day did you finish it?")
MIP_MSG_END_DATE_BEFORE_START = "The completion date can't be before {start_date}, the day this MIP started."
MIP_MSG_END_DATE_BEFORE_CREATION = "The completion date can't be before {created_on}, the day this MIP was made."
MIP_MSG_CLOSE_ALREADY_CLOSED = 'This MIP is already closed as not completed.'
MIP_MSG_CLOSE_NO_CHALLENGES = 'Please share what got in the way before I close this MIP.'
MIP_MSG_STEP_UNKNOWN = "This plan has no step {steps}. It has steps 1 to {count}."
MIP_MSG_COMPLETION_NOT_CLAIMED = "This MIP isn't marked as complete yet."
# The congratulation the bot relays once complete_mip saved the completion date: the day the user gave, or (they
# don't remember it) the day they said it was complete.
MIP_MSG_COMPLETED = "Congratulations on completing your {title} MIP on {end_date}! That's a great achievement."
MIP_MSG_COMPLETED_REPORTED_DAY = ("Congratulations on completing your {title} MIP! I've saved {end_date}, the day you "
                                  'told me it was complete, as its completion date.')
# ── MIP check-ins: the completion-date question used when the rule's template can't be used, e.g. it names
# {end_date}, which is never saved while this is asked (chatbot/services/mip/check_in_messages.py) ──
MIP_MSG_CHECK_IN_END_DATE_QUESTION = 'When did you complete your {title} MIP? An approximate date is fine.'
# ── MIP bot tools: results the bot gets when a tool can't run (chatbot/services/mip/tools.py) ──
MIP_MSG_TOOL_NOT_ALLOWED = "This chat can't change that MIP."
MIP_MSG_TOOL_NO_MIP = 'This chat has no MIP yet.'
MIP_MSG_TOOL_FAILED = "The change couldn't be saved. Tell the user something went wrong and to try again later."
MIP_MSG_TOOL_NEEDS_USER_REPLY = "Not saved: this needs the user's own confirmation in their next message."
ADMIN_MSG_MIP_RULE_BROKEN_PLACEHOLDER = 'The message has a broken placeholder: {error}.'
ADMIN_MSG_MIP_RULE_UNKNOWN_PLACEHOLDER = 'Placeholders {unknown} are not allowed. Use only {allowed}.'
ADMIN_MSG_MIP_RULE_CHIPS = 'Quick-reply chips must be a list of non-empty strings, e.g. ["Yes", "Not yet"].'
ADMIN_MSG_MIP_RULE_DAY_OFFSETS = 'Day offsets must be a list of whole numbers of 0 or more, e.g. [1, 2, 9].'
