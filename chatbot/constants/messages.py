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

# ── MIP admin: check-in rule form (chatbot/admin/mip_admin.py) ──────────────
ADMIN_MSG_MIP_RULE_SYNC_NOTE = (
    'Rules whose code is in chatbot/scripts/bot_setup/mip_check_in_rules.py are rewritten by the next '
    'sync_saathi_bot.py --apply, so change those there. A rule with any other code is kept as it is. '
    'The check-in engine schedules every active rule; a change applies from each MIP\'s next question or event.'
)

# ── MIP start date: replies the bot relays when a start date is refused (chatbot/services/mip/start_date.py) ──
MIP_MSG_START_DATE_COMPLETED = 'This MIP is already completed, so its start date can no longer be changed.'
# No example date and no ask: the bot asks again in its own words (MIP_TOOL_NEXT_START_DATE_REFUSED).
MIP_MSG_START_DATE_INVALID = "That doesn't look like a date I can use."
MIP_MSG_START_DATE_BEFORE_CREATION = ("The start date can't be before {created_on}, the day this MIP was made. "
                                      'Please share a date on or after it.')
# ── MIP start date: the acknowledgement the bot relays once a start date is saved (chatbot/services/mip/tools.py) ──
# {title} is Mip.title, {start_date} the date written out ("9 December 2026").
MIP_MSG_START_DATE_SET = "Got it! Your {title} MIP starts {start_date}. I'll check in with you from here."
MIP_MSG_START_DATE_SET_PAST = "Got it! Your {title} MIP started {start_date}. I'll check in with you from here."
MIP_MSG_START_DATE_UNKNOWN = ("Got it! Your {title} MIP started {start_date}, the day it was made. "
                              "I'll check in with you from here.")
MIP_MSG_START_DATE_CHANGED = ("Got it! The start date of your {title} MIP is now {start_date}. "
                              "I'll check in with you from here.")
MIP_MSG_START_DATE_DEFAULTED = ("I couldn't get a start date I can use, so your {title} MIP starts {start_date}, "
                                "the day it was made. You can change it until the MIP is completed. "
                                "I'll check in with you from here.")
# The same, once the user has said the MIP is complete: the completion date is asked next, so no check-in line.
MIP_MSG_START_DATE_SET_BEFORE_COMPLETION = 'Got it! Your {title} MIP started {start_date}.'
# ── MIP completion, close and step progress: replies the bot relays when a change is refused
# (chatbot/services/mip/completion.py). {end_date} / {start_date} are dates written out ("9 December 2026").
MIP_MSG_COMPLETION_COMPLETED = 'This MIP was already completed on {end_date}, so it can no longer be changed.'
MIP_MSG_COMPLETION_NO_START_DATE = 'I need the day you started this MIP before I can save the day you completed it.'
MIP_MSG_END_DATE_INVALID = "That doesn't look like a completion date I can use."
MIP_MSG_END_DATE_FUTURE = "The completion date can't be after today."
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
